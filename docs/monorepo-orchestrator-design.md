# Monorepo CI Orchestrator — Architecture & Design Document

> This document describes the architecture, policy rules, impact-resolution algorithm, security model, and target fixes for the monorepo CI orchestrator currently staged in `monorepo-orchestrator-starter/`.
>
> **Status:** Planner-only increment (resolves and reports execution plans; does not yet execute service CI jobs or publish images).  
> **Location note:** GitHub Actions only reads workflows from root `.github/workflows/`. The starter files currently live under `monorepo-orchestrator-starter/.github/` and must be promoted to root `.github/` when ready to activate on GitHub.

---

## 1. Architecture Overview

The orchestrator is a **policy and impact planner** for a four-service polyglot monorepo:

| Service ID | Directory | Stack | Ports | Responsibility |
|---|---|---|---|---|
| `user` | `user_service/` | Go `1.26.3` · Fiber v2 · GORM · PostgreSQL | REST `:8080` | Auth authority: user CRUD, bcrypt, HS256 JWT issuer |
| `product` | `product_service/` | Go `1.26.3` · Fiber v2 · gRPC · GORM · PostgreSQL | REST `:8081`, gRPC `:50051` | Product catalog, stock/status, gRPC `ProductService.GetProduct` server |
| `order` | `order_service/` | Go `1.26.3` · Fiber v2 · gRPC client · RabbitMQ · Outbox · PostgreSQL | REST `:8082` | Orders, gRPC client to Product, transactional outbox publisher for `order.created` / `order.cancelled` |
| `notification` | `notification_service/` | Python `3.11` · Django `5.2.19` · DRF · Pika · PostgreSQL/SQLite | REST `:8000` + Consumer process | In-app notifications API + RabbitMQ consumer with idempotency (`ProcessedEvent`) and DLQ |

### Actual Service Communication Graph

```mermaid
flowchart LR
    Client["HTTP Client"]
    US["user_service<br/>(Go · :8080)<br/>JWT Issuer (HS256)"]
    PS["product_service<br/>(Go · :8081 / gRPC :50051)"]
    OS["order_service<br/>(Go · :8082)<br/>Outbox Dispatcher"]
    MQ["RabbitMQ<br/>exchange: order.events (topic)"]
    NS["notification_service<br/>(Python/Django · :8000)<br/>API + order_consumer"]

    Client -->|REST| US
    Client -->|REST + Bearer JWT| PS
    Client -->|REST + Bearer JWT| OS
    Client -->|REST + Bearer JWT| NS

    OS -->|"gRPC ProductService.GetProduct"| PS
    OS -->|"Publish order.created / order.cancelled<br/>(Transactional Outbox + Confirms)"| MQ
    MQ -->|"Consume notification.order-events<br/>(DLX: notification.dlx / DLQ)"| NS

    US -.->|"Shared HS256 JWT contract<br/>(currently NOT in dependency-graph.json)"| PS
    US -.->|"Shared HS256 JWT contract<br/>(currently NOT in dependency-graph.json)"| OS
    US -.->|"Shared HS256 JWT contract<br/>(currently NOT in dependency-graph.json)"| NS
```

> **Producer / Consumer reality check (from source code):**
> - **gRPC:** `product_service` is the server (`internal/api/grpc/handler/product_handler.go`), `order_service` is the client (`internal/client/product_grpc_client.go`). Identical `.proto` files currently exist in both trees (`product_service/proto/product/v1/product.proto` and `order_service/proto/product/v1/product.proto`).
> - **RabbitMQ events:** `order_service` is the producer (`internal/events/order_created.go`, `internal/messaging/rabbitmq/publisher.go`, `internal/messaging/outbox/dispatcher.go`). `notification_service` is the consumer (`notifications/consumers/order_consumer.py`), event processor (`notifications/services.py`), and broker topology config holder (`config/settings.py` `RABBITMQ_CONFIG`).
> - **JWT authentication:** `user_service/internal/helper/helper.go` is the sole token issuer (note: `user_service/internal/auth/jwt.go` is currently unimported). `product_service/internal/help/help.go`, `order_service/internal/helper/token.go`, and `notification_service/notifications/authentication.py` are validators only.

---

## 2. Component Responsibilities

| Component | Path (under `monorepo-orchestrator-starter/`) | Why It Exists | Inputs | Outputs | Depends On |
|---|---|---|---|---|---|
| Workflow Entrypoint | `.github/workflows/orchestrator.yml` | Connects GitHub events to the planner with least-privilege permissions and concurrency rules | GitHub event payload, refs, SHAs, repository history | Job outputs (`policy`, `artifact_action`, `validation_services`, `image_services`, `contract_tests`, `integration_tests`, `registry_write_allowed`, etc.) | `actions/checkout`, `dependency-graph.json`, `resolve-impact.py` |
| Dependency & Policy Config | `.github/config/dependency-graph.json` | Keeps service paths, contracts, runtime dependencies, global rules, ignores, and GitFlow targets declarative and separate from code | Edited by engineers when architecture changes | JSON schema consumed by `resolve-impact.py` | Actual repository layout |
| Orchestration Engine | `.github/scripts/resolve-impact.py` | Implements GitFlow validation, Git diff computation, path classification, fallback rules, and GitHub Actions output serialization using Python stdlib only | `IMPACT_CONFIG`, `GITHUB_EVENT_NAME`, `GITHUB_EVENT_PATH`, Git env vars, `git diff` | `$GITHUB_OUTPUT`, `$GITHUB_STEP_SUMMARY`, JSON plan on stdout, exit code `0` or `1` | `dependency-graph.json`, `git` CLI |
| Unit Tests | `tests/test_resolve_impact.py` | Verifies the orchestrator as a decision engine locally without burning GitHub Actions minutes | `dependency-graph.json`, synthetic events/paths | `unittest` pass/fail report | `resolve-impact.py`, `dependency-graph.json` |
| Starter README | `README.md` | Explains scope boundary (planner-only) and local validation commands | Human documentation | Developer guidance | All files above |
| Checkout Action | `actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1` | Clones repo and full Git history (`fetch-depth: 0`) so `git diff` can compare `base...head` and `before..after` | GitHub repository token (`contents: read`) | Working tree + full commit graph | GitHub API / Git |

### Why this separation?
- **YAML (`orchestrator.yml`)** only handles GitHub Actions concerns (triggers, permissions, concurrency, runner setup, checkout, wiring outputs). Putting complex branching/glob logic in bash/YAML is brittle and untestable.
- **JSON (`dependency-graph.json`)** captures *what* the architecture is. Adding a service or contract updates data, not Python code.
- **Python (`resolve-impact.py`)** captures *how* events and paths become an execution plan. Using only the standard library means zero dependency installation time on `ubuntu-latest` and clean unit tests with `unittest`.

---

## 3. Data Flow: GitHub Event to Execution Plan

```mermaid
flowchart TD
    E["GitHub Event<br/>(pull_request / push / merge_group / workflow_dispatch)"] --> W["orchestrator.yml<br/>(concurrency + permissions + checkout fetch-depth: 0)"]
    W --> C["Load & validate dependency-graph.json"]
    C --> P["classify_event()<br/>Validate GitFlow direction & branch"]
    P -->|Invalid branch/direction/event| FAIL["Exit 1 + ::error:: + Summary<br/>(Fail closed)"]
    P -->|ignored = true<br/>(closed unmerged, merged non-main PR, branch deleted)| EMPTY["Empty plan, artifact_action=none,<br/>registry_write_allowed=false"]
    P -->|active event| D["get_diff_spec()"]
    D -->|revision == None<br/>(initial push, missing SHA, manual run)| FULL["force_full = True<br/>All services, contracts, integrations, images"]
    D -->|revision expression| GD["git diff --no-renames --name-only -z <rev>"]
    GD -->|CalledProcessError / OSError| FULL
    GD -->|changed_paths[]| R["resolve_paths(changed_paths, config)"]
    R --> OUT["Compute registry_write_allowed<br/>Write $GITHUB_OUTPUT & $GITHUB_STEP_SUMMARY"]
    EMPTY --> OUT
    FULL --> OUT
    OUT --> NEXT["Downstream CI/CD Jobs<br/>(to be wired in next stage)"]
```

---

## 4. `dependency-graph.json` Structure

| Section | Purpose | Key Fields |
|---|---|---|
| `version` | Config schema version (validated as `1`) | Integer `1` |
| `service_order` | Canonical deterministic ordering for all output arrays | `["user", "product", "order", "notification"]` |
| `services` | Declares each deployable service and its owned paths | `<service_id>.display_name`, `<service_id>.paths[]` |
| `contracts` | Declares **wire/schema contracts** shared across services | `name`, `paths[]`, `validation_services[]`, `image_services[]`, `integration_tests[]` |
| `global_rules` | Declares repo-wide/shared files (CI config, root workspace, shared tooling) | `name`, `paths[]`, `validation_services` (`"all"` or list), `image_services[]` |
| `ignored_paths` | Paths that never trigger validation or image builds (checked first) | List of glob patterns (e.g., `README.md`, `**/*.md`, `docs/**`, `**/docs/**`) |
| `fallback` | Documents fail-safe behavior for unknown paths and failed Git diffs | `unknown_path: "all"`, `diff_error: "all"` |
| `pull_request_targets` | Allowed GitFlow PR source-kind → target-branch rules | `feature`, `bugfix`, `release`, `hotfix` |
| `dependencies` | Declares **runtime coupling** where changing one side's implementation requires verifying the other | `name`, `paths[]`, `validation_services[]`, `integration_tests[]`, `image_services[]` |

### `contracts` vs `dependencies`: Why Both Exist

They model two genuinely different failure modes in microservices:

| Dimension | `contracts` | `dependencies` |
|---|---|---|
| **What changed?** | Shared interface / wire format / broker protocol (e.g., `.proto` files, event envelope, RabbitMQ publisher) | Runtime implementation of one side of a link (e.g., Product service handler/logic, Notification consumer/processor/settings) |
| **Output field** | Populates `contract_tests` **AND** `integration_tests` **AND** `validation_services` **AND** `image_services` | Populates `integration_tests` **AND** `validation_services` **AND** `image_services` (NOT `contract_tests`) |
| **Example (gRPC)** | Editing `product_service/proto/product/v1/product.proto` → validates `product` + `order`, runs `product-order-grpc` contract check + `product-order-integration`, rebuilds **both** `product` and `order` images | Editing `product_service/internal/service/service.go` → validates `product` + `order`, runs `product-order-integration`, rebuilds **`product` only** (Order's binary didn't change) |
| `order-notification-events` (`contracts`) | Editing `order_service/internal/events/order_created.go` or `order_service/internal/messaging/rabbitmq/publisher.go` (wire envelope, exchange name/type, durability, AMQP properties) | validates `order` + `notification`, runs `order-notification-events` **and** `order-notification-integration`, rebuilds `order` only |
| `order-messaging-runtime-consumed-by-notification` (`dependencies`) | Editing `order_service/internal/messaging/rabbitmq/connection.go`, `order_service/internal/messaging/outbox/dispatcher.go`, or other internal files under `order_service/internal/messaging/**` | validates `order` + `notification`, runs `order-notification-integration` **only** (no contract test), rebuilds `order` only |
| `notification-consumes-order-events` (`dependencies`) | Editing `notification_service/notifications/consumers/**`, `notification_service/notifications/services.py`, or `notification_service/config/settings.py` | validates `order` + `notification`, runs `order-notification-integration` **only**, rebuilds `notification` only |

> **Important nuance in `resolve_paths()`:** Rules are **additive** (union of sets). A single file can match multiple sections — for example, `product_service/proto/product/v1/product.proto` matches:
> 1. `contracts[product-order-grpc]` → validates/builds `product` + `order`, adds `product-order-grpc` & `product-order-integration`.
> 2. `dependencies[product-runtime-consumed-by-order]` → validates `product` + `order`, builds `product`, adds `product-order-integration`.
> 3. `services.product` → validates/builds `product`.
>
> The final union is cleanly deduplicated and sorted by `service_order`.

---

## 5. GitFlow Policy

```mermaid
flowchart LR
    F["feature/*"] -->|"PR allowed"| D["develop<br/>(push → publish_dev_images)"]
    B["bugfix/*"] -->|"PR allowed"| D
    B -->|"PR allowed"| R["release/*<br/>(push → publish_rc_images)"]
    R -->|"PR allowed (backflow)"| D
    R -->|"PR merge"| M["main<br/>(merge → promote_release_digest)"]
    H["hotfix/*"] -->|"PR allowed"| M
    H -->|"PR allowed (backflow)"| D
    H -->|"PR allowed (backflow)"| R
```

- **Allowed PR directions (from `pull_request_targets`):**
  - `feature/*` → `develop`
  - `bugfix/*` → `develop`, `release/*`
  - `release/*` → `main`, `develop`
  - `hotfix/*` → `main`, `develop`, `release/*`
- **Rejected PR directions (fail closed with exit `1`):**
  - `develop` → `release/*`: **explicitly NOT supported as a PR** (`branch_kind("develop")` returns `None`). Release branches are created by branching `release/X.Y.Z` from `develop` and **pushing** directly (which triggers `policy=release_candidate`, `artifact_action=publish_rc_images`, `full_validation=true`).
  - `feature/*` → `main` or `release/*`
  - `bugfix/*` → `main`
  - Any source branch not matching `feature/<non-empty>`, `bugfix/<non-empty>`, `release/<non-empty>`, `hotfix/<non-empty>` (including `develop`, `main`, `fix/foo`, or bare `feature/`).
  - Any target branch matching empty suffix like `release/`.
- **Rejected / untriggered `push` branches:**
  - `orchestrator.yml` intentionally **omits `main` from `on.push.branches`**. When a `release/*` or `hotfix/*` PR merges into `main`, GitHub emits a `push` event on `refs/heads/main`, **but the workflow does not trigger on it** — so normal merges never produce a failing redundant push run. Only `pull_request` (`action: closed`, `merged: true`) handles `main` releases and hotfixes.
  - Because `main` is omitted from `on.push.branches`, unauthorized direct pushes to `main` are **not** blocked or detected by `orchestrator.yml`; they must be prevented by **GitHub branch protection rules / rulesets**. `resolve-impact.py`'s `PlanningError` on `push` to `main` is strictly a defense-in-depth guard if the script is ever invoked directly (e.g., unit tests or a future trigger change).
  - Tags and arbitrary branches are likewise omitted from `on.push.branches` and rejected if passed directly to `resolve-impact.py`.
- **Branch deletion behavior (`push` with `deleted: true` or all-zero `after` SHA):**
  - Triggered via `orchestrator.yml` for deletions of `feature/*`, `bugfix/*`, `hotfix/*`, `release/*`, and `develop` → returns `policy="branch_deleted"`, `artifact_action="none"`, `registry_write_allowed=false`, `ignored=true`, empty lists, exit `0`.
  - If `resolve-impact.py` is invoked directly with `deleted: true` (or all-zero `after`) for `main` or an arbitrary branch, the deletion check runs *before* branch-name validation, so it also returns `policy="branch_deleted"`, `ignored=true`, exit `0`.
  - Note: deleting `main` via GitHub does not trigger `orchestrator.yml` because `main` is not in `on.push.branches` (and must be blocked by branch protection).
- **Merged PR & backflow behavior (`pull_request`, `action="closed"`, `merged=true`):**
  - `feature/*` → `develop`: `merged_backflow_pr`, `ignored=true`, `artifact_action="none"` (`push` to `develop` validates + publishes dev images). *(Note: the policy name `merged_backflow_pr` is reused for all non-`main` merged PRs, not just release/hotfix backflows.)*
  - `bugfix/*` → `develop`: `merged_backflow_pr`, `ignored=true`, `artifact_action="none"` (`push` to `develop` handles it).
  - `bugfix/*` → `release/*`: `merged_backflow_pr`, `ignored=true`, `artifact_action="none"` (`push` to `release/*` publishes RC images).
  - `release/*` → `develop` (backflow): `merged_backflow_pr`, `ignored=true`, `artifact_action="none"` (`push` to `develop` handles it).
  - `hotfix/*` → `develop` (backflow): `merged_backflow_pr`, `ignored=true`, `artifact_action="none"` (`push` to `develop` handles it).
  - `hotfix/*` → `release/*` (backflow): `merged_backflow_pr`, `ignored=true`, `artifact_action="none"` (`push` to `release/*` publishes RC images).
  - `release/*` → `main`: `release_merge_to_main`, `ignored=false`, `artifact_action="promote_release_digest"`, `registry_write_allowed=true`.
  - `hotfix/*` → `main`: `hotfix_merge_to_main`, `ignored=false`, `artifact_action="build_and_publish_hotfix"`, `registry_write_allowed=true`.
- **Current repo note:** Only `main` exists right now (`git branch -a`). The `develop` and `release/*` branches must be created manually before GitFlow runs on GitHub.

---

## 6. Event Handling Flow

```mermaid
flowchart TD
    PR["pull_request<br/>(opened, synchronize, reopened,<br/>ready_for_review, edited, closed)"] --> PRC{"action == closed?"}
    PRC -->|"No"| PRV["Validate direction<br/>→ pull_request_validation<br/>artifact_action = none"]
    PRC -->|"Yes, merged=false"| PRI["closed_without_merge<br/>ignored = true<br/>artifact_action = none"]
    PRC -->|"Yes, merged=true"| PRM{"base == main?"}
    PRM -->|"release/* → main"| REL["release_merge_to_main<br/>artifact_action = promote_release_digest<br/>registry_write_allowed = true"]
    PRM -->|"hotfix/* → main"| HOT["hotfix_merge_to_main<br/>artifact_action = build_and_publish_hotfix<br/>registry_write_allowed = true"]
    PRM -->|"develop or release/*"| BFL["merged_backflow_pr<br/>ignored = true (push owns it)<br/>artifact_action = none"]

    PU["push<br/>(feature/*, bugfix/*, hotfix/*,<br/>develop, release/*)"] --> PUD{"deleted == true or<br/>after == ZERO_SHA?"}
    PUD -->|"Yes"| DEL["branch_deleted<br/>ignored = true<br/>artifact_action = none"]
    PUD -->|"No"| PUB{"branch?"}
    PUB -->|"develop"| DEV["develop_integration<br/>publish_dev_images (write=true)"]
    PUB -->|"release/*"| RC["release_candidate<br/>publish_rc_images (write=true)"]
    PUB -->|"feature/bugfix/hotfix"| SL["short_lived_branch_validation<br/>none (write=false)"]

    MG["merge_group<br/>(checks_requested)"] --> MGV{"base in main,<br/>develop, release/*?"}
    MGV -->|"Yes"| MQ["merge_queue_validation<br/>none (write=false)"]
    MGV -->|"No"| ERR["PlanningError (exit 1)"]

    WD["workflow_dispatch"] --> MAN["manual_full_validation<br/>force_full = true<br/>none (write=false)"]
```

### Concurrency Rules (Target Design Fix)
- Regular PR validations (`opened`, `synchronize`, `reopened`, `ready_for_review`, `edited`, unmerged `closed`) share group `orchestrator-<pr_number>` with `cancel-in-progress: true`.
- **Merged PR runs** (`action == 'closed' && merged == true`) use a separate group `orchestrator-merge-<pr_number>` with `cancel-in-progress: false` so no subsequent or overlapping PR event can cancel a `promote_release_digest` or `build_and_publish_hotfix` run.
- `push` runs use `orchestrator-<ref>` with `cancel-in-progress: false` so protected-branch publish runs (`develop`, `release/*`) are never cancelled.
- `merge_group` runs use `orchestrator-<ref>` with `cancel-in-progress: true`.

---

## 7. Changed-Path Impact Resolution & Fallback Strategy

### Matching Rules
- `read_changed_paths()` runs `git diff --no-renames --name-only -z <revision>`.
  - **`--no-renames`** ensures a cross-service rename (`mv user_service/a.go product_service/b.go`) emits **both** the old path and the new path, so both services are validated and rebuilt.
  - **Deletions** are included (no `--diff-filter=d`), so deleting a file triggers impact resolution for that path.
  - **`-z`** uses NUL separators so spaces or special characters in filenames are safe.
- `matches()` normalizes paths via `PurePosixPath(path)` and matches with `fnmatch.fnmatchcase`. Note: in Python `fnmatch`, `*` matches `/`, so `*.md` also matches nested markdown files, while `**/docs/**` matches nested `docs/` dirs and `docs/**` matches root `docs/`.

### Evaluation Order (per changed file)
1. `ignored_paths` — if matched, skip this file completely.
2. `global_rules` — if matched, add `validation_services` (or all if `"all"` + set `full_validation = True`) and `image_services`.
3. `contracts` — if matched, add contract name, `validation_services`, `integration_tests`, `image_services`.
4. `dependencies` — if matched, add `validation_services`, `integration_tests`, `image_services`.
5. `services` — if matched, add service to both `validation_services` and `image_services`.
6. If **none** of steps 2–5 matched → append to `unknown_paths`.

### Post-loop Escalation & Fallback Strategy
- If `unknown_paths` is non-empty → `full_validation = True`, add **all** services to `validation_services` **and** `image_services`, add **all** contracts and integration tests.
- If `global_rules` triggered `full_validation = True` (without `unknown_paths`) → add **all** services to `validation_services`, add **all** contracts and integration tests, **do NOT force extra `image_services`** (any images already added by other changed files remain!).
- If `revision` is `None` (missing SHA, `before == 0000...` initial branch push, or `workflow_dispatch`) → `force_full = True` (all services, contracts, integrations, images).
- If `git diff` raises `CalledProcessError` or `OSError` → `force_full = True` (safe fallback).
- If `changed_paths` is empty (or all ignored) → empty plan (0 services, 0 images).

---

## 8. Planner Output Contract (`$GITHUB_OUTPUT`)

| Output Key | Format | Producer | Purpose |
|---|---|---|---|
| `policy` | String | `classify_event` | High-level event classification (e.g., `pull_request_validation`, `develop_integration`, `release_merge_to_main`, `branch_deleted`) |
| `artifact_action` | String | `classify_event` | Intended artifact operation: `none`, `publish_dev_images`, `publish_rc_images`, `promote_release_digest`, `build_and_publish_hotfix` |
| `source_branch` | String | `classify_event` | Source branch name (or push branch) |
| `target_branch` | String | `classify_event` | Target/base branch (empty for `push` / `workflow_dispatch`) |
| `branch_valid` | `"true"` | `main` | Confirms policy validation passed (planner exits `1` on failure) |
| `ignored` | `"true"` / `"false"` | `classify_event` | Whether downstream jobs should skip execution cleanly |
| `full_validation` | `"true"` / `"false"` | `resolve_paths` | True if a global rule, unknown path, or diff fallback escalated scope |
| `registry_write_allowed` | `"true"` / `"false"` | `main` | **Planning intent only** — true solely for the four publish/promote `artifact_action` values |
| `changed_files_count` | Integer string | `main` | Total number of files returned by `git diff` (before ignoring docs) |
| `validation_services` | JSON array | `resolve_paths` | Ordered list of service IDs to lint/unit-test |
| `contract_tests` | JSON array | `resolve_paths` | Sorted list of contract check names |
| `integration_tests` | JSON array | `resolve_paths` | Sorted list of cross-service integration suite names |
| `image_services` | JSON array | `resolve_paths` | Ordered list of service IDs requiring a Docker build |
| `unknown_paths` | JSON array | `resolve_paths` | Unclassified paths that triggered fail-safe fallback |
| `reason` | Single-line string | `resolve_paths` / `main` | Human-readable explanation of the resolution outcome (newlines sanitized for `$GITHUB_OUTPUT` safety) |

---

## 9. Publishing Security Model

> **Critical rule:** `registry_write_allowed=true` and `artifact_action` are **planning signals, NOT security boundaries**.

When implementing downstream publish/promote workflows, every job with registry-write credentials MUST independently enforce:

1. **Trusted event & ref guard (`if:`):**
   - Dev publish: `github.event_name == 'push' && github.ref == 'refs/heads/develop'`
   - RC publish: `github.event_name == 'push' && startsWith(github.ref, 'refs/heads/release/')`
   - Release promote: `github.event_name == 'pull_request' && github.event.action == 'closed' && github.event.pull_request.merged == true && github.event.pull_request.base.ref == 'main' && startsWith(github.event.pull_request.head.ref, 'release/')`
   - Hotfix publish: same pattern with `startsWith(..., 'hotfix/')`
2. **Least-privilege `permissions`:** Keep `permissions: contents: read, pull-requests: read` at workflow level; grant `packages: write` (or registry OIDC token permissions) **only** inside the specific publish/promote job.
3. **GitHub Environments & Branch Protection:** Gate production promotion/publishing behind a protected GitHub Environment (`production` / `staging`) whose deployment branch policy restricts secrets to `main`, `release/*`, or `develop`.
4. **No secrets on PRs:** Pull request validation jobs (especially from forks) must never receive registry credentials or production secrets.
5. **Immutable digests for release promotion:** `promote_release_digest` must look up and promote the exact image digest built and tested for the `release/*` commit (`github.event.pull_request.head.sha`), rather than rebuilding from scratch.
6. **Commit SHA pinning:** Pin all third-party GitHub Actions to full 40-char commit SHAs (as already done for `actions/checkout`).
7. **Credential persistence:** Set `persist-credentials: false` on checkout steps that do not push to Git.

---

## 10. Complete Scenario Matrix

### Event & GitFlow Scenarios

| # | Event | Source → Target | Action / State | `policy` | `artifact_action` | `registry_write_allowed` | `ignored` | Diff Range |
|---|---|---|---|---|---|---|---|---|
| 1 | `pull_request` | `feature/x` → `develop` | `opened`/`synchronize`/`reopened`/`ready_for_review`/`edited` | `pull_request_validation` | `none` | `false` | `false` | `base.sha...head.sha` |
| 2 | `pull_request` | `bugfix/x` → `develop` or `release/1.0` | active | `pull_request_validation` | `none` | `false` | `false` | `base.sha...head.sha` |
| 3 | `pull_request` | `release/1.0` → `main` or `develop` | active | `pull_request_validation` | `none` | `false` | `false` | `base.sha...head.sha` |
| 4 | `pull_request` | `hotfix/x` → `main`, `develop`, or `release/1.0` | active | `pull_request_validation` | `none` | `false` | `false` | `base.sha...head.sha` |
| 5 | `pull_request` | `feature/x` → `main` (or edited to `main`) | active | **Error (`PlanningError`, exit 1)** | — | — | — | — |
| 6 | `pull_request` | Any → Any | `closed`, `merged=false` | `closed_without_merge` | `none` | `false` | `true` | skipped |
| 7 | `pull_request` | `release/1.0` → `main` | `closed`, `merged=true` | `release_merge_to_main` | `promote_release_digest` | `true` | `false` | `base.sha...head.sha` |
| 8 | `pull_request` | `hotfix/x` → `main` | `closed`, `merged=true` | `hotfix_merge_to_main` | `build_and_publish_hotfix` | `true` | `false` | `base.sha...head.sha` |
| 9 | `pull_request` | `feature/*`/`bugfix/*`/`release/*`/`hotfix/*` → `develop`/`release/*` | `closed`, `merged=true` | `merged_backflow_pr` | `none` | `false` | `true` | skipped (`push` owns it) |
| 10 | `push` | `develop` | normal commit | `develop_integration` | `publish_dev_images` | `true` | `false` | `before..after` |
| 11 | `push` | `release/1.0` | normal commit | `release_candidate` | `publish_rc_images` | `true` | `false` | `before..after` |
| 12 | `push` | `feature/*`/`bugfix/*`/`hotfix/*` | normal commit | `short_lived_branch_validation` | `none` | `false` | `false` | `before..after` |
| 13 | `push` | Any allowed branch | `before = 0000...` (new branch) | branch policy above | per branch | per branch | `false` | `force_full = true` |
| 14 | `push` | Any allowed branch | `deleted = true` or `after = 0000...` | `branch_deleted` | `none` | `false` | `true` | skipped |
| 15 | `push` | `main` or arbitrary branch (not deleted) | not triggered by `orchestrator.yml`; if invoked directly | **Error (`PlanningError`, exit 1)** | — | — | — | — |
| 16 | `pull_request` | `develop` → `release/*` | any (except closed unmerged) | **Error (`PlanningError`, exit 1)** | — | — | — | — |
| 17 | `merge_group` | base in `main`/`develop`/`release/*` | `checks_requested` | `merge_queue_validation` | `none` | `false` | `false` | `base_sha...head_sha` |
| 18 | `workflow_dispatch` | any branch | manual trigger | `manual_full_validation` | `none` | `false` | `false` | `force_full = true` |

### Changed-Path Scenarios

| Changed Path Example | `validation_services` | `contract_tests` | `integration_tests` | `image_services` | `full_validation` |
|---|---|---|---|---|---|
| `user_service/main.go` | `["user"]` | `[]` | `[]` | `["user"]` | `false` |
| `user_service/Dockerfile` | `["user"]` | `[]` | `[]` | `["user"]` | `false` |
| `product_service/internal/service/service.go` | `["product", "order"]` | `[]` | `["product-order-integration"]` | `["product"]` | `false` |
| `product_service/proto/product/v1/product.proto` | `["product", "order"]` | `["product-order-grpc"]` | `["product-order-integration"]` | `["product", "order"]` | `false` |
| `order_service/proto/product/v1/product.proto` | `["product", "order"]` | `["product-order-grpc"]` | `["product-order-integration"]` | `["product", "order"]` | `false` |
| `order_service/main.go` | `["order"]` | `[]` | `[]` | `["order"]` | `false` |
| `order_service/migrations/000002_create_outbox_table.up.sql` | `["order"]` | `[]` | `[]` | `["order"]` | `false` |
| `order_service/internal/events/order_created.go` | `["order", "notification"]` | `["order-notification-events"]` | `["order-notification-integration"]` | `["order"]` | `false` |
| `order_service/internal/messaging/rabbitmq/publisher.go` | `["order", "notification"]` | `["order-notification-events"]` | `["order-notification-integration"]` | `["order"]` | `false` |
| `order_service/internal/messaging/rabbitmq/connection.go` | `["order", "notification"]` | `[]` | `["order-notification-integration"]` | `["order"]` | `false` |
| `order_service/internal/messaging/outbox/dispatcher.go` | `["order", "notification"]` | `[]` | `["order-notification-integration"]` | `["order"]` | `false` |
| `notification_service/notifications/views.py` | `["notification"]` | `[]` | `[]` | `["notification"]` | `false` |
| `notification_service/notifications/consumers/order_consumer.py` | `["order", "notification"]` | `[]` | `["order-notification-integration"]` | `["notification"]` | `false` |
| `notification_service/notifications/services.py` *(after fix)* | `["order", "notification"]` | `[]` | `["order-notification-integration"]` | `["notification"]` | `false` |
| `notification_service/config/settings.py` *(after fix)* | `["order", "notification"]` | `[]` | `["order-notification-integration"]` | `["notification"]` | `false` |
| `.github/workflows/orchestrator.yml` | all 4 | both | both | `[]` | `true` |
| `.github/workflows/orchestrator.yml` + `user_service/main.go` | all 4 | both | both | `["user"]` | `true` |
| `README.md` or `order_service/docs/order_service.md` | `[]` | `[]` | `[]` | `[]` | `false` |
| `unknown-root-file.txt` | all 4 | both | both | all 4 | `true` |
| Rename `user_service/a.go` → `product_service/b.go` | `["user", "product", "order"]` | `[]` | `["product-order-integration"]` | `["user", "product"]` | `false` |
| Delete `product_service/internal/dto/dto.go` | `["product", "order"]` | `[]` | `["product-order-integration"]` | `["product"]` | `false` |

---

## 11. Adding a New Service

Adding a new service (e.g., `payment_service` calling `order_service` via gRPC) requires **only updating `dependency-graph.json`** — no changes to `resolve-impact.py`:

```json
// 1. Add to service_order
"service_order": ["user", "product", "order", "notification", "payment"]

// 2. Add to services
"payment": {
  "display_name": "Payment Service",
  "paths": ["payment_service/**"]
}

// 3. If it introduces a shared contract, add to contracts
{
  "name": "order-payment-grpc",
  "description": "Shared Payment gRPC contract consumed by Order.",
  "paths": ["payment_service/proto/**", "order_service/proto/payment/**"],
  "validation_services": ["order", "payment"],
  "image_services": ["order", "payment"],
  "integration_tests": ["order-payment-integration"]
}

// 4. If Order depends on Payment runtime behavior, add to dependencies
{
  "name": "payment-runtime-consumed-by-order",
  "description": "Changes to Payment runtime require Order integration validation.",
  "paths": ["payment_service/**"],
  "validation_services": ["order", "payment"],
  "integration_tests": ["order-payment-integration"],
  "image_services": ["payment"]
}
```

Then add unit tests in `tests/test_resolve_impact.py` covering the new service, contract, and runtime dependency.

---

## 12. Known Limitations & Future Considerations

1. **Shared JWT contract not yet modeled (intentionally deferred):** `user_service/internal/helper/helper.go` issues HS256 JWT tokens (`user_id`, `role`, `sub=email`, `exp`, `iat`) consumed by `product_service`, `order_service`, and `notification_service`. Note that `sub` is the user's email, so the numeric `sub` fallback in all three consumers cannot recover from a missing `user_id`. Because `helper.go` also contains bcrypt password hashing (`HashPassword`, `CheckPassword`), adding it directly would cause false-positive 4-service fan-out on bcrypt-only edits. **Recommended design:** split into `user_service/internal/helper/password.go` and `user_service/internal/helper/jwt.go` (or consolidate with the currently unimported `user_service/internal/auth/jwt.go`), then add a `user-jwt-auth` rule targeting only the JWT file (validating all 4 services, rebuilding `user` only).
2. **No `user_service/Dockerfile` siblings:** Only `user_service/Dockerfile` exists (now fixed to `golang:1.26.3-alpine` and `go build -o /app/server .`). `product_service`, `order_service`, and `notification_service` do not yet have Dockerfiles.
3. **Repository `.gitignore` blockers fixed locally, not yet committed:** `user_service/.gitignore`, `product_service/.gitignore`, and `order_service/.gitignore` no longer ignore `go.mod`, `go.sum`, `.env.example`, or `order_service/migrations/`, so those files must be committed before GitHub CI runs.
4. **Orchestrator staging path:** Files live in `monorepo-orchestrator-starter/.github/` and must be moved/copied to root `.github/` to run on GitHub Actions.
5. **Direct push to `main`:** `main` is intentionally excluded from `on.push.branches` so merged `release/*` and `hotfix/*` PRs do not trigger failing redundant runs. Unauthorized direct pushes to `main` must be prevented by GitHub branch protection rules/rulesets (an optional future audit workflow could also alert on non-PR commits to `main`).
6. **New branch creation fallback:** First push to a new `feature/*` or `bugfix/*` branch has `before = 0000...`, triggering `force_full = true` (conservative). Acceptable for `release/*`, noisy for short-lived branches if desired to optimize later using `git merge-base`.
7. **Unused legacy config rules:** `shared-go-workspace` (`go.work`, root `go.mod`) and `shared-python-tooling` (`pyproject.toml`, `ruff.toml`) do not match any files in the repository today.
8. **Legacy alias package:** `order_service/internal/massaging/rabbitmq/connection.go` is an unimported typo-named alias for `internal/messaging/rabbitmq/`.
9. **Merge Queue (`merge_group`):** Implemented as forward-compatibility; requires GitHub Enterprise / ruleset Merge Queue to be active.
10. **Duplicate `product.proto` & generated stubs:** Both `product_service/proto/product/v1/` and `order_service/proto/product/v1/` currently hold byte-identical copies of `product.proto`, `product.pb.go`, and `product_grpc.pb.go`. Run `monorepo-orchestrator-starter/.github/scripts/check-proto-sync.py` (promoted to `.github/scripts/check-proto-sync.py`) inside the `product-order-grpc` contract check job (and optionally locally) to fail fast on drift.
11. **Order messaging `*_test.go` files:** Unit test files inside `order_service/internal/events/` and `order_service/internal/messaging/` currently match the contract/integration globs conservatively (safe, minor extra CI runtime).
