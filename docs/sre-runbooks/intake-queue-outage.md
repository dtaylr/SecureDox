# Intake Queue Outage

Alert: none yet. Detect it with the readiness probe and the queue depth below.

Covers two failures: Redis (the intake queue) is down, or the worker dies.

## Signals

- `GET /ready` returns 503 with `"queue": "error"` while Redis is down.
- Uploads still return 202. The API stages each job in `outbox_messages`, and the rows stay unpublished (`published_at` is null) until Redis returns.
- `securedox_queue_depth{queue="intake"}` grows while the worker is down. The API sets it each time `/ready` is called.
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
- A job that ended on the dead-letter queue can be replayed once the cause is fixed: `redis-cli LMOVE securedox:intake:dead securedox:intake LEFT RIGHT`.

## Known gap: jobs the worker had already taken

If the worker dies while it is processing a job, or while a job waits out a retry backoff, that job is lost. The worker takes jobs with BLPOP, which removes them from Redis, and holds a pending retry in memory. The document stays `EXTRACTING` and is in neither queue, and its outbox row is already marked published. tests/chaos/test_worker_crash.py reproduces both cases as strict xfails.

To find affected documents, look for documents in `EXTRACTING` that are not in either queue:

```sql
select id, tenant_id, updated_at from documents
 where status = 'EXTRACTING' and updated_at < now() - interval '10 minutes';
```

Requeue each one by pushing its outbox payload back onto the queue:

```sql
select payload from outbox_messages where document_id = '<id>';
```

```sh
redis-cli RPUSH securedox:intake '<payload>'
```

## Verification

- `/ready` returns 200.
- No outbox rows are left with `published_at` null.
- `securedox_queue_depth` returns to its baseline, and documents uploaded during the outage reach `REVIEW_REQUIRED`, `VALIDATED` or `REJECTED`.

## Failure Injection Drill

Run `make test-chaos` (or `tests/chaos/run-scenarios.sh -k "queue_outage or worker_crash"`). The queue outage scenario stops Redis, uploads a document and checks that the outbox relays it once Redis is back. The worker crash scenario kills the worker with jobs queued and checks that they are processed after the restart. Confirm the correlation_id of each upload appears in the worker's `job_complete` log line.
