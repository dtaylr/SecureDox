# Local shadow pilot

Three historical revision pairs were analyzed locally using deterministic QIP.
These are observations, not precision or recall measurements because no
independent change-to-test ground truth exists.

| Pair | Changed area | Initial selected tests | Reviewed selected tests | Finding |
| --- | --- | ---: | ---: | --- |
| HEAD~1..HEAD | QIP and agent assets | 55 | 7 | Generic `models.py` was incorrectly called a database schema change; path rule corrected. |
| HEAD~2..HEAD~1 | Agent assets | 48 | pending | Earlier substring mapping selected unrelated suites. |
| HEAD~3..HEAD~2 | Security workflow and pre-commit | 32 | 0 | Broad inferred mapping produced unrelated tests; removed. |

The zero selection for workflow-only changes is an explicit limitation: QIP
does not model CI workflow ownership of checks. Mandatory host release gates
continue to run independently. This pilot does not qualify policy enforcement.
