import copy
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "resolve_impact", ROOT / ".github/scripts/resolve-impact.py"
)
resolver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(resolver)

PROTO_SPEC = importlib.util.spec_from_file_location(
    "check_proto_sync", ROOT / ".github/scripts/check-proto-sync.py"
)
proto_sync = importlib.util.module_from_spec(PROTO_SPEC)
PROTO_SPEC.loader.exec_module(proto_sync)

with open(ROOT / ".github/config/dependency-graph.json", encoding="utf-8") as handle:
    CONFIG = json.load(handle)

ZERO_SHA = "0" * 40


class DependencyGraphTests(unittest.TestCase):
    def test_loaded_config_is_valid(self):
        resolver.validate_config(CONFIG)

    def test_user_change_only_impacts_user(self):
        result = resolver.resolve_paths(["user_service/main.go"], CONFIG)
        self.assertEqual(result["validation_services"], ["user"])
        self.assertEqual(result["image_services"], ["user"])
        self.assertEqual(result["contract_tests"], [])
        self.assertEqual(result["integration_tests"], [])
        self.assertFalse(result["full_validation"])

    def test_product_proto_impacts_product_and_order(self):
        result = resolver.resolve_paths(
            ["product_service/proto/product/v1/product.proto"], CONFIG
        )
        self.assertEqual(result["validation_services"], ["product", "order"])
        self.assertEqual(result["image_services"], ["product", "order"])
        self.assertEqual(result["contract_tests"], ["product-order-grpc"])
        self.assertEqual(result["integration_tests"], ["product-order-integration"])

    def test_order_copy_of_product_proto_impacts_product_and_order(self):
        result = resolver.resolve_paths(
            ["order_service/proto/product/v1/product.proto"], CONFIG
        )
        self.assertEqual(result["validation_services"], ["product", "order"])
        self.assertEqual(result["image_services"], ["product", "order"])
        self.assertEqual(result["contract_tests"], ["product-order-grpc"])
        self.assertEqual(result["integration_tests"], ["product-order-integration"])

    def test_order_event_contract_validates_notification_but_builds_order_only(self):
        result = resolver.resolve_paths(
            ["order_service/internal/events/order_created.go"], CONFIG
        )
        self.assertEqual(result["validation_services"], ["order", "notification"])
        self.assertEqual(result["image_services"], ["order"])
        self.assertEqual(result["contract_tests"], ["order-notification-events"])
        self.assertEqual(result["integration_tests"], ["order-notification-integration"])

    def test_order_rabbitmq_publisher_change_checks_notification_compatibility(self):
        result = resolver.resolve_paths(
            ["order_service/internal/messaging/rabbitmq/publisher.go"], CONFIG
        )
        self.assertEqual(result["validation_services"], ["order", "notification"])
        self.assertEqual(result["contract_tests"], ["order-notification-events"])
        self.assertEqual(result["integration_tests"], ["order-notification-integration"])
        self.assertEqual(result["image_services"], ["order"])

    def test_order_internal_messaging_runtime_runs_integration_without_contract_test(self):
        for path in (
            "order_service/internal/messaging/rabbitmq/connection.go",
            "order_service/internal/messaging/outbox/dispatcher.go",
        ):
            result = resolver.resolve_paths([path], CONFIG)
            self.assertEqual(result["validation_services"], ["order", "notification"], path)
            self.assertEqual(result["contract_tests"], [], path)
            self.assertEqual(result["integration_tests"], ["order-notification-integration"], path)
            self.assertEqual(result["image_services"], ["order"], path)

    def test_product_code_change_runs_order_integration_but_rebuilds_product_only(self):
        result = resolver.resolve_paths(["product_service/internal/service/product.go"], CONFIG)
        self.assertEqual(result["validation_services"], ["product", "order"])
        self.assertEqual(result["integration_tests"], ["product-order-integration"])
        self.assertEqual(result["image_services"], ["product"])

    def test_notification_consumer_change_runs_cross_service_integration(self):
        result = resolver.resolve_paths(
            ["notification_service/notifications/consumers/order_consumer.py"], CONFIG
        )
        self.assertEqual(result["validation_services"], ["order", "notification"])
        self.assertEqual(result["integration_tests"], ["order-notification-integration"])
        self.assertEqual(result["image_services"], ["notification"])

    def test_notification_event_services_change_runs_cross_service_integration(self):
        result = resolver.resolve_paths(
            ["notification_service/notifications/services.py"], CONFIG
        )
        self.assertEqual(result["validation_services"], ["order", "notification"])
        self.assertEqual(result["integration_tests"], ["order-notification-integration"])
        self.assertEqual(result["image_services"], ["notification"])

    def test_notification_settings_change_runs_cross_service_integration(self):
        result = resolver.resolve_paths(
            ["notification_service/config/settings.py"], CONFIG
        )
        self.assertEqual(result["validation_services"], ["order", "notification"])
        self.assertEqual(result["integration_tests"], ["order-notification-integration"])
        self.assertEqual(result["image_services"], ["notification"])

    def test_notification_api_view_change_only_impacts_notification(self):
        result = resolver.resolve_paths(
            ["notification_service/notifications/views.py"], CONFIG
        )
        self.assertEqual(result["validation_services"], ["notification"])
        self.assertEqual(result["image_services"], ["notification"])
        self.assertEqual(result["integration_tests"], [])

    def test_regular_order_change_does_not_impact_notification(self):
        result = resolver.resolve_paths(["order_service/main.go"], CONFIG)
        self.assertEqual(result["validation_services"], ["order"])
        self.assertEqual(result["image_services"], ["order"])
        self.assertEqual(result["contract_tests"], [])

    def test_dockerfile_and_migration_changes_target_owning_service(self):
        dockerfile = resolver.resolve_paths(["user_service/Dockerfile"], CONFIG)
        self.assertEqual(dockerfile["validation_services"], ["user"])
        self.assertEqual(dockerfile["image_services"], ["user"])

        migration = resolver.resolve_paths(
            ["order_service/migrations/000002_create_outbox_table.up.sql"], CONFIG
        )
        self.assertEqual(migration["validation_services"], ["order"])
        self.assertEqual(migration["image_services"], ["order"])

    def test_orchestrator_change_validates_all_without_rebuilding_images(self):
        result = resolver.resolve_paths(
            [".github/workflows/orchestrator.yml"], CONFIG
        )
        self.assertEqual(
            result["validation_services"],
            ["user", "product", "order", "notification"],
        )
        self.assertEqual(result["image_services"], [])
        self.assertTrue(result["full_validation"])
        self.assertEqual(result["contract_tests"], ["order-notification-events", "product-order-grpc"])
        self.assertEqual(
            result["integration_tests"],
            ["order-notification-integration", "product-order-integration"],
        )
        self.assertIn("without rebuilding runtime images", result["reason"])

    def test_global_ci_change_with_service_change_reports_accurate_reason_and_images(self):
        result = resolver.resolve_paths(
            [".github/workflows/orchestrator.yml", "user_service/main.go"], CONFIG
        )
        self.assertTrue(result["full_validation"])
        self.assertEqual(
            result["validation_services"],
            ["user", "product", "order", "notification"],
        )
        self.assertEqual(result["image_services"], ["user"])
        self.assertNotIn("without rebuilding runtime images", result["reason"])
        self.assertIn("user", result["reason"])

    def test_multiple_services_combine_in_canonical_order(self):
        result = resolver.resolve_paths(
            ["notification_service/notifications/views.py", "user_service/main.go"], CONFIG
        )
        self.assertEqual(result["validation_services"], ["user", "notification"])
        self.assertEqual(result["image_services"], ["user", "notification"])
        self.assertFalse(result["full_validation"])

    def test_unknown_path_falls_back_to_all_services_and_images(self):
        result = resolver.resolve_paths(["new-root-config.toml"], CONFIG)
        self.assertTrue(result["full_validation"])
        self.assertEqual(
            result["validation_services"],
            ["user", "product", "order", "notification"],
        )
        self.assertEqual(
            result["image_services"],
            ["user", "product", "order", "notification"],
        )
        self.assertEqual(result["contract_tests"], ["order-notification-events", "product-order-grpc"])
        self.assertEqual(
            result["integration_tests"],
            ["order-notification-integration", "product-order-integration"],
        )
        self.assertEqual(result["unknown_paths"], ["new-root-config.toml"])

    def test_docs_are_ignored(self):
        for doc_path in (
            "README.md",
            "docs/monorepo-orchestrator-design.md",
            "order_service/docs/README.md",
            "notification_service/docs/event-contract.md",
        ):
            result = resolver.resolve_paths([doc_path], CONFIG)
            self.assertEqual(result["validation_services"], [], doc_path)
            self.assertEqual(result["image_services"], [], doc_path)
            self.assertFalse(result["full_validation"], doc_path)

    def test_empty_changed_files_returns_empty_plan(self):
        result = resolver.resolve_paths([], CONFIG)
        self.assertEqual(result["validation_services"], [])
        self.assertEqual(result["image_services"], [])
        self.assertFalse(result["full_validation"])
        self.assertEqual(result["reason"], "No changed files detected.")


class ConfigValidationTests(unittest.TestCase):
    def test_rejects_unknown_service_reference(self):
        bad = copy.deepcopy(CONFIG)
        bad["contracts"][0]["validation_services"].append("typo_service")
        with self.assertRaises(resolver.PlanningError):
            resolver.validate_config(bad)

    def test_rejects_string_instead_of_list_for_contract_services(self):
        bad = copy.deepcopy(CONFIG)
        bad["global_rules"][0]["validation_services"] = "everyone"
        with self.assertRaises(resolver.PlanningError):
            resolver.validate_config(bad)

    def test_rejects_service_order_mismatch(self):
        bad = copy.deepcopy(CONFIG)
        bad["service_order"].append("ghost")
        with self.assertRaises(resolver.PlanningError):
            resolver.validate_config(bad)

    def test_rejects_unsupported_version(self):
        bad = copy.deepcopy(CONFIG)
        bad["version"] = 2
        with self.assertRaises(resolver.PlanningError):
            resolver.validate_config(bad)

    def test_rejects_unsupported_fallback_mode(self):
        bad = copy.deepcopy(CONFIG)
        bad["fallback"]["diff_error"] = "ignore"
        with self.assertRaises(resolver.PlanningError):
            resolver.validate_config(bad)


class BranchPolicyTests(unittest.TestCase):
    def decision(self, head, base, action="opened", merged=False):
        payload = {
            "action": action,
            "pull_request": {
                "head": {"ref": head},
                "base": {"ref": base},
                "merged": merged,
            },
        }
        return resolver.classify_event("pull_request", payload, {}, CONFIG)

    def test_all_allowed_pr_directions(self):
        allowed_cases = [
            ("feature/add-orders", "develop"),
            ("bugfix/fix-timeout", "develop"),
            ("bugfix/fix-timeout", "release/1.2.0"),
            ("release/1.2.0", "main"),
            ("release/1.2.0", "develop"),
            ("hotfix/fix-payment", "main"),
            ("hotfix/fix-payment", "develop"),
            ("hotfix/fix-payment", "release/1.2.0"),
        ]
        for head, base in allowed_cases:
            res = self.decision(head, base)
            self.assertEqual(res["policy"], "pull_request_validation", f"{head} -> {base}")
            self.assertEqual(res["artifact_action"], "none")
            self.assertFalse(res["ignored"])

    def test_all_rejected_pr_directions(self):
        rejected_cases = [
            ("develop", "release/1.2.0"),
            ("feature/add-orders", "main"),
            ("feature/add-orders", "release/1.2.0"),
            ("bugfix/fix-timeout", "main"),
            ("bugfix/fix-timeout", "release/"),
            ("develop", "main"),
            ("fix/non-gitflow", "develop"),
            ("feature/", "develop"),
        ]
        for head, base in rejected_cases:
            with self.assertRaises(resolver.PlanningError, msg=f"{head} -> {base}"):
                self.decision(head, base)

    def test_pr_edited_to_invalid_base_is_rejected(self):
        with self.assertRaises(resolver.PlanningError):
            self.decision("feature/add-orders", "main", action="edited")

    def test_pr_edited_to_valid_base_validates(self):
        res = self.decision("bugfix/fix-timeout", "release/1.2.0", action="edited")
        self.assertEqual(res["policy"], "pull_request_validation")
        self.assertEqual(res["artifact_action"], "none")

    def test_pr_closed_without_merge_is_ignored_even_if_invalid(self):
        res = self.decision("feature/add-orders", "main", action="closed", merged=False)
        self.assertEqual(res["policy"], "closed_without_merge")
        self.assertEqual(res["artifact_action"], "none")
        self.assertTrue(res["ignored"])

    def test_release_merge_to_main_promotes_existing_digest(self):
        result = self.decision(
            "release/1.2.0", "main", action="closed", merged=True
        )
        self.assertEqual(result["policy"], "release_merge_to_main")
        self.assertEqual(result["artifact_action"], "promote_release_digest")
        self.assertFalse(result["ignored"])

    def test_hotfix_merge_to_main_builds_new_image(self):
        result = self.decision(
            "hotfix/fix-payment", "main", action="closed", merged=True
        )
        self.assertEqual(result["policy"], "hotfix_merge_to_main")
        self.assertEqual(result["artifact_action"], "build_and_publish_hotfix")
        self.assertFalse(result["ignored"])

    def test_merged_backflow_pr_is_ignored_for_push_handler(self):
        for head, base in [
            ("feature/add-orders", "develop"),
            ("bugfix/fix-timeout", "develop"),
            ("bugfix/fix-timeout", "release/1.2.0"),
            ("release/1.2.0", "develop"),
            ("hotfix/fix-payment", "develop"),
            ("hotfix/fix-payment", "release/1.2.0"),
        ]:
            res = self.decision(head, base, action="closed", merged=True)
            self.assertEqual(res["policy"], "merged_backflow_pr", f"{head} -> {base}")
            self.assertEqual(res["artifact_action"], "none")
            self.assertTrue(res["ignored"])

    def test_develop_push_publishes_dev_images(self):
        result = resolver.classify_event(
            "push", {"ref": "refs/heads/develop"}, {"GITHUB_REF_NAME": "develop"}, CONFIG
        )
        self.assertEqual(result["policy"], "develop_integration")
        self.assertEqual(result["artifact_action"], "publish_dev_images")
        self.assertFalse(result["ignored"])

    def test_release_push_publishes_rc_images(self):
        result = resolver.classify_event(
            "push", {"ref": "refs/heads/release/1.2.0"}, {"GITHUB_REF_NAME": "release/1.2.0"}, CONFIG
        )
        self.assertEqual(result["policy"], "release_candidate")
        self.assertEqual(result["artifact_action"], "publish_rc_images")

    def test_short_lived_branch_push_does_not_publish(self):
        for branch in ("feature/a", "bugfix/b", "hotfix/c"):
            result = resolver.classify_event(
                "push", {"ref": f"refs/heads/{branch}"}, {"GITHUB_REF_NAME": branch}, CONFIG
            )
            self.assertEqual(result["policy"], "short_lived_branch_validation")
            self.assertEqual(result["artifact_action"], "none")

    def test_branch_deletion_push_is_ignored(self):
        for branch, extra in (
            ("feature/a", {"deleted": True}),
            ("bugfix/b", {"deleted": True}),
            ("hotfix/c", {"deleted": True}),
            ("release/1.0.0", {}),
            ("develop", {"deleted": True}),
            ("main", {"deleted": True}),
            ("misc/old", {"deleted": True}),
        ):
            payload = {"ref": f"refs/heads/{branch}", "before": "a" * 40, "after": ZERO_SHA, **extra}
            result = resolver.classify_event("push", payload, {"GITHUB_REF_NAME": branch}, CONFIG)
            self.assertEqual(result["policy"], "branch_deleted", branch)
            self.assertEqual(result["artifact_action"], "none", branch)
            self.assertTrue(result["ignored"], branch)

    def test_push_to_main_or_empty_suffix_is_rejected(self):
        for branch in ("main", "release/", "feature/", "misc/branch"):
            with self.assertRaises(resolver.PlanningError, msg=branch):
                resolver.classify_event(
                    "push", {"ref": f"refs/heads/{branch}"}, {"GITHUB_REF_NAME": branch}, CONFIG
                )

    def test_merge_group_supported_and_unsupported_targets(self):
        for base in ("main", "develop", "release/1.0.0"):
            res = resolver.classify_event(
                "merge_group",
                {"merge_group": {"base_ref": f"refs/heads/{base}", "head_ref": "refs/heads/gh-readonly-queue/main/pr-1"}},
                {},
                CONFIG,
            )
            self.assertEqual(res["policy"], "merge_queue_validation")
            self.assertEqual(res["artifact_action"], "none")

        with self.assertRaises(resolver.PlanningError):
            resolver.classify_event(
                "merge_group",
                {"merge_group": {"base_ref": "refs/heads/feature/x", "head_ref": "q"}},
                {},
                CONFIG,
            )

    def test_workflow_dispatch_and_unsupported_event(self):
        res = resolver.classify_event("workflow_dispatch", {}, {"GITHUB_REF_NAME": "develop"}, CONFIG)
        self.assertEqual(res["policy"], "manual_full_validation")
        self.assertEqual(res["artifact_action"], "none")

        with self.assertRaises(resolver.PlanningError):
            resolver.classify_event("schedule", {}, {}, CONFIG)


class DiffSpecAndGitTests(unittest.TestCase):
    def test_get_diff_spec_for_all_events(self):
        self.assertEqual(
            resolver.get_diff_spec(
                "pull_request",
                {"action": "opened", "pull_request": {"base": {"sha": "aaa"}, "head": {"sha": "bbb"}}},
            ),
            ("aaa...bbb", "pr"),
        )
        self.assertEqual(
            resolver.get_diff_spec("pull_request", {"action": "opened", "pull_request": {}}),
            (None, "missing_pr_sha"),
        )
        self.assertEqual(
            resolver.get_diff_spec("push", {"before": "aaa", "after": "bbb"}),
            ("aaa..bbb", "push"),
        )
        self.assertEqual(
            resolver.get_diff_spec("push", {"before": ZERO_SHA, "after": "bbb"}),
            (None, "initial_or_missing_push_sha"),
        )
        self.assertEqual(
            resolver.get_diff_spec(
                "merge_group",
                {"merge_group": {"base_sha": "aaa", "head_sha": "bbb"}},
            ),
            ("aaa...bbb", "merge_group"),
        )
        self.assertEqual(
            resolver.get_diff_spec("workflow_dispatch", {}),
            (None, "manual_full_validation"),
        )

    def test_real_git_diff_handles_delete_and_cross_service_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
            subprocess.run(["git", "init", "-q"], cwd=cwd, check=True, env=env)
            (cwd / "user_service").mkdir()
            (cwd / "product_service").mkdir()
            (cwd / "order_service").mkdir()
            (cwd / "user_service/old.go").write_text("package main\n", encoding="utf-8")
            (cwd / "order_service/remove.go").write_text("package main\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=cwd, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=cwd, check=True, env=env)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True).strip()

            # Rename across services + delete file
            subprocess.run(["git", "mv", "user_service/old.go", "product_service/new.go"], cwd=cwd, check=True, env=env)
            subprocess.run(["git", "rm", "-q", "order_service/remove.go"], cwd=cwd, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "rename and delete"], cwd=cwd, check=True, env=env)
            head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True).strip()

            prev = os.getcwd()
            try:
                os.chdir(cwd)
                changed = resolver.read_changed_paths(f"{base_sha}...{head_sha}")
            finally:
                os.chdir(prev)

            self.assertEqual(
                set(changed),
                {"user_service/old.go", "product_service/new.go", "order_service/remove.go"},
            )
            plan = resolver.resolve_paths(changed, CONFIG)
            self.assertEqual(plan["validation_services"], ["user", "product", "order"])
            self.assertEqual(plan["image_services"], ["user", "product", "order"])
            self.assertEqual(plan["integration_tests"], ["product-order-integration"])


class EndToEndPlannerTests(unittest.TestCase):
    def run_main(self, event_name, payload, extra_env=None, diff_side_effect=None, config_override=None):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            event_file = tmp_path / "event.json"
            output_file = tmp_path / "output.txt"
            summary_file = tmp_path / "summary.md"
            config_file = ROOT / ".github/config/dependency-graph.json"
            if config_override is not None:
                config_file = tmp_path / "config.json"
                config_file.write_text(json.dumps(config_override), encoding="utf-8")

            event_file.write_text(json.dumps(payload), encoding="utf-8")
            env = {
                "IMPACT_CONFIG": str(config_file),
                "GITHUB_EVENT_NAME": event_name,
                "GITHUB_EVENT_PATH": str(event_file),
                "GITHUB_OUTPUT": str(output_file),
                "GITHUB_STEP_SUMMARY": str(summary_file),
                **(extra_env or {}),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                if diff_side_effect is not None:
                    with mock.patch.object(resolver, "read_changed_paths", side_effect=diff_side_effect):
                        code = resolver.main()
                else:
                    code = resolver.main()

            outputs = {}
            if output_file.exists():
                for line in output_file.read_text(encoding="utf-8").splitlines():
                    key, val = line.split("=", 1)
                    outputs[key] = val
            summary = summary_file.read_text(encoding="utf-8") if summary_file.exists() else ""
            return code, outputs, summary

    def test_failed_git_diff_triggers_safe_full_fallback_and_sanitizes_reason(self):
        err = subprocess.CalledProcessError(128, ["git", "diff"], stderr=b"fatal: bad object\nline2")
        code, outputs, summary = self.run_main(
            "pull_request",
            {
                "action": "synchronize",
                "pull_request": {
                    "head": {"ref": "feature/test", "sha": "bbb"},
                    "base": {"ref": "develop", "sha": "aaa"},
                    "merged": False,
                },
            },
            diff_side_effect=err,
        )
        self.assertEqual(code, 0)
        self.assertEqual(outputs["full_validation"], "true")
        self.assertEqual(outputs["validation_services"], '["user","product","order","notification"]')
        self.assertEqual(outputs["image_services"], '["user","product","order","notification"]')
        self.assertEqual(outputs["registry_write_allowed"], "false")
        self.assertNotIn("\n", outputs["reason"])
        self.assertIn("Safe fallback: git diff failed", summary)

    def test_first_push_to_new_release_branch_requests_full_rc_publish(self):
        code, outputs, _ = self.run_main(
            "push",
            {"ref": "refs/heads/release/1.0.0", "before": ZERO_SHA, "after": "1" * 40},
            extra_env={"GITHUB_REF_NAME": "release/1.0.0"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(outputs["policy"], "release_candidate")
        self.assertEqual(outputs["artifact_action"], "publish_rc_images")
        self.assertEqual(outputs["registry_write_allowed"], "true")
        self.assertEqual(outputs["full_validation"], "true")
        self.assertEqual(outputs["image_services"], '["user","product","order","notification"]')

    def test_branch_delete_push_exits_zero_with_no_work(self):
        code, outputs, _ = self.run_main(
            "push",
            {"ref": "refs/heads/feature/done", "deleted": True, "before": "1" * 40, "after": ZERO_SHA},
            extra_env={"GITHUB_REF_NAME": "feature/done"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(outputs["policy"], "branch_deleted")
        self.assertEqual(outputs["ignored"], "true")
        self.assertEqual(outputs["registry_write_allowed"], "false")
        self.assertEqual(outputs["validation_services"], "[]")
        self.assertEqual(outputs["image_services"], "[]")

    def test_release_merge_to_main_sets_promote_and_registry_write_intent(self):
        code, outputs, _ = self.run_main(
            "pull_request",
            {
                "action": "closed",
                "pull_request": {
                    "head": {"ref": "release/1.0.0", "sha": "bbb"},
                    "base": {"ref": "main", "sha": "aaa"},
                    "merged": True,
                },
            },
            diff_side_effect=lambda _rev: ["order_service/main.go"],
        )
        self.assertEqual(code, 0)
        self.assertEqual(outputs["policy"], "release_merge_to_main")
        self.assertEqual(outputs["artifact_action"], "promote_release_digest")
        self.assertEqual(outputs["registry_write_allowed"], "true")
        self.assertEqual(outputs["image_services"], '["order"]')
        self.assertEqual(outputs["changed_files_count"], "1")

    def test_invalid_config_exits_nonzero_with_summary(self):
        bad = copy.deepcopy(CONFIG)
        bad["services"]["user"]["paths"] = []
        code, _, summary = self.run_main(
            "workflow_dispatch",
            {},
            extra_env={"GITHUB_REF_NAME": "develop"},
            config_override=bad,
        )
        self.assertEqual(code, 1)
        self.assertIn("Orchestrator planning failed", summary)

    def test_missing_config_file_exits_nonzero_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary_file = Path(tmp) / "summary.md"
            event_file = Path(tmp) / "event.json"
            event_file.write_text("{}", encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {
                    "IMPACT_CONFIG": str(Path(tmp) / "does-not-exist.json"),
                    "GITHUB_EVENT_NAME": "workflow_dispatch",
                    "GITHUB_EVENT_PATH": str(event_file),
                    "GITHUB_STEP_SUMMARY": str(summary_file),
                },
                clear=False,
            ):
                code = resolver.main()
            self.assertEqual(code, 1)
            self.assertIn("Orchestrator planning failed", summary_file.read_text(encoding="utf-8"))


class ProtoSyncTests(unittest.TestCase):
    def test_repo_product_proto_and_stubs_are_in_sync(self):
        repo_root = ROOT.parent
        errors = proto_sync.check_proto_sync(repo_root)
        self.assertEqual(errors, [])

    def test_detects_proto_drift_and_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            left = root / "product_service/proto/product/v1/product.proto"
            right = root / "order_service/proto/product/v1/product.proto"
            left.parent.mkdir(parents=True)
            right.parent.mkdir(parents=True)
            left.write_text('syntax = "proto3";\nmessage A { uint64 id = 1; }\n', encoding="utf-8")
            right.write_text('syntax = "proto3";\nmessage A { string id = 1; }\n', encoding="utf-8")

            errors = proto_sync.check_proto_sync(root)
            self.assertEqual(len(errors), 3)
            self.assertTrue(errors[0].startswith("DRIFT:"))
            self.assertIn("-message A { uint64 id = 1; }", errors[0])
            self.assertIn("+message A { string id = 1; }", errors[0])
            self.assertTrue(errors[1].startswith("MISSING:"))
            self.assertTrue(errors[2].startswith("MISSING:"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
