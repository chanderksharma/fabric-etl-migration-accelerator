---
title: Security Scan Results
description: Dependency, static-analysis, and platform security validation evidence
ms.date: 2026-12-13
---

| Scan | Command | Result |
|------|---------|--------|
| Python dependency audit | `pip-audit --strict --disable-pip --require-hashes -r requirements/dev.txt` in the `python-supply-chain` job of `.github/workflows/ci.yml` (and `azure-pipelines.yml`), after verifying the hash-locked `requirements/*.txt` match their `.in` inputs | Enforced in CI; the job fails on any known vulnerability. The earlier `uv.lock` audit (94 packages, no findings, see AF-09) no longer applies because `uv.lock` was replaced by the hash-locked requirement files |
| Web dependency audit | `npm audit --audit-level=high --omit=dev` for `apps/etl-migration-assessment-app` and its `rayfin/functions` | Enforced in CI |
| Container image scan | Trivy (`CRITICAL`, `HIGH`, unfixed ignored) plus a CycloneDX image SBOM in the `container` job | Enforced in CI |
| Static analysis (SAST) | GitHub CodeQL `security-extended` (`python`, `javascript-typescript`), Ruff (including selected `S` rules), and `mypy --strict` | Enforced in CI |
| Adversarial and fuzz tests | `pytest tests/test_malicious_inputs.py tests/test_codegen_fuzz.py` | Run with every `pytest`. The fuzz suite pins six open code-generation defects as strict `xfail` tests (see [Known gaps](../Security/threat-model.md#known-gaps)) |
| Threat model | STRIDE review (`docs/Security/threat-model.md`) | Updated 2026-12-13, including an explicit known-gaps list |

The SDL prerequisites (STRIDE threat modeling, SAST, dependency vulnerability
scanning, and OIDC workload identity support) are implemented. Customer-data
sanitization is complete in the working tree only: Git history still contains
customer-derived generated artifacts (commit `617bed4`) that must be purged
before the repository is shared further.
