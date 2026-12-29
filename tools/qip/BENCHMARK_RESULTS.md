# Benchmark Results

Initial local verification covers contract strictness, repository dependency scanning, exact revision binding, artifact generation, and CLI health. This is a smoke/integration suite, not the requested held-out benchmark. Precision/recall targets are therefore **not measured** and production qualification is not claimed.

Retrieval is now measured by `qip evaluate` (`benchmarks/rag.json`), at first on ten labelled changes. On 2026-12-29, recall at 8 rose from 0.17 with term counting to 0.48 with BM25, and to 0.63 once the search also used the changed file's symbol names and opening lines. On 27 cases taken from files committed together, which the evaluation does not include, the last step went from 0.34 to 0.52.

The benchmark now has 52 labelled changes; the 42 added ones are drafts awaiting human review. Ranking files linked by imports higher moved recall at 8 from 0.62 to 0.66 and mean reciprocal rank from 0.69 to 0.73. On the 27 commit cases, recall went from 0.48 to 0.52. The first ten labels alone fell from 0.63 to 0.55, so a difference this size on ten cases means little. This is still too few to claim production quality.
