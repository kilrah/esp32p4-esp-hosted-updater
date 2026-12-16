"""
Local builds of the ESP-Hosted coprocessor firmware for boards whose
coprocessor does not use the default partition layout.

The prebuilt esphome images read the partition table at 0x8000. A coprocessor
whose bootloader keeps it elsewhere (e.g. 0xC000 on the Waveshare
ESP32-P4-NANO-WIFI6-DB) bootloops after an OTA to such an image. This module
rebuilds the same firmware with the board's real partition table and offset,
following esphome's CI recipe
(https://github.com/esphome/esp-hosted-firmware/blob/main/.github/workflows/build.yml):

ESP-Hosted 3.x (3.0.6 and newer):
  1. project from espressif/esp_hosted==<ver>:bluetooth/esp_hosted_nimble/bleprph_wifi_coex/cp
  2. esphome's ESP-NOW overlay as components/esp_now_hosted
  3. WPA2 Enterprise on, size optimisation, version.txt = <ver>

ESP-Hosted 2.x:
  1. project from espressif/esp_hosted==<ver>:slave
  2. esphome's ESP-NOW overlay spliced into main/ (as its apply-overlay.sh does;
     skipped on releases whose CustomRpc API predates it)
  3. size optimisation

Both: plus a board fragment: custom partition CSV + CONFIG_PARTITION_TABLE_OFFSET.

3.0.0-3.0.5 cannot be built (no coprocessor example; same limit as esphome's CI).
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import urllib.request
import zipfile
from pathlib import Path

# esphome/esp-hosted-firmware commit providing slave-overlay/ (Apache-2.0).
ESPHOME_FW_COMMIT = "037983843fbb118c8852de2a3a5aeaa6fba306ef"
ESPHOME_FW_ZIP = f"https://codeload.github.com/esphome/esp-hosted-firmware/zip/{ESPHOME_FW_COMMIT}"
CP_EXAMPLES = {2: "slave", 3: "bluetooth/esp_hosted_nimble/bleprph_wifi_coex/cp"}
MIN_VERSION_3X = (3, 0, 6)
# Bump a generation's revision when its recipe changes, to invalidate cached builds.
RECIPE_REV = {2: "1", 3: "2"}
OVERLAY_MARKER = "esp-now-hosted overlay (added by updater cpbuild.py)"


class BuildError(Exception):
    pass


def _vtuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def _major(version: str) -> int:
    return _vtuple(version)[0]


def supported(version: str) -> bool:
    v = _vtuple(version)
    return v[0] == 2 or v >= MIN_VERSION_3X


def _fetch_overlay(cache_dir: Path) -> Path:
    dest = cache_dir / f"esphome-overlay-{ESPHOME_FW_COMMIT[:12]}"
    if (dest / "CMakeLists.txt").exists():
        return dest
    req = urllib.request.Request(ESPHOME_FW_ZIP, headers={"User-Agent": "esp32p4-esp-hosted-updater"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = resp.read()
    tmp = dest.with_suffix(".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in zf.namelist():
            parts = name.split("/", 1)
            if len(parts) == 2 and parts[1].startswith("slave-overlay/") and not name.endswith("/"):
                rel = parts[1][len("slave-overlay/"):]
                out = tmp / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(zf.read(name))
    if not (tmp / "CMakeLists.txt").exists():
        raise BuildError("esphome overlay not found in the downloaded archive")
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    return dest


def _min_app_slot(csv: Path) -> int:
    sizes = []
    for line in csv.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        f = [x.strip() for x in line.split(",")]
        if len(f) >= 5 and f[1] == "app":
            m = re.fullmatch(r"(0x[0-9a-fA-F]+|\d+)([KM]?)", f[4])
            if m:
                n = int(m.group(1), 0) * {"": 1, "K": 1024, "M": 1024 * 1024}[m.group(2)]
                sizes.append(n)
    if not sizes:
        raise BuildError(f"no app partitions in {csv}")
    return min(sizes)


def _splice_overlay_2x(project: Path, overlay: Path, log) -> None:
    """Port of esphome's apply-overlay.sh: the 2.x slave example keeps the
    CustomRpc API private to main/, so the overlay sources go there."""
    main = project / "main"
    cmake = main / "CMakeLists.txt"
    text = cmake.read_text(encoding="utf-8", errors="replace")
    gate = "if(CONFIG_ESP_HOSTED_ENABLE_PEER_DATA_TRANSFER)"
    header = main / "esp_hosted_peer_data.h"
    # The overlay uses the callback API with a context pointer; older 2.x
    # releases (e.g. 2.9.3) have CustomRpc without it. esphome's prebuilt
    # images of those releases predate the overlay, so they lack ESP-NOW too.
    api = re.search(r"esp_hosted_register_custom_callback\s*\([^;]*local_context",
                    header.read_text(encoding="utf-8", errors="replace")) if header.exists() else None
    if gate not in text or not api:
        log("This ESP-Hosted version lacks the CustomRpc API esphome's ESP-NOW overlay "
            "needs; building without it (as esphome's prebuilt image of it)")
        return
    for name in ("esp_now_hosted_slave.c", "esp_now_hosted_slave.h", "esp_now_hosted_rpc.h"):
        shutil.copy(overlay / name, main / name)
    text = text.replace(gate, gate + "\n\tlist(APPEND COMPONENT_SRCS esp_now_hosted_slave.c)", 1)
    # Nothing references the self-registering overlay; keep the linker from dropping it.
    text += (f"\n# --- {OVERLAY_MARKER} ---\n"
             'target_link_libraries(${COMPONENT_LIB} INTERFACE "-u esp_now_hosted_slave_init")\n')
    cmake.write_text(text, encoding="utf-8")
    with (project / "sdkconfig.defaults").open("a", encoding="utf-8") as fh:
        fh.write(f"\n# --- {OVERLAY_MARKER} ---\n"
                 "CONFIG_ESP_HOSTED_ENABLE_PEER_DATA_TRANSFER=y\n"
                 "CONFIG_ESP_HOSTED_MAX_CUSTOM_MSG_HANDLERS=8\n")


def _fix_mempool_clash_2x(project: Path, log) -> None:
    """2.x up to 2.12.3 carries main/mempool_ll.c, a private copy of NimBLE's
    os_mempool. Newer ESP-IDF 5.5.x releases always link the bt component's own
    copy, so the link fails with 'multiple definition of os_mempool_init'.
    Rename the private copy within main/ (it has its own header and structs and
    only main/ calls it); the firmware keeps using its own implementation."""
    src = project / "main" / "mempool_ll.c"
    if not src.exists():
        return
    names = sorted(set(re.findall(r"^(os_mem(?:pool|block)_\w+)\s*\(", src.read_text(encoding="utf-8", errors="replace"), re.M)))
    if not names:
        return
    defs = " ".join(f"{n}=eh_{n}" for n in names)
    with (project / "main" / "CMakeLists.txt").open("a", encoding="utf-8") as fh:
        fh.write("\n# --- added by updater cpbuild.py: keep the private os_mempool copy apart from bt's ---\n"
                 f"target_compile_definitions(${{COMPONENT_LIB}} PRIVATE {defs})\n")
    log(f"Renamed the firmware's private os_mempool copy ({len(names)} functions) to avoid "
        "clashing with ESP-IDF's bt component")


def _edit_defaults(project: Path, version: str) -> None:
    defaults = project / "sdkconfig.defaults"
    if _major(version) >= 3:
        # WPA2 Enterprise (esphome sends EAP RPCs when 'eap:' is configured)
        lines = [l for l in defaults.read_text(encoding="utf-8", errors="replace").splitlines()
                 if not l.startswith("CONFIG_ESP_WIFI_ENTERPRISE_SUPPORT=")]
        lines += ["CONFIG_ESP_WIFI_ENTERPRISE_SUPPORT=y", "CONFIG_ESP_HOSTED_CP_FEAT_WIFI_EXT_ENT=y"]
        defaults.write_text("\n".join(lines) + "\n", encoding="utf-8")
    # Optimise for size in every defaults file
    for f in project.glob("sdkconfig.defaults*"):
        kept = [l for l in f.read_text(encoding="utf-8", errors="replace").splitlines()
                if not re.match(r"CONFIG_COMPILER_OPTIMIZATION_(PERF|SIZE|DEBUG|NONE)=", l)]
        f.write_text("\n".join(kept) + "\n", encoding="utf-8")
    with defaults.open("a", encoding="utf-8") as fh:
        fh.write("\nCONFIG_COMPILER_OPTIMIZATION_SIZE=y\n")
    # 3.x sets no version (the image would say "1"); 2.x takes it from
    # main/esp_hosted_coprocessor_fw_ver.h and ignores this file.
    (project / "version.txt").write_text(version, encoding="utf-8")


def _pin_component(project: Path, version: str) -> None:
    """The example's manifest asks for esp_hosted '*', which the component
    manager may resolve to an older release (3.1.0 came out as 3.0.10)."""
    manifest = project / "main" / "idf_component.yml"
    text = manifest.read_text(encoding="utf-8", errors="replace")
    new, n = re.subn(r"(espressif/esp_hosted:\s*\n\s*version:\s*)\S+",
                     lambda m: f"{m.group(1)}'=={version}'", text)
    if n != 1:
        raise BuildError(f"could not pin esp_hosted in {manifest}")
    manifest.write_text(new, encoding="utf-8")


def _resolved_version(project: Path) -> str:
    manifest = project / "managed_components" / "espressif__esp_hosted" / "idf_component.yml"
    m = re.search(r"^version:\s*['\"]?([^'\"\s]+)", manifest.read_text(encoding="utf-8", errors="replace"), re.M)
    return m.group(1) if m else "?"


def _example_version(project: Path) -> str:
    """Version of a 2.x slave example, from the header its CMakeLists reads."""
    hdr = (project / "main" / "esp_hosted_coprocessor_fw_ver.h").read_text(encoding="utf-8", errors="replace")
    parts = [re.search(rf"PROJECT_VERSION_{p}_1\s+(\d+)", hdr) for p in ("MAJOR", "MINOR", "PATCH")]
    return ".".join(m.group(1) for m in parts) if all(parts) else "?"


def build(idf, chip: str, version: str, layout: dict, work_dir: Path, log) -> dict:
    """Build the coprocessor firmware. layout = {"name", "csv": Path, "offset": "0xC000"}.

    Returns {"app": Path, "factory": Path}. Results are cached per chip,
    version, layout and recipe revision.
    """
    if not supported(version):
        raise BuildError(f"local coprocessor builds need ESP-Hosted 2.x or >= "
                         f"{'.'.join(map(str, MIN_VERSION_3X))} (got {version})")
    gen = _major(version)
    csv = Path(layout["csv"])
    offset = layout["offset"]
    key = hashlib.sha256(
        b"|".join([chip.encode(), version.encode(), offset.encode(), csv.read_bytes(),
                   RECIPE_REV[gen].encode(), ESPHOME_FW_COMMIT.encode(),
                   ".".join(map(str, idf.version or ())).encode()])).hexdigest()[:12]
    root = work_dir / "cp-builds" / f"{chip}-{version}-{layout['name']}-{key}"
    out_app = root / f"network_adapter_{chip}.bin"
    out_factory = root / f"network_adapter_{chip}.factory.bin"
    if out_app.exists() and out_factory.exists():
        log(f"Using cached coprocessor build {root.name}")
        return {"app": out_app, "factory": out_factory}

    overlay = _fetch_overlay(work_dir)
    project = root / "project"
    shutil.rmtree(project, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)

    log(f"Building ESP-Hosted {version} coprocessor firmware for {chip} "
        f"(partition table at {offset}) - the first build takes several minutes")
    idf.idf_py("create-project-from-example", "--path", str(project),
               f"espressif/esp_hosted=={version}:{CP_EXAMPLES[gen]}")
    if gen >= 3:
        shutil.copytree(overlay, project / "components" / "esp_now_hosted")
        _pin_component(project, version)
    else:
        # The 2.x slave example carries the firmware itself, no esp_hosted dependency.
        if _example_version(project) != version:
            raise BuildError(f"downloaded slave example is {_example_version(project)}, "
                             f"expected {version}")
        _splice_overlay_2x(project, overlay, log)
        _fix_mempool_clash_2x(project, log)
    _edit_defaults(project, version)

    shutil.copy(csv, project / "partitions_board.csv")
    board_cfg = project / "sdkconfig.board"
    board_cfg.write_text("\n".join([
        "CONFIG_PARTITION_TABLE_CUSTOM=y",
        'CONFIG_PARTITION_TABLE_CUSTOM_FILENAME="partitions_board.csv"',
        'CONFIG_PARTITION_TABLE_FILENAME="partitions_board.csv"',
        f"CONFIG_PARTITION_TABLE_OFFSET={offset}",
    ]) + "\n")

    build_dir = project / "build"
    # Applied last, so the board fragment overrides sdkconfig.defaults.<target>.
    idf.idf_py("-C", str(project), "-B", str(build_dir), f"-DIDF_TARGET={chip}",
               f"-DSDKCONFIG_DEFAULTS={project / 'sdkconfig.defaults'};{board_cfg}", "build")
    idf.idf_py("-C", str(project), "-B", str(build_dir), "merge-bin", "-o", "factory.bin")

    if gen >= 3:
        resolved = _resolved_version(project)
        if resolved != version:
            raise BuildError(f"component manager used esp_hosted {resolved}, expected {version}")

    cfg = (project / "sdkconfig").read_text(encoding="utf-8", errors="replace")
    if f"CONFIG_PARTITION_TABLE_OFFSET={offset}".lower() not in cfg.lower():
        raise BuildError("the partition table offset did not apply")

    desc = json.loads((build_dir / "project_description.json").read_text(encoding="utf-8", errors="replace"))
    app = (build_dir / desc["app_bin"]).read_bytes()
    img_version = app[48:80].split(b"\0", 1)[0].decode(errors="replace")
    if img_version != version:
        raise BuildError(f"built image reports version '{img_version}', expected '{version}'")
    slot = _min_app_slot(csv)
    if len(app) > slot:
        raise BuildError(f"image ({len(app)} bytes) does not fit the {slot}-byte update slot")
    log(f"Coprocessor image: {len(app)} bytes, update slot {slot} bytes "
        f"({(slot - len(app)) * 100 // slot}% free)")

    out_app.write_bytes(app)
    shutil.copy(build_dir / "factory.bin", out_factory)
    return {"app": out_app, "factory": out_factory}
