#!/usr/bin/env python3
"""Verify duplicated Product gRPC proto and generated stubs stay byte-identical.

Uses only the Python standard library so it can run locally or in the
`product-order-grpc` contract check job without installing protoc or extras.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import sys
from pathlib import Path

PROTO_PAIRS: tuple[tuple[str, str], ...] = (
    (
        "product_service/proto/product/v1/product.proto",
        "order_service/proto/product/v1/product.proto",
    ),
    (
        "product_service/proto/product/v1/product.pb.go",
        "order_service/proto/product/v1/product.pb.go",
    ),
    (
        "product_service/proto/product/v1/product_grpc.pb.go",
        "order_service/proto/product/v1/product_grpc.pb.go",
    ),
)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_proto_sync(
    root: Path,
    pairs: tuple[tuple[str, str], ...] = PROTO_PAIRS,
    *,
    max_diff_lines: int = 40,
) -> list[str]:
    """Return human-readable mismatch errors. Empty list means all pairs match."""
    errors: list[str] = []

    for left_rel, right_rel in pairs:
        left_path = root / left_rel
        right_path = root / right_rel

        if not left_path.is_file():
            errors.append(f"MISSING: {left_rel}")
            continue
        if not right_path.is_file():
            errors.append(f"MISSING: {right_rel}")
            continue

        left_hash = sha256_file(left_path)
        right_hash = sha256_file(right_path)
        if left_hash != right_hash:
            left_lines = left_path.read_text(encoding="utf-8", errors="replace").splitlines(True)
            right_lines = right_path.read_text(encoding="utf-8", errors="replace").splitlines(True)
            diff_lines = list(
                difflib.unified_diff(left_lines, right_lines, fromfile=left_rel, tofile=right_rel)
            )
            preview = "".join(diff_lines[:max_diff_lines]).rstrip()
            if len(diff_lines) > max_diff_lines:
                preview += f"\n... ({len(diff_lines) - max_diff_lines} more diff line(s))"
            errors.append(
                f"DRIFT: {left_rel} ({left_hash[:12]}) != {right_rel} ({right_hash[:12]})\n{preview}"
            )

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("."),
        help="Repository root directory (defaults to current working directory).",
    )
    args = parser.parse_args(argv)

    errors = check_proto_sync(args.root.resolve())
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1

    print(f"OK: {len(PROTO_PAIRS)} Product gRPC proto/stub pairs are byte-identical.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
