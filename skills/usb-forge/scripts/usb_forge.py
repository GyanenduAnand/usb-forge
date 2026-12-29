#!/usr/bin/env python3
"""usb-forge: Safe USB inspection, ISO analysis, checksum verification, and planning CLI.

Zero external dependencies (Python 3.10+ stdlib only).
NEVER performs destructive disk operations directly — outputs verified dry-run plans
and optional autounattend.xml files for review before running the guarded flash script.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

FAT32_MAX_FILE_BYTES = 4 * 1024 * 1024 * 1024 - 1  # 4 GiB - 1 byte
DEFAULT_MAX_USB_BYTES = 256 * 1024 * 1024 * 1024   # 256 GiB safety cap against backup HDDs
ISO_SECTOR_SIZE = 2048
MIN_USB_OVERHEAD_BYTES = 128 * 1024 * 1024         # 128 MiB headroom above ISO size


@dataclass
class DiskCandidate:
    number: int
    friendly_name: str
    serial_number: str
    bus_type: str
    size_bytes: int
    is_system: bool
    is_boot: bool
    is_offline: bool
    is_read_only: bool
    drive_letters: list[str]
    partition_style: str = ""
    media_type: str = ""

    @property
    def size_gb(self) -> float:
        return round(self.size_bytes / (1024**3), 2)


def evaluate_disk_safety(
    disk: DiskCandidate,
    *,
    min_size_bytes: int = 0,
    max_usb_bytes: int = DEFAULT_MAX_USB_BYTES,
    allow_large_usb: bool = False,
    system_drive_letter: str | None = None,
) -> tuple[bool, list[str]]:
    """Return (is_safe, block_reasons) for a disk candidate.

    All checks are fail-closed: any system/boot/non-USB/OS-letter disk is rejected.
    """
    reasons: list[str] = []
    sys_letter = (system_drive_letter or os.environ.get("SystemDrive", "C:")).rstrip(":\\/").upper()

    if disk.bus_type.strip().upper() != "USB":
        reasons.append(f"bus_type is '{disk.bus_type}', not USB")
    if disk.is_system:
        reasons.append("marked as system disk")
    if disk.is_boot:
        reasons.append("marked as boot disk")
    if disk.is_offline:
        reasons.append("disk is offline")
    if disk.is_read_only:
        reasons.append("disk is read-only")
    if any(letter.rstrip(":\\/").upper() == sys_letter for letter in disk.drive_letters):
        reasons.append(f"contains system drive ({sys_letter}:)")
    if disk.size_bytes <= 0:
        reasons.append("invalid or zero disk size")
    if min_size_bytes > 0 and disk.size_bytes < min_size_bytes:
        need_gb = min_size_bytes / (1024**3)
        reasons.append(f"too small ({disk.size_gb:.2f} GiB < {need_gb:.2f} GiB required)")
    if not allow_large_usb and disk.size_bytes > max_usb_bytes:
        cap_gb = max_usb_bytes / (1024**3)
        reasons.append(
            f"exceeds {cap_gb:.0f} GiB safety cap (possible external backup HDD; pass --allow-large-usb if intentional)"
        )

    return (len(reasons) == 0, reasons)


def _powershell_run(command: str) -> str:
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"PowerShell failed ({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def _powershell_json(command: str) -> Any:
    raw = _powershell_run(command).strip()
    if not raw:
        return []
    return json.loads(raw)


def list_windows_disks() -> list[DiskCandidate]:
    ps = r"""
$disks = Get-Disk | Sort-Object Number
$out = foreach ($d in $disks) {
    $parts = Get-Partition -DiskNumber $d.Number -ErrorAction SilentlyContinue
    $letters = @($parts | Where-Object { $_.DriveLetter } | ForEach-Object { [string]$_.DriveLetter })
    [PSCustomObject]@{
        number          = [int]$d.Number
        friendly_name   = [string]$d.FriendlyName
        serial_number   = ([string]$d.SerialNumber).Trim()
        bus_type        = [string]$d.BusType
        size_bytes      = [int64]$d.Size
        is_system       = [bool]$d.IsSystem
        is_boot         = [bool]$d.IsBoot
        is_offline      = [bool]$d.IsOffline
        is_read_only    = [bool]$d.IsReadOnly
        drive_letters   = $letters
        partition_style = [string]$d.PartitionStyle
        media_type      = [string]$d.MediaType
    }
}
@($out) | ConvertTo-Json -Depth 4 -Compress
"""
    data = _powershell_json(ps)
    if isinstance(data, dict):
        data = [data]
    return [DiskCandidate(**row) for row in data]


def format_size(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{num_bytes} B"


def default_iso_search_dirs() -> list[Path]:
    home = Path.home()
    candidates = [home / "Downloads", home / "Desktop", home / "Documents"]
    return [p for p in candidates if p.is_dir()]


def find_isos(dirs: list[Path], max_depth: int = 2) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for base in dirs:
        if not base.is_dir():
            continue
        base_resolved = base.resolve()
        for root, subdirs, files in os.walk(base_resolved):
            rel_depth = len(Path(root).relative_to(base_resolved).parts)
            if rel_depth >= max_depth:
                subdirs[:] = []
            for fname in files:
                if not fname.lower().endswith(".iso"):
                    continue
                p = Path(root) / fname
                rp = p.resolve()
                if rp in seen:
                    continue
                seen.add(rp)
                try:
                    info = classify_iso(inspect_iso_header(rp))
                    found.append(info)
                except OSError:
                    continue
    found.sort(key=lambda x: x["name"].lower())
    return found


def pick_iso_windows_dialog() -> str | None:
    """Open native Windows File Explorer picker dialog to select an ISO file."""
    ps = r"""
Add-Type -AssemblyName System.Windows.Forms
$dlg = New-Object System.Windows.Forms.OpenFileDialog
$dlg.Title = "Select Windows or Linux ISO Image"
$dlg.Filter = "ISO Images (*.iso)|*.iso|All Files (*.*)|*.*"
$dlg.InitialDirectory = [Environment]::GetFolderPath('UserProfile') + '\Downloads'
if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
    Write-Output $dlg.FileName
}
"""
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-Command", ps],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to open file picker: {proc.stderr.strip()}")
    chosen = proc.stdout.strip()
    return chosen or None


def compute_sha256(path: Path, chunk_size: int = 4 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def parse_expected_hash(expected: str | None, checksum_file: Path | None, target_name: str) -> str | None:
    if expected:
        cleaned = expected.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", cleaned):
            raise ValueError("Expected SHA-256 hash must be exactly 64 hexadecimal characters.")
        return cleaned

    if checksum_file:
        text = checksum_file.read_text(encoding="utf-8", errors="replace")
        entries: list[tuple[str, str]] = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+)$", stripped)
            if m:
                entries.append((m.group(1).lower(), Path(m.group(2).strip()).name))
            elif re.fullmatch(r"[0-9a-fA-F]{64}", stripped):
                entries.append((stripped.lower(), ""))

        for h, fname in entries:
            if fname and fname.lower() == target_name.lower():
                return h
        if len(entries) == 1:
            return entries[0][0]
        raise ValueError(f"Could not find SHA-256 entry for '{target_name}' in {checksum_file}")

    return None


def parse_dism_wim_info(dism_output: str) -> list[dict[str, Any]]:
    """Parse `dism /Get-WimInfo /WimFile:...` output into structured edition entries."""
    editions: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for raw_line in dism_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_idx = re.match(r"^Index\s*:\s*(\d+)$", line, re.IGNORECASE)
        if m_idx:
            if current.get("index"):
                editions.append(current)
            current = {"index": int(m_idx.group(1)), "name": "", "description": "", "size": ""}
            continue
        if not current:
            continue
        m_name = re.match(r"^Name\s*:\s*(.+)$", line, re.IGNORECASE)
        if m_name:
            current["name"] = m_name.group(1).strip()
            continue
        m_desc = re.match(r"^Description\s*:\s*(.+)$", line, re.IGNORECASE)
        if m_desc:
            current["description"] = m_desc.group(1).strip()
            continue
        m_size = re.match(r"^Size\s*:\s*(.+)$", line, re.IGNORECASE)
        if m_size:
            current["size"] = m_size.group(1).strip()
    if current.get("index"):
        editions.append(current)
    return editions


def parse_wim_xml(xml_text: str) -> list[dict[str, Any]]:
    """Parse UTF-16LE XML metadata stored inside a WIM/ESD MSWIM header."""
    cleaned = xml_text.lstrip("\ufeff").strip()
    if not cleaned:
        return []
    root = ET.fromstring(cleaned)
    editions: list[dict[str, Any]] = []
    for img in root.findall(".//IMAGE"):
        idx_raw = img.attrib.get("INDEX", "").strip()
        if not idx_raw.isdigit():
            continue
        name = (img.findtext("NAME") or img.findtext("DISPLAYNAME") or "").strip()
        desc = (img.findtext("DESCRIPTION") or img.findtext("DISPLAYDESCRIPTION") or "").strip()
        total_bytes_raw = (img.findtext("TOTALBYTES") or "").strip()
        size_label = format_size(int(total_bytes_raw)) if total_bytes_raw.isdigit() else ""
        editions.append(
            {
                "index": int(idx_raw),
                "name": name,
                "description": desc,
                "size": size_label,
            }
        )
    editions.sort(key=lambda e: e["index"])
    return editions


def list_windows_editions(iso_path: Path) -> dict[str, Any]:
    """Mount a Windows ISO read-only and read WIM/ESD XML metadata without requiring Admin."""
    escaped = str(iso_path.resolve()).replace("'", "''")
    ps = f"""
$img = Mount-DiskImage -ImagePath '{escaped}' -Access ReadOnly -PassThru -ErrorAction Stop
try {{
    Start-Sleep -Milliseconds 300
    $vol = $img | Get-Volume | Where-Object {{ $_.DriveLetter }} | Select-Object -First 1
    if (-not $vol) {{ throw "Mounted ISO has no drive letter." }}
    $root = "$($vol.DriveLetter):\\"
    $wim = Join-Path $root 'sources\\install.wim'
    $esd = Join-Path $root 'sources\\install.esd'
    $target = if (Test-Path -LiteralPath $wim) {{ $wim }} elseif (Test-Path -LiteralPath $esd) {{ $esd }} else {{ '' }}
    if (-not $target) {{ throw "No sources\\install.wim or sources\\install.esd found. Is this a Windows ISO?" }}
    $fs = [System.IO.File]::Open($target, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read)
    try {{
        $hdr = New-Object byte[] 208
        [void]$fs.Read($hdr, 0, 208)
        $magic = [System.Text.Encoding]::ASCII.GetString($hdr, 0, 5)
        if ($magic -ne 'MSWIM') {{ throw "Unexpected WIM/ESD header magic: $magic" }}
        $xmlSize = [int64]([BitConverter]::ToUInt64($hdr, 72) -band 0x00FFFFFFFFFFFFFFL)
        $xmlOff = [BitConverter]::ToInt64($hdr, 80)
        if ($xmlSize -le 0 -or $xmlOff -le 0) {{ throw "Invalid WIM/ESD XML metadata offset." }}
        [void]$fs.Seek($xmlOff, [System.IO.SeekOrigin]::Begin)
        $xbytes = New-Object byte[] $xmlSize
        [void]$fs.Read($xbytes, 0, [int]$xmlSize)
        $xmlText = [System.Text.Encoding]::Unicode.GetString($xbytes).TrimStart([char]0xFEFF)
    }} finally {{
        $fs.Close()
    }}
    [PSCustomObject]@{{
        image_file = if ($target -eq $wim) {{ 'sources\\install.wim' }} else {{ 'sources\\install.esd' }}
        xml_text   = $xmlText
    }} | ConvertTo-Json -Depth 2 -Compress
}} finally {{
    Dismount-DiskImage -ImagePath '{escaped}' -ErrorAction SilentlyContinue | Out-Null
}}
"""
    payload = _powershell_json(ps)
    editions = parse_wim_xml(payload.get("xml_text", ""))
    return {
        "iso": str(iso_path.resolve()),
        "image_file": payload.get("image_file", ""),
        "editions": editions,
    }


def inspect_iso_header(iso_path: Path) -> dict[str, Any]:
    """Read ISO 9660 / UDF descriptors directly without mounting."""
    size_bytes = iso_path.stat().st_size
    info: dict[str, Any] = {
        "path": str(iso_path.resolve()),
        "name": iso_path.name,
        "size_bytes": size_bytes,
        "size_human": format_size(size_bytes),
        "is_iso9660": False,
        "is_udf": False,
        "volume_id": "",
        "publisher_id": "",
        "system_id": "",
        "detected_os_family": "unknown",
        "boot_hint": "unknown",
    }

    with iso_path.open("rb") as fh:
        fh.seek(16 * ISO_SECTOR_SIZE)
        pvd = fh.read(ISO_SECTOR_SIZE)
        if len(pvd) >= 512 and pvd[0:1] == b"\x01" and pvd[1:6] == b"CD001" and pvd[6:7] == b"\x01":
            info["is_iso9660"] = True
            info["system_id"] = pvd[8:40].decode("ascii", errors="ignore").strip()
            info["volume_id"] = pvd[40:72].decode("ascii", errors="ignore").strip()
            info["publisher_id"] = pvd[318:446].decode("ascii", errors="ignore").strip()

        has_el_torito = False
        for sector in range(16, 32):
            fh.seek(sector * ISO_SECTOR_SIZE)
            block = fh.read(ISO_SECTOR_SIZE)
            if len(block) < 7:
                break
            if block[0:1] == b"\x00" and block[1:6] == b"CD001" and b"EL TORITO SPECIFICATION" in block[7:72]:
                has_el_torito = True
            if block[1:6] in (b"BEA01", b"NSR02", b"NSR03", b"TEA01"):
                info["is_udf"] = True

    if has_el_torito:
        info["boot_hint"] = "el-torito"

    hint_text = " ".join([info["volume_id"], info["publisher_id"], info["name"]]).lower()
    if any(k in hint_text for k in ("ccc_", "cena_", "ccsa_", "win10", "win11", "windows", "microsoft")):
        info["detected_os_family"] = "windows"
    elif any(
        k in hint_text
        for k in (
            "ubuntu",
            "debian",
            "fedora",
            "arch",
            "linux",
            "mint",
            "pop",
            "manjaro",
            "kali",
            "zorin",
            "opensuse",
            "cachyos",
            "bazzite",
            "nixos",
            "alpine",
            "rocky",
            "alma",
        )
    ):
        info["detected_os_family"] = "linux"

    return info


def deep_inspect_windows(iso_path: Path) -> dict[str, Any]:
    """Mount ISO read-only on Windows to inspect UEFI boot files and large WIM/ESD images."""
    escaped = str(iso_path.resolve()).replace("'", "''")
    ps = f"""
$img = Mount-DiskImage -ImagePath '{escaped}' -Access ReadOnly -PassThru -ErrorAction Stop
try {{
    Start-Sleep -Milliseconds 300
    $vol = $img | Get-Volume | Where-Object {{ $_.DriveLetter }} | Select-Object -First 1
    if (-not $vol) {{ throw "Mounted ISO has no drive letter." }}
    $root = "$($vol.DriveLetter):\\"
    $files = Get-ChildItem -LiteralPath $root -Recurse -File -ErrorAction SilentlyContinue
    $largest = $files | Sort-Object Length -Descending | Select-Object -First 1
    $hasUefi = Test-Path (Join-Path $root 'efi\\boot\\bootx64.efi')
    $hasSetupExe = Test-Path (Join-Path $root 'setup.exe')
    $installWim = Join-Path $root 'sources\\install.wim'
    $installEsd = Join-Path $root 'sources\\install.esd'
    $hasWim = Test-Path $installWim
    $hasEsd = Test-Path $installEsd
    $wimBytes = if ($hasWim) {{ (Get-Item -LiteralPath $installWim).Length }} else {{ 0 }}
    $esdBytes = if ($hasEsd) {{ (Get-Item -LiteralPath $installEsd).Length }} else {{ 0 }}
    $hasCasper = Test-Path (Join-Path $root 'casper')
    $hasIsolinux = (Test-Path (Join-Path $root 'isolinux')) -or (Test-Path (Join-Path $root 'boot\\grub'))
    $hasDiskInfo = Test-Path (Join-Path $root '.disk\\info')
    $diskInfoText = if ($hasDiskInfo) {{ (Get-Content -LiteralPath (Join-Path $root '.disk\\info') -Raw).Trim() }} else {{ '' }}
    [PSCustomObject]@{{
        file_count          = @($files).Count
        largest_file_rel    = if ($largest) {{ $largest.FullName.Substring($root.Length) }} else {{ '' }}
        largest_file_bytes  = if ($largest) {{ [int64]$largest.Length }} else {{ 0 }}
        has_uefi_bootx64    = [bool]$hasUefi
        has_windows_setup   = [bool]$hasSetupExe
        has_install_wim     = [bool]$hasWim
        install_wim_bytes   = [int64]$wimBytes
        has_install_esd     = [bool]$hasEsd
        install_esd_bytes   = [int64]$esdBytes
        has_linux_casper    = [bool]$hasCasper
        has_linux_boot      = [bool]$hasIsolinux
        linux_disk_info     = [string]$diskInfoText
    }} | ConvertTo-Json -Depth 3 -Compress
}} finally {{
    Dismount-DiskImage -ImagePath '{escaped}' -ErrorAction SilentlyContinue | Out-Null
}}
"""
    return _powershell_json(ps)


def classify_iso(header: dict[str, Any], deep: dict[str, Any] | None = None) -> dict[str, Any]:
    result = dict(header)
    if deep:
        result["deep"] = deep
        largest = int(deep.get("largest_file_bytes") or 0)
        wim_bytes = int(deep.get("install_wim_bytes") or 0)
        esd_bytes = int(deep.get("install_esd_bytes") or 0)
        result["exceeds_fat32_4gb_limit"] = largest > FAT32_MAX_FILE_BYTES
        result["wim_needs_split_for_fat32"] = wim_bytes > FAT32_MAX_FILE_BYTES
        result["esd_exceeds_fat32"] = esd_bytes > FAT32_MAX_FILE_BYTES
        if deep.get("has_windows_setup") and (deep.get("has_install_wim") or deep.get("has_install_esd")):
            result["detected_os_family"] = "windows"
        elif deep.get("has_linux_casper") or deep.get("has_linux_boot") or deep.get("linux_disk_info"):
            result["detected_os_family"] = "linux"

    os_family = result["detected_os_family"]
    if os_family == "windows":
        if result.get("wim_needs_split_for_fat32"):
            result["recommended_mode"] = "windows-fat32-split-wim"
            result["recommendation"] = (
                "GPT (UEFI) or MBR (Legacy BIOS) + FAT32, automatically splitting sources/install.wim "
                "into <=3800 MiB install.swm parts via DISM."
            )
        elif result.get("esd_exceeds_fat32"):
            result["recommended_mode"] = "windows-ntfs-or-single-edition"
            result["recommendation"] = (
                "sources/install.esd exceeds FAT32's 4 GiB file limit! Use NTFS (keeps all editions, fast copy) "
                "OR pick one edition (--edition-index <N>) with FAT32 (exports + splits cleanly for strict UEFI)."
            )
        elif result.get("exceeds_fat32_4gb_limit"):
            result["recommended_mode"] = "windows-ntfs"
            result["recommendation"] = (
                "ISO contains a file larger than FAT32's 4 GiB limit. Use NTFS."
            )
        else:
            result["recommended_mode"] = "windows-fat32"
            result["recommendation"] = "GPT (UEFI) or MBR (Legacy BIOS) + FAT32 with full ISO file copy."
    elif os_family == "linux":
        result["recommended_mode"] = "raw"
        result["recommendation"] = (
            "Hybrid Linux ISO detected. Use raw sector-level write (DD mode) for maximum boot compatibility."
        )
    else:
        result["recommended_mode"] = "inspect-first"
        result["recommendation"] = (
            "OS family could not be confirmed from header alone. Run `inspect-iso --deep` on Windows before flashing."
        )
    return result


def generate_autounattend_xml(
    *,
    bypass_tpm: bool = True,
    bypass_secure_boot: bool = True,
    bypass_ram: bool = True,
    bypass_cpu: bool = True,
    bypass_nro: bool = True,
) -> str:
    """Generate a minimal, standard Windows 11 Setup autounattend.xml for Rufus-style bypasses."""
    winpe_cmds: list[tuple[int, str]] = []
    order = 1
    lab_key = r"HKLM\SYSTEM\Setup\LabConfig"
    if bypass_tpm:
        winpe_cmds.append((order, f"reg add {lab_key} /v BypassTPMCheck /t REG_DWORD /d 1 /f"))
        order += 1
    if bypass_secure_boot:
        winpe_cmds.append((order, f"reg add {lab_key} /v BypassSecureBootCheck /t REG_DWORD /d 1 /f"))
        order += 1
    if bypass_ram:
        winpe_cmds.append((order, f"reg add {lab_key} /v BypassRAMCheck /t REG_DWORD /d 1 /f"))
        order += 1
    if bypass_cpu:
        winpe_cmds.append((order, f"reg add {lab_key} /v BypassCPUCheck /t REG_DWORD /d 1 /f"))
        order += 1

    oobe_cmds: list[tuple[int, str]] = []
    if bypass_nro:
        oobe_cmds.append(
            (1, r"reg add HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\OOBE /v BypassNRO /t REG_DWORD /d 1 /f")
        )

    unattend_ns = "urn:schemas-microsoft-com:unattend"
    wcm_ns = "http://schemas.microsoft.com/WMIConfig/2002/State"
    ET.register_namespace("", unattend_ns)
    ET.register_namespace("wcm", wcm_ns)

    root = ET.Element(f"{{{unattend_ns}}}unattend")

    def add_runsync(settings_pass: str, component_name: str, cmds: list[tuple[int, str]]) -> None:
        if not cmds:
            return
        settings = ET.SubElement(root, f"{{{unattend_ns}}}settings", {"pass": settings_pass})
        comp = ET.SubElement(
            settings,
            f"{{{unattend_ns}}}component",
            {
                "name": component_name,
                "processorArchitecture": "amd64",
                "publicKeyToken": "31bf3856ad364e35",
                "language": "neutral",
                "versionScope": "nonSxS",
            },
        )
        run_sync = ET.SubElement(comp, f"{{{unattend_ns}}}RunSynchronous")
        for idx, cmd in cmds:
            item = ET.SubElement(
                run_sync,
                f"{{{unattend_ns}}}RunSynchronousCommand",
                {f"{{{wcm_ns}}}action": "add"},
            )
            ET.SubElement(item, f"{{{unattend_ns}}}Order").text = str(idx)
            ET.SubElement(item, f"{{{unattend_ns}}}Path").text = cmd

    add_runsync("windowsPE", "Microsoft-Windows-Setup", winpe_cmds)
    add_runsync("specialize", "Microsoft-Windows-Deployment", oobe_cmds)

    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def build_plan(
    *,
    iso_info: dict[str, Any],
    disk: DiskCandidate,
    mode: str,
    partition_scheme: str = "gpt",
    filesystem: str = "auto",
    label: str = "USB_BOOT",
    edition_index: int = 0,
    unlock_all_editions: bool = False,
    autounattend_path: Path | None = None,
    allow_large_usb: bool = False,
) -> dict[str, Any]:
    scheme = partition_scheme.lower()
    if scheme not in ("gpt", "mbr"):
        raise ValueError("partition_scheme must be 'gpt' or 'mbr'")
    fs_req = filesystem.lower()
    if fs_req not in ("auto", "fat32", "ntfs"):
        raise ValueError("filesystem must be 'auto', 'fat32', or 'ntfs'")
    if edition_index < 0:
        raise ValueError("edition_index must be >= 0")

    min_needed = int(iso_info["size_bytes"]) + MIN_USB_OVERHEAD_BYTES
    is_safe, reasons = evaluate_disk_safety(
        disk,
        min_size_bytes=min_needed,
        allow_large_usb=allow_large_usb,
    )
    if not is_safe:
        return {
            "status": "BLOCKED",
            "block_reasons": reasons,
            "disk": asdict(disk),
            "iso": iso_info,
        }

    resolved_mode = mode
    if mode == "auto":
        rec = iso_info.get("recommended_mode", "")
        if rec.startswith("windows"):
            resolved_mode = "windows"
        elif rec == "raw":
            resolved_mode = "raw"
        else:
            resolved_mode = "windows" if iso_info.get("detected_os_family") == "windows" else "raw"

    # Choose filesystem safely (never fail silently on >4 GiB install.esd!)
    if resolved_mode == "windows":
        if fs_req == "auto":
            if iso_info.get("esd_exceeds_fat32") and edition_index == 0:
                resolved_fs = "NTFS"
            elif iso_info.get("exceeds_fat32_4gb_limit") and not iso_info.get("wim_needs_split_for_fat32") and edition_index == 0:
                resolved_fs = "NTFS"
            else:
                resolved_fs = "FAT32"
        else:
            resolved_fs = fs_req.upper()
    else:
        resolved_fs = "RAW"

    script_path = Path(__file__).resolve().parent / "flash_windows.ps1"
    dry_cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script_path),
        "-DiskNumber",
        str(disk.number),
        "-IsoPath",
        iso_info["path"],
        "-Mode",
        resolved_mode,
        "-Label",
        label,
    ]
    if resolved_mode == "windows":
        dry_cmd.extend(["-PartitionScheme", scheme.upper()])
        dry_cmd.extend(["-FileSystem", resolved_fs])
        if edition_index > 0:
            dry_cmd.extend(["-EditionIndex", str(edition_index)])
        if unlock_all_editions:
            dry_cmd.append("-UnlockAllEditions")
        if autounattend_path:
            dry_cmd.extend(["-UnattendXml", str(autounattend_path.resolve())])
    if allow_large_usb:
        dry_cmd.append("-AllowLargeUsb")

    exec_cmd = dry_cmd + ["-Execute"]

    if resolved_mode == "windows":
        scheme_desc = "GPT (modern UEFI)" if scheme == "gpt" else "MBR (Legacy BIOS + bootsect)"
        steps = [
            f"Re-verify Disk {disk.number} ({disk.friendly_name}, {disk.size_gb} GiB) is USB and not system/boot",
            f"Clear Disk {disk.number}, initialize as {scheme_desc}, create {resolved_fs} partition labeled '{label}'",
            f"Mount ISO read-only: {iso_info['name']}",
        ]
        if edition_index > 0:
            split_note = ", auto-splitting if > 4 GiB" if resolved_fs == "FAT32" else ""
            steps.append(
                f"Copy ISO files with live progress bar (export ONLY Windows edition index {edition_index} via DISM{split_note})"
            )
        elif resolved_fs == "FAT32":
            steps.append(
                "Copy all ISO files with live progress bar (auto-splitting sources/install.wim via DISM if > 4 GiB)"
            )
        else:
            steps.append(
                "Copy all ISO files directly to NTFS with live progress bar (supports > 4 GiB install.esd/install.wim without splitting)"
            )
        if unlock_all_editions:
            steps.append("Write sources\\ei.cfg so Windows Setup shows the edition picker (ignores OEM BIOS key)")
        if scheme == "mbr":
            steps.append("Write Legacy BIOS boot code with bootsect /nt60 <drive>: /mbr (if bootsect.exe is available)")
        if autounattend_path:
            steps.append(f"Copy autounattend.xml to USB root: {autounattend_path.name}")
        steps.append("Dismount ISO cleanly and flush volume buffers")
    else:
        steps = [
            f"Re-verify Disk {disk.number} ({disk.friendly_name}, {disk.size_gb} GiB) is USB and not system/boot",
            f"Clean Disk {disk.number} partition table so Windows releases mounted handles",
            f"Write raw ISO bytes sequentially to \\\\.\\PhysicalDrive{disk.number} with live progress bar, speed & ETA",
            "Read back and verify first 16 MiB SHA-256 against the source ISO",
        ]

    return {
        "status": "READY_FOR_REVIEW",
        "mode": resolved_mode,
        "partition_scheme": scheme.upper() if resolved_mode == "windows" else "RAW/ISO-HYBRID",
        "filesystem": resolved_fs,
        "edition_index": edition_index if (resolved_mode == "windows" and edition_index > 0) else None,
        "unlock_all_editions": bool(unlock_all_editions and resolved_mode == "windows"),
        "disk": asdict(disk),
        "iso": iso_info,
        "steps": steps,
        "dry_run_command": subprocess.list2cmdline(dry_cmd),
        "execute_command_admin_only": subprocess.list2cmdline(exec_cmd),
        "warning": (
            f"Running with -Execute WILL PERMANENTLY ERASE ALL DATA on Disk {disk.number} "
            f"({disk.friendly_name}, {disk.size_gb} GiB). Require explicit user confirmation first."
        ),
    }


def cmd_list_drives(args: argparse.Namespace) -> None:
    if platform.system() != "Windows":
        raise SystemExit(
            "v1 currently supports live drive listing on Windows only. "
            "Linux/macOS backends are planned for v2."
        )
    disks = list_windows_disks()
    entries = []
    for d in disks:
        safe, reasons = evaluate_disk_safety(
            d,
            min_size_bytes=args.min_gb * (1024**3) if args.min_gb else 0,
            allow_large_usb=args.allow_large_usb,
        )
        entries.append(
            {
                **asdict(d),
                "size_gib": d.size_gb,
                "eligible": safe,
                "block_reasons": reasons,
            }
        )
    if args.only_safe:
        entries = [e for e in entries if e["eligible"]]

    if args.json:
        print(json.dumps(entries, indent=2))
        return

    if not entries:
        print("No matching drives found.")
        return

    for e in entries:
        status = "SAFE USB" if e["eligible"] else "BLOCKED"
        letters = ", ".join(f"{l}:" for l in e["drive_letters"]) or "(no letter)"
        print(f"[{status}] Disk {e['number']}: {e['friendly_name']} | {e['size_gib']:.2f} GiB | {e['bus_type']} | {letters}")
        if e["serial_number"]:
            print(f"    Serial: {e['serial_number']}")
        if e["block_reasons"]:
            print(f"    Blocked: {'; '.join(e['block_reasons'])}")


def cmd_find_isos(args: argparse.Namespace) -> None:
    dirs = [Path(d) for d in args.dirs] if args.dirs else default_iso_search_dirs()
    isos = find_isos(dirs, max_depth=args.depth)
    if args.json:
        print(json.dumps(isos, indent=2))
        return
    if not isos:
        searched = ", ".join(str(d) for d in dirs) or "(none)"
        print(f"No .iso files found in: {searched}")
        print("Tip: Run `pick-iso` to browse manually, or pass an exact path to `inspect-iso`.")
        return
    for idx, info in enumerate(isos, start=1):
        print(f"[{idx}] {info['name']} ({info['size_human']}) | OS: {info['detected_os_family']} | Mode: {info['recommended_mode']}")
        print(f"    Path: {info['path']}")


def cmd_pick_iso(args: argparse.Namespace) -> None:
    if platform.system() != "Windows":
        raise SystemExit("Native file picker dialog currently supports Windows only.")
    chosen = pick_iso_windows_dialog()
    if not chosen:
        if args.json:
            print(json.dumps({"selected": None}))
        else:
            print("Cancelled (no ISO selected).")
        return
    if args.json:
        print(json.dumps({"selected": chosen}))
    else:
        print(chosen)


def _resolve_iso_path(iso_arg: str | None) -> Path:
    if iso_arg:
        p = Path(iso_arg)
    else:
        if platform.system() != "Windows":
            raise SystemExit("No ISO path provided (interactive file picker currently supports Windows only).")
        chosen = pick_iso_windows_dialog()
        if not chosen:
            raise SystemExit("Cancelled (no ISO selected).")
        p = Path(chosen)
    if not p.is_file():
        raise SystemExit(f"ISO file not found: {p}")
    return p


def cmd_inspect_iso(args: argparse.Namespace) -> None:
    iso_path = _resolve_iso_path(args.iso)
    header = inspect_iso_header(iso_path)
    deep = None
    if args.deep:
        if platform.system() != "Windows":
            raise SystemExit("--deep ISO mounting currently supports Windows only.")
        deep = deep_inspect_windows(iso_path)
    info = classify_iso(header, deep)
    if args.json:
        print(json.dumps(info, indent=2))
        return

    print(f"ISO: {info['name']} ({info['size_human']})")
    print(f"  Format: ISO9660={info['is_iso9660']} | UDF={info['is_udf']} | Boot={info['boot_hint']}")
    if info["volume_id"]:
        print(f"  Volume ID: {info['volume_id']}")
    print(f"  Detected OS: {info['detected_os_family']}")
    if deep:
        print(f"  Files: {deep['file_count']} | UEFI bootx64.efi: {deep['has_uefi_bootx64']}")
        if deep["largest_file_rel"]:
            print(f"  Largest file: {deep['largest_file_rel']} ({format_size(deep['largest_file_bytes'])})")
        if deep["has_install_wim"]:
            print(
                f"  install.wim: {format_size(deep['install_wim_bytes'])} "
                f"(split needed for FAT32: {info['wim_needs_split_for_fat32']})"
            )
        if deep["has_install_esd"]:
            print(
                f"  install.esd: {format_size(deep['install_esd_bytes'])} "
                f"(exceeds FAT32 4 GiB limit: {info['esd_exceeds_fat32']})"
            )
        if deep["linux_disk_info"]:
            print(f"  Linux .disk/info: {deep['linux_disk_info']}")
    print(f"  Recommended mode: {info['recommended_mode']}")
    print(f"  Note: {info['recommendation']}")


def cmd_list_editions(args: argparse.Namespace) -> None:
    if platform.system() != "Windows":
        raise SystemExit("`list-editions` requires Windows (uses Mount-DiskImage + MSWIM header reader).")
    iso_path = _resolve_iso_path(args.iso)
    data = list_windows_editions(iso_path)
    if args.json:
        print(json.dumps(data, indent=2))
        return
    print(f"Windows image: {data['image_file']} ({iso_path.name})")
    if not data["editions"]:
        print("  No editions parsed.")
        return
    for ed in data["editions"]:
        size_part = f" | {ed['size']}" if ed.get("size") else ""
        print(f"  [{ed['index']}] {ed['name']}{size_part}")
    print("\nTip: Pass --edition-index <N> to `plan` to keep only one edition (faster + smaller USB),")
    print("     or pass --unlock-all-editions to let you pick any edition during Windows Setup.")


def cmd_verify_sha256(args: argparse.Namespace) -> None:
    iso_path = _resolve_iso_path(args.iso)
    expected = parse_expected_hash(
        args.expected,
        Path(args.checksum_file) if args.checksum_file else None,
        iso_path.name,
    )
    actual = compute_sha256(iso_path)
    matched = None if expected is None else (actual == expected)
    out = {
        "file": str(iso_path.resolve()),
        "sha256": actual,
        "expected": expected,
        "verified": matched,
    }
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"SHA-256: {actual}")
        if expected is not None:
            print(f"Expected: {expected}")
            print("Result: MATCH (verified)" if matched else "Result: MISMATCH (DO NOT FLASH)")
    if matched is False:
        raise SystemExit(1)


def cmd_make_unattend(args: argparse.Namespace) -> None:
    xml_text = generate_autounattend_xml(
        bypass_tpm=not args.no_tpm_bypass,
        bypass_secure_boot=not args.no_secureboot_bypass,
        bypass_ram=not args.no_ram_bypass,
        bypass_cpu=not args.no_cpu_bypass,
        bypass_nro=not args.no_account_bypass,
    )
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(xml_text, encoding="utf-8")
    print(f"Wrote {out_path.resolve()}")


def cmd_plan(args: argparse.Namespace) -> None:
    if platform.system() != "Windows":
        raise SystemExit("v1 plan generation against live disks currently supports Windows only.")
    iso_path = _resolve_iso_path(args.iso)
    header = inspect_iso_header(iso_path)
    deep = deep_inspect_windows(iso_path) if args.deep else None
    iso_info = classify_iso(header, deep)

    disks = {d.number: d for d in list_windows_disks()}
    if args.disk not in disks:
        raise SystemExit(f"Disk {args.disk} not found.")
    plan = build_plan(
        iso_info=iso_info,
        disk=disks[args.disk],
        mode=args.mode,
        partition_scheme=args.partition_scheme,
        filesystem=args.filesystem,
        label=args.label,
        edition_index=args.edition_index,
        unlock_all_editions=args.unlock_all_editions,
        autounattend_path=Path(args.unattend) if args.unattend else None,
        allow_large_usb=args.allow_large_usb,
    )
    if args.json:
        print(json.dumps(plan, indent=2))
    else:
        print(f"Status: {plan['status']}")
        if plan["status"] == "BLOCKED":
            for reason in plan["block_reasons"]:
                print(f"  BLOCKED: {reason}")
            raise SystemExit(2)
        print(f"Mode: {plan['mode']} | Partition scheme: {plan['partition_scheme']} | FileSystem: {plan['filesystem']}")
        if plan["edition_index"]:
            print(f"Windows edition index: {plan['edition_index']}")
        if plan["unlock_all_editions"]:
            print("Windows edition picker: unlocked (sources\\ei.cfg)")
        print("Planned steps:")
        for idx, step in enumerate(plan["steps"], start=1):
            print(f"  {idx}. {step}")
        print("\nDry-run command:")
        print(f"  {plan['dry_run_command']}")
        print("\nExecute command (Administrator only, AFTER user confirms):")
        print(f"  {plan['execute_command_admin_only']}")
        print(f"\nWARNING: {plan['warning']}")
    if plan["status"] == "BLOCKED":
        raise SystemExit(2)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="usb-forge",
        description="Safe USB inspection, ISO detection, edition listing, SHA-256 verification, and dry-run planning.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list-drives", help="List disks and mark which USB drives are safe targets")
    p_list.add_argument("--only-safe", action="store_true", help="Show only eligible USB drives")
    p_list.add_argument("--min-gb", type=int, default=0, help="Minimum required size in GiB")
    p_list.add_argument("--allow-large-usb", action="store_true", help="Allow USB drives > 256 GiB")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list_drives)

    p_find = sub.add_parser("find-isos", help="Scan Downloads/Desktop/Documents (or custom dirs) for .iso files")
    p_find.add_argument("--dirs", nargs="+", help="Custom directories to scan")
    p_find.add_argument("--depth", type=int, default=2, help="Max subfolder depth (default: 2)")
    p_find.add_argument("--json", action="store_true")
    p_find.set_defaults(func=cmd_find_isos)

    p_pick = sub.add_parser("pick-iso", help="Open a Windows File Explorer picker dialog to select an ISO")
    p_pick.add_argument("--json", action="store_true")
    p_pick.set_defaults(func=cmd_pick_iso)

    p_iso = sub.add_parser("inspect-iso", help="Inspect ISO headers and detect Windows vs Linux layout")
    p_iso.add_argument("iso", nargs="?", help="Path to ISO file (omit to open File Explorer picker)")
    p_iso.add_argument("--deep", action="store_true", help="Mount read-only (Windows) to inspect UEFI/WIM files")
    p_iso.add_argument("--json", action="store_true")
    p_iso.set_defaults(func=cmd_inspect_iso)

    p_ed = sub.add_parser("list-editions", help="List Windows editions inside an ISO (Home/Pro/etc.)")
    p_ed.add_argument("iso", nargs="?", help="Path to Windows ISO file (omit to open File Explorer picker)")
    p_ed.add_argument("--json", action="store_true")
    p_ed.set_defaults(func=cmd_list_editions)

    p_sha = sub.add_parser("verify-sha256", help="Compute and optionally verify SHA-256 hash of an ISO")
    p_sha.add_argument("iso", nargs="?", help="Path to ISO/image file (omit to open File Explorer picker)")
    p_sha.add_argument("--expected", help="Expected 64-char SHA-256 hex digest")
    p_sha.add_argument("--checksum-file", help="Path to SHA256SUMS file")
    p_sha.add_argument("--json", action="store_true")
    p_sha.set_defaults(func=cmd_verify_sha256)

    p_xml = sub.add_parser("make-unattend", help="Generate Windows 11 bypass autounattend.xml")
    p_xml.add_argument("-o", "--output", default="autounattend.xml", help="Output XML file path")
    p_xml.add_argument("--no-tpm-bypass", action="store_true")
    p_xml.add_argument("--no-secureboot-bypass", action="store_true")
    p_xml.add_argument("--no-ram-bypass", action="store_true")
    p_xml.add_argument("--no-cpu-bypass", action="store_true")
    p_xml.add_argument("--no-account-bypass", action="store_true", help="Keep Microsoft online account prompt")
    p_xml.set_defaults(func=cmd_make_unattend)

    p_plan = sub.add_parser("plan", help="Generate a verified dry-run flashing plan (never erases)")
    p_plan.add_argument("--disk", type=int, required=True, help="Target USB DiskNumber")
    p_plan.add_argument("--iso", help="Path to ISO file (omit to open File Explorer picker)")
    p_plan.add_argument("--mode", choices=["auto", "windows", "raw"], default="auto")
    p_plan.add_argument(
        "--partition-scheme",
        choices=["gpt", "mbr"],
        default="gpt",
        help="gpt = modern UEFI PCs (default); mbr = older Legacy BIOS PCs",
    )
    p_plan.add_argument(
        "--filesystem",
        choices=["auto", "fat32", "ntfs"],
        default="auto",
        help="auto chooses FAT32 when safe, or NTFS for >4 GiB install.esd multi-edition ISOs",
    )
    p_plan.add_argument("--label", default="USB_BOOT", help="FAT32 volume label (windows mode)")
    p_plan.add_argument(
        "--edition-index",
        type=int,
        default=0,
        help="Optional Windows edition index from `list-editions` (exports only that edition)",
    )
    p_plan.add_argument(
        "--unlock-all-editions",
        action="store_true",
        help="Write sources\\ei.cfg so Windows Setup shows the edition picker (ignores OEM BIOS key)",
    )
    p_plan.add_argument("--unattend", help="Optional autounattend.xml path (windows mode)")
    p_plan.add_argument("--deep", action="store_true", help="Mount ISO read-only to verify contents")
    p_plan.add_argument("--allow-large-usb", action="store_true")
    p_plan.add_argument("--json", action="store_true")
    p_plan.set_defaults(func=cmd_plan)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
