#!/usr/bin/env python3
"""Reusable Python helpers for mesh-onboarded projects.

The mesh distributes this module to every node and injects it into PYTHONPATH for
project commands it runs. Project code should keep domain-specific read/write
logic in its own adapter, and use this module for stable packet IDs, bundle
packets, packet parsing, and simple local DB helper patterns.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterable


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stable_hash(value: Any, *, length: int = 24) -> str:
    return hashlib.sha256(stable_json(value).encode()).hexdigest()[:length]


def operation_packet(
    *,
    packet_id: str,
    kind: str,
    payload: dict[str, Any],
    schema: str | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    return {
        "id": packet_id,
        "kind": kind,
        "schema": schema or kind,
        "created_at": created_at or utc_now(),
        "payload": payload,
    }


def bundle_packet(
    *,
    packet_id_prefix: str,
    kind: str,
    schema: str,
    operations: list[dict[str, Any]],
    checkpoint: str = "",
    owner: str = "",
    apply_adapter: str = "",
    apply_command: str = "apply",
    apply_mode: str = "transactional-best-effort",
    payload_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one stable mesh packet containing many project operations.

    The bundle ID intentionally hashes operation IDs, not operation timestamps.
    That makes repeated query runs idempotent when the underlying state is the
    same, so mesh can skip already-applied bundles.
    """
    material = {
        "checkpoint": checkpoint,
        "owner": owner,
        "operation_ids": [op.get("id") for op in operations],
        "operation_count": len(operations),
    }
    payload = {
        "checkpoint": checkpoint,
        "owner": owner,
        "operation_count": len(operations),
        "operations": operations,
        "apply": {
            "adapter": apply_adapter,
            "command": apply_command,
            "mode": apply_mode,
        },
    }
    if payload_extra:
        payload.update(payload_extra)
    return {
        "id": f"{packet_id_prefix}-{stable_hash(material)}",
        "kind": kind,
        "schema": schema,
        "created_at": utc_now(),
        "payload": payload,
    }


def read_packet_from_env_or_stdin(env_name: str = "MESH_SYNC_PACKET_FILE") -> dict[str, Any]:
    packet_file = os.environ.get(env_name)
    if packet_file:
        return json.loads(Path(packet_file).read_text(encoding="utf-8"))
    return json.load(sys.stdin)


def packet_list_from_stdout(text: str) -> list[dict[str, Any]]:
    """Parse packet command output, tolerating wrapper noise before JSON."""
    raw = text or "{}"
    candidates = [raw] + [line for line in raw.splitlines() if line.strip().startswith(("{", "["))]
    last_error = "empty stdout"
    for candidate in candidates:
        try:
            data = json.loads(candidate)
            break
        except Exception as exc:  # noqa: BLE001 - report parse failure cleanly
            last_error = str(exc)
    else:
        raise ValueError("sync query did not emit parseable JSON: " + last_error)
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("packets"), list):
        return data["packets"]
    if isinstance(data, dict) and isinstance(data.get("packet"), dict):
        return [data["packet"]]
    return []


def expand_path(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def sqlite_connect_wal(path: str) -> sqlite3.Connection:
    expanded = expand_path(path)
    os.makedirs(os.path.dirname(expanded), exist_ok=True)
    con = sqlite3.connect(expanded)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def count_drop_alert_packets(
    *,
    current_counts: dict[str, int],
    previous_counts: dict[str, int | None],
    packet_id_prefix: str,
    owner: str,
    workspace: str = "",
    threshold_ratio: float = 0.75,
    minimum_prior: int = 20,
) -> list[dict[str, Any]]:
    packets = []
    for key, current in current_counts.items():
        prior = previous_counts.get(key)
        if prior is None or prior < minimum_prior or current >= prior * threshold_ratio:
            continue
        payload = {
            "owner": owner,
            "workspace": workspace,
            "severity": "error",
            "title": f"{owner} count dropped for {key}",
            "details": {"table": key, "previous_count": prior, "current_count": current},
            "created_at": utc_now(),
        }
        packets.append(operation_packet(
            packet_id=f"{packet_id_prefix}-{stable_hash(payload)}",
            kind="partner.alert.v1",
            schema="partner.alert.v1",
            payload=payload,
        ))
    return packets


def run_docker_compose_psql(
    sql: str,
    *,
    db: str,
    user: str,
    compose: str = "docker compose",
    service: str = "postgres",
    timeout: int = 60,
) -> str:
    cmd = compose.split() + ["exec", "-T", service, "psql", "-U", user, "-d", db, "-v", "ON_ERROR_STOP=1", "-Atq", "-f", "-"]
    proc = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "psql failed").strip()[:1000])
    return proc.stdout.strip()


def print_packets(packets: Iterable[dict[str, Any]]) -> None:
    print(json.dumps({"packets": list(packets)}, ensure_ascii=False, separators=(",", ":")))


def _cmd_selfcheck(_args: argparse.Namespace) -> int:
    sample = [operation_packet(packet_id="demo-op-1", kind="demo.op.v1", payload={"n": 1})]
    bundle = bundle_packet(
        packet_id_prefix="demo-bundle",
        kind="demo.sync-bundle.v1",
        schema="demo.sync-bundle.v1",
        checkpoint="demo",
        owner="selfcheck",
        operations=sample,
        apply_adapter="demo_adapter.py",
    )
    assert bundle["id"] == bundle_packet(
        packet_id_prefix="demo-bundle",
        kind="demo.sync-bundle.v1",
        schema="demo.sync-bundle.v1",
        checkpoint="demo",
        owner="selfcheck",
        operations=sample,
        apply_adapter="demo_adapter.py",
    )["id"]
    print(json.dumps({"ok": True, "module": __name__, "bundle_id": bundle["id"]}, separators=(",", ":")))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    selfcheck = sub.add_parser("selfcheck")
    selfcheck.set_defaults(func=_cmd_selfcheck)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
