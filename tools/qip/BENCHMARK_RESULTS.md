# Benchmark Results

Initial local verification covers contract strictness, repository dependency scanning, exact revision binding, artifact generation, and CLI health. This is a smoke/integration suite, not the requested held-out benchmark. Precision/recall targets are therefore **not measured** and production qualification is not claimed.

Retrieval is now measured by `qip evaluate` on ten labelled changes (`benchmarks/rag.json`). On 2026-12-29, recall at 8 rose from 0.17 with term counting to 0.48 with BM25, and to 0.63 once the search also used the changed file's symbol names and opening lines. On 27 cases taken from files committed together, which the evaluation does not include, the last step went from 0.34 to 0.52. Ten labels are too few to claim production quality.
