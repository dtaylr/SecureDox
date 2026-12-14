# QIP Architecture

The engine is an isolated Python package with typed contracts at its boundaries. `git.py` resolves immutable revisions and produces a `ChangeSet`; `analysis.py` constructs dependency and test evidence; `retrieval.py` provides a lexical baseline; `providers.py` is the provider boundary; `risk.py` owns deterministic scoring; `pipeline.py` composes the assessment; `cli.py` writes artifacts.

The deterministic path remains usable when AI is disabled or unavailable. Repository-specific behavior is represented by paths and evidence, not hardcoded release decisions. The LLM boundary is intentionally narrow: it can propose candidate gaps, while risk and policy decisions remain deterministic.
