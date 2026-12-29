# Windows Bootable USB Reference

## Mode & Partition Scheme Guide

| Option | Plain-English Meaning | What `flash_windows.ps1` Does |
|---|---|---|
| `windows` + `GPT` | **Modern PCs (UEFI, ~2015+)** | GPT + FAT32 + live progress bar copy (auto-splits `install.wim > 4 GiB` into `install.swm` chunks ≤ 3800 MiB) |
| `windows` + `MBR` | **Older PCs (Legacy BIOS)** | MBR + Active FAT32 partition + live progress bar copy + `bootsect /nt60 <drive>: /mbr` (if available) |
| `raw` | **Linux hybrid ISO** (Ubuntu, Fedora, Debian, Arch, etc.) | `diskpart clean` + 4 MiB sector-aligned raw write to `\\.\PhysicalDriveN` with live progress bar + first 16 MiB SHA-256 read-back verification |

## Windows Edition Options

- **Default (all editions kept):** Leaves `sources\install.wim` / `install.esd` untouched so Windows Setup shows whatever editions the ISO supports.
- **`-UnlockAllEditions` (`sources\ei.cfg`):** Writes a tiny `sources\ei.cfg` (`[Channel]\nRetail\n[VL]\n0\n`) so Windows Setup ignores any pre-installed OEM BIOS key and lets you pick the edition manually.
- **`-EditionIndex <N>`:** Uses `dism /Export-Image` to export **only one edition** (from `usb_forge.py list-editions <iso>`) into the USB — making the flash smaller/faster and guaranteeing that exact edition without risky auto-wipe `DiskConfiguration` XML!

## Why `install.wim` Splitting Beats NTFS on Strict UEFI
Many UEFI motherboards only include a built-in **FAT32** driver and cannot boot directly from NTFS without a third-party shim. Splitting `sources\install.wim` into `sources\install.swm` / `install2.swm` lets the installer boot natively on any standard UEFI system — Windows Setup reassembles `.swm` files automatically.

## Common Issues & Fixes

- **Raw write fails with "Access is denied" or locked volume:**
  - Close File Explorer windows pointing to the USB drive and briefly pause antivirus scanning if it holds a handle.
  - Ensure PowerShell is launched **As Administrator**.
- **ISO won't boot on target PC:**
  - Open BIOS/UEFI boot menu (`F12`, `F11`, `F8`, `Esc`, or `Del`) and select **UEFI: <USB brand>** (for GPT) or the non-UEFI **<USB brand>** entry (for MBR).
  - For Linux ISOs with Secure Boot enabled, check whether the distro signs its shim (Ubuntu/Fedora do; Arch/custom spins may require turning Secure Boot off).
- **Large USB SSD / External HDD (> 256 GiB):**
  - Blocked by default to prevent wiping backup drives. Only pass `--allow-large-usb` / `-AllowLargeUsb` after double-checking serial number and drive model.
- **`autounattend.xml` bypasses:**
  - `BypassTPMCheck`, `BypassSecureBootCheck`, `BypassRAMCheck`, and `BypassCPUCheck` are applied in `windowsPE` via `HKLM\SYSTEM\Setup\LabConfig`.
  - `BypassNRO` enables the offline local account path during OOBE setup.
  - Microsoft may adjust OOBE behavior across future Windows builds; confirm with your target ISO version.
