#!/usr/bin/env python3
"""Print a concise table of Trivy SARIF findings to stdout and GITHUB_STEP_SUMMARY."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _extract_field(help_text: str, prefix: str) -> str:
    for line in help_text.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return ""


def summarize_sarif(sarif_path: Path, title: str) -> tuple[int, str]:
    if not sarif_path.is_file():
        return 0, f"### {title}\n\n_No SARIF report found at `{sarif_path}`._\n"

    data = json.loads(sarif_path.read_text(encoding="utf-8"))
    rows: list[tuple[str, str, str, str, str]] = []
    for run in data.get("runs", []):
        rules = {r["id"]: r for r in run.get("tool", {}).get("driver", {}).get("rules", [])}
        for res in run.get("results", []):
            rid = res.get("ruleId", "UNKNOWN")
            rule = rules.get(rid, {})
            help_text = rule.get("help", {}).get("text", "")
            severity = _extract_field(help_text, "Severity:") or res.get("level", "")
            package = _extract_field(help_text, "Package:")
            fixed = _extract_field(help_text, "Fixed Version:") or "none"
            locs = [
                loc.get("physicalLocation", {}).get("artifactLocation", {}).get("uri", "")
                for loc in res.get("locations", [])
            ]
            target = ", ".join(filter(None, locs)) or "-"
            rows.append((rid, severity, package or "-", fixed, target))

    if not rows:
        return 0, f"### {title}\n\nPASS: 0 findings.\n"

    lines = [
        f"### {title} ({len(rows)} finding(s))",
        "",
        "| ID | Severity | Package | Fixed Version | Target |",
        "|---|---|---|---|---|",
    ]
    for rid, sev, pkg, fixed, target in rows:
        lines.append(f"| `{rid}` | `{sev}` | `{pkg}` | `{fixed}` | `{target}` |")
    return len(rows), "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sarif_path", type=Path)
    parser.add_argument("--title", default="Trivy Scan Results")
    args = parser.parse_args(argv)

    count, markdown = summarize_sarif(args.sarif_path, args.title)
    print(markdown)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(markdown + "\n")
    # Never alter exit code; Trivy step itself enforces fail/pass.
    return 0 if count >= 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
