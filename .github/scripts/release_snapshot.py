#!/usr/bin/env python3
"""Assemble, validate, and resolve unified immutable Release Snapshots.

A Release Snapshot binds a single SemVer release version and exact release commit SHA
to the complete set of verified, Trivy-passed image digests for every service in the
monorepo. Promotion consumes this snapshot as its sole source of truth and never
rebuilds images or walks Git history.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
RELEASE_SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")

_MANIFEST_MOD_PATH = Path(__file__).with_name("resolve-release-manifest.py")
_MANIFEST_SPEC = importlib.util.spec_from_file_location("resolve_release_manifest", _MANIFEST_MOD_PATH)
_manifest_mod = importlib.util.module_from_spec(_MANIFEST_SPEC)
assert _MANIFEST_SPEC and _MANIFEST_SPEC.loader
_MANIFEST_SPEC.loader.exec_module(_manifest_mod)


class SnapshotError(RuntimeError):
    """Raised when a release snapshot is missing, incomplete, or fails provenance checks."""


def validate_snapshot(
    snapshot: Any,
    *,
    required_services: list[str],
    expected_version: str | None = None,
    expected_commit: str | None = None,
) -> dict[str, Any]:
    if not isinstance(snapshot, dict):
        raise SnapshotError("Release snapshot must be a JSON object.")
    if snapshot.get("schema_version") != 1:
        raise SnapshotError(f"Unsupported snapshot schema_version: {snapshot.get('schema_version')!r}.")

    version = snapshot.get("release_version", "")
    if not isinstance(version, str) or not RELEASE_SEMVER_RE.match(version):
        raise SnapshotError(f"Invalid snapshot release_version: {version!r}. Expected MAJOR.MINOR.PATCH.")
    if expected_version and version != expected_version:
        raise SnapshotError(
            f"Snapshot version mismatch: expected '{expected_version}', got '{version}'."
        )

    release_commit = snapshot.get("release_commit", "")
    if not isinstance(release_commit, str) or not SHA_RE.match(release_commit):
        raise SnapshotError(f"Invalid snapshot release_commit: {release_commit!r}.")
    if expected_commit and release_commit != expected_commit:
        raise SnapshotError(
            f"Snapshot commit provenance mismatch: expected '{expected_commit}', got '{release_commit}'."
        )

    prev_digest = snapshot.get("previous_snapshot_digest", "")
    if prev_digest and (not isinstance(prev_digest, str) or not DIGEST_RE.match(prev_digest)):
        raise SnapshotError(f"Invalid previous_snapshot_digest: {prev_digest!r}.")

    images = snapshot.get("images")
    if not isinstance(images, dict) or not images:
        raise SnapshotError("Snapshot 'images' must be a non-empty object keyed by service ID.")

    for svc, entry in images.items():
        if not isinstance(entry, dict):
            raise SnapshotError(f"Snapshot entry for '{svc}' must be an object.")
        image = entry.get("image", "")
        digest = entry.get("digest", "")
        source_commit = entry.get("source_commit", "")
        scan_status = entry.get("scan_status", "")
        if not isinstance(image, str) or not image or image != image.lower():
            raise SnapshotError(f"Invalid lowercase image for '{svc}': {image!r}.")
        if not isinstance(digest, str) or not DIGEST_RE.match(digest):
            raise SnapshotError(f"Invalid immutable digest for '{svc}': {digest!r}.")
        if not isinstance(source_commit, str) or not SHA_RE.match(source_commit):
            raise SnapshotError(f"Invalid source_commit for '{svc}': {source_commit!r}.")
        if scan_status != "passed":
            raise SnapshotError(
                f"Refusing snapshot entry for '{svc}': scan_status is '{scan_status}', expected 'passed'."
            )

    if not required_services:
        raise SnapshotError("required_services must not be empty.")
    missing = [svc for svc in required_services if svc not in images]
    if missing:
        raise SnapshotError(
            f"Incomplete release snapshot for '{version}': missing service(s) {', '.join(missing)}."
        )

    return snapshot


def assemble_snapshot(
    previous_snapshot: dict[str, Any] | None,
    previous_snapshot_digest: str,
    new_manifests: list[dict[str, Any]],
    *,
    release_version: str,
    release_commit: str,
    service_order: list[str],
) -> dict[str, Any]:
    if not RELEASE_SEMVER_RE.match(release_version):
        raise SnapshotError(
            f"Invalid release_version '{release_version}'. Expected MAJOR.MINOR.PATCH without 'v' prefix."
        )
    if not SHA_RE.match(release_commit):
        raise SnapshotError(f"Invalid release_commit '{release_commit}'. Expected 40-char hex SHA.")
    if not service_order:
        raise SnapshotError("service_order must not be empty.")
    if previous_snapshot_digest and not DIGEST_RE.match(previous_snapshot_digest):
        raise SnapshotError(f"Invalid previous_snapshot_digest '{previous_snapshot_digest}'.")

    merged_images: dict[str, dict[str, Any]] = {}
    if previous_snapshot is not None:
        validated_prev = validate_snapshot(
            previous_snapshot,
            required_services=service_order,
            expected_version=release_version,
        )
        for svc, entry in validated_prev["images"].items():
            if svc in service_order:
                merged_images[svc] = dict(entry)

    allowed_services = set(service_order)
    for raw in new_manifests:
        try:
            validated = _manifest_mod.validate_manifest(
                raw,
                expected_sha=release_commit,
                allowed_actions={"publish_rc_images"},
            )
        except _manifest_mod.ManifestError as exc:
            raise SnapshotError(str(exc)) from exc
        for entry in validated["images"]:
            svc = entry["service"]
            if svc not in allowed_services:
                raise SnapshotError(f"Manifest contains unknown service '{svc}'.")
            merged_images[svc] = {
                "image": entry["image"],
                "tag": entry.get("tag", ""),
                "digest": entry["digest"],
                "source_commit": validated["commit_sha"],
                "scan_status": entry["scan_status"],
                "build_run_id": str(validated.get("workflow_run_id", "")),
            }

    snapshot = {
        "schema_version": 1,
        "release_version": release_version,
        "release_commit": release_commit,
        "previous_snapshot_digest": previous_snapshot_digest,
        "images": {svc: merged_images[svc] for svc in service_order if svc in merged_images},
    }
    return validate_snapshot(
        snapshot,
        required_services=service_order,
        expected_version=release_version,
        expected_commit=release_commit,
    )


def snapshot_to_promotions(
    snapshot: dict[str, Any],
    *,
    release_version: str,
    commit_sha: str,
    service_order: list[str],
    include_prod_sha_tag: bool = True,
) -> list[dict[str, Any]]:
    validate_snapshot(snapshot, required_services=service_order, expected_version=release_version)
    short_sha = commit_sha[:12] if commit_sha else ""
    promotions: list[dict[str, Any]] = []
    for svc in service_order:
        entry = snapshot["images"][svc]
        image = entry["image"]
        tags = [f"{image}:v{release_version}", f"{image}:{release_version}"]
        if include_prod_sha_tag and short_sha:
            tags.append(f"{image}:prod-{short_sha}")
        promotions.append(
            {
                "service": svc,
                "source_image": f"{image}@{entry['digest']}",
                "source_digest": entry["digest"],
                "source_commit": entry["source_commit"],
                "target_images": "\n".join(dict.fromkeys(tags)),
            }
        )
    return promotions


def _load_service_order(config_path: Path) -> list[str]:
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    order = cfg.get("service_order")
    if not isinstance(order, list) or not order:
        raise SnapshotError(f"Invalid or empty service_order in '{config_path}'.")
    return order


def _write_github_output(values: dict[str, str]) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_base = sub.add_parser("diff-base", help="Extract and validate release_commit from a previous snapshot.")
    p_base.add_argument("--snapshot", type=Path, required=True)
    p_base.add_argument("--config", type=Path, default=Path(".github/config/dependency-graph.json"))
    p_base.add_argument("--release-version", required=True)

    p_asm = sub.add_parser("assemble", help="Merge per-service RC manifests onto a previous snapshot.")
    p_asm.add_argument("--config", type=Path, default=Path(".github/config/dependency-graph.json"))
    p_asm.add_argument("--previous-snapshot", type=Path)
    p_asm.add_argument("--previous-digest", default="")
    p_asm.add_argument("--manifest-dir", type=Path)
    p_asm.add_argument("--release-version", required=True)
    p_asm.add_argument("--release-commit", required=True)
    p_asm.add_argument("--output", type=Path, required=True)

    p_val = sub.add_parser("validate", help="Validate a snapshot and emit promotion matrix items.")
    p_val.add_argument("--snapshot", type=Path, required=True)
    p_val.add_argument("--config", type=Path, default=Path(".github/config/dependency-graph.json"))
    p_val.add_argument("--release-version", required=True)
    p_val.add_argument("--expected-commit", default="")
    p_val.add_argument("--target-commit-sha", default="")
    p_val.add_argument("--skip-prod-sha-tag", action="store_true")

    args = parser.parse_args(argv)

    try:
        service_order = _load_service_order(args.config)

        if args.command == "diff-base":
            snap = json.loads(args.snapshot.read_text(encoding="utf-8"))
            validate_snapshot(snap, required_services=service_order, expected_version=args.release_version)
            _write_github_output({"base_sha": snap["release_commit"]})
            print(snap["release_commit"])
            return 0

        if args.command == "assemble":
            prev_snap = None
            if args.previous_snapshot and args.previous_snapshot.is_file():
                prev_snap = json.loads(args.previous_snapshot.read_text(encoding="utf-8"))
            new_manifests: list[dict[str, Any]] = []
            if args.manifest_dir and args.manifest_dir.is_dir():
                for path in sorted(args.manifest_dir.rglob("*.json")):
                    new_manifests.append(json.loads(path.read_text(encoding="utf-8")))
            snapshot = assemble_snapshot(
                prev_snap,
                args.previous_digest,
                new_manifests,
                release_version=args.release_version,
                release_commit=args.release_commit,
                service_order=service_order,
            )
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(snapshot, indent=2))
            return 0

        if args.command == "validate":
            snap = json.loads(args.snapshot.read_text(encoding="utf-8"))
            validate_snapshot(
                snap,
                required_services=service_order,
                expected_version=args.release_version,
                expected_commit=args.expected_commit or None,
            )
            promotions = snapshot_to_promotions(
                snap,
                release_version=args.release_version,
                commit_sha=args.target_commit_sha or snap["release_commit"],
                service_order=service_order,
                include_prod_sha_tag=not args.skip_prod_sha_tag,
            )
            _write_github_output(
                {
                    "promotions": json.dumps(promotions, separators=(",", ":")),
                    "release_commit": snap["release_commit"],
                }
            )
            print(json.dumps(promotions, indent=2))
            return 0

        raise SnapshotError(f"Unsupported command: {args.command}")
    except (SnapshotError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"::error::Release snapshot error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
