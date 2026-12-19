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

    def test_docs_and_starter_ignored_and_unknown_falls_back(self):
        for p in ("README.md", "docs/cicd-architecture.md", "monorepo-orchestrator-starter/README.md"):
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
        ):
            with self.assertRaises(resolver.PlanningError, msg=f"{head} -> {base}"):
                self.pr(head, base)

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
        self.assertIn("v[0-9]+.[0-9]+.[0-9]+", on_block["push"]["tags"])
        self.assertNotIn("paths", on_block["pull_request"])
        self.assertEqual(orch["jobs"]["required"]["name"], "monorepo-ci / required")
        self.assertIn("always()", orch["jobs"]["required"]["if"])
        for readonly_job in ("go-ci", "python-ci", "contract-tests", "integration-tests", "pr-image-security"):
            self.assertEqual(orch["jobs"][readonly_job]["permissions"], {"contents": "read"}, readonly_job)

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
