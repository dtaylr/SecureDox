# Intake Queue Outage

Alerts: `IntakeBacklogGrowing`, `IntakeLoadShedding`, `DocumentsStuck`
(observability/prometheus/alerts.yml). Redis itself being down is still
detected with the readiness probe below.

Covers three failures: Redis (the intake queue) is down, the worker dies or
falls behind, or documents are stranded in a non-terminal status.

## Signals

- `GET /ready` returns 503 with `"queue": "error"` while Redis is down.
- Uploads still return 202. The API stages each job in `outbox_messages`, and the rows stay unpublished (`published_at` is null) until Redis returns.
- `securedox_queue_depth` grows while the worker is down or slow. The worker sets it every second for each part of the pipeline: `queue="intake"` (waiting), `delayed` (waiting for a retry), `processing` (taken by a consumer), `dead` (dead-letter). The API also sets `intake` each time `/ready` is called, so the value keeps moving while the worker is down.
- When the intake backlog reaches `INTAKE_MAX_BACKLOG` (default 5000), uploads get 503 with code `SERVICE_BUSY` and `Retry-After` (`INTAKE_RETRY_AFTER_SECONDS`, default 30), and `securedox_intake_shed_total` rises. Nothing is stored for a refused upload; the client retries later.
- `securedox_documents_stuck{status}` counts documents whose non-terminal status has not changed for `STUCK_DOCUMENT_AFTER_SECONDS` (default 900).
- `securedox_jobs_processed_total` stops increasing on the worker.
- Worker logs show `queue_unavailable` (Redis down) or stop entirely (worker down).

## Triage

1. Check `make ps`: is `redis` or `worker` down or restarting?
2. Call `/ready` and read `checks`: it names the dependency that is down.
3. Count staged jobs: `select count(*) from outbox_messages where published_at is null;`
4. Count queued and parked jobs: `redis-cli LLEN securedox:intake` and `redis-cli LLEN securedox:intake:dead`.

## Mitigation

- Restart the failed service: `docker compose -f infra/docker/docker-compose.yml --env-file .env up -d --wait redis worker`.
- Do not replay outbox rows by hand. The worker's outbox relay publishes rows older than 30 seconds every 10 seconds.
- Dead-letter queue: once the cause is fixed, sort it with a dry run, then apply. Entries whose document has since finished (or was deleted) are dropped; entries whose document is still in flight go back on the queue with a fresh retry budget (attempt 1); anything that is not a readable job stays for a human:

  ```bash
  docker compose -f infra/docker/docker-compose.yml --env-file .env exec worker python -m worker.recovery --dead-letter
  docker compose -f infra/docker/docker-compose.yml --env-file .env exec worker python -m worker.recovery --dead-letter --apply
  ```

  Each entry is removed by its exact value in the same transaction as its replay, so it is safe while the worker runs.

- Load shedding (`IntakeLoadShedding`) means the workers are behind, not broken. Add worker replicas or concurrency; raise `INTAKE_MAX_BACKLOG` only if the longer wait is acceptable (backlog / drain rate = wait).
- Stuck documents (`DocumentsStuck`): list them with a dry run, then re-stage the ones that have no job left in Redis:

  ```bash
  docker compose -f infra/docker/docker-compose.yml --env-file .env exec worker python -m worker.recovery
  docker compose -f infra/docker/docker-compose.yml --env-file .env exec worker python -m worker.recovery --apply
  ```

  A document whose job is still in the queue, the delayed set, a processing list or the dead-letter queue is left alone, so recovery never runs a job twice at once. Re-staged jobs go through the outbox; the relay publishes them within about 40 seconds.

## Jobs the worker had already taken

A job the worker has taken sits in that worker's processing list
(`securedox:intake:processing:<consumer>`) until its outcome is recorded, and a
scheduled retry sits in `securedox:intake:delayed` (scored by the epoch second it
is due). Each worker refreshes `securedox:intake:heartbeat:<consumer>` (TTL 15
seconds). When a worker dies, another one moves its processing list back to the
head of the queue once the heartbeat expires, and logs
`dead_consumer_jobs_recovered`. No manual step is needed.

To inspect:

```sh
redis-cli SMEMBERS securedox:intake:consumers
redis-cli LRANGE securedox:intake:processing:<consumer> 0 -1
redis-cli ZRANGE securedox:intake:delayed 0 -1 WITHSCORES
```

If no worker is running, nothing is recovered: start one. A job that crashes the
worker every time is requeued every time; look for the same `document_id` in
repeated `dead_consumer_jobs_recovered` lines and dead-letter it by hand.

Documents stuck in `EXTRACTING` from before this change (326dc1d) can be
requeued from their outbox payload:

```sql
select o.payload from outbox_messages o join documents d on d.id = o.document_id
 where d.status = 'EXTRACTING' and d.updated_at < now() - interval '10 minutes';
```

```sh
redis-cli RPUSH securedox:intake '<payload>'
```

## Verification

- `/ready` returns 200.
- No outbox rows are left with `published_at` null.
- `securedox_queue_depth` returns to its baseline, and documents uploaded during the outage reach `REVIEW_REQUIRED`, `VALIDATED` or `REJECTED`.

## Failure Injection Drill

Run `make test-chaos` (or `tests/chaos/run-scenarios.sh -k "queue_outage or worker_crash"`). The queue outage scenario stops Redis, uploads a document and checks that the outbox relays it once Redis is back. The worker crash scenarios kill the worker with jobs queued, with a job in flight, and during a retry backoff, and check that every job is processed. Confirm the correlation_id of each upload appears in the worker's `job_complete` log line.
