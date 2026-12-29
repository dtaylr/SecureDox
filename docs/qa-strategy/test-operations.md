# Test operations

How the suites stay fast and believable as they grow.

| Practice                   | Where it lives                                                           |
| -------------------------- | ------------------------------------------------------------------------ |
| Failure classification     | `scripts/reporting/classify-failures.ts`, shown on the run dashboard     |
| Deterministic mocks        | `apps/worker/worker/ocr/mock.py`, `apps/worker/tests/scripted_vendor.py` |
| Isolated test data         | `tests/helpers/tenant_factory.py`, `tests/conftest.py`                   |
| Duration-balanced sharding | `tests/testops/sharding.py`, `tests/testops/durations.json`              |
| Golden datasets            | `tests/fixtures/golden/documents.json`, `tools/qip/benchmarks/rag.json`  |
| Metamorphic testing        | `apps/worker/tests/test_metamorphic.py`, `tools/qip/tests/test_rag.py`   |
| RAG evaluation             | `tools/qip/qip/rag.py`, run by `qip evaluate`                            |
| Quarantine with a deadline | `tests/testops/quarantine.py`, `tests/testops/quarantine.json`           |

## Failure classification

The run dashboard has a "Why tests failed" section. Each failure gets a likely
cause from its message, and a next step:

| Likely cause | Example                                                    |
| ------------ | ---------------------------------------------------------- |
| environment  | connection refused, a 502, 503 or 504 from a dead upstream |
| test data    | a duplicate document, a unique key violation               |
| test code    | a missing fixture, an import error, an ambiguous selector  |
| timing       | timed out waiting for a document                           |
| flaky        | failed, then passed on a retry                             |
| product      | any other failed assertion                                 |
| unclassified | no rule knows the message                                  |

It also counts the tests that never ran because the stack was down, and names
containers that were not healthy. A suite that skips everything looks green in
pytest, so this is the place that says it proved nothing.

The classification is a first guess and changes no gate result. A failure put
down to the environment still blocks.

## Deterministic mocks

- `MockOcrAdapter` derives its answer from a hash of the document, so the same
  bytes give the same extraction on any machine. Golden values in
  `apps/worker/tests/test_ocr_mocks.py` pin that. Degraded mode is repeatable too.
- `ScriptedVendor` stands in for the paid OCR vendor. A test gives it a script
  such as `[503, "timeout", extraction({...})]`. It uses no network, and a
  request the script does not expect fails the test.

Both adapters are checked against the same rule: every catalogue field is
present in the result.

## Isolated test data

`admin_api` signs in to a new tenant for each test. Documents, duplicate
detection, lists and audit logs are scoped to a tenant, so tests can run in any
order, in parallel, or again on a stack that was not reset.

Test tenants are not deleted. Audit rows are append-only in the database, and
they refer to their tenant. The rows go with the stack's volume (`make down`).

Not isolated yet: the Playwright and contract suites, the chaos and scale
suites, `tests/security`, and the cross-tenant module. They sign in to the
seeded tenants and keep apart by uploading unique files.

## Duration-balanced sharding

```bash
python -m pytest tests/api tests/db tests/ocr --shard 1/3
```

Files are dealt out longest first, each to the shard with the least work so
far. Measured locally on 2026-12-28, the chaos suite takes 279 s. The recorded
times split it into three shards of 91, 90 and 98 s. Dealing the same files out
by count gives 32, 161 and 86 s.

- A file is never split, so the slowest file sets the floor (86 s for chaos).
- A new file counts as the median until its time is recorded.
- Chaos scenarios stop services, so each chaos shard needs a stack of its own.
  The API, database and OCR suites can share one.

Refresh the times after a full run:

```bash
python -m tests.testops.sharding record reports/junit-*.xml
```

`release-gates.yml` runs the chaos suite this way on `main`: three shards, each
with its own stack, beside the other evidence. `tests/testops/merge_junit.py`
joins their reports for the release decision.

## Golden datasets

A golden dataset holds agreed outcomes, written by hand and changed only when
the decision behind them changes.

| Dataset                                | What it fixes                                             | Checked by                                   |
| -------------------------------------- | --------------------------------------------------------- | -------------------------------------------- |
| `tests/fixtures/golden/documents.json` | fields, decision and reasons for all of `test-documents/` | `apps/worker/tests/test_golden_documents.py` |
| `tools/qip/benchmarks/rag.json`        | the files a reviewer needs, and answers labelled by hand  | `tools/qip/tests/test_rag.py`                |

A new file in `test-documents/` fails the suite until it has an agreed outcome.

## Metamorphic testing

These tests change an input in a known way and check how the result moves. They
need no expected output, so they also cover inputs nobody has labelled.

- Documents (`apps/worker/tests/test_metamorphic.py`): another name, another
  field order or extra bytes never change the decision. A worse scan or a
  missing field never improves it.
- Retrieval (`tools/qip/tests/test_rag.py`): the order of the files, and the
  case, order or repetition of the query words, never change what is found.

A value the OCR vendor returns without a confidence goes to a human review.

## RAG evaluation

QIP, the release risk tool, retrieves repository files as evidence.
It searches for each changed file by its path, symbol names and opening lines,
and ranks files that import it, or that it imports, higher.
`qip evaluate` scores that:

| Metric               | Question it answers                             | 2026-12-29 | Minimum |
| -------------------- | ----------------------------------------------- | ---------- | ------- |
| recall at 8          | how many of the needed files are found?         | 0.66       | 0.64    |
| mean reciprocal rank | how high is the first needed file?              | 0.73       | 0.71    |
| judge accuracy       | does the judge agree with the hand-made labels? | 1.0        | 1.0     |

The search is scored on 52 labelled changes in `tools/qip/benchmarks/rag.json`.
The 42 with a `why` are drafts that await human review.

The judge decides whether an answer is faithful (every sentence is supported by
its evidence) and relevant (it addresses the question). It compares words, so it
is free and repeatable, but it misses an answer that reuses the evidence's words
to say the opposite. The dataset records that miss.

QIP has no live model, so faithfulness is measured on labelled answers, not on a
model's output. The minimums stop quality from dropping; they are not a target.

## Where these run

| Check                            | CI job                                                   | If it fails            |
| -------------------------------- | -------------------------------------------------------- | ---------------------- |
| golden and metamorphic documents | `merge gate unit tests`                                  | the merge is blocked   |
| RAG evaluation                   | `qip-advisory` on pull requests, `release-gates` on both | reported, not blocking |
| sharding and quarantine rules    | `platform and iac checks`                                | the merge is blocked   |

## Quarantine

A quarantined test still runs, but its failure does not fail its suite. Add an
entry to `tests/testops/quarantine.json`:

```json
{
  "test": "tests/chaos/test_worker_crash.py::test_name",
  "reason": "what is unstable, and what was tried",
  "owner": "platform-sre",
  "issue": "https://github.com/dtaylr/SecureDox/issues/0",
  "opened": "2026-12-28"
}
```

| The test proves      | Time to fix                                                |
| -------------------- | ---------------------------------------------------------- |
| a P0 area            | cannot be quarantined: fix it                              |
| a P1 area            | cannot be quarantined: use `security/policies/waivers.yml` |
| a P2 area            | 14 days                                                    |
| no area (`unlisted`) | 7 days                                                     |

At most five tests can be quarantined at once. The deadline enforces itself:
after it, the test's failures count again, and `tests/architecture` fails until
the entry is removed. The run dashboard lists each entry with the days left.

This is separate from the 2% flake limit in the release scorecard, which
measures how often end-to-end tests need a retry.
