# Casio Connected ECR BLE Wire Protocol

Wire-level specification for Casio Connected Electronic Cash Registers (`SR-S720`, `PCR-T276`, `SR-S820` family), verified on live `SR-S720` (`EY201` / `5150`) hardware.

---

## 1. GATT Service & Transport

| Parameter | Value |
|---|---|
| **Service UUID** | `0179bbd0-5351-48b5-bf6d-2167639bc867` |
| **Data Characteristic UUID** | `0179bbd1-5351-48b5-bf6d-2167639bc867` |
| **TX Properties** | `Write Without Response` |
| **RX Properties** | `Notify` |
| **TX Chunking** | Max **57 bytes** per GATT write, **50 ms** pacing between chunks |

All packets are framed inside a stream; RX notifications may split or coalesce packets, so receivers must reassemble frames using the 16-bit little-endian length prefix.

---

## 2. Packet Framing

```text
+--------+--------+------+-----+------+-------------+-----+
| LEN_LO | LEN_HI | TYPE | SEQ | TEXT | payload ... | LRC |
+--------+--------+------+-----+------+-------------+-----+
  1 B      1 B      1 B    1 B   1 B    0..N B        1 B
```

- **`LEN`** (`LEN_LO | (LEN_HI << 8)`): Byte length of `[TYPE][SEQ][TEXT][payload...][LRC]` (i.e. `total_frame_bytes - 2`).
- **`LRC`**: Longitudinal Redundancy Check — bitwise `XOR` of all preceding bytes in the frame (`LEN_LO` through end of `payload`).

### Control & Status Packet Types (`TYPE`)

Base control packets have `LEN = 0x0004`, `SEQ = 0x00`, `TEXT = 0x81`, and no payload:

| `TYPE` | Name | Meaning |
|---|---|---|
| `0x01` | `JOB` | Job command frame (`0x01 0x00 0x81 <comp> ':' <cmd> ...`) |
| `0x02` | `DATA` | Data chunk frame (`TEXT`: `0x01` first, `0x00` middle, `0x80` last, `0x81` single) |
| `0x03` | `ETX` | End of session |
| `0x06` | `STX` | Start of session |
| `0x07` | `CTS` | Clear to send / ready |
| `0x08` | `EOT` | End of transmission (phase terminator) |
| `0xF0` | `ACK` | Positive acknowledgement |
| `0xF2` | `BUSY` | ECR busy (e.g. mode key not in `REG`, or active sale in progress) |
| `0xF5` | `JOB_DONE` | Immediate single-frame job response (payload carries response data) |
| `0xF6` | `COMM_ERR` | Communication / protocol error |

---

## 3. Simple Jobs (`0010`, `0008`, `0001`, `0014`)

Simple jobs use a `JOB` frame (`TYPE = 0x01`) with `comp = 'n'` (`0x6E`, uncompressed):

```text
[LEN_LO][LEN_HI][0x01][0x00][0x81]['n'][':']['J'][4-byte ASCII job_code][':'][payload...][LRC]
```

### Standard Handshake

```text
Host                                      ECR
  |--- STX (0x06) ----------------------->|
  |<-- CTS (0x07) or ACK (0xF0) ----------|
  |--- JOB ('n', ":J<code>:<payload>") -->|
  |<-- JOB_DONE (0xF5, response data) ----|   (single-frame response)
```

If the ECR responds with `ACK (0xF0)` instead of `0xF5`, the host sends `EOT (0x08)`, receives `ACK (0xF0)`, reads `DATA (0x02)` frames (acking each with `0xF0`) until `CTS (0x07)` or `EOT (0x08)`, then closes with `ETX (0x03)` -> `ACK (0xF0)`.

### Verified Job Codes

| Job Code | Name | Request Payload | Response |
|---|---|---|---|
| `0010` | Echo | Optional ASCII/bytes | Echoed payload in `0xF5` |
| `0008` | Register Info | Empty | Model / firmware info |
| `0001` | Set Date/Time | `YYMMDD:HHMMSS:` (ASCII, 14 bytes) | Empty `0xF5` |
| `0014` | Sales Confirm | Empty | 112+ byte BCD sales summary in `0xF5` |

### Job `0014` Sales Payload Layout

Each slot begins with a 12-byte header (byte `0 == 0xFF` indicates an unused/empty slot) followed by big-endian packed BCD counters (5 bytes = 10 decimal digits each):

| Offset | Length | Field | BCD Slices |
|---|---|---|---|
| `0..22` | 22 B | Gross Sales | `qty = slot[12:17]`, `amt = slot[17:22]` |
| `22..44` | 22 B | Net Sales | `qty = slot[12:17]`, `amt = slot[17:22]` |
| `44..61` | 17 B | Cash in Drawer | `amt = slot[12:17]` |
| `61..78` | 17 B | Reserved / Charge | `amt = slot[12:17]` |
| `78..95` | 17 B | Checks in Drawer | `amt = slot[12:17]` |
| `95..112` | 17 B | Credit in Drawer | `amt = slot[12:17]` |

---

## 4. Settings Read (`9001` / `'P'`) & Write (`9002` / `'S'`)

Bulk settings transfers (`0092:` `FileAll` container) use `JOB2` (`TYPE = 0x01`) with `comp = 'c'` (`0x63`, RLE-compressed container):

```text
[LEN_LO][LEN_HI][0x01][0x00][0x81]['c'][':'][transfer_char]['0']['0']['9']['2'][':'][LRC]
```

where `transfer_char` is `'P'` (`0x50`) for Read (`9001`) or `'S'` (`0x53`) for Write (`9002`).

### Read Handshake (`'P'`)

```text
Host                                      ECR
  |--- STX (0x06) ----------------------->|
  |<-- CTS (0x07) / ACK (0xF0) -----------|
  |--- JOB2('c', 'P', "0092:") ---------->|
  |<-- ACK (0xF0) ------------------------|
  |--- EOT (0x08) ----------------------->|
  |<-- ACK (0xF0) ------------------------|
  |                                       |
  |  loop until DATA.TEXT in (0x80, 0x81):|
  |--- CTS (0x07) ----------------------->|
  |<-- DATA (0x02, TEXT, chunk) ----------|
  |                                       |
  |--- ACK (0xF0) ----------------------->|
  |<-- EOT (0x08) ------------------------|
  |--- ACK (0xF0) ----------------------->|
  |<-- CTS (0x07) ------------------------|
  |--- ETX (0x03) ----------------------->|
  |<-- ACK (0xF0) ------------------------|
```

### Write Handshake (`'S'`) and the `EOT (0x08)` Command-Phase Fix

> [!IMPORTANT]
> After `JOB2('c', 'S', "0092:")` is acknowledged with `ACK (0xF0)`, the ECR **stalls** waiting for **`EOT (0x08)`** to terminate the command phase before it will issue `CTS (0x07)` to accept `DATA (0x02)` chunks. Sending `DATA (0x02)` immediately after `ACK (0xF0)` causes a timeout.

```text
Host                                      ECR
  |--- STX (0x06) ----------------------->|
  |<-- CTS (0x07) / ACK (0xF0) -----------|
  |--- JOB2('c', 'S', "0092:") ---------->|
  |<-- ACK (0xF0) ------------------------|
  |--- EOT (0x08)  [command phase end] -->|  <-- critical terminator
  |<-- ACK (0xF0) ------------------------|
  |<-- CTS (0x07) ------------------------|
  |                                       |
  |  for each 74-byte chunk of FileAll:   |
  |--- DATA (0x02, seq%256, TEXT, chunk)->|  TEXT: 0x81 (single), 0x01 (first),
  |<-- ACK (0xF0) ------------------------|        0x00 (mid), 0x80 (last)
  |                                       |
  |--- EOT (0x08)  [data phase end] ----->|
  |<-- ACK (0xF0) ------------------------|
  |<-- CTS (0x07)  [ECR commits flash] ---|  (allow ~30s timeout)
  |--- ETX (0x03) ----------------------->|
  |<-- ACK (0xF0) ------------------------|
```

---

## 5. `FileAll` Container (`0092:`)

The `0092:` payload is a binary `FileAll` container:

1. **`SectionH` (32 bytes)**
   - Byte `0`: `0x68` (`'h'`)
   - Bytes `5..10`: 5-byte BCD timestamp `YY MM DD HH MM`
   - Bytes `16..20`: ASCII model/table ID (e.g. `"5150"` on `SR-S720` `EY201`)

2. **File Entries (`SectionI` + `SectionFHeader` blocks)**
   - **`SectionI`**:
     - Byte `0`: `0x69` (`'i'`)
     - Bytes `1..3`: `sec_i_len` (`>H`, uint16 BE); total `SectionI` size is `sec_i_len + 3`
     - Bytes `3..5`: `fno` (`>H`, file number)
     - Byte `7`: `m_pgm` (number of field descriptors)
     - Bytes `10..`: `m_pgm` × 3-byte field descriptors: `(fid: >H, flen: B)`
   - **`SectionFHeader` (18 bytes)** (one or more per file, starting with `0x66` `'f'`):
     - Bytes `6..10`: `rec_len` (`>I`, decompressed record length)
     - Bytes `10..14`: `start_rec` (`>I`, 1-based)
     - Bytes `14..18`: `end_rec` (`>I`, inclusive)
   - Followed immediately by `end_rec - start_rec + 1` **RLE-compressed records**.

### Record RLE Compression (`0xFD` / `0xFE`)

- `0xFE 0x00` -> literal byte `0xFE`
- `0xFE <cnt>` (`cnt > 0`) -> `<cnt>` bytes of `0x00`
- `0xFD 0x00` -> literal byte `0xFD`
- `0xFD <cnt>` (`cnt > 0`) -> `<cnt>` bytes of `0x20` (ASCII space)
- Any other byte -> literal byte

### Text Encoding (`CP858` + `0xFF` Double-Width Prefix)

- Strings are fixed-length, right-padded with `0x20` (`' '`), encoded in `cp858`.
- **`0xFF`** is the Casio double-width character prefix (often mapped to/from `'_'` `0x5F` in text editors so double-width receipt headers round-trip cleanly).

### `EY201` (`SR-S720`) File Schemas

| `fno` | Description | Records | Bytes/Rec | Field Descriptors `(fid, flen)` |
|---|---|---|---|---|
| `0002` | Tax / Function Settings | 13 | 4 | `(92, 2)`, `(71, 1)`, `(14, 1)` |
| `0004` | PLUs | 700 | 16 | `(13, 12)` name, `(15, 3)` BCD price, `(16, 1)` BCD dept link |
| `0005` | Departments | 24 | 18 | `(13, 12)` name, `(15, 3)` BCD price, `(71, 1)` BCD tax, `(14, 2)` flags |
| `0022` | System Flags | 9 | 2 | `(14, 2)` flags |
| `0025` | Keyboard / Function Table | 4 | 88 | `(14, 88)` data |
| `0027` | Program / Machine Flags | 1 | 4 | `(14, 4)` flags |
| `0032` | Receipt Header / Footer Messages | 8 | 24 | `(13, 24)` text |
