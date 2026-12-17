#!/usr/bin/env python3
"""
ESP-Hosted coprocessor updater for ESP32-P4 boards.

Builds and flashes a temporary ESP32-P4 firmware that updates the ESP32-C5 /
ESP32-C6 coprocessor attached via ESP-Hosted, optionally backing up the
existing P4 flash contents first and restoring them afterwards.

Run without arguments for an interactive wizard, or pass every option on the
command line (see --help) for unattended use.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cpbuild  # noqa: E402

ROOT = Path(__file__).resolve().parent
FIRMWARE_DIR = ROOT / "firmware"
WORK_DIR = ROOT / "work"
BACKUP_DIR = ROOT / "backups"

MANIFEST_URL = "https://esphome.github.io/esp-hosted-firmware/manifest/{chip}.json"
COPROCESSORS = {"esp32c5": "ESP32-C5", "esp32c6": "ESP32-C6"}

# Must match firmware/partitions.csv and firmware/main/main.c
CP_FW_PARTITION_OFFSET = 0x200000
CP_FW_PARTITION_SIZE = 0x200000
UPDATER_FLASH_SPAN = CP_FW_PARTITION_OFFSET + CP_FW_PARTITION_SIZE  # everything the updater occupies
CP_FW_IMAGE_OFFSET = 0x1000
HDR_MAGIC = b"EHUPDv1\0"
FLAG_FORCE = 1

MIN_IDF = (5, 5)

# Board presets: sdkconfig lines selecting ESP-Hosted's built-in board pinouts.
BOARD_PRESETS = {
    "esp32c6": {
        "function-ev": ("ESP32-P4-Function-EV-Board (C6)", ["CONFIG_ESP_HOSTED_P4_DEV_BOARD_FUNC_BOARD=y"]),
        "p4-c6-core": ("ESP32-P4 + C6 Core Board", ["CONFIG_ESP_HOSTED_P4_C6_CORE_BOARD=y"]),
        "p4-eye": ("ESP32-P4-EYE", ["CONFIG_ESP32P4_EYE_C6_BOARD=y"]),
        "m5-tab5": ("M5Stack Tab5", ["CONFIG_ESP32P4_TAB5_C6_BOARD=y"]),
        "waveshare-nano": ("Waveshare ESP32-P4-NANO (on-board C6)", ["CONFIG_ESP_HOSTED_P4X_C5_DEV_BOARD_FUNC_BOARD=y"]),
    },
    "esp32c5": {
        "p4x-function-ev": ("ESP32-P4X-Function-EV-Board (on-board C5)",
                            ["CONFIG_ESP_HOSTED_P4X_C5_DEV_BOARD_FUNC_BOARD=y"]),
        "waveshare-nano-wifi6-db": ("Waveshare ESP32-P4-NANO-WIFI6-DB (on-board C5)",
                            ["CONFIG_ESP_HOSTED_P4X_C5_DEV_BOARD_FUNC_BOARD=y"]),
        "function-ev": ("ESP32-P4-Function-EV-Board with C5 module",
                            ["CONFIG_ESP_HOSTED_P4_DEV_BOARD_FUNC_BOARD=y"]),
        "p4-c5-core": ("ESP32-P4 + C5 Core Board", ["CONFIG_ESP_HOSTED_P4_C5_CORE_BOARD=y"]),
    },
}
CUSTOM_PIN_NAMES = ["clk", "cmd", "d0", "d1", "d2", "d3", "reset"]

# ESP-Hosted host component per generation. The host generation has to suit
# the firmware the coprocessor runs *before* the update: coprocessors shipped
# with 2.x firmware may not answer a 3.x host (seen on the Waveshare
# ESP32-P4-NANO), and a 2.x host cannot talk to a 3.x coprocessor.
HOST_GENS = {"2": "~2.13.1", "3": "~3.1.0"}

# Boards whose coprocessor does not use the default partition layout (table at
# 0x8000). The prebuilt esphome images bootloop on them, so the coprocessor
# firmware is built locally with the board's own table (see cpbuild.py).
CP_LAYOUTS = {
    ("esp32c5", "waveshare-nano-wifi6-db"): {
        "name": "waveshare-p4-nano",
        "csv": ROOT / "coprocessor" / "partitions" / "waveshare_p4_nano_wifi6_c5.csv",
        "offset": "0xC000",
        # Identical to the stock ESP-Hosted 2.x C5 table: the prebuilt 2.x
        # images fit it, only 3.x needs a local build.
        "gen": 2,
        "label": "Waveshare ESP32-P4-NANO-WIFI6-DB layout (stock 2.x C5, table at 0xC000)",
    },
}
# Stock coprocessor layouts per ESP-Hosted generation. An OTA keeps the
# coprocessor's bootloader and partition table, so they stay as the firmware it
# shipped with left them. On the ESP32-C5 the generations differ: 2.x keeps the
# table at 0xC000, 3.x at 0x8000. Crossing that boundary with a prebuilt image
# bootloops, so it is built locally for the layout the coprocessor really has.
# (ESP32-C6: 0x8000 in both generations, the prebuilt images work.)
CP_STOCK_LAYOUTS = {
    "eh2-c5": {"name": "eh2-c5-stock", "gen": 2, "chips": ["esp32c5"], "offset": "0xC000",
               "csv": ROOT / "coprocessor" / "partitions" / "esp_hosted_2x_esp32c5.csv",
               "label": "ESP-Hosted 2.x stock layout (C5, table at 0xC000)"},
    "eh3": {"name": "eh3-stock", "gen": 3, "chips": ["esp32c5"], "offset": "0x8000",
            "csv": ROOT / "coprocessor" / "partitions" / "esp_hosted_3x.csv",
            "label": "ESP-Hosted 3.x stock layout (C5, table at 0x8000)"},
}
# ESP-IDF used for local coprocessor builds: esphome builds with the release
# ESPHome recommends (5.5.x at the time of writing); prefer a matching install.
CP_BUILD_IDF = (5, 5)


# --------------------------------------------------------------------------- #
# Console helpers
# --------------------------------------------------------------------------- #

def info(msg: str) -> None:
    print(f"\033[36m==>\033[0m {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"\033[33mWARNING:\033[0m {msg}", flush=True)


def die(msg: str, code: int = 1) -> "NoReturn":  # type: ignore[name-defined]
    print(f"\033[31mERROR:\033[0m {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def ask_choice(prompt: str, options: list[tuple[str, str]], default: int = 0) -> str:
    """options: list of (value, label). Returns the chosen value."""
    print(f"\n{prompt}")
    for i, (_, label) in enumerate(options, 1):
        mark = " (default)" if i - 1 == default else ""
        print(f"  {i}) {label}{mark}")
    while True:
        raw = input(f"Select [1-{len(options)}, Enter={default + 1}]: ").strip()
        if not raw:
            return options[default][0]
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1][0]
        print("  Invalid selection, try again.")


def ask_yes_no(prompt: str, default: bool) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    while True:
        raw = input(f"\n{prompt} {suffix}: ").strip().lower()
        if not raw:
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False


def ask_int(prompt: str) -> int:
    while True:
        raw = input(f"  {prompt}: ").strip()
        if raw.isdigit():
            return int(raw)
        print("  Enter a GPIO number.")


# --------------------------------------------------------------------------- #
# Firmware manifest
# --------------------------------------------------------------------------- #

def http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "esp32p4-esp-hosted-updater"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def fetch_manifest(chip: str) -> list[dict]:
    url = MANIFEST_URL.format(chip=chip)
    try:
        data = json.loads(http_get(url))
    except Exception as e:  # noqa: BLE001
        die(f"Could not fetch firmware list from {url}: {e}")
    versions = data.get("versions", [])
    if not versions:
        die(f"No firmware versions listed in {url}")
    return versions


def version_key(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", v))


def download_firmware(chip: str, entry: dict) -> Path:
    dest_dir = WORK_DIR / "downloads" / chip
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"network_adapter_{chip}_{entry['version']}.bin"
    expected = entry["sha256"].lower()

    if dest.exists() and hashlib.sha256(dest.read_bytes()).hexdigest() == expected:
        info(f"Using cached firmware {dest.name}")
        return dest

    info(f"Downloading {entry['url']}")
    data = http_get(entry["url"])
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        die(f"SHA-256 mismatch for downloaded firmware:\n  expected {expected}\n  got      {actual}")
    if not data or data[0] != 0xE9:
        die("Downloaded file is not an ESP application image")
    dest.write_bytes(data)
    info(f"Firmware verified ({len(data)} bytes, sha256 {actual[:16]}...)")
    return dest


def build_cp_fw_blob(chip: str, version: str, image: bytes, force: bool) -> bytes:
    if len(image) > CP_FW_PARTITION_SIZE - CP_FW_IMAGE_OFFSET:
        die("Coprocessor image does not fit in the cp_fw partition")
    hdr = struct.pack(
        "<8sII32s32s16s",
        HDR_MAGIC,
        len(image),
        FLAG_FORCE if force else 0,
        hashlib.sha256(image).digest(),
        version.encode()[:31],
        chip.encode()[:15],
    )
    return hdr.ljust(CP_FW_IMAGE_OFFSET, b"\xff") + image


# --------------------------------------------------------------------------- #
# ESP-IDF environment
# --------------------------------------------------------------------------- #

def idf_version(idf_path: Path) -> tuple[int, int, int] | None:
    vf = idf_path / "tools" / "cmake" / "version.cmake"
    try:
        txt = vf.read_text()
    except OSError:
        return None
    nums = []
    for part in ("MAJOR", "MINOR", "PATCH"):
        m = re.search(rf"IDF_VERSION_{part}\s+(\d+)", txt)
        nums.append(int(m.group(1)) if m else 0)
    return tuple(nums)  # type: ignore[return-value]


def eim_installs() -> list[dict]:
    """ESP-IDF installs registered by the Espressif Installation Manager."""
    candidates = [
        Path("C:/Espressif/tools/eim_idf.json"),
        Path.home() / ".espressif" / "tools" / "eim_idf.json",
        Path.home() / ".espressif" / "eim_idf.json",
    ]
    found = []
    for c in candidates:
        try:
            data = json.loads(c.read_text())
        except (OSError, ValueError):
            continue
        for inst in data.get("idfInstalled", []):
            path = Path(inst.get("path", ""))
            ver = idf_version(path)
            if ver and inst.get("activationScript"):
                found.append({"name": inst.get("name", str(ver)), "path": path,
                              "version": ver, "activate": inst["activationScript"]})
    found.sort(key=lambda i: i["version"], reverse=True)
    return found


def env_from_activation_script(script: str) -> dict:
    if script.lower().endswith(".ps1"):
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            die("PowerShell is required to activate the ESP-IDF environment")
        cmd = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
               f"& '{script}' *> $null; [Environment]::GetEnvironmentVariables() | ConvertTo-Json -Compress"]
    else:
        cmd = ["bash", "-c", f'source "{script}" >/dev/null 2>&1; '
               f'"{sys.executable}" -c "import json,os;print(json.dumps(dict(os.environ)))"']
    out = subprocess.run(cmd, capture_output=True, text=True)
    try:
        env = json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        die(f"Could not activate ESP-IDF via {script}:\n{out.stderr}")
    return {str(k): str(v) for k, v in env.items()}


class Idf:
    def __init__(self, env: dict, idf_path: Path):
        # idf.py refuses to work when started from an MSYS/Git-Bash shell.
        self.env = {k: v for k, v in env.items() if k.upper() not in ("MSYSTEM",)}
        self.path = idf_path
        self.version = idf_version(idf_path)
        venv = env.get("IDF_PYTHON_ENV_PATH")
        py = None
        if venv:
            for cand in ("Scripts/python.exe", "bin/python"):
                if (Path(venv) / cand).exists():
                    py = str(Path(venv) / cand)
        self.python = py or shutil.which("python", path=env.get("PATH")) or sys.executable

    def idf_py(self, *args: str, cwd: Path | None = None) -> None:
        cmd = [self.python, str(self.path / "tools" / "idf.py"), *args]
        print("$ " + " ".join(cmd), flush=True)
        r = subprocess.run(cmd, env=self.env, cwd=cwd)
        if r.returncode != 0:
            die(f"idf.py {' '.join(args)} failed")

    _ESPTOOL_RENAMED = {"flash_id", "read_flash", "write_flash", "erase_region", "default_reset",
                        "hard_reset"}

    def esptool_major(self) -> int:
        if not hasattr(self, "_esptool_major"):
            r = subprocess.run([self.python, "-m", "esptool", "version"], env=self.env,
                               capture_output=True, text=True)
            m = re.search(r"v?(\d+)\.\d+", r.stdout)
            self._esptool_major = int(m.group(1)) if m else 4
        return self._esptool_major

    def esptool(self, *args: str, capture: bool = False, cwd: Path | None = None,
                check: bool = True) -> tuple[int, str]:
        # esptool v5 renamed commands/choices to kebab-case (old names still work, with warnings).
        if self.esptool_major() >= 5:
            args = tuple(a.replace("_", "-") if a in self._ESPTOOL_RENAMED else a for a in args)
        cmd = [self.python, "-m", "esptool", *args]
        print("$ " + " ".join(cmd), flush=True)
        r = subprocess.run(cmd, env=self.env, cwd=cwd, capture_output=capture, text=True)
        out = r.stdout or ""
        if capture:
            sys.stdout.write(out)
        if check and r.returncode != 0:
            if capture:
                sys.stderr.write(r.stderr)
            die("esptool failed")
        return r.returncode, out


def locate_idf(args) -> Idf:
    if args.idf_path:
        idf_path = Path(args.idf_path)
        installs = [i for i in eim_installs() if Path(i["path"]) == idf_path]
        if installs:
            env = env_from_activation_script(installs[0]["activate"])
        elif os.environ.get("IDF_PATH") and Path(os.environ["IDF_PATH"]) == idf_path:
            env = dict(os.environ)
        else:
            die("--idf-path must be an EIM-registered install or the currently exported IDF_PATH")
    elif os.environ.get("IDF_PATH") and os.environ.get("IDF_PYTHON_ENV_PATH"):
        env = dict(os.environ)
        idf_path = Path(env["IDF_PATH"])
    else:
        installs = [i for i in eim_installs() if i["version"][:2] >= MIN_IDF]
        if not installs:
            die("No ESP-IDF >= 5.5 found. Run this script from an ESP-IDF terminal "
                "(export.sh / export.ps1) or pass --idf-path.")
        chosen = installs[0]
        info(f"Using ESP-IDF {chosen['name']} at {chosen['path']}")
        env = env_from_activation_script(chosen["activate"])
        idf_path = Path(chosen["path"])

    idf = Idf(env, idf_path)
    if not idf.version or idf.version[:2] < MIN_IDF:
        die(f"ESP-IDF >= {MIN_IDF[0]}.{MIN_IDF[1]} required, found {idf.version} at {idf_path}")
    return idf


# --------------------------------------------------------------------------- #
# Serial helpers (run inside the ESP-IDF python, which ships pyserial)
# --------------------------------------------------------------------------- #

def list_serial_ports(idf: Idf) -> list[tuple[str, str]]:
    code = ("import json,serial.tools.list_ports as l;"
            "print(json.dumps([(p.device,p.description or '') for p in l.comports()]))")
    r = subprocess.run([idf.python, "-c", code], env=idf.env, capture_output=True, text=True)
    try:
        return [tuple(p) for p in json.loads(r.stdout)]  # type: ignore[misc]
    except ValueError:
        return []


MONITOR_CODE = r"""
import re, sys, time, serial
port, timeout = sys.argv[1], float(sys.argv[2])
sys.stdout.reconfigure(errors="replace")  # cp1252 consoles/pipes vs. arbitrary serial bytes
deadline = time.time() + timeout
ser = None
while time.time() < deadline:
    if ser is None:
        try:
            # Configure DTR/RTS before opening so auto-reset circuits stay idle.
            ser = serial.Serial()
            ser.port, ser.baudrate, ser.timeout = port, 115200, 0.5
            ser.dtr = False; ser.rts = False
            ser.open()
        except Exception:
            ser = None
            time.sleep(0.5); continue
    try:
        line = ser.readline()
    except Exception:
        try: ser.close()
        except Exception: pass
        ser = None; continue
    if not line:
        continue
    text = line.decode('utf-8', 'replace').rstrip()
    print(text, flush=True)
    m = re.search(r'EHUPD: RESULT (\w+) ?(.*)', text)
    if m:
        sys.exit({'OK': 0, 'WARN': 3, 'NOCONN': 5, 'UNVERIFIED': 6}.get(m.group(1), 2))
sys.exit(4)
"""
RC_OK, RC_FAIL, RC_WARN, RC_TIMEOUT, RC_NOCONN, RC_UNVERIFIED = 0, 2, 3, 4, 5, 6


def monitor_until_result(idf: Idf, port: str, timeout: float) -> int:
    info("Waiting for the updater to finish (output below)...")
    r = subprocess.run([idf.python, "-c", MONITOR_CODE, port, str(timeout)], env=idf.env)
    return r.returncode


# --------------------------------------------------------------------------- #
# Main workflow
# --------------------------------------------------------------------------- #

def sdkconfig_fragment(args, gen: str) -> str:
    lines = ["# Generated by updater.py - do not edit",
             f'CONFIG_UPDATER_HOST_GEN_NAME="{gen}.x"']
    if args.p4_rev == "pre":
        lines.append("CONFIG_ESP32P4_SELECTS_REV_LESS_V3=y")
    else:
        lines.append("# CONFIG_ESP32P4_SELECTS_REV_LESS_V3 is not set")

    target = args.coprocessor.upper()  # ESP32C6
    lines.append(f"CONFIG_SLAVE_IDF_TARGET_{target}=y")
    if gen == "3":
        lines += [f"CONFIG_ESP_HOSTED_CP_TARGET_{target}=y",
                  "CONFIG_ESP_HOSTED_HOST_TRANSPORT_BUS_SDIO=y"]
    else:
        # Let the updater report NOCONN instead of the 2.x host rebooting the P4.
        lines += ["CONFIG_ESP_HOSTED_SDIO_HOST_INTERFACE=y",
                  "# CONFIG_ESP_HOSTED_TRANSPORT_RESTART_ON_FAILURE is not set"]

    if args.board == "custom":
        p = dict(zip(CUSTOM_PIN_NAMES, args.pins))
        lines += ["CONFIG_ESP_HOSTED_P4_DEV_BOARD_NONE=y", "CONFIG_ESP_HOSTED_SDIO_SLOT_1=y"]
        # Kconfig names differ between the 2.x and 3.x host components.
        prefix, reset = (("CONFIG_ESP_HOSTED_HOST_SDIO_PIN_", "CONFIG_ESP_HOSTED_HOST_RESET_GPIO")
                         if gen == "3" else
                         ("CONFIG_ESP_HOSTED_SDIO_PIN_", "CONFIG_ESP_HOSTED_SDIO_GPIO_RESET_SLAVE"))
        lines.append("CONFIG_ESP_HOSTED_HOST_SDIO_BUS_WIDTH_4=y" if gen == "3"
                     else "CONFIG_ESP_HOSTED_SDIO_4_BIT_BUS=y")
        lines += [f"{prefix}{n.upper()}={p[n]}" for n in ("clk", "cmd", "d0", "d1", "d2", "d3")]
        lines.append(f"{reset}={p['reset']}")
    else:
        lines += BOARD_PRESETS[args.coprocessor][args.board][1]
    if args.debug:
        lines.append("CONFIG_UPDATER_DEBUG_LOGS=y")
    return "\n".join(lines) + "\n"


def prepare_project(gen: str) -> Path:
    """Copy firmware/ to work/project-eh<gen>/ pinned to that ESP-Hosted host
    generation. Separate copies keep each generation's managed_components."""
    dest = WORK_DIR / f"project-eh{gen}"
    dest.mkdir(parents=True, exist_ok=True)
    for item in ("CMakeLists.txt", "partitions.csv", "sdkconfig.defaults"):
        src = (FIRMWARE_DIR / item).read_bytes()
        if not (dest / item).exists() or (dest / item).read_bytes() != src:
            (dest / item).write_bytes(src)
    (dest / "main").mkdir(exist_ok=True)
    for src in (FIRMWARE_DIR / "main").iterdir():
        data = src.read_bytes()
        if src.name == "idf_component.yml":
            data = re.sub(rb'(espressif/esp_hosted:\s*\n\s*version:\s*)"[^"]*"',
                          lambda m: m.group(1) + f'"{HOST_GENS[gen]}"'.encode(), data)
        target = dest / "main" / src.name
        if not target.exists() or target.read_bytes() != data:
            target.write_bytes(data)
    return dest


def build_firmware(idf: Idf, args, gen: str) -> Path:
    variant = f"{args.coprocessor}-{args.p4_rev}-{args.board}"
    if args.board == "custom":
        variant += "-" + "_".join(str(p) for p in args.pins)
    variant += f"-eh{gen}"
    build_dir = WORK_DIR / "build" / variant
    build_dir.mkdir(parents=True, exist_ok=True)
    project = prepare_project(gen)

    fragment = build_dir / "sdkconfig.updater"
    fragment.write_text(sdkconfig_fragment(args, gen))
    defaults = [str(project / "sdkconfig.defaults"), str(fragment)]
    if args.sdkconfig_extra:
        defaults.append(str(Path(args.sdkconfig_extra).resolve()))

    # Regenerate sdkconfig from defaults every time so option changes apply.
    sdkconfig = build_dir / "sdkconfig"
    if sdkconfig.exists():
        sdkconfig.unlink()

    info(f"Building updater firmware ({variant}, ESP-Hosted host {HOST_GENS[gen]}) with ESP-IDF "
         f"{'.'.join(map(str, idf.version or ()))}")
    idf.idf_py("-C", str(project), "-B", str(build_dir),
               f"-DSDKCONFIG={sdkconfig}",
               f"-DSDKCONFIG_DEFAULTS={';'.join(defaults)}",
               "-DIDF_TARGET=esp32p4", "build")

    # Make sure the chip-revision option really took effect.
    cfg = sdkconfig.read_text()
    want_pre = args.p4_rev == "pre"
    if want_pre != ("CONFIG_ESP32P4_SELECTS_REV_LESS_V3=y" in cfg):
        die("The P4 chip revision option did not apply; check your ESP-IDF version")
    return build_dir


def parse_flash_size(output: str) -> int | None:
    m = re.search(r"(?:Detected flash size|Flash size)\s*:\s*(\d+)\s*([KM])B", output)
    if not m:
        return None
    return int(m.group(1)) * (1024 * 1024 if m.group(2) == "M" else 1024)


def cp_layout(args) -> dict | None:
    """Coprocessor partition layout needing a local build, or None for the default."""
    if args.cp_layout in CP_STOCK_LAYOUTS:
        if args.cp_partitions:
            die("--cp-layout and --cp-partitions are mutually exclusive")
        layout = CP_STOCK_LAYOUTS[args.cp_layout]
        if args.coprocessor not in layout["chips"]:
            die(f"--cp-layout {args.cp_layout} does not apply to {args.coprocessor}")
        return layout
    if args.cp_partitions:
        if not args.cp_table_offset:
            die("--cp-partitions needs --cp-table-offset")
        csv = Path(args.cp_partitions).resolve()
        if not csv.is_file():
            die(f"Partition CSV not found: {csv}")
        return {"name": "custom-" + csv.stem, "csv": csv, "offset": args.cp_table_offset}
    if args.cp_table_offset:
        die("--cp-table-offset needs --cp-partitions")
    return CP_LAYOUTS.get((args.coprocessor, args.board))


def cp_build_idf(idf: Idf) -> Idf:
    if idf.version and idf.version[:2] == CP_BUILD_IDF:
        return idf
    match = [i for i in eim_installs() if i["version"][:2] == CP_BUILD_IDF]
    if match:
        info(f"Using ESP-IDF {match[0]['name']} for the coprocessor build (as esphome does)")
        return Idf(env_from_activation_script(match[0]["activate"]), Path(match[0]["path"]))
    warn(f"No ESP-IDF {CP_BUILD_IDF[0]}.{CP_BUILD_IDF[1]} found; building the coprocessor "
         f"firmware with {'.'.join(map(str, idf.version or ()))} (esphome uses "
         f"{CP_BUILD_IDF[0]}.{CP_BUILD_IDF[1]})")
    return idf


def run(args, idf: Idf) -> None:
    # ---- firmware selection ----
    layout = cp_layout(args)
    versions = fetch_manifest(args.coprocessor)
    if layout:
        versions = [v for v in versions if cpbuild.supported(v["version"])]
    if args.version in (None, "latest"):
        entry = max(versions, key=lambda v: version_key(v["version"]))
    else:
        entry = next((v for v in versions if v["version"] == args.version), None)
        if not entry:
            die(f"Version {args.version} not available"
                + (" for local builds" if layout else "") + ". Available: "
                + ", ".join(v["version"] for v in versions))

    target_gen = version_key(entry["version"])[0]
    if layout and layout.get("gen") == target_gen:
        info(f"The prebuilt {entry['version']} image already uses the {layout['label']}.")
        layout = None
        prebuilt_ok = True
    else:
        prebuilt_ok = False

    if layout:
        info(f"The coprocessor keeps its partition table at {layout['offset']}"
             + (f" ({layout['label']})" if "label" in layout else "")
             + f"; building {entry['version']} locally for that layout.")
        try:
            built = cpbuild.build(cp_build_idf(idf), args.coprocessor, entry["version"], layout,
                                  WORK_DIR, info)
        except cpbuild.BuildError as e:
            die(f"Coprocessor build failed: {e}")
        fw_path = built["app"]
        info(f"Full coprocessor image for UART recovery (flash at 0x0): {built['factory']}")
    else:
        fw_path = download_firmware(args.coprocessor, entry)
    if args.cp_layout == "same":
        pass  # the wizard confirmed the layout matches the prebuilt image
    elif not layout and not prebuilt_ok and args.coprocessor == "esp32c5":
        warn(f"Prebuilt ESP32-C5 {target_gen}.x images expect the coprocessor's partition table at "
             f"{'0xC000' if target_gen == 2 else '0x8000'} (ESP-Hosted {target_gen}.x layout). If this "
             f"coprocessor shipped with ESP-Hosted {3 if target_gen == 2 else 2}.x it will bootloop; "
             f"pass --cp-layout {'eh3' if target_gen == 2 else 'eh2-c5'} to build for its layout instead.")
    elif not layout and not prebuilt_ok:
        warn("OTA replaces only the coprocessor app, not its bootloader or partition table. The "
             "prebuilt images expect the partition table at 0x8000; if this board's coprocessor "
             "keeps it elsewhere the new firmware bootloops (use --cp-partitions/--cp-table-offset "
             "to build for it). See 'Recovering a bootlooping coprocessor' in README.md.")
    blob = build_cp_fw_blob(args.coprocessor, entry["version"], fw_path.read_bytes(), args.force)
    blob_path = WORK_DIR / "cp_fw_partition.bin"
    blob_path.write_bytes(blob)

    if version_key(entry["version"])[0] >= 3:
        warn("Coprocessor firmware 3.x requires your own P4 application to use ESP-Hosted 3.x "
             "on the host side. Older (2.x) host applications cannot talk to a 3.x coprocessor.")

    # ---- build ----
    # 'auto' starts with the 2.x host (what most boards ship on the
    # coprocessor) and falls back to 3.x if the coprocessor does not answer.
    gens = ["2", "3"] if args.host_gen == "auto" else [args.host_gen]
    build_dirs: dict[str, Path] = {}

    def get_build(gen: str) -> Path:
        if gen not in build_dirs:
            build_dirs[gen] = build_firmware(idf, args, gen)
        return build_dirs[gen]

    if args.build_only:
        for gen in gens:
            info(f"Build complete: {get_build(gen)}")
        info(f"Coprocessor partition image: {blob_path} (flash at {hex(CP_FW_PARTITION_OFFSET)})")
        return
    get_build(gens[0])  # fail early on build problems, before touching the board

    base = ["--chip", "esp32p4", "-p", args.port, "-b", str(args.baud)]

    # ---- backup ----
    backup_file = None
    if args.backup:
        _, out = idf.esptool(*base, "flash_id", capture=True)
        size = parse_flash_size(out)
        if not size:
            die("Could not determine the flash size for the backup")
        BACKUP_DIR.mkdir(exist_ok=True)
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_file = BACKUP_DIR / f"p4_flash_backup_{stamp}_{size // (1024 * 1024)}MB.bin"
        info(f"Backing up {size // (1024 * 1024)} MB of flash to {backup_file} "
             "(this can take several minutes)...")
        idf.esptool(*base, "read_flash", "0", str(size), str(backup_file))
        if not backup_file.exists() or backup_file.stat().st_size != size:
            die("Backup file is incomplete; aborting before anything is written")
        info("Backup complete.")

    def flash_and_wait(gen: str, cp_blob: Path) -> int:
        build_dir = get_build(gen)
        info(f"Flashing updater firmware (ESP-Hosted {gen}.x host) and coprocessor image...")
        flash_args = (build_dir / "flash_args").read_text().split()
        # flash_args contains paths relative to the build dir; run esptool from there.
        rc, _ = idf.esptool(*base, "--before", "default_reset", "--after", "hard_reset",
                            "write_flash", *flash_args, hex(CP_FW_PARTITION_OFFSET), str(cp_blob),
                            cwd=build_dir, check=False)
        if rc != 0:
            if backup_file:
                warn(f"Flashing failed. Your backup is at {backup_file}")
            die("Flashing the updater failed")
        return monitor_until_result(idf, args.port, args.timeout)

    # ---- flash updater(s) and wait for the result ----
    rc = RC_NOCONN
    for i, gen in enumerate(gens):
        rc = flash_and_wait(gen, blob_path)
        if rc == RC_NOCONN and i + 1 < len(gens):
            warn(f"The coprocessor does not answer an ESP-Hosted {gen}.x host; "
                 f"retrying with a {gens[i + 1]}.x host.")
            continue
        if rc == RC_UNVERIFIED:
            # Crossed the 2.x <-> 3.x boundary: confirm with the other host generation.
            other = "3" if gen == "2" else "2"
            info(f"Update sent. Verifying with an ESP-Hosted {other}.x host...")
            verify_blob = WORK_DIR / "cp_fw_partition_verify.bin"
            verify_blob.write_bytes(build_cp_fw_blob(args.coprocessor, entry["version"],
                                                     fw_path.read_bytes(), force=False))
            rc = flash_and_wait(other, verify_blob)
            if rc == RC_NOCONN:
                rc = RC_WARN
        break

    ok = rc in (RC_OK, RC_WARN)
    if rc == RC_OK:
        info(f"Coprocessor successfully updated to {entry['version']}.")
    elif rc == RC_WARN:
        warn("Update was sent but could not be verified.")
    elif rc == RC_TIMEOUT:
        warn(f"No result seen within {args.timeout:.0f}s.")
    elif rc == RC_NOCONN:
        warn("The coprocessor did not answer. Check the board preset/pins, the P4 revision, "
             "and that the coprocessor runs ESP-Hosted firmware (try --debug).")
    else:
        warn("The updater reported a failure (see log above).")

    # ---- restore ----
    if backup_file:
        if not ok and not args.yes:
            if not ask_yes_no("The update did not succeed. Restore the backup anyway?", True):
                info(f"Backup kept at {backup_file}. Restore later with:\n"
                     f"  python updater.py --restore {backup_file} -p {args.port}")
                sys.exit(1)
        info("Restoring original flash contents...")
        idf.esptool(*base, "--after", "hard_reset", "write_flash", "0", str(backup_file))
        info(f"Original firmware restored (backup kept at {backup_file}).")
    elif rc == RC_OK and args.erase_updater:
        info(f"Erasing the updater from the ESP32-P4 flash (0x0-{hex(UPDATER_FLASH_SPAN)})...")
        rc_erase, _ = idf.esptool(*base, "--after", "hard_reset", "erase_region", "0",
                                  hex(UPDATER_FLASH_SPAN), check=False)
        if rc_erase == 0:
            info("Updater erased. The P4 has no application now; flash your own application.")
        else:
            warn("Erasing the updater failed; it is still on the board. Flash your own application "
                 "over it.")
    else:
        if args.erase_updater:
            info("The update did not fully succeed, so the updater was kept on the board.")
        info("The board is still running the updater firmware; flash your own application now.")

    sys.exit(0 if ok else 1)


# --------------------------------------------------------------------------- #
# Argument handling / interactive wizard
# --------------------------------------------------------------------------- #

def interactive(args, idf_probe) -> None:
    print("\n=== ESP32-P4 ESP-Hosted coprocessor updater ===")

    if not args.coprocessor:
        args.coprocessor = ask_choice("Which coprocessor does your board use?",
                                      [(k, v) for k, v in COPROCESSORS.items()], default=1)

    if not args.board:
        presets = BOARD_PRESETS[args.coprocessor]
        args.board = ask_choice("Board / SDIO wiring preset:",
                                [(k, v[0]) for k, v in presets.items()]
                                + [("custom", "Custom SDIO pins (enter GPIO numbers)")])
    if args.board == "custom" and not args.pins:
        print("\nEnter the P4 GPIOs wired to the coprocessor (SDIO slot 1, 4-bit):")
        args.pins = [ask_int(n.upper() if n != "reset" else "Coprocessor RESET/EN") for n in CUSTOM_PIN_NAMES]

    if not args.version:
        versions = sorted(fetch_manifest(args.coprocessor),
                          key=lambda v: version_key(v["version"]), reverse=True)
        layout = cp_layout(args)
        if layout:
            # Boards needing a local build only support versions cpbuild can build.
            versions = [v for v in versions if cpbuild.supported(v["version"])]

        def label(i: int, v: dict) -> str:
            text = v["version"] + ("  (latest)" if i == 0 else "")
            if layout and layout.get("gen") != version_key(v["version"])[0]:
                text += "  (built locally for this board)"
            return text

        args.version = ask_choice(
            f"Available {COPROCESSORS[args.coprocessor]} firmware versions:",
            [(v["version"], label(i, v)) for i, v in enumerate(versions)])

    if (args.coprocessor == "esp32c5" and not args.cp_layout and not args.cp_partitions
            and not cp_layout(args)):
        gen = version_key(args.version)[0] if args.version != "latest" else 3
        other = 3 if gen == 2 else 2
        args.cp_layout = ask_choice(
            "An OTA keeps the C5's bootloader and partition table as its original firmware left "
            "them:\n0xC000 with ESP-Hosted 2.x, 0x8000 with 3.x. Installing a version of the other "
            "generation needs\na local build for that layout. Which did this coprocessor ship with?",
            [("same", f"ESP-Hosted {gen}.x, or already updated to {gen}.x without problems "
                      "(use the prebuilt image)"),
             ("eh2-c5" if other == 2 else "eh3",
              f"ESP-Hosted {other}.x (build {args.version} locally for its layout)"),
             ("none", "Unknown (use the prebuilt image; see 'Recovering a bootlooping "
                      "coprocessor' in README.md if it fails)")])

    if not args.p4_rev:
        args.p4_rev = ask_choice(
            "Which ESP32-P4 chip revision does your board have?",
            [("prod", "Production silicon, revision v3.0 or newer"),
             ("pre", "Pre-production silicon, revision below v3.0 (v0.x / v1.x, early boards)")])

    if not args.build_only and not args.port:
        ports = list_serial_ports(idf_probe())
        if ports:
            args.port = ask_choice("Serial port of the ESP32-P4:",
                                   [(d, f"{d}  {desc}") for d, desc in ports])
        else:
            args.port = input("\nSerial port of the ESP32-P4 (e.g. COM5 or /dev/ttyUSB0): ").strip()

    if not args.build_only and args.backup is None:
        args.backup = ask_yes_no(
            "Back up the current ESP32-P4 flash and restore it after the update?\n"
            "(Recommended if you want to keep your existing application. Not possible with flash "
            "encryption enabled.)", True)

    if not args.build_only and not args.backup and args.erase_updater is None:
        args.erase_updater = ask_yes_no(
            "Erase the updater from the ESP32-P4 flash once the update has succeeded?\n"
            "(Otherwise the board keeps running the updater until you flash your own application.)",
            False)

    print("\nSummary:")
    print(f"  Coprocessor : {COPROCESSORS[args.coprocessor]}, firmware {args.version}")
    print(f"  ESP32-P4    : {'pre-production (<v3.0)' if args.p4_rev == 'pre' else 'production (>=v3.0)'}")
    print(f"  Board       : {args.board}" + (f" pins={args.pins}" if args.board == "custom" else ""))
    layout = cp_layout(args)
    if layout:
        print(f"  CP layout   : " + (layout.get("label")
                                     or f"table at {layout['offset']} ({Path(layout['csv']).name})"))
    if not args.build_only:
        print(f"  Port        : {args.port}")
        print(f"  Backup      : {'yes, restore afterwards' if args.backup else 'no (existing app is lost)'}")
        if not args.backup:
            print(f"  Updater     : {'erase after a successful update' if args.erase_updater else 'keep on the board'}")
    if not ask_yes_no("Proceed?", True):
        sys.exit(0)


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Update the ESP-Hosted coprocessor (ESP32-C5/C6) of an ESP32-P4 board.",
        epilog="Run with no options for an interactive wizard.")
    ap.add_argument("-c", "--coprocessor", choices=list(COPROCESSORS), help="coprocessor chip")
    ap.add_argument("-v", "--version", help="coprocessor firmware version, or 'latest'")
    ap.add_argument("--list-versions", action="store_true",
                    help="list available firmware versions for --coprocessor and exit")
    ap.add_argument("-r", "--p4-rev", choices=["prod", "pre"],
                    help="ESP32-P4 silicon: 'prod' (>= v3.0) or 'pre' (< v3.0, pre-production)")
    ap.add_argument("-b", "--board", help="board preset (see --list-boards) or 'custom'")
    ap.add_argument("--list-boards", action="store_true", help="list board presets and exit")
    ap.add_argument("--pins", type=int, nargs=7, metavar=("CLK", "CMD", "D0", "D1", "D2", "D3", "RESET"),
                    help="SDIO GPIOs for --board custom")
    ap.add_argument("-p", "--port", help="serial port of the ESP32-P4")
    ap.add_argument("--baud", type=int, default=460800, help="flashing baud rate (default 460800)")
    bk = ap.add_mutually_exclusive_group()
    bk.add_argument("--backup", dest="backup", action="store_true", default=None,
                    help="back up the P4 flash first and restore it afterwards")
    bk.add_argument("--no-backup", dest="backup", action="store_false",
                    help="do not back up; the existing P4 application will be lost")
    er = ap.add_mutually_exclusive_group()
    er.add_argument("--erase-updater", dest="erase_updater", action="store_true", default=None,
                    help="without --backup: erase the updater from the P4 flash after a successful "
                         "update")
    er.add_argument("--keep-updater", dest="erase_updater", action="store_false",
                    help="leave the updater on the P4 after the update (default without the wizard)")
    ap.add_argument("--force", action="store_true",
                    help="reflash even if the coprocessor already runs the chosen version")
    ap.add_argument("--build-only", action="store_true", help="only build, do not flash")
    ap.add_argument("--cp-partitions", metavar="CSV",
                    help="partition table CSV of the coprocessor, when it differs from the default "
                         "layout: builds the coprocessor firmware locally for it")
    ap.add_argument("--cp-table-offset", metavar="HEX",
                    help="flash offset of the coprocessor's partition table (e.g. 0xC000), "
                         "used with --cp-partitions")
    ap.add_argument("--cp-layout", choices=list(CP_STOCK_LAYOUTS) + ["none"],
                    help="stock layout the coprocessor shipped with, when installing a version of the "
                         "other ESP-Hosted generation on an ESP32-C5: 'eh2-c5' (table at 0xC000) or "
                         "'eh3' (0x8000). Builds the firmware locally when needed")
    ap.add_argument("--host-gen", choices=["auto", "2", "3"], default="auto",
                    help="ESP-Hosted host generation for the updater; must suit the firmware the "
                         "coprocessor runs now. 'auto' tries 2.x, then 3.x (default)")
    ap.add_argument("--debug", action="store_true",
                    help="build the updater with verbose ESP-Hosted logs (for troubleshooting)")
    ap.add_argument("--restore", metavar="BACKUP_BIN",
                    help="only write a previously made backup back to the P4 (needs --port)")
    ap.add_argument("--sdkconfig-extra", help="extra sdkconfig fragment (e.g. for SPI transports)")
    ap.add_argument("--idf-path", help="ESP-IDF to use (default: exported env or newest EIM install)")
    ap.add_argument("--timeout", type=float, default=300, help="seconds to wait for the result")
    ap.add_argument("-y", "--yes", action="store_true", help="never prompt (fail if info is missing)")
    args = ap.parse_args()

    if args.list_boards:
        for chip, presets in BOARD_PRESETS.items():
            print(f"{COPROCESSORS[chip]}:")
            for k, (label, _) in presets.items():
                print(f"  {k:16} {label}")
        print("Any:\n  custom           custom SDIO pins via --pins")
        return
    if args.list_versions:
        if not args.coprocessor:
            die("--list-versions needs --coprocessor")
        for v in sorted(fetch_manifest(args.coprocessor), key=lambda v: version_key(v["version"]),
                        reverse=True):
            print(v["version"])
        return

    idf_cache: list[Idf] = []

    def idf_probe() -> Idf:
        if not idf_cache:
            idf_cache.append(locate_idf(args))
        return idf_cache[0]

    if args.restore:
        backup = Path(args.restore)
        if not backup.is_file():
            die(f"Backup file not found: {backup}")
        if not args.port:
            die("--restore needs --port")
        info(f"Restoring {backup} to the ESP32-P4 on {args.port}...")
        idf_probe().esptool("--chip", "esp32p4", "-p", args.port, "-b", str(args.baud),
                            "--after", "hard_reset", "write_flash", "0", str(backup))
        info("Restore complete.")
        return

    missing = (not args.coprocessor or not args.version or not args.p4_rev or not args.board
               or (not args.build_only and (not args.port or args.backup is None)))
    if missing:
        if args.yes or not sys.stdin.isatty():
            die("Missing options; required: --coprocessor --version --p4-rev --board "
                "and (unless --build-only) --port and --backup/--no-backup")
        interactive(args, idf_probe)

    if args.board != "custom" and args.board not in BOARD_PRESETS[args.coprocessor]:
        die(f"Unknown board '{args.board}' for {args.coprocessor}; see --list-boards")
    if args.board == "custom" and not args.pins:
        die("--board custom requires --pins CLK CMD D0 D1 D2 D3 RESET")

    run(args, idf_probe())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
        die("Interrupted", 130)
