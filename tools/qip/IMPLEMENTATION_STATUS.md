# QIP Implementation Status

## Current phase

Phase 7 local advisory module delivered; external provider and remote CI execution remain pending.

## Implemented and verified

- Pydantic v2 contracts for request, changes, dependencies, tests, evidence, gaps, risk, release assessment, and evaluation result.
- Exact Git revision resolution, merge-base discovery, rename-aware change detection, numstat, symbol heuristics, and change classification.
- Language-agnostic import scanning with reverse dependency traversal, bounded explainable paths, cycles tolerated, and unresolved imports reported.
- Repository test discovery and observed/inferred test mappings.
- Lexical evidence ingestion/retrieval with provenance and bounded content.
- Safe deterministic mock AI provider and explicit disabled/mock/unavailable status.
- Deterministic weighted risk model and advisory policy triggers.
- CLI commands: `doctor`, `validate-config`, `analyze`, `report`, `evaluate`, `compare`.
- JSON and Markdown artifacts plus local unit/integration tests.

## Remaining / partial

- Live LLM adapters and semantic embeddings remain intentionally disabled; provider output validation and outage handling are implemented at the boundary.
- Runtime artifact ingestion, deterministic API/database diff findings, historical defect scoring, artifact manifests, and held-out behavioral evaluation are implemented.
- Compiler-grade AST/semantic analysis and full schema compatibility tooling remain future work.
- CI advisory workflow is additive and local validation is available; remote CI results are not claimed.

## Verification

Run: `python -m pytest tools/qip/tests -q`.
