#!/usr/bin/env python3
"""Verify Order <-> Notification RabbitMQ event contract parity statically.

Checks that Go event envelope/publisher constants match Python Notification
consumer settings without needing a running broker.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path


def check_event_contract(root: Path) -> list[str]:
    errors: list[str] = []

    events_go = root / "order_service/internal/events/order_created.go"
    publisher_go = root / "order_service/internal/messaging/rabbitmq/publisher.go"
    settings_py = root / "notification_service/config/settings.py"
    consumer_py = root / "notification_service/notifications/consumers/order_consumer.py"

    for path in (events_go, publisher_go, settings_py, consumer_py):
        if not path.is_file():
            errors.append(f"MISSING: {path.relative_to(root)}")
    if errors:
        return errors

    events_src = events_go.read_text(encoding="utf-8")
    pub_src = publisher_go.read_text(encoding="utf-8")
    settings_src = settings_py.read_text(encoding="utf-8")
    consumer_src = consumer_py.read_text(encoding="utf-8")

    go_exchange = re.search(r'DefaultExchange\s*=\s*"([^"]+)"', pub_src)
    go_ex_type = re.search(r'ExchangeType\s*=\s*"([^"]+)"', pub_src)
    py_exchange = re.search(r"'EXCHANGE_NAME'\s*:\s*'([^']+)'", settings_src)
    py_ex_type = re.search(r"'EXCHANGE_TYPE'\s*:\s*'([^']+)'", settings_src)

    if not go_exchange or not py_exchange or go_exchange.group(1) != py_exchange.group(1):
        errors.append(
            f"EXCHANGE MISMATCH: Go={go_exchange.group(1) if go_exchange else None} vs Python={py_exchange.group(1) if py_exchange else None}"
        )
    if not go_ex_type or not py_ex_type or go_ex_type.group(1) != py_ex_type.group(1):
        errors.append(
            f"EXCHANGE TYPE MISMATCH: Go={go_ex_type.group(1) if go_ex_type else None} vs Python={py_ex_type.group(1) if py_ex_type else None}"
        )

    go_event_types = set(re.findall(r'EventType:\s*"([^"]+)"', events_src))
    py_routing_block = re.search(r"'ROUTING_KEYS'\s*:\s*\[([^\]]+)\]", settings_src)
    py_routing_keys = set(re.findall(r"'([^']+)'", py_routing_block.group(1))) if py_routing_block else set()
    py_handled_events = set(re.findall(r"event_type\s*==\s*'([^']+)'", consumer_src))

    if not go_event_types:
        errors.append("MISSING: no EventType definitions found in order_created.go")
    if go_event_types != py_routing_keys:
        errors.append(
            f"ROUTING KEY MISMATCH: Go={sorted(go_event_types)} vs Python settings={sorted(py_routing_keys)}"
        )
    if go_event_types != py_handled_events:
        errors.append(
            f"CONSUMER HANDLER MISMATCH: Go={sorted(go_event_types)} vs Python consumer={sorted(py_handled_events)}"
        )

    go_versions = set(re.findall(r"SchemaVersion:\s*(\d+)", events_src))
    py_versions = set(re.findall(r"schema_version\s*!=\s*(\d+)", consumer_src))
    if not go_versions or go_versions != py_versions:
        errors.append(
            f"SCHEMA VERSION MISMATCH: Go={sorted(go_versions)} vs Python consumer={sorted(py_versions)}"
        )

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    args = parser.parse_args(argv)
    errors = check_event_contract(args.root.resolve())
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    print("OK: Order <-> Notification RabbitMQ event contract is in sync.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
