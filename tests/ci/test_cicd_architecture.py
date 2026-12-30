import copy
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GITHUB_DIR = REPO_ROOT / ".github"
CONFIG_PATH = GITHUB_DIR / "config/dependency-graph.json"
SCRIPTS_DIR = GITHUB_DIR / "scripts"
WORKFLOWS_DIR = GITHUB_DIR / "workflows"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


resolver = load_module("resolve_impact_root", SCRIPTS_DIR / "resolve-impact.py")
proto_sync = load_module("check_proto_sync_root", SCRIPTS_DIR / "check-proto-sync.py")
event_contract = load_module("check_event_contract_root", SCRIPTS_DIR / "check-event-contract.py")
manifest_mod = load_module("resolve_release_manifest", SCRIPTS_DIR / "resolve-release-manifest.py")
snapshot_mod = load_module("release_snapshot", SCRIPTS_DIR / "release_snapshot.py")
sarif_summary = load_module("print_sarif_summary", SCRIPTS_DIR / "print-sarif-summary.py")

CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
ZERO_SHA = "0" * 40
SHA_A = "a" * 40
SHA_B = "b" * 40
DIGEST_1 = "sha256:" + "1" * 64
DIGEST_2 = "sha256:" + "2" * 64


class DependencyGraphTests(unittest.TestCase):
    def test_config_is_valid_and_matches_real_dockerfiles(self):
        resolver.validate_config(CONFIG)
        for svc_id, meta in CONFIG["services"].items():
            self.assertTrue((REPO_ROOT / meta["directory"]).is_dir(), svc_id)
            self.assertTrue((REPO_ROOT / meta["dockerfile"]).is_file(), svc_id)

    def test_config_globs_match_real_files_and_rule_names_are_unique(self):
        repo_files = [
            str(p.relative_to(REPO_ROOT).as_posix())
            for p in REPO_ROOT.rglob("*")
            if p.is_file() and ".git" not in p.parts
        ]
        seen_names: set[str] = set()
        for section in ("contracts", "dependencies", "global_rules"):
            for rule in CONFIG.get(section, []):
                name = rule["name"]
                self.assertNotIn(name, seen_names, f"Duplicate rule name: {name}")
                seen_names.add(name)
                if section in ("contracts", "dependencies"):
                    for pattern in rule["paths"]:
                        matched = [f for f in repo_files if resolver.matches(f, pattern)]
                        self.assertTrue(
                            matched,
                            f"{section}[{name}] pattern '{pattern}' matched no real repository files",
                        )
        for svc_id, meta in CONFIG["services"].items():
            for pattern in meta["paths"]:
                matched = [f for f in repo_files if resolver.matches(f, pattern)]
                self.assertTrue(matched, f"services[{svc_id}] pattern '{pattern}' matched no files")

    def test_ci_self_test_path_does_not_trigger_unknown_or_image_builds(self):
        r = resolver.resolve_paths(["tests/ci/test_cicd_architecture.py"], CONFIG)
        self.assertEqual(r["unknown_paths"], [])
        self.assertEqual(r["image_services"], [])
        self.assertEqual(r["validation_services"], [])
        self.assertFalse(r["full_validation"])

    def test_only_user_changed(self):
        r = resolver.resolve_paths(["user_service/main.go"], CONFIG)
        self.assertEqual(r["validation_services"], ["user"])
        self.assertEqual(r["go_validation_services"], ["user"])
        self.assertEqual(r["python_validation_services"], [])
        self.assertEqual(r["image_services"], ["user"])
        self.assertTrue(r["user_changed"])
        self.assertFalse(r["product_changed"])
        self.assertFalse(r["order_changed"])
        self.assertFalse(r["notification_changed"])
        self.assertFalse(r["proto_changed"])
        self.assertFalse(r["events_changed"])
        self.assertFalse(r["global_changed"])

    def test_only_product_runtime_changed(self):
        r = resolver.resolve_paths(["product_service/internal/service/service.go"], CONFIG)
        self.assertEqual(r["validation_services"], ["product", "order"])
        self.assertEqual(r["image_services"], ["product"])
        self.assertEqual(r["contract_tests"], [])
        self.assertEqual(r["integration_tests"], ["product-order-integration"])

    def test_product_proto_changed_both_trees(self):
        for p in (
            "product_service/proto/product/v1/product.proto",
            "order_service/proto/product/v1/product.proto",
        ):
            r = resolver.resolve_paths([p], CONFIG)
            self.assertEqual(r["validation_services"], ["product", "order"], p)
            self.assertEqual(r["image_services"], ["product", "order"], p)
            self.assertEqual(r["contract_tests"], ["product-order-grpc"], p)
            self.assertEqual(r["integration_tests"], ["product-order-integration"], p)
            self.assertTrue(r["proto_changed"], p)

    def test_order_only_changed(self):
        r = resolver.resolve_paths(["order_service/main.go"], CONFIG)
        self.assertEqual(r["validation_services"], ["order"])
        self.assertEqual(r["image_services"], ["order"])
        self.assertEqual(r["contract_tests"], [])
        self.assertEqual(r["integration_tests"], [])

    def test_order_event_contract_and_publisher_changed(self):
        for p in (
            "order_service/internal/events/order_created.go",
            "order_service/internal/messaging/rabbitmq/publisher.go",
        ):
            r = resolver.resolve_paths([p], CONFIG)
            self.assertEqual(r["validation_services"], ["order", "notification"], p)
            self.assertEqual(r["image_services"], ["order"], p)
            self.assertEqual(r["contract_tests"], ["order-notification-events"], p)
            self.assertEqual(r["integration_tests"], ["order-notification-integration"], p)
            self.assertTrue(r["events_changed"], p)

    def test_order_internal_messaging_runtime_skips_contract_test(self):
        for p in (
            "order_service/internal/messaging/rabbitmq/connection.go",
            "order_service/internal/messaging/outbox/dispatcher.go",
        ):
            r = resolver.resolve_paths([p], CONFIG)
            self.assertEqual(r["validation_services"], ["order", "notification"], p)
            self.assertEqual(r["image_services"], ["order"], p)
            self.assertEqual(r["contract_tests"], [], p)
            self.assertEqual(r["integration_tests"], ["order-notification-integration"], p)

    def test_notification_only_vs_consumer_paths(self):
        api_only = resolver.resolve_paths(["notification_service/notifications/views.py"], CONFIG)
        self.assertEqual(api_only["validation_services"], ["notification"])
        self.assertEqual(api_only["python_validation_services"], ["notification"])
        self.assertEqual(api_only["go_validation_services"], [])
        self.assertEqual(api_only["image_services"], ["notification"])
        self.assertEqual(api_only["integration_tests"], [])

        for p in (
            "notification_service/notifications/consumers/order_consumer.py",
            "notification_service/notifications/services.py",
            "notification_service/config/settings.py",
        ):
            r = resolver.resolve_paths([p], CONFIG)
            self.assertEqual(r["validation_services"], ["order", "notification"], p)
            self.assertEqual(r["image_services"], ["notification"], p)
            self.assertEqual(r["integration_tests"], ["order-notification-integration"], p)

    def test_shared_go_dependency_and_shared_python_tooling(self):
        go_ws = resolver.resolve_paths(["go.work"], CONFIG)
        self.assertEqual(go_ws["validation_services"], ["user", "product", "order"])
        self.assertEqual(go_ws["image_services"], ["user", "product", "order"])
        self.assertFalse(go_ws["notification_changed"])

        py_tool = resolver.resolve_paths(["pyproject.toml"], CONFIG)
        self.assertEqual(py_tool["validation_services"], ["notification"])
        self.assertEqual(py_tool["image_services"], ["notification"])

    def test_global_ci_file_validates_all_without_forcing_images(self):
        ci_only = resolver.resolve_paths([".github/workflows/orchestrator.yml"], CONFIG)
        self.assertTrue(ci_only["full_validation"])
        self.assertTrue(ci_only["global_changed"])
        self.assertEqual(ci_only["validation_services"], ["user", "product", "order", "notification"])
        self.assertEqual(ci_only["image_services"], [])

        mixed = resolver.resolve_paths([".github/workflows/orchestrator.yml", "user_service/main.go"], CONFIG)
        self.assertTrue(mixed["full_validation"])
        self.assertEqual(mixed["image_services"], ["user"])
        self.assertNotIn("without rebuilding runtime images", mixed["reason"])

    def test_docs_ignored_and_unknown_falls_back(self):
        for p in ("README.md", "docs/cicd-architecture.md", "order_service/docs/order_service.md"):
            r = resolver.resolve_paths([p], CONFIG)
            self.assertEqual(r["validation_services"], [], p)
            self.assertEqual(r["image_services"], [], p)

        unk = resolver.resolve_paths(["docker-compose.yml"], CONFIG)
        self.assertTrue(unk["full_validation"])
        self.assertEqual(unk["validation_services"], ["user", "product", "order", "notification"])
        self.assertEqual(unk["image_services"], ["user", "product", "order", "notification"])

    def test_no_changes_returns_empty_plan(self):
        r = resolver.resolve_paths([], CONFIG)
        self.assertEqual(r["validation_services"], [])
        self.assertEqual(r["image_services"], [])
        self.assertEqual(r["go_validation_targets"], [])
        self.assertEqual(r["python_validation_targets"], [])
        self.assertEqual(r["image_targets"], [])

    def test_real_git_rename_and_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "t@e.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "t@e.com",
            }
            subprocess.run(["git", "init", "-q"], cwd=cwd, check=True, env=env)
            for d in ("user_service", "product_service", "order_service"):
                (cwd / d).mkdir()
            (cwd / "user_service/old.go").write_text("package main\n", encoding="utf-8")
            (cwd / "order_service/del.go").write_text("package main\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=cwd, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=cwd, check=True, env=env)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True).strip()

            subprocess.run(["git", "mv", "user_service/old.go", "product_service/new.go"], cwd=cwd, check=True, env=env)
            subprocess.run(["git", "rm", "-q", "order_service/del.go"], cwd=cwd, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "change"], cwd=cwd, check=True, env=env)
            head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True).strip()

            prev = os.getcwd()
            try:
                os.chdir(cwd)
                changed = resolver.read_changed_paths(f"{base_sha}...{head_sha}")
            finally:
                os.chdir(prev)

            r = resolver.resolve_paths(changed, CONFIG)
            self.assertEqual(r["validation_services"], ["user", "product", "order"])
            self.assertEqual(r["image_services"], ["user", "product", "order"])

    def test_invalid_config_missing_image_name_fails_closed(self):
        bad = copy.deepcopy(CONFIG)
        del bad["services"]["user"]["image_name"]
        with self.assertRaises(resolver.PlanningError):
            resolver.validate_config(bad)

        bad_svc_ref = copy.deepcopy(CONFIG)
        bad_svc_ref["contracts"][0]["validation_services"].append("nonexistent")
        with self.assertRaises(resolver.PlanningError):
            resolver.validate_config(bad_svc_ref)

        bad_runtime = copy.deepcopy(CONFIG)
        bad_runtime["services"]["user"]["runtime"] = "rust"
        with self.assertRaises(resolver.PlanningError):
            resolver.validate_config(bad_runtime)

        bad_order = copy.deepcopy(CONFIG)
        bad_order["service_order"].append("ghost")
        with self.assertRaises(resolver.PlanningError):
            resolver.validate_config(bad_order)


class GitFlowPolicyTests(unittest.TestCase):
    def pr(self, head, base, action="opened", merged=False):
        return resolver.classify_event(
            "pull_request",
            {"action": action, "pull_request": {"head": {"ref": head}, "base": {"ref": base}, "merged": merged}},
            {},
            CONFIG,
        )

    def test_short_lived_push_skips_integration_and_image_scan(self):
        for branch in ("feature/abc", "bugfix/def", "hotfix/ghi"):
            d = resolver.classify_event(
                "push", {"ref": f"refs/heads/{branch}"}, {"GITHUB_REF_NAME": branch}, CONFIG
            )
            self.assertEqual(d["policy"], "short_lived_branch_validation")
            self.assertEqual(d["artifact_action"], "none")
            self.assertFalse(d["run_integration"])
            self.assertFalse(d["run_pr_image_scan"])

    def test_pr_enables_integration_and_local_image_scan_without_publishing(self):
        for head, base in (
            ("feature/x", "develop"),
            ("bugfix/x", "develop"),
            ("bugfix/x", "release/1.2.0"),
            ("release/1.2.0", "main"),
            ("release/1.2.0", "develop"),
            ("hotfix/x", "main"),
            ("hotfix/x", "develop"),
            ("hotfix/x", "release/1.2.0"),
        ):
            d = self.pr(head, base)
            self.assertEqual(d["policy"], "pull_request_validation")
            self.assertEqual(d["artifact_action"], "none")
            self.assertTrue(d["run_integration"])
            self.assertTrue(d["run_pr_image_scan"])

    def test_invalid_pr_directions_rejected(self):
        for head, base in (
            ("feature/x", "main"),
            ("feature/x", "release/1.2.0"),
            ("bugfix/x", "main"),
            ("develop", "release/1.2.0"),
            ("develop", "main"),
            ("feature/", "develop"),
            ("release/v1.2.0", "main"),
            ("release/latest", "main"),
            ("bugfix/x", "release/v1.2.0"),
        ):
            with self.assertRaises(resolver.PlanningError, msg=f"{head} -> {base}"):
                self.pr(head, base)

    def test_release_push_uses_snapshot_base_sha_and_rejects_non_semver(self):
        with self.assertRaises(resolver.PlanningError):
            resolver.classify_event(
                "push", {"ref": "refs/heads/release/v1.2.0"}, {"GITHUB_REF_NAME": "release/v1.2.0"}, CONFIG
            )
        with self.assertRaises(resolver.PlanningError):
            resolver.classify_event(
                "push", {"ref": "refs/heads/release/staging"}, {"GITHUB_REF_NAME": "release/staging"}, CONFIG
            )

        # Concurrency recovery: even if before==SHA_B (dropped pending run), diff runs from snapshot_base==SHA_A!
        spec = resolver.get_diff_spec(
            "push",
            {"ref": "refs/heads/release/1.2.0", "before": SHA_B, "after": "c" * 40},
            {"GITHUB_REF_NAME": "release/1.2.0", "RELEASE_SNAPSHOT_BASE_SHA": SHA_A},
        )
        self.assertEqual(spec, (f"{SHA_A}..{'c' * 40}", "release_snapshot_base"))

        # Initial release with no prior snapshot falls back to full build
        spec_init = resolver.get_diff_spec(
            "push",
            {"ref": "refs/heads/release/1.2.0", "before": SHA_A, "after": SHA_B},
            {"GITHUB_REF_NAME": "release/1.2.0", "RELEASE_SNAPSHOT_BASE_SHA": ""},
        )
        self.assertEqual(spec_init, (None, "no_previous_release_snapshot"))

    def test_develop_and_release_pushes_publish_and_run_integration(self):
        dev = resolver.classify_event("push", {"ref": "refs/heads/develop"}, {"GITHUB_REF_NAME": "develop"}, CONFIG)
        self.assertEqual(dev["artifact_action"], "publish_dev_images")
        self.assertTrue(dev["run_integration"])
        self.assertFalse(dev["run_pr_image_scan"])

        rc = resolver.classify_event("push", {"ref": "refs/heads/release/1.2.0"}, {"GITHUB_REF_NAME": "release/1.2.0"}, CONFIG)
        self.assertEqual(rc["artifact_action"], "publish_rc_images")
        self.assertEqual(rc["release_version"], "1.2.0")
        self.assertTrue(rc["run_integration"])

    def test_release_and_hotfix_merge_to_main(self):
        rel = self.pr("release/1.2.0", "main", action="closed", merged=True)
        self.assertEqual(rel["artifact_action"], "promote_release_digest")
        self.assertEqual(rel["release_version"], "1.2.0")
        self.assertFalse(rel["run_integration"])

        hot = self.pr("hotfix/urgent", "main", action="closed", merged=True)
        self.assertEqual(hot["artifact_action"], "build_and_publish_hotfix")
        self.assertFalse(hot["ignored"])

    def test_version_tag_promotion_and_rejection(self):
        tag_ok = resolver.classify_event(
            "push",
            {"ref": "refs/tags/v1.2.0", "before": ZERO_SHA, "after": SHA_A},
            {"GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": "v1.2.0"},
            CONFIG,
        )
        self.assertEqual(tag_ok["policy"], "version_tag_promotion")
        self.assertEqual(tag_ok["artifact_action"], "promote_version_tag")
        self.assertEqual(tag_ok["release_version"], "1.2.0")

        for bad_tag in ("v1.2", "1.2.0", "v1.2.0-rc.1", "latest"):
            with self.assertRaises(resolver.PlanningError, msg=bad_tag):
                resolver.classify_event(
                    "push",
                    {"ref": f"refs/tags/{bad_tag}", "after": SHA_A},
                    {"GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": bad_tag},
                    CONFIG,
                )

    def test_pr_edited_closed_unmerged_and_merged_backflow(self):
        with self.assertRaises(resolver.PlanningError):
            self.pr("feature/x", "main", action="edited")
        self.assertEqual(self.pr("bugfix/x", "release/1.2.0", action="edited")["policy"], "pull_request_validation")

        closed = self.pr("feature/x", "main", action="closed", merged=False)
        self.assertEqual(closed["policy"], "closed_without_merge")
        self.assertTrue(closed["ignored"])

        for head, base in (
            ("feature/x", "develop"),
            ("bugfix/x", "develop"),
            ("bugfix/x", "release/1.2.0"),
            ("release/1.2.0", "develop"),
            ("hotfix/x", "develop"),
            ("hotfix/x", "release/1.2.0"),
        ):
            res = self.pr(head, base, action="closed", merged=True)
            self.assertEqual(res["policy"], "merged_backflow_pr", f"{head} -> {base}")
            self.assertTrue(res["ignored"])
            self.assertEqual(res["artifact_action"], "none")

    def test_branch_and_tag_deletions_merge_group_and_dispatch(self):
        for branch in ("feature/a", "bugfix/b", "hotfix/c", "release/1.0.0", "develop"):
            res = resolver.classify_event(
                "push",
                {"ref": f"refs/heads/{branch}", "deleted": True, "before": SHA_A, "after": ZERO_SHA},
                {"GITHUB_REF_NAME": branch},
                CONFIG,
            )
            self.assertEqual(res["policy"], "branch_deleted", branch)
            self.assertTrue(res["ignored"])

        tag_del = resolver.classify_event(
            "push",
            {"ref": "refs/tags/v1.2.0", "deleted": True, "before": SHA_A, "after": ZERO_SHA},
            {"GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": "v1.2.0"},
            CONFIG,
        )
        self.assertEqual(tag_del["policy"], "tag_deleted")
        self.assertTrue(tag_del["ignored"])

        for base in ("main", "develop", "release/1.0.0"):
            mq = resolver.classify_event(
                "merge_group",
                {"merge_group": {"base_ref": f"refs/heads/{base}", "head_ref": "queue"}},
                {},
                CONFIG,
            )
            self.assertEqual(mq["policy"], "merge_queue_validation")
            self.assertEqual(mq["artifact_action"], "none")

        with self.assertRaises(resolver.PlanningError):
            resolver.classify_event(
                "merge_group",
                {"merge_group": {"base_ref": "refs/heads/feature/x", "head_ref": "queue"}},
                {},
                CONFIG,
            )

        wd = resolver.classify_event("workflow_dispatch", {}, {"GITHUB_REF_NAME": "develop"}, CONFIG)
        self.assertEqual(wd["policy"], "manual_full_validation")
        self.assertEqual(wd["artifact_action"], "none")

    def test_detector_failure_triggers_full_validation_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            event_file = tmp_path / "event.json"
            output_file = tmp_path / "out.txt"
            summary_file = tmp_path / "sum.md"
            event_file.write_text(
                json.dumps(
                    {
                        "action": "synchronize",
                        "pull_request": {
                            "head": {"ref": "feature/x", "sha": SHA_B},
                            "base": {"ref": "develop", "sha": SHA_A},
                            "merged": False,
                        },
                    }
                ),
                encoding="utf-8",
            )
            env = {
                "IMPACT_CONFIG": str(CONFIG_PATH),
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_EVENT_PATH": str(event_file),
                "GITHUB_OUTPUT": str(output_file),
                "GITHUB_STEP_SUMMARY": str(summary_file),
            }
            err = subprocess.CalledProcessError(128, ["git", "diff"])
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                resolver, "read_changed_paths", side_effect=err
            ):
                code = resolver.main()
            self.assertEqual(code, 0)
            outputs = dict(line.split("=", 1) for line in output_file.read_text().splitlines())
            self.assertEqual(outputs["full_validation"], "true")
            self.assertEqual(outputs["registry_write_allowed"], "false")
            self.assertEqual(outputs["image_services"], '["user","product","order","notification"]')


class ContractAndManifestTests(unittest.TestCase):
    def test_repo_proto_and_event_contracts_pass(self):
        self.assertEqual(proto_sync.check_proto_sync(REPO_ROOT), [])
        self.assertEqual(event_contract.check_event_contract(REPO_ROOT), [])

    def test_proto_sync_detects_drift_and_missing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            left = root / "product_service/proto/product/v1/product.proto"
            right = root / "order_service/proto/product/v1/product.proto"
            left.parent.mkdir(parents=True)
            right.parent.mkdir(parents=True)
            left.write_text("message A { uint64 id = 1; }\n", encoding="utf-8")
            right.write_text("message A { string id = 1; }\n", encoding="utf-8")
            errs = proto_sync.check_proto_sync(root)
            self.assertEqual(len(errs), 3)
            self.assertTrue(errs[0].startswith("DRIFT:"))
            self.assertTrue(errs[1].startswith("MISSING:"))
            self.assertTrue(errs[2].startswith("MISSING:"))

    def test_event_contract_detects_exchange_routing_and_version_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {
                "order_service/internal/events/order_created.go": 'EventType: "order.created"\nSchemaVersion: 2\n',
                "order_service/internal/messaging/rabbitmq/publisher.go": 'DefaultExchange = "wrong.events"\nExchangeType = "direct"\n',
                "notification_service/config/settings.py": "'EXCHANGE_NAME': 'order.events'\n'EXCHANGE_TYPE': 'topic'\n'ROUTING_KEYS': ['order.created', 'order.cancelled']\n",
                "notification_service/notifications/consumers/order_consumer.py": "if event_type == 'order.other':\nif schema_version != 1:\n",
            }
            for rel, content in files.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            errs = event_contract.check_event_contract(root)
            self.assertTrue(any("EXCHANGE MISMATCH" in e for e in errs))
            self.assertTrue(any("EXCHANGE TYPE MISMATCH" in e for e in errs))
            self.assertTrue(any("ROUTING KEY MISMATCH" in e for e in errs))
            self.assertTrue(any("CONSUMER HANDLER MISMATCH" in e for e in errs))
            self.assertTrue(any("SCHEMA VERSION MISMATCH" in e for e in errs))

    def test_sarif_summary_formats_findings_and_empty_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "test.sarif"
            p.write_text(
                json.dumps(
                    {
                        "runs": [
                            {
                                "tool": {
                                    "driver": {
                                        "rules": [
                                            {
                                                "id": "CVE-2026-0001",
                                                "help": {
                                                    "text": "Severity: HIGH\nPackage: stdlib\nFixed Version: 1.26.12\n"
                                                },
                                            }
                                        ]
                                    }
                                },
                                "results": [
                                    {
                                        "ruleId": "CVE-2026-0001",
                                        "level": "error",
                                        "locations": [
                                            {"physicalLocation": {"artifactLocation": {"uri": "server"}}}
                                        ],
                                    }
                                ],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            count, md = sarif_summary.summarize_sarif(p, "Test Scan")
            self.assertEqual(count, 1)
            self.assertIn("CVE-2026-0001", md)
            self.assertIn("1.26.12", md)

    def test_release_manifest_promotion_preserves_exact_digest(self):
        manifest = {
            "schema_version": 1,
            "commit_sha": SHA_A,
            "ref_name": "release/1.2.0",
            "artifact_action": "publish_rc_images",
            "workflow_run_id": "123",
            "images": [
                {
                    "service": "order",
                    "image": "ghcr.io/aaboelala/order-service",
                    "tag": f"rc-1.2.0-{SHA_A[:12]}",
                    "digest": DIGEST_1,
                    "scan_status": "passed",
                }
            ],
        }
        res = manifest_mod.resolve_promotion_targets(
            [manifest],
            ["order"],
            expected_sha=SHA_A,
            allowed_actions={"publish_rc_images"},
            release_version="1.2.0",
            commit_sha=SHA_A,
        )
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["source_image"], f"ghcr.io/aaboelala/order-service@{DIGEST_1}")
        self.assertIn("ghcr.io/aaboelala/order-service:v1.2.0", res[0]["target_images"])
        self.assertIn(f"ghcr.io/aaboelala/order-service:prod-{SHA_A[:12]}", res[0]["target_images"])

    def test_release_manifest_rejects_failed_scan_missing_service_or_sha_mismatch(self):
        bad_scan = {
            "schema_version": 1,
            "commit_sha": SHA_A,
            "artifact_action": "publish_rc_images",
            "images": [
                {
                    "service": "order",
                    "image": "ghcr.io/aaboelala/order-service",
                    "digest": DIGEST_2,
                    "scan_status": "failed",
                }
            ],
        }
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.validate_manifest(bad_scan, expected_sha=SHA_A)

        good_order = copy.deepcopy(bad_scan)
        good_order["images"][0]["scan_status"] = "passed"
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.resolve_promotion_targets([good_order], ["order", "product"], expected_sha=SHA_A)
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.resolve_promotion_targets([good_order], ["order"], expected_sha=SHA_B)
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.resolve_promotion_targets(
                [good_order], ["order"], expected_sha=SHA_A, allowed_actions={"build_and_publish_hotfix"}
            )
        with self.assertRaises(manifest_mod.ManifestError):
            manifest_mod.resolve_promotion_targets([good_order], [], expected_sha=SHA_A)

    def test_select_latest_runs_orders_oldest_first(self):
        runs = [
            {"id": 200, "run_number": 5, "run_attempt": 2, "head_sha": SHA_A, "status": "completed", "conclusion": "success"},
            {"id": 100, "run_number": 5, "run_attempt": 1, "head_sha": SHA_A, "status": "completed", "conclusion": "success"},
            {"id": 300, "run_number": 6, "run_attempt": 1, "head_sha": SHA_B, "status": "completed", "conclusion": "success"},
            {"id": 400, "run_number": 7, "run_attempt": 1, "head_sha": SHA_A, "status": "completed", "conclusion": "failure"},
        ]
        ordered_runs = manifest_mod.select_latest_runs(runs, SHA_A)
        self.assertEqual([r["id"] for r in ordered_runs], [100, 200])

    def _svc_manifest(self, service: str, sha: str, digest: str, scan_status: str = "passed"):
        return {
            "schema_version": 1,
            "commit_sha": sha,
            "ref_name": "release/1.2.0",
            "artifact_action": "publish_rc_images",
            "workflow_run_id": f"run-{sha[:6]}",
            "images": [
                {
                    "service": service,
                    "image": f"ghcr.io/aaboelala/{service}-service",
                    "tag": f"rc-1.2.0-{sha[:12]}",
                    "digest": digest,
                    "scan_status": scan_status,
                }
            ],
        }

    def test_unified_release_snapshot_multi_commit_and_docs_carry_forward(self):
        order = CONFIG["service_order"]
        sha_0 = "0" * 39 + "1"
        sha_a = "a" * 40
        sha_c = "c" * 40
        sha_d = "d" * 40
        sha_merge = "e" * 40
        d = {
            "user": "sha256:" + "a" * 64,
            "product0": "sha256:" + "b" * 64,
            "productA": "sha256:" + "c" * 64,
            "order0": "sha256:" + "d" * 64,
            "orderC": "sha256:" + "e" * 64,
            "notif0": "sha256:" + "f" * 64,
            "notifC": "sha256:" + "1" * 64,
            "snap0": "sha256:" + "2" * 64,
            "snapA": "sha256:" + "3" * 64,
            "snapC": "sha256:" + "4" * 64,
        }

        # 1. Initial release push builds all 4 services
        snap0 = snapshot_mod.assemble_snapshot(
            None,
            "",
            [
                self._svc_manifest("user", sha_0, d["user"]),
                self._svc_manifest("product", sha_0, d["product0"]),
                self._svc_manifest("order", sha_0, d["order0"]),
                self._svc_manifest("notification", sha_0, d["notif0"]),
            ],
            release_version="1.2.0",
            release_commit=sha_0,
            service_order=order,
        )
        self.assertEqual(set(snap0["images"].keys()), set(order))

        # 2. Commit A updates product only; other 3 carry forward unchanged
        snap_a = snapshot_mod.assemble_snapshot(
            snap0,
            d["snap0"],
            [self._svc_manifest("product", sha_a, d["productA"])],
            release_version="1.2.0",
            release_commit=sha_a,
            service_order=order,
        )
        self.assertEqual(snap_a["previous_snapshot_digest"], d["snap0"])
        self.assertEqual(snap_a["images"]["product"]["digest"], d["productA"])
        self.assertEqual(snap_a["images"]["product"]["source_commit"], sha_a)
        self.assertEqual(snap_a["images"]["user"]["digest"], d["user"])
        self.assertEqual(snap_a["images"]["user"]["source_commit"], sha_0)

        # 3. Commit C (after dropped pending B) updates order + notification
        snap_c = snapshot_mod.assemble_snapshot(
            snap_a,
            d["snapA"],
            [
                self._svc_manifest("order", sha_c, d["orderC"]),
                self._svc_manifest("notification", sha_c, d["notifC"]),
            ],
            release_version="1.2.0",
            release_commit=sha_c,
            service_order=order,
        )
        self.assertEqual(snap_c["images"]["product"]["digest"], d["productA"])
        self.assertEqual(snap_c["images"]["order"]["digest"], d["orderC"])
        self.assertEqual(snap_c["images"]["notification"]["digest"], d["notifC"])

        # 4. Commit D is docs-only: carries forward all 4 digests identically
        snap_d = snapshot_mod.assemble_snapshot(
            snap_c,
            d["snapC"],
            [],
            release_version="1.2.0",
            release_commit=sha_d,
            service_order=order,
        )
        self.assertEqual(snap_d["release_commit"], sha_d)
        self.assertEqual(snap_d["images"], snap_c["images"])

        # 5. Promotion binds prod-<merge_sha12> and v1.2.0 to exact tested digests
        promos = snapshot_mod.snapshot_to_promotions(
            snap_d,
            release_version="1.2.0",
            commit_sha=sha_merge,
            service_order=order,
        )
        self.assertEqual([p["service"] for p in promos], order)
        by_svc = {p["service"]: p for p in promos}
        self.assertEqual(by_svc["product"]["source_digest"], d["productA"])
        self.assertEqual(by_svc["order"]["source_digest"], d["orderC"])
        self.assertEqual(by_svc["notification"]["source_digest"], d["notifC"])
        self.assertIn(f":prod-{sha_merge[:12]}", by_svc["order"]["target_images"])
        self.assertIn(":v1.2.0", by_svc["order"]["target_images"])

    def test_release_snapshot_fails_closed_on_incomplete_or_mismatched_data(self):
        order = CONFIG["service_order"]
        sha_0 = "0" * 39 + "1"
        sha_bad = "f" * 40
        digest = "sha256:" + "a" * 64

        # Missing services on initial snapshot
        with self.assertRaises(snapshot_mod.SnapshotError):
            snapshot_mod.assemble_snapshot(
                None,
                "",
                [self._svc_manifest("user", sha_0, digest)],
                release_version="1.2.0",
                release_commit=sha_0,
                service_order=order,
            )

        # Failed Trivy scan
        with self.assertRaises(snapshot_mod.SnapshotError):
            snapshot_mod.assemble_snapshot(
                None,
                "",
                [
                    self._svc_manifest("user", sha_0, digest, scan_status="failed"),
                    self._svc_manifest("product", sha_0, digest),
                    self._svc_manifest("order", sha_0, digest),
                    self._svc_manifest("notification", sha_0, digest),
                ],
                release_version="1.2.0",
                release_commit=sha_0,
                service_order=order,
            )

        valid_snap = snapshot_mod.assemble_snapshot(
            None,
            "",
            [self._svc_manifest(s, sha_0, digest) for s in order],
            release_version="1.2.0",
            release_commit=sha_0,
            service_order=order,
        )
        # Version mismatch
        with self.assertRaises(snapshot_mod.SnapshotError):
            snapshot_mod.validate_snapshot(valid_snap, required_services=order, expected_version="1.2.1")
        # Commit provenance mismatch
        with self.assertRaises(snapshot_mod.SnapshotError):
            snapshot_mod.validate_snapshot(valid_snap, required_services=order, expected_commit=sha_bad)
        # Non-SemVer release version
        with self.assertRaises(snapshot_mod.SnapshotError):
            snapshot_mod.assemble_snapshot(
                valid_snap, digest, [], release_version="v1.2.0", release_commit=sha_0, service_order=order
            )


class WorkflowSecurityAndContractTests(unittest.TestCase):
    def test_all_workflows_parse_pin_shas_and_forbid_pull_request_target(self):
        sha_pin = re.compile(r"^[^@]+@[0-9a-f]{40}$")
        wf_files = sorted(WORKFLOWS_DIR.glob("*.yml"))
        self.assertEqual(len(wf_files), 8)

        for path in wf_files:
            raw = path.read_text(encoding="utf-8")
            doc = yaml.safe_load(raw)
            on_block = doc.get("on", doc.get(True))
            self.assertNotIn("pull_request_target", on_block, path.name)
            is_reusable = "workflow_call" in on_block
            declared_inputs = (
                set((on_block.get("workflow_call") or {}).get("inputs", {}).keys())
                if is_reusable
                else set()
            )
            declared_secrets = (
                set((on_block.get("workflow_call") or {}).get("secrets", {}).keys())
                if is_reusable
                else set()
            )

            # Workflow-level env must never expose secrets globally
            for env_key, env_val in (doc.get("env") or {}).items():
                self.assertNotIn("secrets.", str(env_val), f"{path.name}: workflow env.{env_key}")

            for job_id, job in doc.get("jobs", {}).items():
                job_if = str(job.get("if", ""))
                for bad_ctx in ("secrets.", "steps.", "env."):
                    self.assertNotIn(
                        bad_ctx, job_if, f"{path.name}:{job_id} uses {bad_ctx} in job if:"
                    )
                if is_reusable:
                    job_blob = str({k: v for k, v in job.items() if k != "steps"})
                    for inp in re.findall(r"inputs\.([a-zA-Z0-9_-]+)", job_blob):
                        self.assertIn(inp, declared_inputs, f"{path.name}:{job_id}: unknown inputs.{inp}")
                if "uses" in job and not job["uses"].startswith("./"):
                    self.assertRegex(job["uses"], sha_pin, f"{path.name}:{job_id}")
                for step in job.get("steps", []):
                    step_if = str(step.get("if", ""))
                    self.assertNotIn(
                        "secrets.",
                        step_if,
                        f"{path.name}:{job_id}:{step.get('name', 'unnamed')} uses secrets in step if:",
                    )
                    if is_reusable:
                        step_blob = str(step)
                        for inp in re.findall(r"inputs\.([a-zA-Z0-9_-]+)", step_blob):
                            self.assertIn(
                                inp,
                                declared_inputs,
                                f"{path.name}:{job_id}:{step.get('name', 'unnamed')}: unknown inputs.{inp}",
                            )
                        for sec in re.findall(r"secrets\.([a-zA-Z0-9_-]+)", step_blob):
                            if sec != "GITHUB_TOKEN":
                                self.assertIn(
                                    sec,
                                    declared_secrets,
                                    f"{path.name}:{job_id}:{step.get('name', 'unnamed')}: undeclared secrets.{sec}",
                                )
                    if "uses" in step and not step["uses"].startswith("./"):
                        self.assertRegex(step["uses"], sha_pin, f"{path.name}:{job_id}")

    def test_orchestrator_permissions_triggers_and_required_gate(self):
        orch = yaml.safe_load((WORKFLOWS_DIR / "orchestrator.yml").read_text(encoding="utf-8"))
        on_block = orch.get("on", orch.get(True))
        self.assertEqual(orch["permissions"], {"contents": "read", "pull-requests": "read"})
        self.assertNotIn("main", on_block["push"]["branches"])
        self.assertIn("edited", on_block["pull_request"]["types"])
        self.assertIn("v[0-9]*.[0-9]*.[0-9]*", on_block["push"]["tags"])
        self.assertNotIn("v[0-9]+.[0-9]+.[0-9]+", on_block["push"]["tags"])
        self.assertNotIn("paths", on_block["pull_request"])

        # Independent self-test job must NOT depend on `plan` and MUST gate `required`
        self_test = orch["jobs"]["orchestrator-self-test"]
        self.assertNotIn("needs", self_test)
        self.assertEqual(self_test["permissions"], {"contents": "read"})
        self.assertIn("unittest discover -s tests/ci", str(self_test["steps"]))
        self.assertIn("orchestrator-self-test", orch["jobs"]["required"]["needs"])
        self.assertIn("SELF_TEST_RESULT", str(orch["jobs"]["required"]["steps"]))

        self.assertEqual(orch["jobs"]["required"]["name"], "monorepo-ci / required")
        self.assertIn("always()", orch["jobs"]["required"]["if"])
        for readonly_job in ("go-ci", "python-ci", "contract-tests", "integration-tests", "pr-image-security"):
            self.assertEqual(orch["jobs"][readonly_job]["permissions"], {"contents": "read"}, readonly_job)

        # Verify Python unit test workflow supplies non-empty dummy JWT env
        py_wf = yaml.safe_load((WORKFLOWS_DIR / "python-service-ci.yml").read_text(encoding="utf-8"))
        py_verify_step = next(s for s in py_wf["jobs"]["verify"]["steps"] if s.get("id") == "py_verify")
        self.assertTrue(py_verify_step.get("env", {}).get("JWT_SECRET_KEY"))
        self.assertEqual(py_verify_step.get("env", {}).get("JWT_ALGORITHM"), "HS256")

        # Verify publish and promote jobs have independent trusted event guards
        pub_if = orch["jobs"]["build-publish"]["if"]
        self.assertIn("refs/heads/develop", pub_if)
        self.assertIn("refs/heads/release/", pub_if)
        self.assertIn("merged == true", pub_if)
        self.assertIn("hotfix/", pub_if)

        promo_if = orch["jobs"]["promote-release"]["if"]
        self.assertIn("merged == true", promo_if)
        self.assertIn("release/", promo_if)
        self.assertIn("ref_type == 'tag'", promo_if)

        # Verify atomic snapshot assembly job & least-privilege promote resolver
        asm = orch["jobs"]["assemble-release-snapshot"]
        self.assertEqual(asm["needs"], ["plan", "required", "build-publish"])
        self.assertIn("needs.build-publish.result == 'success'", asm["if"])
        self.assertIn("needs.required.result == 'success'", asm["if"])
        self.assertEqual(asm["permissions"], {"contents": "read", "packages": "write", "actions": "read"})

        promo_wf = yaml.safe_load((WORKFLOWS_DIR / "promote-release.yml").read_text(encoding="utf-8"))
        self.assertEqual(promo_wf["jobs"]["resolve"]["permissions"], {"contents": "read", "packages": "read"})
        promo_pull_script = promo_wf["jobs"]["resolve"]["steps"][2]["run"]
        self.assertNotIn("rc-${RELEASE_VERSION}-latest", promo_pull_script)
        self.assertIn("rc-${RELEASE_VERSION}-${src_short}", promo_pull_script)
        self.assertIn("prod-${src_short}", promo_pull_script)

    def test_reusable_workflow_callers_and_outputs_stay_in_sync(self):
        orch = yaml.safe_load((WORKFLOWS_DIR / "orchestrator.yml").read_text(encoding="utf-8"))
        for job_id, job in orch["jobs"].items():
            uses = str(job.get("uses", ""))
            if not uses.startswith("./"):
                continue
            target_path = REPO_ROOT / uses.removeprefix("./")
            self.assertTrue(target_path.is_file(), f"Missing reusable workflow: {target_path}")
            target = yaml.safe_load(target_path.read_text(encoding="utf-8"))
            wc = target.get("on", target.get(True))["workflow_call"]
            declared_inputs = wc.get("inputs") or {}
            passed_inputs = job.get("with") or {}
            self.assertEqual(set(passed_inputs) - set(declared_inputs), set(), f"{job_id} unknown inputs")
            missing_req = {k for k, v in declared_inputs.items() if v.get("required") and k not in passed_inputs}
            self.assertEqual(missing_req, set(), f"{job_id} missing required inputs")

        orch_outputs = set(orch["jobs"]["plan"]["outputs"].keys())
        plan = {
            **resolver.classify_event("workflow_dispatch", {}, {}, CONFIG),
            **resolver.resolve_paths([], CONFIG),
            "branch_valid": True,
            "registry_write_allowed": False,
            "changed_files_count": 0,
        }
        with tempfile.NamedTemporaryFile(mode="r+", delete=False) as tf:
            out_path = tf.name
        try:
            resolver.write_outputs(plan, out_path)
            script_outputs = {line.split("=", 1)[0] for line in Path(out_path).read_text().splitlines()}
        finally:
            os.unlink(out_path)
        self.assertEqual(orch_outputs - script_outputs, set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
