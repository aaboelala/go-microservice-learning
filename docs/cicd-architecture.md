# GitFlow CI/CD Architecture — `go-microservice-learning`

This repository uses a centralized **GitFlow Monorepo CI/CD Orchestrator** built on top of reusable GitHub workflows (`.github/workflows/`) and pinned Composite Actions from [`aaboelala/ci-cd-component`](https://github.com/aaboelala/ci-cd-component) (`@01380bf15cc77c486d67c4386e522d80e4995e1e`).

---

## 1. Architecture Overview

```mermaid
flowchart TD
    EV["GitHub Event<br/>pull_request | push (branches + vX.Y.Z tags) | merge_group | workflow_dispatch"]
    ORCH["orchestrator.yml<br/>Central Entrypoint & Policy Gate"]
    PLAN["plan job<br/>resolve-impact.py + dependency-graph.json"]

    subgraph RO["Read-Only Validation Layer (contents: read)"]
      GOCI["go-service-ci.yml<br/>go-verify + trivy-dependency-scan + optional sonar"]
      PYCI["python-service-ci.yml<br/>python-verify + trivy-dependency-scan + optional sonar"]
      CT["contract-tests.yml<br/>check-proto-sync.py + check-event-contract.py"]
      IT["integration-tests.yml<br/>gRPC + RabbitMQ service tests"]
      PRIMG["pr-image-security.yml<br/>Local Buildx + Trivy scan (NO PUSH)"]
    end

    GATE["monorepo-ci / required<br/>Stable Required Status Check (if: always())"]

    subgraph PUB["Trusted Publishing Layer (job-scoped packages: write + Environments)"]
      BP["build-publish.yml<br/>Local Trivy gate → docker-buildx-push → Manifest JSON"]
      PR["promote-release.yml<br/>resolve-release-manifest.py → image-promote (NO REBUILD)"]
    end

    GHCR["GHCR<br/>Immutable Tags & SHA-256 Digests"]

    EV --> ORCH --> PLAN
    PLAN --> GOCI & PYCI & CT & IT & PRIMG
    GOCI & PYCI & CT & IT & PRIMG --> GATE
    GATE -->|develop / release/* push<br/>or merged hotfix/* → main| BP --> GHCR
    GATE -->|merged release/* → main<br/>or vX.Y.Z tag push| PR --> GHCR
```

### Separation of Responsibilities
| Layer | Location | Owns |
|---|---|---|
| **Orchestrator** | `.github/workflows/orchestrator.yml` | Event triggers, concurrency, read-only default permissions, calling reusable workflows, `monorepo-ci / required` gate |
| **Dependency Graph** | `.github/config/dependency-graph.json` | Service definitions, runtime/directory/Dockerfile/image names, contracts, runtime dependencies, global rules, ignores, GitFlow targets |
| **Policy & Impact Engine** | `.github/scripts/resolve-impact.py` | Fail-closed config validation, GitFlow enforcement, `git diff --no-renames`, impact resolution, fallback handling, output serialization |
| **Contract Checks** | `.github/scripts/check-proto-sync.py`, `check-event-contract.py` | Byte-identical proto/stub verification and Go↔Python RabbitMQ exchange/routing-key/version parity |
| **Manifest Verifier** | `.github/scripts/resolve-release-manifest.py` | Fail-closed immutable digest resolution & provenance verification for release/tag promotions |
| **Reusable Workflows** | `.github/workflows/*.yml` | Service/lifecycle orchestration using `workflow_call` |
| **Composite Actions** | `aaboelala/ci-cd-component` | Atomic CI execution (`go-verify`, `python-verify`, `trivy-dependency-scan`, `sonarqube-scan`, `trivy-image-scan`, `docker-buildx-push`, `image-promote`) |

---

## 2. GitFlow Branching & Artifact Lifecycle

| Event | Source → Target | Policy | Integration / PR Scan | Artifact Action | Image Tag(s) | Rebuild? |
|---|---|---|---|---|---|---|
| `push` | `feature/*`, `bugfix/*`, `hotfix/*` | `short_lived_branch_validation` | Skipped (fast feedback) | `none` | — | No |
| `pull_request` (active/edited) | `feature/*` → `develop`<br/>`bugfix/*` → `develop` or `release/*`<br/>`release/*` → `main` or `develop`<br/>`hotfix/*` → `main`, `develop`, or `release/*` | `pull_request_validation` | **Yes** (local Buildx + Trivy, NO push) | `none` | local ephemeral only | Local scan only |
| `pull_request` (invalid) | e.g., `feature/*` → `main`, `develop` → `release/*` | **FAIL (exit 1)** | Blocked | — | — | No |
| `pull_request` (`closed`, unmerged) | Any | `closed_without_merge` | Skipped | `none` | — | No |
| `pull_request` (`closed`, merged) | Any non-`main` target | `merged_backflow_pr` | Skipped (`push` owns it) | `none` | — | No |
| `push` | `develop` | `develop_integration` | Integration: Yes | `publish_dev_images` | `dev-<sha12>` | Affected only |
| `push` | `release/X.Y.Z` | `release_candidate` | Integration: Yes | `publish_rc_images` | `rc-X.Y.Z-<sha12>` | Affected only |
| `pull_request` (`closed`, merged) | `release/X.Y.Z` → `main` | `release_merge_to_main` | Skipped (already tested) | `promote_release_digest` | `vX.Y.Z`, `X.Y.Z`, `prod-<sha12>` | **Never** |
| `pull_request` (`closed`, merged) | `hotfix/*` → `main` | `hotfix_merge_to_main` | Pre-publish Trivy gate | `build_and_publish_hotfix` | `hotfix-<sha12>`, `prod-<sha12>` | Affected only |
| `push` (tag) | `vMAJOR.MINOR.PATCH` | `version_tag_promotion` | Skipped | `promote_version_tag` | `vX.Y.Z`, `X.Y.Z`, `prod-<sha12>` | **Never** |
| `push` (`deleted: true` / all-zero `after`) | Allowed branches / tags | `branch_deleted` / `tag_deleted` | Skipped | `none` | — | No |
| `merge_group` | `main`, `develop`, `release/*` | `merge_queue_validation` | Integration + PR scan | `none` | — | Local scan only |
| `workflow_dispatch` | Any | `manual_full_validation` | Full | `none` | — | Local scan only |

> **Never `:latest`:** All tags are immutable SHA-based or strict SemVer tags. `docker-buildx-push` sets `flavor: latest=false`.

---

## 3. Image Naming, Manifests & QA Handoff

- **Registry:** `ghcr.io/<owner-lowercase>/<image-name>`
  - `user-service`
  - `product-service`
  - `order-service`
  - `notification-service`
- **Digest Manifest Artifact:** Every `build-publish.yml` job uploads `image-manifest-<service>-<full-sha>` (90-day retention) containing:
  ```json
  {
    "schema_version": 1,
    "commit_sha": "<40-char-sha>",
    "ref_name": "release/1.2.0",
    "artifact_action": "publish_rc_images",
    "workflow_run_id": "<run-id>",
    "images": [
      {
        "service": "order",
        "image": "ghcr.io/aaboelala/order-service",
        "tag": "rc-1.2.0-<sha12>",
        "digest": "sha256:...",
        "scan_status": "passed"
      }
    ]
  }
  ```
- **How QA consumes images:** Pull exact immutable digests (`ghcr.io/<owner>/<service>@sha256:...`) listed in the `release/*` or `develop` workflow run's `image-manifest-*` artifact / step summary. Never pull moving branch tags.
- **How `promote-release.yml` prevents rebuilding:** Downloads and validates the manifest JSON for `source-commit-sha`, verifies `scan_status == "passed"`, `commit_sha` provenance, and allowed `artifact_action`, then calls `image-promote` (`crane tag` + `verify-digest: "true"`). Missing/mismatched digests fail closed.

---

## 4. Required GitHub Repository Settings

1. **Create permanent branch `develop`** (currently only `main` exists).
2. **Branch Protection / Rulesets** on `main`, `develop`, and `release/*`:
   - Require a Pull Request before merging (blocks unauthorized direct pushes to `main`, since `main` is intentionally omitted from `on.push.branches`).
   - Require status check: **`monorepo-ci / required`**.
   - Require branches to be up to date before merging.
   - Disallow force pushes and deletions.
3. **GitHub Environments** (Settings → Environments):
   - `development`: allow `develop` branch.
   - `release-candidate`: allow `release/*` branches.
   - `production`: allow `main` branch + `v*.*.*` tags; configure required reviewers for production approval.
4. **Workflow Permissions:** Set default `GITHUB_TOKEN` permission to **Read repository contents and packages**. Only `build-publish.yml` and `promote-release.yml` request job-scoped `packages: write`.
5. **Optional Repository Variables & Secrets:**
   - `vars.GO_LINTER_ENABLED` (`"true"` once `.golangci.yml` is added and lint issues resolved)
   - `vars.PYTHON_RUFF_ENABLED` (`"true"` once `ruff` is added to `notification_service/requirements-dev.txt`)
   - `vars.BUILDKIT_CACHE_ENABLED` (`"true"` once registry cache packages exist)
   - `vars.SONAR_ENABLED` (`"true"`), `vars.SONAR_HOST_URL`, and `secrets.SONAR_TOKEN` (for SonarQube Quality Gate)

---

## 5. Adding a New Service

Update **only** `.github/config/dependency-graph.json` — no changes needed to `orchestrator.yml` or `resolve-impact.py`:

1. Add the service ID to `service_order`.
2. Add an entry under `services` with `display_name`, `runtime` (`"go"` or `"python"`), `directory`, `dockerfile`, `image_name` (lowercase), and `paths`.
3. Add any shared wire contracts under `contracts` and runtime couplings under `dependencies`.
4. Add unit tests in `tests/ci/test_cicd_architecture.py` and run:
   ```bash
   python3 -m unittest discover -s tests/ci -v
   ```
