#!/usr/bin/env python3
"""Validate and resolve immutable image digests from build-publish manifests.

Fail-closed helper used by `.github/workflows/promote-release.yml` so Release
and SemVer tag promotions NEVER rebuild and NEVER trust mutable tags.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class ManifestError(RuntimeError):
    """Raised when a manifest is missing, malformed, or fails provenance checks."""


def validate_manifest(
    manifest: Any,
    *,
    expected_sha: str | None = None,
    allowed_actions: set[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ManifestError("Manifest must be a JSON object.")
    if manifest.get("schema_version") != 1:
        raise ManifestError(f"Unsupported manifest schema_version: {manifest.get('schema_version')!r}.")

    commit_sha = manifest.get("commit_sha", "")
    if not isinstance(commit_sha, str) or not SHA_RE.match(commit_sha):
        raise ManifestError(f"Invalid manifest commit_sha: {commit_sha!r}.")
    if expected_sha and commit_sha != expected_sha:
        raise ManifestError(
            f"Manifest provenance mismatch: expected commit_sha '{expected_sha}', got '{commit_sha}'."
        )

    action = manifest.get("artifact_action", "")
    if allowed_actions and action not in allowed_actions:
        raise ManifestError(
            f"Manifest artifact_action '{action}' is not allowed for promotion (allowed: {sorted(allowed_actions)})."
        )

    images = manifest.get("images")
    if not isinstance(images, list) or not images:
        raise ManifestError("Manifest 'images' must be a non-empty list.")

    seen: set[str] = set()
    for entry in images:
        if not isinstance(entry, dict):
            raise ManifestError("Each manifest image entry must be an object.")
        service = entry.get("service", "")
        image = entry.get("image", "")
        digest = entry.get("digest", "")
        scan_status = entry.get("scan_status", "")
        if not service or service in seen:
            raise ManifestError(f"Invalid or duplicate service in manifest: {service!r}.")
        seen.add(service)
        if not isinstance(image, str) or not image or image != image.lower():
            raise ManifestError(f"Invalid lowercase image name for '{service}': {image!r}.")
        if not isinstance(digest, str) or not DIGEST_RE.match(digest):
            raise ManifestError(f"Invalid immutable digest for '{service}': {digest!r}.")
        if scan_status != "passed":
            raise ManifestError(
                f"Refusing to promote '{service}': scan_status is '{scan_status}', expected 'passed'."
            )

    return manifest


def load_manifests_from_dir(directory: Path) -> list[dict[str, Any]]:
    manifests: list[dict[str, Any]] = []
    for path in sorted(directory.rglob("*.json")):
        manifests.append(json.loads(path.read_text(encoding="utf-8")))
    return manifests


def resolve_promotion_targets(
    manifests: list[dict[str, Any]],
    required_services: list[str],
    *,
    expected_sha: str | None = None,
    allowed_actions: set[str] | None = None,
    release_version: str = "",
    commit_sha: str = "",
) -> list[dict[str, Any]]:
    """Build exact immutable promotion items (fail closed if any service is missing)."""
    by_service: dict[str, dict[str, Any]] = {}
    for raw in manifests:
        validated = validate_manifest(raw, expected_sha=expected_sha, allowed_actions=allowed_actions)
        for entry in validated["images"]:
            by_service[entry["service"]] = {**entry, "source_commit": validated["commit_sha"]}

    if not required_services:
        raise ManifestError(
            "required_services must not be empty; refusing implicit promotion of discovered manifests."
        )

    missing = [svc for svc in required_services if svc not in by_service]
    if missing:
        raise ManifestError(
            f"Missing verified immutable digest(s) for service(s): {', '.join(missing)}."
        )

    short_sha = (commit_sha or expected_sha or "")[:12]
    results: list[dict[str, Any]] = []
    for svc in required_services:
        entry = by_service[svc]
        image = entry["image"]
        tags: list[str] = []
        if release_version:
            tags.append(f"{image}:v{release_version}")
            tags.append(f"{image}:{release_version}")
        if short_sha:
            tags.append(f"{image}:prod-{short_sha}")
        if not tags:
            raise ManifestError(f"Could not derive target tags for service '{svc}'.")
        results.append(
            {
                "service": svc,
                "source_image": f"{image}@{entry['digest']}",
                "source_digest": entry["digest"],
                "source_commit": entry["source_commit"],
                "target_images": "\n".join(dict.fromkeys(tags)),
            }
        )
    return results


def select_latest_runs(runs: list[dict[str, Any]], head_sha: str) -> list[dict[str, Any]]:
    """Filter successful runs for head_sha and return them oldest-first so newest overwrites oldest."""
    matching = [
        run for run in runs if run.get("head_sha") == head_sha and run.get("status") == "completed" and run.get("conclusion") == "success"
    ]
    return sorted(matching, key=lambda r: (int(r.get("run_number", 0)), int(r.get("run_attempt", 0)), int(r.get("id", 0))))


def fetch_artifacts_from_github(
    repo: str, head_sha: str, token: str, artifact_prefix: str
) -> list[dict[str, Any]]:
    """Download manifest artifacts from successful workflow runs for head_sha (oldest -> newest)."""
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    def api_get(url: str) -> bytes:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read()

    all_runs: list[dict[str, Any]] = []
    for page in range(1, 6):
        runs_url = f"https://api.github.com/repos/{repo}/actions/runs?head_sha={head_sha}&status=success&per_page=100&page={page}"
        runs_data = json.loads(api_get(runs_url).decode("utf-8"))
        batch = runs_data.get("workflow_runs", [])
        if not batch:
            break
        all_runs.extend(batch)
        if len(batch) < 100:
            break

    manifests: list[dict[str, Any]] = []
    for run in select_latest_runs(all_runs, head_sha):
        artifacts_data = json.loads(api_get(run["artifacts_url"]).decode("utf-8"))
        for art in artifacts_data.get("artifacts", []):
            name = art.get("name", "")
            if art.get("expired") or not name.startswith(artifact_prefix):
                continue
            zip_bytes = api_get(art["archive_download_url"])
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                for member in zf.namelist():
                    if member.endswith(".json"):
                        manifests.append(json.loads(zf.read(member).decode("utf-8")))

    return manifests


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest-dir", type=Path, help="Local directory containing manifest JSON files.")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--head-sha", default="")
    parser.add_argument("--artifact-prefix", default="image-manifest-")
    parser.add_argument("--required-services-json", default="[]")
    parser.add_argument("--allowed-actions", default="publish_rc_images,build_and_publish_hotfix")
    parser.add_argument("--release-version", default="")
    parser.add_argument("--output-file", type=Path)
    args = parser.parse_args(argv)

    try:
        required_services = json.loads(args.required_services_json)
        allowed_actions = {item.strip() for item in args.allowed_actions.split(",") if item.strip()}

        if args.manifest_dir:
            manifests = load_manifests_from_dir(args.manifest_dir)
        else:
            token = os.environ.get("GITHUB_TOKEN", "")
            if not token or not args.repo or not args.head_sha:
                raise ManifestError(
                    "GITHUB_TOKEN, --repo, and --head-sha are required when --manifest-dir is not provided."
                )
            manifests = fetch_artifacts_from_github(args.repo, args.head_sha, token, args.artifact_prefix)

        if not manifests:
            raise ManifestError(
                f"No image manifest artifacts found for commit '{args.head_sha or 'local'}'."
            )

        promotions = resolve_promotion_targets(
            manifests,
            required_services,
            expected_sha=args.head_sha or None,
            allowed_actions=allowed_actions,
            release_version=args.release_version,
            commit_sha=args.head_sha,
        )

        if args.output_file:
            args.output_file.parent.mkdir(parents=True, exist_ok=True)
            args.output_file.write_text(json.dumps(promotions, indent=2), encoding="utf-8")

        github_output = os.environ.get("GITHUB_OUTPUT")
        if github_output:
            with open(github_output, "a", encoding="utf-8") as handle:
                handle.write(f"promotions={json.dumps(promotions, separators=(',', ':'))}\n")

        print(json.dumps(promotions, indent=2))
        return 0
    except (ManifestError, OSError, ValueError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
        print(f"::error::Release manifest resolution failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
