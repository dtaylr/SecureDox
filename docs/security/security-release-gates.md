# Security Release Gates

Security gates are release blockers, not informational dashboards.

## Required Evidence

| Evidence                | Source                                                                                | Blocks On                               |
| ----------------------- | ------------------------------------------------------------------------------------- | --------------------------------------- |
| Secret scan             | `reports/gitleaks.sarif`                                                              | Any finding                             |
| SAST                    | `reports/semgrep.sarif`                                                               | Any ERROR or WARNING finding            |
| Dependency scan         | `reports/trivy-fs.json`                                                               | Any critical vulnerability              |
| Container scan          | `reports/trivy-images.json`                                                           | Any critical vulnerability              |
| SBOM                    | `security/sbom/securedox-source.cdx.json`, `security/sbom/securedox-source.spdx.json` | Missing file, or one that lists nothing |
| IDOR tests              | `tests/reports/security-playwright-results.json`                                      | Missing/failing IDOR spec               |
| Log redaction tests     | `tests/reports/security-playwright-results.json`                                      | Missing/failing redaction spec          |
| Upload validation tests | `tests/reports/security-playwright-results.json`                                      | Missing/failing upload validation spec  |

A report that is missing, empty, unreadable or covers nothing also blocks.

`yarn test:scanners` runs before the scans. It plants a secret, unsafe code and a
vulnerable package in a throwaway repository and fails if a scanner misses one.

The API refuses to start with a published or short `AUTH_JWT_SECRET` when
`SECUREDOX_ENV` is `staging` or `production`. Every deployment must set
`SECUREDOX_ENV`: it defaults to `local`, where the check does not apply.

Inline comments that silence a finding (`nosemgrep`, `gitleaks:allow`,
`hadolint ignore`) have no effect on these scans. To accept a finding, change the
scanner's locked config. The scans also run daily, so a new vulnerability does not
wait for the next pull request.

## Policy Files

- `security/policies/dependency-policy.yml`
- `security/policies/container-policy.yml`
- `security/policies/release-security-policy.yml`
- `security/gitleaks/gitleaks.toml`
- `security/semgrep/rules.yml`
- `security/trivy/trivy.yaml`

## Failure Examples

- A leaked token appears in a commit.
- A tenant can read another tenant's document.
- A document parser exception leaks raw document content.
- A critical container vulnerability is present.
- SBOM generation fails.

Every exception requires a ticket, owner, expiry, and compensating control.
