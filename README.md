# casio-ecr-ble

Open-source replacement for the discontinued **CASIO ECR+** app (`jp.co.casio.exconnect`): Bluetooth Low Energy (BLE) Python CLI (`bleak`), offline Web Bluetooth PWA, and verified wire-protocol documentation for Casio Connected Electronic Cash Registers (`SR-S720`, `PCR-T276`, `SM-T277`, `SR-S820`, `SR-S500`, `EY201` / `ML7125`, GATT `CASIO REGISTER`).

## Features

- **Python CLI (`casio_ecr_ble.py` / `casio_ecr_ble`)**:
  - `scan`: Discover nearby Casio Connected ECRs advertising GATT service `0179bbd0-5351-48b5-bf6d-2167639bc867`.
  - `backup`: Download the full `0092:` `FileAll` memory image (`.bin`) and export editable `config.json` (receipt messages, departments, PLUs).
  - `export`: Extract `config.json` offline from an existing `.bin` backup.
  - `apply`: Pack `config.json` onto a `.bin` template, upload `0092:` to the register, and automatically verify with a read-back check.
  - `set-time`: Sync the register's real-time clock to your computer's local time (`job 0001`).
  - `sales`: Query live sales totals (`job 0014`) and decode BCD amounts (Gross Sales, Net Sales, Cash/Checks/Credit in Drawer).
  - Auto-discovers the first matching Casio ECR if `--addr` is omitted.
- **Web Bluetooth PWA (`web_pwa/`)**:
  - Zero-install, offline-capable Progressive Web App for Android Chrome / desktop Chrome & Edge.
  - Read live sales (`0014`), sync the register clock (`0001`), and keep local reading history in `localStorage`.
- **Wire Protocol Spec (`docs/PROTOCOL.md`)**:
  - Documented GATT UUIDs, 57-byte chunking, packet framing & LRC, `0xFD`/`0xFE` RLE compression, `FileAll` schemas, and the `EOT (0x08)` command-phase terminator required for `0092:` writes.

## Tested Hardware & Compatibility

- **Verified on real hardware**:
  - **Casio SR-S720** (`EY201` / `5150AAVFAB` / `ML7125-002-001`) — `scan`, `backup` (`0092:` read), `apply` (`0092:` write + read-back verification), `set-time` (`0001`), and `sales` (`0014`) have been tested end-to-end against a physical register.
- **Same-manual / protocol-compatible models (not yet live-tested in this repo)**:
  - **Casio PCR-T276**, **SM-T277**, and **SR-S820** share the same Casio Connected ECR BLE protocol family and manual, but have not yet been live-tested in this repository. Always take a `backup` before writing `0092:` to an untested model.

## Safety Notes

> [!WARNING]
> **Check your AA memory-backup batteries before writing or unplugging.**
> Casio ECRs rely on AA backup batteries to retain RAM/settings when AC power is disconnected. Always take a `backup` first so you have a known-good `.bin` image, and keep the mode key in `REG` (with no active sale open) during BLE transfers.

## Quick Start

```bash
pip install -r requirements.txt

# 1. Discover your register's BLE address
python casio_ecr_ble.py scan

# 2. Back up current settings (auto-discovers if --addr is omitted)
python casio_ecr_ble.py backup --out backup_0092.bin --json config.json

# 3. Edit config.json (see examples/config.example.json), then apply & verify
python casio_ecr_ble.py apply config.json --template backup_0092.bin

# 4. Sync clock or query live sales
python casio_ecr_ble.py set-time
python casio_ecr_ble.py sales
```

### Passing an explicit address

```bash
python casio_ecr_ble.py --addr XX:XX:XX:XX:XX:XX sales
```

## Testing

Run the unit test suite (no physical ECR required):

```bash
python -m unittest discover -s tests -v
```

## Web PWA

Serve `web_pwa/` over HTTPS (or `http://localhost` for local testing) and open it in Google Chrome or Microsoft Edge:

```bash
python -m http.server 8080 --directory web_pwa
```

*(Note: iOS Safari does not support Web Bluetooth.)*

## Repository Layout

```text
casio-ecr-ble/
├── casio_ecr_ble/
│   ├── __init__.py           # Package exports
│   ├── binary.py             # FileAll / RLE / BCD / string / 0014 parsers
│   ├── cli.py                # CLI subcommands and argument parser
│   ├── exceptions.py         # Custom exception hierarchy
│   ├── protocol.py           # Packet framing, LRC, and CasioRxAssembler
│   └── transport.py          # bleak BLE discovery and GATT transfers
├── casio_ecr_ble.py          # Thin CLI entry-point wrapper
├── tests/
│   ├── test_binary.py        # RLE, BCD, strings, FileAll, and 0014 tests
│   └── test_protocol.py      # LRC, framing, assembler, and apply verification tests
├── .github/
│   └── workflows/
│       └── ci.yml            # GitHub Actions unittest matrix (3.10–3.12)
├── docs/
│   └── PROTOCOL.md           # Verified wire-level protocol spec
├── examples/
│   └── config.example.json   # Sample configuration JSON
├── web_pwa/
│   ├── index.html            # Web Bluetooth PWA
│   ├── manifest.json
│   ├── sw.js
│   └── icon.svg
├── requirements.txt
├── .gitignore
├── LICENSE
└── README.md
```

## License

MIT — see [LICENSE](LICENSE).
