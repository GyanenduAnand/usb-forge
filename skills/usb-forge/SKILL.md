---
name: usb-forge
description: Safely create bootable USB pendrives from Windows 10/11 or Linux ISO files by prompting (Rufus-style workflow with USB-only safety guards, ISO auto-finder & native file picker, Windows edition selector, GPT/MBR option, live progress bar, SHA-256 verification, FAT32 WIM splitting, optional Windows 11 bypass autounattend.xml, and dry-run confirmation). Use whenever a user asks to make a bootable USB/pendrive, flash an ISO, verify an ISO checksum, or prepare a Windows/Linux installer drive.
license: MIT
---

# usb-forge

Turn plain-English requests into a **safe, verified bootable USB pendrive** (Rufus-style) — without risking internal drives or guessing destructive commands.

> **Current OS support (v1):** Windows host (`PowerShell` + `DISM` + `Python 3.10+`). Linux and macOS backends are planned for v2.

## Non-Negotiable Safety Rules

1. **NEVER bypass or edit out USB safety guards** in `scripts/usb_forge.py` or `scripts/flash_windows.ps1`.
2. **NEVER run `-Execute` automatically or silently.** Always run read-only inspection, SHA-256 check, and dry-run plan first, then show the user the exact disk number, model, serial, size, drive letter(s), ISO name, partition scheme, edition choice, mode, and warning.
3. **NEVER target a non-USB, system, boot, offline, read-only, or OS-drive-letter disk.**
4. **Require explicit user approval** before giving or launching the Administrator `-Execute` command. `flash_windows.ps1 -Execute` also requires the user to interactively type `ERASE DISK <N>` in their elevated PowerShell window.
5. **Respect the 256 GiB cap** by default (protects external backup HDDs). Only pass `--allow-large-usb` / `-AllowLargeUsb` if the user explicitly confirms the large drive is a disposable target.
6. **Verify checksums whenever available.** If a SHA-256 mismatch occurs, STOP and do not flash.

## Standard Conversational Workflow

Let `<skill>` be the directory containing this `SKILL.md`.

### 1. Pick the ISO easily (no typing or placeholders!)
If the user already gave an ISO path, use it. Otherwise:
- **Recommended — Native File Explorer browse dialog:**
  ```powershell
  python "<skill>/scripts/usb_forge.py" pick-iso
  ```
  *(Omitting the ISO path in `inspect-iso`, `list-editions`, `verify-sha256`, `plan`, or `flash_windows.ps1` also opens the browse dialog automatically!)*
- Or auto-scan common folders (`Downloads`, `Desktop`, `Documents`):
  ```powershell
  python "<skill>/scripts/usb_forge.py" find-isos
  ```
- If the user has not downloaded an ISO yet, point them to the **official** download page (e.g., Microsoft Windows 11/10 Download, Ubuntu, Fedora, Debian). Never download unofficial/pirated ISOs.

### 2. Inspect available USB drives (read-only)
```powershell
python "<skill>/scripts/usb_forge.py" list-drives
```
Show the user **only eligible `SAFE USB` drives** as choices (noting why other drives are blocked if asked). If no USB drive is plugged in, ask them to insert one and re-run.

### 3. Inspect the ISO (read-only)
```powershell
python "<skill>/scripts/usb_forge.py" inspect-iso "<path-to-iso>" --deep
```
- Detects Windows vs. Linux, `efi\boot\bootx64.efi`, `sources\install.wim` (> 4 GiB triggers automatic FAT32 splitting via DISM), and Linux boot markers.

### 4. For Windows ISOs: ask 3 simple choices (with sensible defaults)
1. **Which Windows edition?** Run:
   ```powershell
   python "<skill>/scripts/usb_forge.py" list-editions "<path-to-iso>"
   ```
   Offer the simple options:
   - Keep all editions (default — choose during Setup; add `--unlock-all-editions` if the user wants to ignore a motherboard OEM key via `sources\ei.cfg`)
   - Or keep **only one edition** (e.g. `Windows 11 Pro`) using `--edition-index <N>` (smaller USB & faster copy via `dism /Export-Image`)
2. **Partition scheme (`GPT` or `MBR`)?**
   - **`gpt` (Recommended / default):** Modern PCs with **UEFI** (most PCs made ~2015 or newer)
   - **`mbr`:** Older PCs with **Legacy BIOS** (marks partition active + runs `bootsect /nt60 <drive>: /mbr`)
3. **Optional Windows 11 bypasses (`autounattend.xml`)?**
   - Ask whether to skip TPM / Secure Boot / RAM / CPU checks and the Microsoft online account prompt (`BypassNRO`):
     ```powershell
     python "<skill>/scripts/usb_forge.py" make-unattend -o "<temp-or-work-dir>/autounattend.xml"
     ```
     (Customize with `--no-tpm-bypass`, `--no-secureboot-bypass`, `--no-ram-bypass`, `--no-cpu-bypass`, `--no-account-bypass`.)

### 5. Verify SHA-256 (recommended)
If the user gave an expected hash or a `SHA256SUMS` file:
```powershell
python "<skill>/scripts/usb_forge.py" verify-sha256 "<path-to-iso>" --expected "<hash>"
# or
python "<skill>/scripts/usb_forge.py" verify-sha256 "<path-to-iso>" --checksum-file "<path-to-SHA256SUMS>"
```
Otherwise compute the SHA-256 so the user can compare it with the official download page.

### 6. Build and test the dry-run plan
```powershell
python "<skill>/scripts/usb_forge.py" plan --disk <N> --iso "<path-to-iso>" --mode auto --partition-scheme gpt --deep --label "WIN11_USB"
```
(Add `--edition-index <N>`, `--unlock-all-editions`, or `--unattend "<path-to-autounattend.xml>"` as selected.)

Run the generated **dry-run command** (no `-Execute`) to verify all PowerShell guardrails pass with zero changes to any disk.

### 7. Hand off the elevated execution command (NO placeholders + one-click UAC!)
Show a crisp confirmation summary:
- **Disk:** `Disk <N>` · model · serial · size · current drive letter(s)
- **ISO:** exact full path · size · SHA-256 status
- **Partition scheme:** `GPT (UEFI)` or `MBR (Legacy BIOS)` or `RAW (Linux hybrid)` + filesystem (`FAT32` / `NTFS`)
- **Windows options:** edition choice, `ei.cfg` status, `autounattend.xml` bypasses (if applicable)
- **Warning:** All data on `Disk <N>` will be permanently erased.

**ALWAYS fill in the exact real ISO path, disk number, and script paths — NEVER leave `<ISO_PATH>` or `<N>` placeholders in a command you tell the user to run.**

Give the user a **one-click UAC elevation launcher** (works from any normal PowerShell — pops the Windows Admin "Yes" prompt automatically so they don't have to hunt for "Run as Administrator"):
```powershell
Start-Process powershell -Verb RunAs -ArgumentList @('-NoExit','-STA','-NoProfile','-ExecutionPolicy','Bypass','-File','<exact-script-path>','-DiskNumber','<exact-N>','-IsoPath','<exact-iso-path>','-Mode','windows','-PartitionScheme','GPT','-FileSystem','FAT32','-Label','WIN11_USB','-Execute')
```
*(Or when the user explicitly confirms in chat, run that `Start-Process -Verb RunAs` command for them so the Windows UAC prompt pops right up — they click **Yes** and type `ERASE DISK <N>` in the elevated window!)*

When run, the script:
1. Prompts them to type `ERASE DISK <N>`
2. Shows a live inline progress bar (`[############------------]  50.0% (2.30/4.60 GiB) | 85.4 MB/s | ETA 0:27`) plus native DISM progress when exporting/splitting WIM images
3. Verifies the first 16 MiB SHA-256 after raw Linux writes

Read `references/windows-flashing.md` for troubleshooting (`install.wim`, `ei.cfg`, MBR bootsect, Secure Boot, raw-write locks).
