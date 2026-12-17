# ESP32-P4 ESP-Hosted coprocessor updater

This is an attempt at creating a universal updater for the Wi-Fi coprocessor on ESP32-P4 boards.  

The [ESP-Hosted](https://github.com/espressif/esp-hosted-mcu) component that allows a P4 which
has no Wi-Fi support of its own to use a separate ESP (usually C6 or more recently also C5 with
5GHz Wi-Fi capability)
for the wireless link usually through 4-bit SDIO requires both sides to be on at least the 
same major version, and dev boards may be delivered with a different version than what the 
application you intend to run on them requires. 
The problem is that while the P4 will be wired to a USB port on the board the coprocessor 
typically isn't, and reflashing it to an appropriate firmware requires having a serial 
adapter and wiring it to the board's coprocessor UART that is usually provided on a header.  

The P4 is however able to flash new coprocessor firmware through the ESP-Hosted link, so this
tool builds a temporary firmware for the P4 that bundles the desired coprocessor firmware and
flashes it on boot.

By default it uses the prebuilt coprocessor firmwares published at
[esphome/esp-hosted-firmware](https://esphome.github.io/esp-hosted-firmware/), but
during development it turned out being "universal" is a bit more complicated, boards
can use different P4 pins to connect to the coprocessor, and coprocessor partition layouts
can differ. Notably ESP-Hosted 2.x and 3.x on a C5 use different C5 partition layouts, and
on these going to 3.x on a board like the Waveshare ESP32-P4-NANO-WIFI6-DB that is 
at the time of this writing (Dec 2026) shipped with a 2.x C5 firmware results in a bootloop
because the firmware looks for the partition table at the wrong place for integrity validation.

Unfortunately the P4 cannot know what the existing coprocessor partition layout is, and together with
the fact that while most boards use one of ESP-Hosted's "standard" P4 -> coprocessor pinouts
there are multiple of them this sadly means board profiles are required.

This tool thus sets up a few of them, PRs are welcome to add new ones when necessary.  

To deal with the C5 partition layout issue the board profile can specify the known layout
of the board as delivered, and instead of using the "standard" builds from esphome it will
instead locally build a coprocessor app that uses it to avoid the mismatch.  

## Requirements

- **ESP-IDF 5.5 or newer**. The tool finds it automatically when run from an
  ESP-IDF terminal (`export.sh` / `export.ps1`) or when ESP-IDF was installed with
  the Espressif Installation Manager (EIM). Otherwise pass `--idf-path`.
- Python 3.9+ to run the script, and internet access (for the firmware list,
  the download and the ESP-Hosted component).
- A USB connection to the ESP32-P4's serial/download port.

## Usage

Interactive wizard:

```sh
python updater.py
```

It asks for:

1. **Coprocessor**: ESP32-C5 or ESP32-C6.
2. **Firmware version**, listed from the
   [C5](https://esphome.github.io/esp-hosted-firmware/manifest/esp32c5.json) /
   [C6](https://esphome.github.io/esp-hosted-firmware/manifest/esp32c6.json) manifests
   or what can be built locally when applicable.
3. **ESP32-P4 silicon revision**:
   - *production*, revision v3.0 or newer (most boards sold since 2025);
   - *pre-production*, revision below v3.0 (v0.x/v1.x). This sets
     `CONFIG_ESP32P4_SELECTS_REV_LESS_V3`. A firmware built for the wrong
     revision does not boot. The ROM boot log shows `chip revision: vX.Y`, or
     run `esptool --chip esp32p4 chip_id`.
4. **Board preset** (SDIO wiring between P4 and coprocessor), or custom GPIOs.
5. **Serial port**.
6. **Backup/restore**: whether to save the P4 flash first and restore it
   when done.
7. **Erase the updater** (only without backup): whether to erase the updater
   from the P4 flash once the update has succeeded.

Unattended (all options on the command line):

```sh
python updater.py -c esp32c6 -v latest -r prod -b function-ev -p COM5 --backup
python updater.py -c esp32c5 -v 3.1.0 -r pre -b custom --pins 18 19 14 15 16 17 54 -p /dev/ttyUSB0 --no-backup --erase-updater
```

Useful extras:

| Option | Purpose |
| --- | --- |
| `--list-versions -c esp32c6` | Show the available firmware versions |
| `--list-boards` | Show the board presets |
| `--build-only` | Build only, do not touch the board |
| `--erase-updater` / `--keep-updater` | Without backup: erase the updater (first 4 MB of the P4 flash) after a successful update, or leave it running (default) |
| `--force` | Reflash even if the coprocessor already runs that version |
| `--host-gen auto\|2\|3` | ESP-Hosted host generation of the updater (see below; default `auto`) |
| `--cp-layout eh2-c5\|eh3` | ESP32-C5 only: the ESP-Hosted generation the coprocessor shipped with, to install a version of the other generation (see below) |
| `--cp-partitions CSV --cp-table-offset HEX` | Build the coprocessor firmware locally for a non-default partition layout (see below) |
| `--debug` | Build the updater with verbose ESP-Hosted logs for troubleshooting |
| `--restore FILE -p PORT` | Write a saved backup back to the P4 |
| `--sdkconfig-extra FILE` | Add sdkconfig lines, e.g. for SPI transports or unusual wiring |
| `--idf-path PATH` | Pick a specific ESP-IDF install |
| `--baud N` | Flashing/backup baud rate (default 460800; raise it to speed up backups) |

### Board presets

| Coprocessor | Preset | Board |
| --- | --- | --- |
| C6 | `function-ev` | ESP32-P4-Function-EV-Board |
| C6 | `p4-c6-core` | ESP32-P4 + C6 Core Board |
| C6 | `p4-eye` | ESP32-P4-EYE |
| C6 | `m5-tab5` | M5Stack Tab5 |
| C6 | `waveshare-nano` | Waveshare ESP32-P4-NANO (same wiring as `p4x-function-ev`) |
| C5 | `p4x-function-ev` | ESP32-P4X-Function-EV-Board (on-board C5) |
| C5 | `function-ev` | ESP32-P4-Function-EV-Board with a C5 module |
| C5 | `p4-c5-core` | ESP32-P4 + C5 Core Board |
| C5 | `waveshare-nano-wifi6-db` | Waveshare ESP32-P4-NANO-WIFI6-DB (same wiring as `p4x-function-ev`; 3.x firmware built locally, see below) |
| any | `custom` | `--pins CLK CMD D0 D1 D2 D3 RESET` (SDIO slot 1, 4-bit) |

Many third-party boards copy the Function-EV-Board wiring
(CLK 18, CMD 19, D0–D3 14–17, reset 54), so try `function-ev` first.

The presets are defined in [`boards.py`](boards.py), one entry per board with its
wiring sdkconfig options and, if needed, its coprocessor partition layout. To add a
board, copy an entry there; the fields are described at the top of the file.

## What happens

1. The chosen firmware is downloaded and checked against the manifest's SHA-256,
   or built locally for boards with a non-default coprocessor partition layout.
2. The P4 updater firmware (`firmware/`) is built for your revision and board.
3. With backup enabled, the whole P4 flash is read to `backups/` (16 MB takes
   a few minutes).
4. The updater is flashed. The coprocessor image goes into its own `cp_fw`
   partition, after a small header that holds its size, SHA-256 and version.
5. On the P4, the updater checks the image and connects to the coprocessor.
   If the coprocessor already runs that version (and `--force` is not set), it
   stops there. Otherwise it streams the image with
   `esp_hosted_cp_ota_begin/write/end`, activates it and restarts. It then
   reads the coprocessor's version back and reports the result over serial.
6. With backup enabled, the original flash image is written back. Without
   backup, and if you chose to, the updater is erased (`0x0`–`0x400000`) once
   the update is verified. It is kept when the update failed or could not be
   verified.

### Host generation

The updater's ESP-Hosted host must be able to talk to the firmware the
coprocessor runs **before** the update. Espressif documents the 3.x host as
compatible with 2.x coprocessors, but not every board's 2.x coprocessor
answers it.  
As per the docs a 2.x host cannot talk to a 3.x coprocessor at all
although in practice it typically works even if it throws a bunch of errors
during the update,
the updater can be built with either host (`--host-gen 2` or `3`) to force a known
version, the default `auto` tries the 2.x host first and switches to 3.x if 
the coprocessor does not answer as a fallback.

If a 2.x host cannot read the new version back the tool then flashes 
the 3.x-host build once more, only to confirm the result.

Neither of those issues were obeserved in practice using a Waveshare ESP32-P4-NANO-WIFI6-DB,
so tho workarounds haven't been tested.

### Local coprocessor builds

When the prebuilt image would look for the partition table in the wrong place,
the tool builds the coprocessor firmware itself (`cpbuild.py`), with the
board's real partition table and offset. Both generations can be built, so you
can also go back to an older 2.x release when an application needs one. It
follows esphome's CI recipe, so the result matches the prebuilt image:

- **3.x** (3.0.6 and newer): the `bleprph_wifi_coex/cp` example of
  `espressif/esp_hosted==<version>`, pinned to that exact version, with
  esphome's ESP-NOW overlay, WPA2 Enterprise enabled and optimisation for size.
- **2.x**: the `slave` example of `espressif/esp_hosted==<version>`, with
  esphome's ESP-NOW overlay spliced in and optimisation for size. Releases
  before 2.12.4 have an older CustomRpc API that the overlay does not support;
  they are built without ESP-NOW, like esphome's prebuilt images of them.
  Those releases also carry a private copy of NimBLE's `os_mempool`, which
  clashes with the copy current ESP-IDF 5.5.x links in. The tool renames the
  firmware's copy so that both link; the firmware still uses its own.

#### ESP32-C5: changing between 2.x and 3.x

An OTA keeps the coprocessor's bootloader and partition table as the firmware
it shipped with left them. On the ESP32-C5 the two generations put the table in
different places: **0xC000 with 2.x**, **0x8000 with 3.x**. (The ESP32-C6 uses
0x8000 in both, so the prebuilt images work across generations.) A prebuilt
image of the other generation therefore bootloops. Tell the tool which
generation the C5 shipped with, and it builds the firmware for that layout when
needed (and uses the prebuilt image when the generations match):

```sh
# C5 that shipped with 3.x, going back to 2.12.13
python updater.py -c esp32c5 -v 2.12.13 -b p4x-function-ev --cp-layout eh3 -p COM5 ...
# C5 that shipped with 2.x, moving to 3.1.0
python updater.py -c esp32c5 -v 3.1.0 -b p4x-function-ev --cp-layout eh2-c5 -p COM5 ...
```

The wizard asks this for C5 boards. The stock tables are in
`coprocessor/partitions/`.

#### Other layouts

The `waveshare-nano-wifi6-db` preset handles this automatically. Its C5 shipped with
2.x and keeps the stock 2.x table at 0xC000: 2.x versions use the prebuilt
images, and 3.x versions are built locally for that table. For another board, pass
the coprocessor's partition CSV and table offset:

```sh
python updater.py -c esp32c5 -v 3.1.0 -b custom --pins ... \
    --cp-partitions my_c5_partitions.csv --cp-table-offset 0xC000 -p COM5
```

To get the CSV, read the table from the coprocessor's flash over its UART (see
the recovery steps below) and convert it with ESP-IDF's
`components/partition_table/gen_esp32part.py table.bin table.csv`.  
You can also use [ESPConnect](https://thelastoutpostworkshop.github.io/ESPConnect/),
go to the `Partitions` tab, clicking `ESP32 partition builder` and then `Download CSV`from there.

- Every version in the manifests can be built: 2.x, and 3.x from 3.0.6 on (3.0.0–3.0.5
  have no coprocessor example; the same limit as esphome's CI).
- It needs ESP-IDF 5.5 (as esphome uses); an EIM install of v5.5.x is picked
  automatically. Tested with v5.5.6 from 2.9.3 to 3.1.0.
- The first build takes several minutes. Results are cached in `work/cp-builds/`.
- Each build also produces `network_adapter_<chip>.factory.bin`, a full image
  that you can flash at `0x0` over the coprocessor's UART for recovery.

## Caveats

- **Partition table offset**: the OTA replaces only the coprocessor's
  application. Its bootloader and partition table stay as they are. The
  prebuilt images read the partition table at `0x8000`, except the ESP32-C5
  2.x images, which read it at `0xC000`. After an update, such a
  coprocessor aborts at boot with `No MD5 found in partition table` and
  reboots in a loop. The P4 then sees the SDIO card but never gets a reply
  (`bring-up timed out` / `NOCONN`). The tool avoids this by building the
  firmware locally for such boards (see above). On the ESP32-C5 the same happens
  when changing between 2.x and 3.x with a prebuilt image; use `--cp-layout`
  (or answer the wizard's question). Otherwise the tool warns you, and the
  recovery steps are below.

- Backup/restore copies the raw flash. It does not work with flash encryption
  enabled, and it needs enough disk space for the whole flash (16–32 MB).
- Without backup, the P4 keeps running the updater afterwards, unless you
  chose to erase it. Either way, flash your application again when done.
- Boards that connect the coprocessor over SPI/UART instead of SDIO need
  `--sdkconfig-extra` with the matching `CONFIG_ESP_HOSTED_*` transport options.

## Recovering a bootlooping coprocessor

For a coprocessor that bootloops because of the partition table offset,
as above. If the board has a local build (see above), the quickest fix is to
flash its `.factory.bin` from `work/cp-builds/` at `0x0` with `BOOT` held.
Otherwise, repair it in place: You need access to the coprocessor's own UART (Waveshare NANO:
`C5_U0TXD`/`C5_U0RXD`/`C5_BOOT` on the expansion header) and a USB-UART
adapter.

1. Put the coprocessor in download mode: hold `BOOT` low and reset it.
2. Find the table's real offset. Read the first 128 KB and look for the
   partition table magic `AA 50` at the start of a 4 KB sector:
   ```sh
   python -m esptool --chip esp32c5 -p PORT --before no-reset read-flash 0 0x20000 head.bin
   ```
3. Check that `0x8000`–`0x8FFF` is still erased (all `FF`) and that the
   bootloader at `0x2000` ends before `0x8000`. Then write a copy of the
   table (`0xC00` bytes from the offset found above) to `0x8000`:
   ```sh
   python -m esptool --chip esp32c5 -p PORT --before no-reset write-flash 0x8000 table.bin
   ```
4. Release `BOOT` and reset. The bootloader keeps using its own table; the
   new firmware finds an identical copy at `0x8000`.

## Layout

```
updater.py               CLI: wizard, download, build, backup, flash, monitor, restore
boards.py                board presets (wiring, coprocessor partition layout)
cpbuild.py               local coprocessor firmware builds (non-default partition layouts)
coprocessor/partitions/  coprocessor partition tables of known boards and stock layouts
firmware/                ESP-IDF project for the ESP32-P4 updater
  main/main.c            OTA logic (reports "EHUPD: ..." lines on the console)
  partitions.csv         factory app + cp_fw partition (fits in 4 MB)
  sdkconfig.defaults     base config; updater.py adds revision/board settings
work/                    downloads and build directories (generated)
backups/                 flash backups (generated)
```
