"""Command-line interface for casio_ecr_ble."""

import argparse
import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from .binary import export_config_bytes, pack_config_bytes, parse_sales_0014
from .exceptions import VerificationError
from .protocol import SERVICE_UUID
from .transport import (
    ble_read_0092,
    ble_run_job,
    ble_write_0092,
    discover_casio_ecrs,
    resolve_addr,
)

HERE = Path(__file__).resolve().parent.parent


def cmd_scan(args) -> None:
    """Discover nearby Casio Connected ECRs over BLE."""
    print(f"Scanning {args.timeout:.1f}s for Casio ECRs (service {SERVICE_UUID})...")
    found = asyncio.run(discover_casio_ecrs(timeout=args.timeout))
    if not found:
        print("No matching Casio ECRs found.")
        return
    for addr, name, rssi in found:
        rssi_str = f"  RSSI={rssi} dBm" if rssi is not None else ""
        print(f"  {addr}  {name}{rssi_str}")


def cmd_backup(args) -> None:
    """Read 0092: from ECR, save .bin backup, and export config.json."""
    addr = asyncio.run(resolve_addr(args.addr))
    print(f"Reading 0092: from {addr}...")
    raw = asyncio.run(ble_read_0092(addr))
    args.out.write_bytes(raw)
    cfg = export_config_bytes(raw)
    args.json.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Saved {len(raw)} bytes -> {args.out}")
    print(f"Exported {len(cfg['messages'])} messages, {len(cfg['departments'])} depts, {len(cfg['plus'])} PLUs -> {args.json}")


def cmd_export(args) -> None:
    """Extract config.json from an offline .bin backup."""
    raw = args.backup.read_bytes()
    cfg = export_config_bytes(raw)
    args.json.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Exported {len(cfg['messages'])} messages, {len(cfg['departments'])} depts, {len(cfg['plus'])} PLUs -> {args.json}")


def cmd_apply(args) -> None:
    """Pack config.json onto a .bin template, write 0092:, and verify read-back."""
    addr = asyncio.run(resolve_addr(args.addr))
    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    template = args.template.read_bytes()
    payload = pack_config_bytes(template, cfg, update_timestamp=True)
    print(f"Writing {len(payload)} bytes to {addr} (0092:)...")
    asyncio.run(ble_write_0092(addr, payload))
    print("Write complete. Waiting 2s and verifying read-back...")
    asyncio.run(asyncio.sleep(2.0))
    verify_raw = asyncio.run(ble_read_0092(addr))
    verify_cfg = export_config_bytes(verify_raw)
    if verify_cfg["messages"] != cfg["messages"]:
        raise VerificationError("Messages mismatch after read-back!")
    if verify_cfg["departments"] != cfg["departments"]:
        raise VerificationError("Departments mismatch after read-back!")
    if verify_cfg["plus"] != cfg["plus"]:
        raise VerificationError("PLUs mismatch after read-back!")
    print("Verification PASSED: ECR configuration matches config.json!")


def cmd_set_time(args) -> None:
    """Set ECR date/time to local PC time via job 0001."""
    addr = asyncio.run(resolve_addr(args.addr))
    now = datetime.now()
    payload = f"{now:%y%m%d}:{now:%H%M%S}:".encode("ascii")
    print(f"Setting ECR date/time on {addr} to {now:%Y-%m-%d %H:%M:%S} (job 0001)...")
    asyncio.run(ble_run_job(addr, "0001", payload))
    print("Date/time updated.")


def cmd_sales(args) -> None:
    """Query live sales totals via job 0014."""
    addr = asyncio.run(resolve_addr(args.addr))
    print(f"Querying live sales totals from {addr} (job 0014)...")
    raw = asyncio.run(ble_run_job(addr, "0014"))
    parsed = parse_sales_0014(raw)
    if parsed["gross"] is not None:
        print(f"  Gross Sales:      {parsed['gross']['amt']:,}  ({parsed['gross']['qty']} items)")
    if parsed["net"] is not None:
        print(f"  Net Sales:        {parsed['net']['amt']:,}  ({parsed['net']['qty']} items)")
    if parsed["cash_in_drawer"] is not None:
        print(f"  Cash in Drawer:   {parsed['cash_in_drawer']:,}")
    if parsed["checks_in_drawer"] is not None:
        print(f"  Checks in Drawer: {parsed['checks_in_drawer']:,}")
    if parsed["credit_in_drawer"] is not None:
        print(f"  Credit in Drawer: {parsed['credit_in_drawer']:,}")
    if args.raw:
        print(f"Raw ({len(raw)} bytes): {raw.hex(' ')}")


def build_parser() -> argparse.ArgumentParser:
    """Construct and return the CLI argument parser."""
    ap = argparse.ArgumentParser(description="Casio Connected ECR BLE CLI (SR-S720 / PCR-T276 / SR-S820)")
    ap.add_argument("--addr", default=None, help="BLE MAC/UUID address (auto-discovers first Casio ECR if omitted)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="Discover nearby Casio Connected ECRs")
    p_scan.add_argument("--timeout", type=float, default=6.0, help="Scan duration in seconds (default: 6.0)")

    p_bak = sub.add_parser("backup", help="Read 0092: from ECR and export config.json")
    p_bak.add_argument("--out", type=Path, default=HERE / "backup_0092.bin")
    p_bak.add_argument("--json", type=Path, default=HERE / "config.json")

    p_exp = sub.add_parser("export", help="Export config.json from an offline .bin backup")
    p_exp.add_argument("backup", type=Path, help="Input .bin backup file")
    p_exp.add_argument("--json", type=Path, default=HERE / "config.json")

    p_app = sub.add_parser("apply", help="Apply config.json to ECR and verify read-back")
    p_app.add_argument("config", type=Path)
    p_app.add_argument("--template", type=Path, default=HERE / "backup_0092.bin")

    sub.add_parser("set-time", help="Set ECR clock to PC time (job 0001)")

    p_sales = sub.add_parser("sales", help="Read live sales totals (job 0014)")
    p_sales.add_argument("--raw", action="store_true", help="Also print raw hex response")

    return ap


def main(argv: Optional[List[str]] = None) -> None:
    """CLI entry point."""
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.cmd == "scan":
        cmd_scan(args)
    elif args.cmd == "backup":
        cmd_backup(args)
    elif args.cmd == "export":
        cmd_export(args)
    elif args.cmd == "apply":
        cmd_apply(args)
    elif args.cmd == "set-time":
        cmd_set_time(args)
    elif args.cmd == "sales":
        cmd_sales(args)
