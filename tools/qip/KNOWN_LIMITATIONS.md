# Known Limitations

- Import resolution is heuristic and does not yet fully implement TypeScript path aliases or Python packaging semantics.
- Full compiler-grade TypeScript/Python resolution and removed-assertion detection remain outside the lightweight analyzer.
- Runtime coverage and historical defect inputs are supported only through explicit, repository-scoped artifacts; missing artifacts abstain rather than fabricate measurements.
- The AI implementation is a deterministic mock provider; no live provider is enabled. Live-provider production claims remain out of scope.
- API/database contract findings are deterministic diff signals, not a replacement for full schema compatibility tooling.
