"""Safe unit tests for usb-forge.

Runs entirely against mocked disk metadata and synthetic temporary files.
Never accesses, formats, or writes to any physical drive.
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "skills" / "usb-forge" / "scripts" / "usb_forge.py"
SPEC = importlib.util.spec_from_file_location("usb_forge", SCRIPT_PATH)
assert SPEC and SPEC.loader
usb_forge = importlib.util.module_from_spec(SPEC)
sys.modules["usb_forge"] = usb_forge
SPEC.loader.exec_module(usb_forge)


def _make_disk(**overrides) -> usb_forge.DiskCandidate:
    base = dict(
        number=2,
        friendly_name="SanDisk Ultra USB 3.0",
        serial_number="1234567890",
        bus_type="USB",
        size_bytes=32 * 1024**3,
        is_system=False,
        is_boot=False,
        is_offline=False,
        is_read_only=False,
        drive_letters=["E"],
    )
    base.update(overrides)
    return usb_forge.DiskCandidate(**base)


def _write_synthetic_iso(path: Path, *, volume_id: str = "", udf: bool = False, el_torito: bool = False) -> None:
    data = bytearray(32 * 2048)
    s16 = 16 * 2048
    data[s16 : s16 + 7] = b"\x01CD001\x01"
    vol_bytes = volume_id.encode("ascii").ljust(32, b" ")[:32]
    data[s16 + 40 : s16 + 72] = vol_bytes

    if el_torito:
        s17 = 17 * 2048
        data[s17 : s17 + 6] = b"\x00CD001"
        data[s17 + 7 : s17 + 30] = b"EL TORITO SPECIFICATION"

    if udf:
        s18 = 18 * 2048
        data[s18 : s18 + 6] = b"\x00BEA01"

    path.write_bytes(bytes(data))


class TestDiskSafety(unittest.TestCase):
    def test_valid_usb_passes(self) -> None:
        safe, reasons = usb_forge.evaluate_disk_safety(_make_disk(), min_size_bytes=8 * 1024**3)
        self.assertTrue(safe)
        self.assertEqual(reasons, [])

    def test_blocks_nvme_and_sata(self) -> None:
        for bus in ("NVMe", "SATA", "RAID", ""):
            safe, reasons = usb_forge.evaluate_disk_safety(_make_disk(bus_type=bus))
            self.assertFalse(safe)
            self.assertTrue(any("not USB" in r for r in reasons))

    def test_blocks_system_boot_offline_readonly_and_os_letter(self) -> None:
        cases = [
            {"is_system": True},
            {"is_boot": True},
            {"is_offline": True},
            {"is_read_only": True},
            {"drive_letters": ["C"]},
            {"drive_letters": ["c:"]},
        ]
        for overrides in cases:
            safe, _ = usb_forge.evaluate_disk_safety(_make_disk(**overrides), system_drive_letter="C")
            self.assertFalse(safe, f"Expected block for {overrides}")

    def test_blocks_large_external_hdd_by_default(self) -> None:
        hdd = _make_disk(friendly_name="WD My Passport", size_bytes=1024 * 1024**3)
        safe, reasons = usb_forge.evaluate_disk_safety(hdd)
        self.assertFalse(safe)
        self.assertTrue(any("safety cap" in r for r in reasons))

        safe_override, _ = usb_forge.evaluate_disk_safety(hdd, allow_large_usb=True)
        self.assertTrue(safe_override)

    def test_blocks_undersized_usb(self) -> None:
        tiny = _make_disk(size_bytes=4 * 1024**3)
        safe, reasons = usb_forge.evaluate_disk_safety(tiny, min_size_bytes=6 * 1024**3)
        self.assertFalse(safe)
        self.assertTrue(any("too small" in r for r in reasons))


class TestIsoDiscoveryAndEditions(unittest.TestCase):
    def test_find_isos_scans_subfolders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sub = root / "downloads"
            sub.mkdir()
            _write_synthetic_iso(root / "Win11.iso", volume_id="CCCOMA_X64FRE_EN-US_DV9", udf=True)
            _write_synthetic_iso(sub / "ubuntu-24.04.iso", volume_id="Ubuntu 24.04", el_torito=True)
            (root / "notes.txt").write_text("not an iso", encoding="utf-8")

            found = usb_forge.find_isos([root], max_depth=2)
            self.assertEqual(len(found), 2)
            names = [f["name"] for f in found]
            self.assertEqual(names, ["ubuntu-24.04.iso", "Win11.iso"])

    def test_parse_dism_wim_info(self) -> None:
        sample = """
Deployment Image Servicing and Management tool
Version: 10.0.22621.1

Details for image : D:\\sources\\install.wim

Index : 1
Name : Windows 11 Home
Description : Windows 11 Home
Size : 16,523,112,345 bytes

Index : 6
Name : Windows 11 Pro
Description : Windows 11 Pro
Size : 17,001,222,111 bytes

The operation completed successfully.
"""
        editions = usb_forge.parse_dism_wim_info(sample)
        self.assertEqual(len(editions), 2)
        self.assertEqual(editions[0]["index"], 1)
        self.assertEqual(editions[0]["name"], "Windows 11 Home")
        self.assertEqual(editions[1]["index"], 6)
        self.assertEqual(editions[1]["name"], "Windows 11 Pro")
        self.assertIn("17,001,222,111", editions[1]["size"])

    def test_parse_wim_xml_non_admin(self) -> None:
        xml_sample = """<WIM>
          <TOTALBYTES>7689907208</TOTALBYTES>
          <IMAGE INDEX="1">
            <NAME>Windows 11 Home</NAME>
            <DESCRIPTION>Windows 11 Home</DESCRIPTION>
            <TOTALBYTES>33328889999</TOTALBYTES>
          </IMAGE>
          <IMAGE INDEX="3">
            <NAME>Windows 11 Pro</NAME>
            <DESCRIPTION>Windows 11 Pro</DESCRIPTION>
            <TOTALBYTES>34316888111</TOTALBYTES>
          </IMAGE>
        </WIM>"""
        editions = usb_forge.parse_wim_xml(xml_sample)
        self.assertEqual(len(editions), 2)
        self.assertEqual(editions[0]["index"], 1)
        self.assertEqual(editions[0]["name"], "Windows 11 Home")
        self.assertEqual(editions[1]["index"], 3)
        self.assertEqual(editions[1]["name"], "Windows 11 Pro")

    def test_large_install_esd_recommends_ntfs_or_single_edition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp) / "Win11Aio.iso"
            _write_synthetic_iso(iso, volume_id="26300.9711", udf=True, el_torito=True)
            header = usb_forge.inspect_iso_header(iso)
            deep = {
                "has_windows_setup": True,
                "has_install_wim": False,
                "install_wim_bytes": 0,
                "has_install_esd": True,
                "install_esd_bytes": 7 * 1024**3,
                "largest_file_bytes": 7 * 1024**3,
            }
            info = usb_forge.classify_iso(header, deep)
            self.assertTrue(info["esd_exceeds_fat32"])
            self.assertEqual(info["recommended_mode"], "windows-ntfs-or-single-edition")

            plan_all = usb_forge.build_plan(iso_info=info, disk=_make_disk(), mode="auto")
            self.assertEqual(plan_all["filesystem"], "NTFS")

            plan_single = usb_forge.build_plan(iso_info=info, disk=_make_disk(), mode="auto", edition_index=3)
            self.assertEqual(plan_single["filesystem"], "FAT32")

    def test_sha256_and_checksum_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp) / "ubuntu-24.04.iso"
            iso.write_bytes(b"hello bootable world")
            digest = usb_forge.compute_sha256(iso)

            sums = Path(tmp) / "SHA256SUMS"
            sums.write_text(
                f"{'0' * 64} *other.iso\n{digest} *ubuntu-24.04.iso\n",
                encoding="utf-8",
            )
            parsed = usb_forge.parse_expected_hash(None, sums, iso.name)
            self.assertEqual(parsed, digest)

    def test_inspect_windows_iso_header_and_wim_split_recommendation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp) / "Win11_24H2.iso"
            _write_synthetic_iso(iso, volume_id="CCCOMA_X64FRE_EN-US_DV9", udf=True, el_torito=True)
            header = usb_forge.inspect_iso_header(iso)
            self.assertTrue(header["is_iso9660"])
            self.assertTrue(header["is_udf"])
            self.assertEqual(header["boot_hint"], "el-torito")
            self.assertEqual(header["detected_os_family"], "windows")

            deep = {
                "has_windows_setup": True,
                "has_install_wim": True,
                "install_wim_bytes": 5 * 1024**3,
                "has_install_esd": False,
                "largest_file_bytes": 5 * 1024**3,
            }
            info = usb_forge.classify_iso(header, deep)
            self.assertTrue(info["wim_needs_split_for_fat32"])
            self.assertEqual(info["recommended_mode"], "windows-fat32-split-wim")

    def test_inspect_linux_iso_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp) / "ubuntu-24.04-desktop-amd64.iso"
            _write_synthetic_iso(iso, volume_id="Ubuntu 24.04 LTS amd64", el_torito=True)
            info = usb_forge.classify_iso(usb_forge.inspect_iso_header(iso))
            self.assertEqual(info["detected_os_family"], "linux")
            self.assertEqual(info["recommended_mode"], "raw")


class TestUnattendAndPlan(unittest.TestCase):
    def test_autounattend_xml_is_valid_and_respects_flags(self) -> None:
        xml_all = usb_forge.generate_autounattend_xml()
        ET.fromstring(xml_all)
        self.assertIn("BypassTPMCheck", xml_all)
        self.assertIn("BypassNRO", xml_all)

        xml_min = usb_forge.generate_autounattend_xml(
            bypass_tpm=False,
            bypass_secure_boot=False,
            bypass_ram=False,
            bypass_cpu=False,
            bypass_nro=True,
        )
        ET.fromstring(xml_min)
        self.assertNotIn("BypassTPMCheck", xml_min)
        self.assertIn("BypassNRO", xml_min)

    def test_plan_supports_mbr_gpt_edition_and_unlock_picker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp) / "Win11_24H2.iso"
            _write_synthetic_iso(iso, volume_id="CCCOMA_X64FRE_EN-US_DV9", udf=True, el_torito=True)
            iso_info = usb_forge.classify_iso(usb_forge.inspect_iso_header(iso))

            plan = usb_forge.build_plan(
                iso_info=iso_info,
                disk=_make_disk(),
                mode="auto",
                partition_scheme="mbr",
                label="WIN11_MBR",
                edition_index=6,
                unlock_all_editions=True,
                autounattend_path=None,
                allow_large_usb=False,
            )
            self.assertEqual(plan["status"], "READY_FOR_REVIEW")
            self.assertEqual(plan["mode"], "windows")
            self.assertEqual(plan["partition_scheme"], "MBR")
            self.assertEqual(plan["edition_index"], 6)
            self.assertTrue(plan["unlock_all_editions"])
            self.assertIn("-PartitionScheme MBR", plan["dry_run_command"])
            self.assertIn("-EditionIndex 6", plan["dry_run_command"])
            self.assertIn("-UnlockAllEditions", plan["dry_run_command"])
            self.assertNotIn("-Execute", plan["dry_run_command"])
            self.assertIn("-Execute", plan["execute_command_admin_only"])

    def test_plan_blocks_system_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp) / "ubuntu.iso"
            _write_synthetic_iso(iso, volume_id="Ubuntu 24.04", el_torito=True)
            iso_info = usb_forge.classify_iso(usb_forge.inspect_iso_header(iso))

            blocked = usb_forge.build_plan(
                iso_info=iso_info,
                disk=_make_disk(bus_type="NVMe", is_system=True, drive_letters=["C"]),
                mode="auto",
                allow_large_usb=False,
            )
            self.assertEqual(blocked["status"], "BLOCKED")


if __name__ == "__main__":
    unittest.main()
