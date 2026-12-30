#!/usr/bin/env python3
"""Resolve GitFlow policy and dependency impact for a GitHub Actions run.

Uses only the Python standard library so it runs on ubuntu-latest with zero
dependency installation. Outputs are consumed by `.github/workflows/orchestrator.yml`.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import PurePosixPath
from typing import Any

ZERO_SHA_PREFIX = "0000000000000000000000000000000000000000"
SEMVER_TAG_RE = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
RELEASE_SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ALLOWED_RUNTIMES = {"go", "python"}
PUBLISH_ACTIONS = {
    "publish_dev_images",
    "publish_rc_images",
    "promote_release_digest",
    "build_and_publish_hotfix",
    "promote_version_tag",
}


class PlanningError(RuntimeError):
    """Raised when configuration or branch policy fails closed."""


def matches(path: str, pattern: str) -> bool:
    """Match repository-relative POSIX paths against simple glob patterns."""
    normalized = str(PurePosixPath(path))
    return fnmatch.fnmatchcase(normalized, pattern)


def validate_service_list(
    values: Any, valid_services: set[str], field_name: str, *, allow_all: bool = False
) -> None:
    if allow_all and values == "all":
        return
    if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
        raise PlanningError(
            f"Invalid config field '{field_name}': expected a list of service IDs"
            + (" or 'all'." if allow_all else ".")
        )
    unknown = sorted(set(values) - valid_services)
    if unknown:
        raise PlanningError(
            f"Invalid config field '{field_name}': unknown service(s) {', '.join(unknown)}."
        )


def validate_config(config: Any) -> None:
    """Validate dependency-graph.json structure and references fail-closed."""
    if not isinstance(config, dict):
        raise PlanningError("Config root must be a JSON object.")
    if config.get("version") != 1:
        raise PlanningError(f"Unsupported config version '{config.get('version')}'. Expected 1.")

    service_order = config.get("service_order")
    if (
        not isinstance(service_order, list)
        or not service_order
        or not all(isinstance(item, str) and item for item in service_order)
    ):
        raise PlanningError("Config 'service_order' must be a non-empty list of service IDs.")
    if len(set(service_order)) != len(service_order):
        raise PlanningError("Config 'service_order' contains duplicate service IDs.")

    services = config.get("services")
    if not isinstance(services, dict) or not services:
        raise PlanningError("Config 'services' must be a non-empty object.")

    order_set = set(service_order)
    services_set = set(services.keys())
    if order_set != services_set:
        raise PlanningError(
            f"Config mismatch between 'service_order' ({sorted(order_set)}) and 'services' ({sorted(services_set)})."
        )

    for service_id, definition in services.items():
        if not isinstance(definition, dict):
            raise PlanningError(f"Service '{service_id}' definition must be an object.")
        paths = definition.get("paths")
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
            raise PlanningError(f"Service '{service_id}' must define a non-empty 'paths' list.")
        runtime = definition.get("runtime")
        if runtime not in ALLOWED_RUNTIMES:
            raise PlanningError(
                f"Service '{service_id}' has unsupported runtime '{runtime}'. Expected one of {sorted(ALLOWED_RUNTIMES)}."
            )
        for field in ("directory", "dockerfile", "image_name"):
            value = definition.get(field)
            if not isinstance(value, str) or not value:
                raise PlanningError(f"Service '{service_id}' must define non-empty '{field}'.")
        if definition["image_name"] != definition["image_name"].lower():
            raise PlanningError(f"Service '{service_id}' image_name must be lowercase.")

    for section in ("global_rules", "contracts", "dependencies"):
        rules = config.get(section, [])
        if not isinstance(rules, list):
            raise PlanningError(f"Config '{section}' must be a list.")
        for rule in rules:
            if not isinstance(rule, dict):
                raise PlanningError(f"Entry in '{section}' must be an object.")
            name = rule.get("name")
            if not isinstance(name, str) or not name:
                raise PlanningError(f"Every entry in '{section}' must have a non-empty 'name'.")
            paths = rule.get("paths")
            if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
                raise PlanningError(f"Rule '{name}' in '{section}' must define a non-empty 'paths' list.")
            validate_service_list(
                rule.get("validation_services"),
                order_set,
                f"{section}[{name}].validation_services",
                allow_all=(section == "global_rules"),
            )
            if "image_services" in rule:
                validate_service_list(
                    rule["image_services"],
                    order_set,
                    f"{section}[{name}].image_services",
                )
            if "integration_tests" in rule:
                tests = rule["integration_tests"]
                if not isinstance(tests, list) or not all(isinstance(t, str) and t for t in tests):
                    raise PlanningError(
                        f"Rule '{name}' in '{section}' has invalid 'integration_tests'."
                    )

    ignored_paths = config.get("ignored_paths", [])
    if not isinstance(ignored_paths, list) or not all(isinstance(p, str) and p for p in ignored_paths):
        raise PlanningError("Config 'ignored_paths' must be a list of non-empty glob strings.")

    fallback = config.get("fallback", {"unknown_path": "all", "diff_error": "all"})
    if not isinstance(fallback, dict):
        raise PlanningError("Config 'fallback' must be an object.")
    for key in ("unknown_path", "diff_error"):
        if fallback.get(key, "all") != "all":
            raise PlanningError(
                f"Unsupported fallback mode '{fallback.get(key)}' for '{key}'. Expected 'all'."
            )

    pr_targets = config.get("pull_request_targets")
    if not isinstance(pr_targets, dict) or not pr_targets:
        raise PlanningError("Config 'pull_request_targets' must be a non-empty object.")
    for kind, targets in pr_targets.items():
        if not isinstance(targets, list) or not all(isinstance(t, str) and t for t in targets):
            raise PlanningError(
                f"Config 'pull_request_targets[{kind}]' must be a list of branch patterns."
            )


def branch_kind(branch: str) -> str | None:
    for kind in ("feature", "bugfix", "release", "hotfix"):
        prefix = f"{kind}/"
        if branch.startswith(prefix) and len(branch) > len(prefix):
            return kind
    return None


def target_matches(target: str, allowed: str) -> bool:
    if allowed == target:
        return True
    if allowed.endswith("/*"):
        prefix = allowed[:-1]
        return target.startswith(prefix) and len(target) > len(prefix)
    return False


def validate_release_version(branch: str) -> str:
    """Extract and validate strict SemVer MAJOR.MINOR.PATCH from release/* branches."""
    version = branch.removeprefix("release/")
    if not RELEASE_SEMVER_RE.match(version):
        raise PlanningError(
            f"Invalid release branch '{branch}'. Expected 'release/MAJOR.MINOR.PATCH' without 'v' prefix (e.g. 'release/1.2.0')."
        )
    return version


def validate_pr_direction(head: str, base: str, config: dict[str, Any]) -> None:
    kind = branch_kind(head)
    if kind is None:
        raise PlanningError(
            f"Unsupported PR source branch '{head}'. Expected feature/*, bugfix/*, release/*, or hotfix/*."
        )

    allowed_targets = config["pull_request_targets"].get(kind, [])
    if not any(target_matches(base, item) for item in allowed_targets):
        allowed = ", ".join(allowed_targets) or "no targets"
        raise PlanningError(
            f"Invalid GitFlow direction: '{head}' -> '{base}'. Allowed target(s) for {kind}: {allowed}."
        )


def classify_event(
    event_name: str, payload: dict[str, Any], env: dict[str, str], config: dict[str, Any]
) -> dict[str, Any]:
    """Return a GitFlow policy decision. Invalid directions/refs fail closed."""
    if event_name == "pull_request":
        pr = payload.get("pull_request", {})
        action = payload.get("action", "")
        head = pr.get("head", {}).get("ref", env.get("GITHUB_HEAD_REF", ""))
        base = pr.get("base", {}).get("ref", env.get("GITHUB_BASE_REF", ""))
        merged = bool(pr.get("merged", False))

        if action == "closed" and not merged:
            return {
                "policy": "closed_without_merge",
                "artifact_action": "none",
                "source_branch": head,
                "target_branch": base,
                "release_version": "",
                "run_integration": False,
                "run_pr_image_scan": False,
                "ignored": True,
            }

        validate_pr_direction(head, base, config)
        if branch_kind(head) == "release":
            validate_release_version(head)
        if base.startswith("release/") and len(base) > len("release/"):
            validate_release_version(base)

        if action == "closed" and merged:
            source_kind = branch_kind(head)
            if base == "main" and source_kind == "release":
                return {
                    "policy": "release_merge_to_main",
                    "artifact_action": "promote_release_digest",
                    "source_branch": head,
                    "target_branch": base,
                    "release_version": validate_release_version(head),
                    "run_integration": False,
                    "run_pr_image_scan": False,
                    "ignored": False,
                }
            if base == "main" and source_kind == "hotfix":
                return {
                    "policy": "hotfix_merge_to_main",
                    "artifact_action": "build_and_publish_hotfix",
                    "source_branch": head,
                    "target_branch": base,
                    "release_version": "",
                    "run_integration": False,
                    "run_pr_image_scan": False,
                    "ignored": False,
                }
            # Non-main merged PRs are owned by the resulting push event on
            # develop or release/*. Avoid duplicate validation/publishing.
            return {
                "policy": "merged_backflow_pr",
                "artifact_action": "none",
                "source_branch": head,
                "target_branch": base,
                "release_version": "",
                "run_integration": False,
                "run_pr_image_scan": False,
                "ignored": True,
            }

        return {
            "policy": "pull_request_validation",
            "artifact_action": "none",
            "source_branch": head,
            "target_branch": base,
            "release_version": "",
            "run_integration": True,
            "run_pr_image_scan": True,
            "ignored": False,
        }

    if event_name == "push":
        raw_ref = payload.get("ref") or env.get("GITHUB_REF", "")
        ref_type = env.get("GITHUB_REF_TYPE", "")
        is_tag = ref_type == "tag" or raw_ref.startswith("refs/tags/")

        if is_tag:
            tag = env.get("GITHUB_REF_NAME", "") or raw_ref.removeprefix("refs/tags/")
            after = payload.get("after", "")
            if payload.get("deleted") is True or (after and after.startswith(ZERO_SHA_PREFIX)):
                return {
                    "policy": "tag_deleted",
                    "artifact_action": "none",
                    "source_branch": tag,
                    "target_branch": "",
                    "release_version": "",
                    "run_integration": False,
                    "run_pr_image_scan": False,
                    "ignored": True,
                }
            if not SEMVER_TAG_RE.match(tag):
                raise PlanningError(
                    f"Unsupported version tag '{tag}'. Expected strict SemVer format vMAJOR.MINOR.PATCH (e.g. v1.2.0)."
                )
            return {
                "policy": "version_tag_promotion",
                "artifact_action": "promote_version_tag",
                "source_branch": tag,
                "target_branch": "main",
                "release_version": tag.removeprefix("v"),
                "run_integration": False,
                "run_pr_image_scan": False,
                "ignored": False,
            }

        branch = env.get("GITHUB_REF_NAME", "") or raw_ref.removeprefix("refs/heads/")
        after = payload.get("after", "")
        if payload.get("deleted") is True or (after and after.startswith(ZERO_SHA_PREFIX)):
            return {
                "policy": "branch_deleted",
                "artifact_action": "none",
                "source_branch": branch,
                "target_branch": "",
                "release_version": "",
                "run_integration": False,
                "run_pr_image_scan": False,
                "ignored": True,
            }

        if branch == "develop":
            return {
                "policy": "develop_integration",
                "artifact_action": "publish_dev_images",
                "source_branch": branch,
                "target_branch": "",
                "release_version": "",
                "run_integration": True,
                "run_pr_image_scan": False,
                "ignored": False,
            }
        if branch.startswith("release/") and len(branch) > len("release/"):
            return {
                "policy": "release_candidate",
                "artifact_action": "publish_rc_images",
                "source_branch": branch,
                "target_branch": "",
                "release_version": validate_release_version(branch),
                "run_integration": True,
                "run_pr_image_scan": False,
                "ignored": False,
            }
        if branch_kind(branch) in {"feature", "bugfix", "hotfix"}:
            # Scenario A: Fast developer feedback on short-lived branches.
            # Expensive integration tests and Docker image scans run on PR validation.
            return {
                "policy": "short_lived_branch_validation",
                "artifact_action": "none",
                "source_branch": branch,
                "target_branch": "",
                "release_version": "",
                "run_integration": False,
                "run_pr_image_scan": False,
                "ignored": False,
            }

        # Note: orchestrator.yml intentionally omits `main` from `on.push.branches`
        # so merged release/hotfix PRs do not trigger a redundant failing push run.
        # This guard remains fail-closed if invoked directly on `main`.
        raise PlanningError(
            f"Unsupported push branch '{branch}'. Main is intentionally handled by merged PR events, not a generic push publisher."
        )

    if event_name == "merge_group":
        group = payload.get("merge_group", {})
        base = group.get("base_ref", "").removeprefix("refs/heads/")
        if not (
            base == "main"
            or base == "develop"
            or (base.startswith("release/") and len(base) > len("release/"))
        ):
            raise PlanningError(f"Unsupported Merge Queue target '{base}'.")
        return {
            "policy": "merge_queue_validation",
            "artifact_action": "none",
            "source_branch": group.get("head_ref", ""),
            "target_branch": base,
            "release_version": "",
            "run_integration": True,
            "run_pr_image_scan": True,
            "ignored": False,
        }

    if event_name == "workflow_dispatch":
        return {
            "policy": "manual_full_validation",
            "artifact_action": "none",
            "source_branch": env.get("GITHUB_REF_NAME", ""),
            "target_branch": "",
            "release_version": "",
            "run_integration": True,
            "run_pr_image_scan": True,
            "ignored": False,
        }

    raise PlanningError(f"Unsupported GitHub event '{event_name}'.")


def get_diff_spec(event_name: str, payload: dict[str, Any], env: dict[str, str] | None = None) -> tuple[str | None, str]:
    """Return (revision expression, mode). None expression means full fallback."""
    env = env or {}
    if event_name == "pull_request":
        pr = payload.get("pull_request", {})
        if payload.get("action") == "closed" and not pr.get("merged", False):
            return "", "ignored"
        base_sha = pr.get("base", {}).get("sha", "")
        head_sha = pr.get("head", {}).get("sha", "")
        if base_sha and head_sha:
            return f"{base_sha}...{head_sha}", "pr"
        return None, "missing_pr_sha"

    if event_name == "push":
        raw_ref = payload.get("ref") or env.get("GITHUB_REF", "")
        if env.get("GITHUB_REF_TYPE") == "tag" or raw_ref.startswith("refs/tags/"):
            return None, "version_tag_promotion"
        before = payload.get("before", "")
        after = payload.get("after", "")
        branch = env.get("GITHUB_REF_NAME", "") or raw_ref.removeprefix("refs/heads/")
        if branch.startswith("release/") and len(branch) > len("release/"):
            snapshot_base = env.get("RELEASE_SNAPSHOT_BASE_SHA", "").strip()
            if snapshot_base:
                if not SHA_RE.match(snapshot_base):
                    return None, "invalid_release_snapshot_base_sha"
                if not after:
                    return None, "missing_push_after_sha"
                if snapshot_base == after:
                    return "", "snapshot_already_at_head"
                return f"{snapshot_base}..{after}", "release_snapshot_base"
            # No previous snapshot exists yet (initial RC or recovery): build full set.
            return None, "no_previous_release_snapshot"
        if not after or before.startswith(ZERO_SHA_PREFIX):
            return None, "initial_or_missing_push_sha"
        return f"{before}..{after}", "push"

    if event_name == "merge_group":
        group = payload.get("merge_group", {})
        base_sha = group.get("base_sha", "")
        head_sha = group.get("head_sha", "")
        if base_sha and head_sha:
            return f"{base_sha}...{head_sha}", "merge_group"
        return None, "missing_merge_group_sha"

    return None, "manual_full_validation"


def read_changed_paths(revision: str) -> list[str]:
    result = subprocess.run(
        ["git", "diff", "--no-renames", "--name-only", "-z", revision],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return [item.decode("utf-8", errors="replace") for item in result.stdout.split(b"\0") if item]


def ordered(values: set[str], service_order: list[str]) -> list[str]:
    return [name for name in service_order if name in values]


def _build_derived_outputs(
    validation_services: list[str],
    image_services: list[str],
    config: dict[str, Any],
) -> dict[str, Any]:
    services = config["services"]
    go_validation = [s for s in validation_services if services[s]["runtime"] == "go"]
    python_validation = [s for s in validation_services if services[s]["runtime"] == "python"]
    service_targets = {
        s: {
            "service": s,
            "runtime": services[s]["runtime"],
            "directory": services[s]["directory"],
            "dockerfile": services[s]["dockerfile"],
            "image_name": services[s]["image_name"],
        }
        for s in config["service_order"]
    }
    return {
        "go_validation_services": go_validation,
        "go_validation_targets": [
            {"service": s, "directory": services[s]["directory"]} for s in go_validation
        ],
        "python_validation_services": python_validation,
        "python_validation_targets": [
            {"service": s, "directory": services[s]["directory"]} for s in python_validation
        ],
        "image_targets": [service_targets[s] for s in image_services],
        "user_changed": "user" in validation_services,
        "product_changed": "product" in validation_services,
        "order_changed": "order" in validation_services,
        "notification_changed": "notification" in validation_services,
    }


def resolve_paths(
    changed_paths: list[str], config: dict[str, Any], *, force_full: bool = False
) -> dict[str, Any]:
    service_order = config["service_order"]
    all_services = set(service_order)
    validation: set[str] = set()
    images: set[str] = set()
    contracts: set[str] = set()
    integration_tests: set[str] = set()
    unknown: list[str] = []
    full_validation = False
    global_full_validation_reasons: set[str] = set()

    if force_full:
        ordered_all = ordered(all_services, service_order)
        all_contracts = sorted({rule["name"] for rule in config.get("contracts", [])})
        all_integrations = sorted(
            {
                test_name
                for rule in (config.get("dependencies", []) + config.get("contracts", []))
                for test_name in rule.get("integration_tests", [])
            }
        )
        return {
            "validation_services": ordered_all,
            "contract_tests": all_contracts,
            "integration_tests": all_integrations,
            "image_services": ordered_all,
            "proto_changed": "product-order-grpc" in all_contracts,
            "events_changed": "order-notification-events" in all_contracts,
            "global_changed": True,
            "full_validation": True,
            "unknown_paths": [],
            "changed_files": changed_paths,
            "reason": "Full validation fallback was selected.",
            **_build_derived_outputs(ordered_all, ordered_all, config),
        }

    for path in changed_paths:
        if any(matches(path, pattern) for pattern in config.get("ignored_paths", [])):
            continue

        path_matched = False

        for rule in config.get("global_rules", []):
            if any(matches(path, pattern) for pattern in rule["paths"]):
                path_matched = True
                rule_services = rule["validation_services"]
                if rule_services == "all":
                    validation.update(all_services)
                    full_validation = True
                    global_full_validation_reasons.add(rule["name"])
                else:
                    validation.update(rule_services)
                images.update(rule.get("image_services", []))

        for rule in config.get("contracts", []):
            if any(matches(path, pattern) for pattern in rule["paths"]):
                path_matched = True
                contracts.add(rule["name"])
                validation.update(rule["validation_services"])
                integration_tests.update(rule.get("integration_tests", []))
                images.update(rule.get("image_services", []))

        for rule in config.get("dependencies", []):
            if any(matches(path, pattern) for pattern in rule["paths"]):
                path_matched = True
                validation.update(rule["validation_services"])
                integration_tests.update(rule.get("integration_tests", []))
                images.update(rule.get("image_services", []))

        for service, definition in config["services"].items():
            if any(matches(path, pattern) for pattern in definition["paths"]):
                path_matched = True
                validation.add(service)
                images.add(service)

        if not path_matched:
            unknown.append(path)

    full_validation = full_validation or bool(unknown)
    if full_validation:
        validation.update(all_services)
        contracts.update(rule["name"] for rule in config.get("contracts", []))
        integration_tests.update(
            test_name
            for rule in (config.get("dependencies", []) + config.get("contracts", []))
            for test_name in rule.get("integration_tests", [])
        )
        if unknown:
            images.update(all_services)

    ordered_validation = ordered(validation, service_order)
    ordered_images = ordered(images, service_order)
    sorted_contracts = sorted(contracts)

    if unknown:
        reason = "Unclassified path(s) triggered full validation and all image targets."
    elif global_full_validation_reasons:
        rule_names = ", ".join(sorted(global_full_validation_reasons))
        if ordered_images:
            reason = (
                f"Global rule(s) {rule_names} triggered full validation; "
                f"runtime images selected for changed path(s): {', '.join(ordered_images)}."
            )
        else:
            reason = f"Global rule(s) {rule_names} triggered full validation without rebuilding runtime images."
    elif not changed_paths:
        reason = "No changed files detected."
    elif not ordered_validation and not ordered_images and not sorted_contracts and not integration_tests:
        reason = "Only ignored path(s) changed; no validation or image builds required."
    else:
        reason = "Dependency graph resolved all changed paths."

    return {
        "validation_services": ordered_validation,
        "contract_tests": sorted_contracts,
        "integration_tests": sorted(integration_tests),
        "image_services": ordered_images,
        "proto_changed": "product-order-grpc" in sorted_contracts,
        "events_changed": "order-notification-events" in sorted_contracts,
        "global_changed": bool(global_full_validation_reasons or unknown),
        "full_validation": full_validation,
        "unknown_paths": unknown,
        "changed_files": changed_paths,
        "reason": reason,
        **_build_derived_outputs(ordered_validation, ordered_images, config),
    }


def _sanitize_output_value(value: Any) -> str:
    text = str(value).lower() if isinstance(value, bool) else str(value)
    return text.replace("\r", " ").replace("\n", " ")


def write_outputs(plan: dict[str, Any], output_path: str) -> None:
    scalar_keys = [
        "policy",
        "artifact_action",
        "source_branch",
        "target_branch",
        "release_version",
        "full_validation",
        "branch_valid",
        "ignored",
        "run_integration",
        "run_pr_image_scan",
        "registry_write_allowed",
        "user_changed",
        "product_changed",
        "order_changed",
        "notification_changed",
        "proto_changed",
        "events_changed",
        "global_changed",
        "changed_files_count",
        "reason",
    ]
    json_keys = [
        "validation_services",
        "go_validation_services",
        "go_validation_targets",
        "python_validation_services",
        "python_validation_targets",
        "contract_tests",
        "integration_tests",
        "image_services",
        "image_targets",
        "unknown_paths",
    ]

    with open(output_path, "a", encoding="utf-8") as handle:
        for key in scalar_keys:
            handle.write(f"{key}={_sanitize_output_value(plan.get(key, ''))}\n")
        for key in json_keys:
            handle.write(f"{key}={json.dumps(plan.get(key, []), separators=(',', ':'))}\n")


def write_summary(plan: dict[str, Any], summary_path: str) -> None:
    def inline_json(key: str) -> str:
        values = plan.get(key, [])
        return ", ".join(f"`{item}`" for item in values) if values else "None"

    lines = [
        "## Monorepo CI Orchestration Plan",
        "",
        f"- **Policy:** `{plan['policy']}`",
        f"- **Source:** `{plan.get('source_branch') or 'N/A'}`",
        f"- **Target:** `{plan.get('target_branch') or 'N/A'}`",
        f"- **Release version:** `{plan.get('release_version') or 'N/A'}`",
        f"- **Artifact action:** `{plan['artifact_action']}`",
        f"- **Registry write intent:** `{str(plan.get('registry_write_allowed', False)).lower()}`",
        f"- **Run integration tests:** `{str(plan.get('run_integration', False)).lower()}`",
        f"- **Run PR local image scan:** `{str(plan.get('run_pr_image_scan', False)).lower()}`",
        f"- **Full validation:** `{str(plan['full_validation']).lower()}`",
        f"- **Changed files:** `{plan['changed_files_count']}`",
        f"- **Go validation services:** {inline_json('go_validation_services')}",
        f"- **Python validation services:** {inline_json('python_validation_services')}",
        f"- **Contract tests:** {inline_json('contract_tests')}",
        f"- **Integration tests:** {inline_json('integration_tests')}",
        f"- **Image targets:** {inline_json('image_services')}",
        f"- **Unknown paths:** {inline_json('unknown_paths')}",
        "",
        f"_{plan.get('reason', '')}_",
    ]
    with open(summary_path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def main() -> int:
    config_path = os.environ.get("IMPACT_CONFIG", ".github/config/dependency-graph.json")
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    output_path = os.environ.get("GITHUB_OUTPUT", "/tmp/orchestrator-output.txt")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "/tmp/orchestrator-summary.md")
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")

    try:
        with open(config_path, encoding="utf-8") as handle:
            config = json.load(handle)
        validate_config(config)
        if not event_path:
            raise PlanningError("GITHUB_EVENT_PATH is not set.")
        with open(event_path, encoding="utf-8") as handle:
            payload = json.load(handle)

        env = dict(os.environ)
        decision = classify_event(event_name, payload, env, config)

        if decision.get("ignored"):
            impact = resolve_paths([], config)
            impact["reason"] = "This event is intentionally handled by another event or requires no work."
        elif decision["artifact_action"] in {"promote_release_digest", "promote_version_tag"}:
            # Release and tag promotions consume the unified immutable Release Snapshot
            # containing ALL services in `service_order` (never diff-derived subsets).
            all_services = list(config["service_order"])
            impact = resolve_paths([], config, force_full=True)
            impact["reason"] = (
                f"Unified release promotion ({decision['artifact_action']}): "
                f"all services ({', '.join(all_services)}) resolved from immutable Release Snapshot."
            )
        else:
            revision, diff_mode = get_diff_spec(event_name, payload, env)
            if revision == "":
                impact = resolve_paths([], config)
            elif revision is None:
                impact = resolve_paths([], config, force_full=True)
                impact["reason"] = f"Safe fallback: {diff_mode}; all services selected."
            else:
                try:
                    changed = read_changed_paths(revision)
                    impact = resolve_paths(changed, config)
                except (subprocess.CalledProcessError, OSError) as exc:
                    impact = resolve_paths([], config, force_full=True)
                    impact["reason"] = f"Safe fallback: git diff failed ({exc}); all services selected."

        artifact_action = decision["artifact_action"]
        registry_write_allowed = artifact_action in PUBLISH_ACTIONS
        plan = {
            **decision,
            **impact,
            "branch_valid": True,
            "registry_write_allowed": registry_write_allowed,
            "changed_files_count": len(impact.get("changed_files", [])),
        }
        write_outputs(plan, output_path)
        write_summary(plan, summary_path)

        print(json.dumps(plan, indent=2))
        return 0
    except (PlanningError, KeyError, ValueError, OSError, json.JSONDecodeError) as exc:
        message = f"::error::Orchestrator planning failed: {exc}"
        print(message, file=sys.stderr)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
                handle.write(f"## Orchestrator planning failed\n\n{exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
