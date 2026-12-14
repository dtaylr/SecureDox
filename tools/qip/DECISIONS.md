# Decisions

- Python/Pydantic was selected because the repository already has Python test and service assets and typed JSON contracts are central to QIP.
- SQLite was deferred because report artifacts are sufficient for the first portable advisory module.
- Lexical retrieval is the default baseline; embeddings require a separate approved provider and data-retention decision.
- Advisory mode is the only default. Existing mandatory tests are never reduced by QIP.
- Mock AI results are visibly labeled and never represented as live validation.
