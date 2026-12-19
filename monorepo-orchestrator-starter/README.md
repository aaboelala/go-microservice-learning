# Monorepo Orchestrator Starter

This is the first, deliberately isolated increment of the GitFlow monorepo CI design.

## Files

- `.github/workflows/orchestrator.yml`: GitHub event entrypoint and planner job.
- `.github/config/dependency-graph.json`: service paths, contract impact, global paths, ignores, and allowed PR directions.
- `.github/scripts/resolve-impact.py`: branch-policy classifier, Git diff reader, and impact resolver.
- `.github/scripts/check-proto-sync.py`: deterministic SHA-256 drift check for duplicated Product gRPC `.proto` and generated `.pb.go` files (intended for the `product-order-grpc` contract job).
- `tests/test_resolve_impact.py`: unit tests for the graph, GitFlow routing, and proto drift check.

## Current service graph

- `user_service/**` -> User
- `product_service/**` -> Product
- `order_service/**` -> Order
- `notification_service/**` -> Notification
- Any Product Service change -> validate Product + Order and run `product-order-integration`; rebuild Product only.
- Product gRPC proto paths -> validate/build Product + Order, run `product-order-grpc` contract checks.
- Order event schemas (`internal/events/**`) and RabbitMQ publisher (`internal/messaging/rabbitmq/publisher.go`) -> validate Order + Notification, build Order, run `order-notification-events` contract checks and `order-notification-integration`.
- Order internal messaging runtime (`internal/messaging/rabbitmq/connection.go`, `internal/messaging/outbox/**`, and other `internal/messaging/**`) -> validate Order + Notification, build Order, run `order-notification-integration` only (no contract test).
- Notification event-consumer, event-processing (`services.py`), and RabbitMQ config (`config/settings.py`) changes -> validate Order + Notification, rebuild Notification, run `order-notification-integration`.
- CI workflow/config changes -> validate all services, without forcing runtime image rebuilds (changed runtime paths still rebuild normally).
- Unclassified paths or an unavailable Git diff -> fail-safe full validation, all cross-service checks, and all image targets.
- Deleted branches (`push` with `deleted: true` or all-zero `after` SHA) -> ignored cleanly with `artifact_action=none`.
- PR base-branch edits (`pull_request.edited`) re-run GitFlow validation and fail closed if retargeted illegally.

## GitFlow policy

- `feature/*` -> PR to `develop`
- `bugfix/*` -> PR to `develop` or `release/*`
- `release/*` -> PR to `main` or back to `develop`
- `hotfix/*` -> PR to `main`, `develop`, or an open `release/*`
- Pushes to `develop` request Dev image publishing.
- Pushes to `release/*` request RC image publishing.
- A merged `release/*` PR to `main` requests promotion of the already-tested digest.
- A merged `hotfix/*` PR to `main` requests a new Hotfix image build.
- PR validation and manual runs never request registry writes.

## Validate locally

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile .github/scripts/resolve-impact.py
```

## Important scope boundary

This first increment resolves and reports the orchestration plan. It does **not** yet execute the Go/Python/contract/integration workflows or publish images. Those execution jobs should be wired only after the plan outputs are verified against real PR/push scenarios. Do not configure this planner-only job as the final required merge check until those validation jobs and the aggregate required gate are connected.
