# usb-forge

![usb-forge — Prompt to Bootable USB](docs/images/usb-forge-hero.jpg)

An open-source, Rufus-inspired **Agent Skill** that lets you create safe, verified bootable USB pendrives from plain-English prompts in **Antigravity**, **Claude Code**, **Cursor**, **Codex**, and other agents.

> **v1 status:** Windows host support (zero external Python dependencies, standard PowerShell + DISM). Linux & macOS backends are planned for v2.

## How It Works

![How usb-forge Works — 4-step wireframe diagram](docs/images/usb-forge-workflow-wireframe.jpg)

## What You Can Ask

- *"Find my downloaded ISOs and list my safe USB pendrives."*
- *"Let me browse for my ISO, list the Windows editions inside it, and prepare a GPT bootable USB for Windows 11 Pro with TPM & online-account bypasses."*
- *"Make an MBR bootable USB for an older PC with a live progress bar."*
- *"Make a dry-run plan to flash `ubuntu-24.04-desktop-amd64.iso` onto Disk 2."*

## Install

Using the open `skills` CLI:

```bash
# Install for Antigravity (global)
npx skills add GyanenduAnand/usb-forge -g -a antigravity

# Install for Claude Code (global)
npx skills add GyanenduAnand/usb-forge -g -a claude-code
```

Or clone manually and copy `skills/usb-forge` into your agent's skills directory.

## Safety Model (Fail-Closed by Default)

Flashing a USB drive permanently erases the target disk. `usb-forge` enforces safety **in code**, not just in prompt instructions:

1. **USB-only filter:** Rejects `NVMe`, `SATA`, `RAID`, system, boot, offline, read-only, and OS-drive-letter disks.
2. **256 GiB backup-HDD cap:** Refuses drives larger than 256 GiB unless explicitly overridden (`--allow-large-usb` / `-AllowLargeUsb`).
3. **Dry-run by default:** Neither `usb_forge.py` nor `flash_windows.ps1` erases any disk without `-Execute`.
4. **Admin + typed confirmation:** Flashing requires an Administrator PowerShell **and** typing `ERASE DISK <N>` interactively.
5. **ISO & checksum verification:** Checks ISO 9660/UDF headers, detects `install.wim > 4 GiB` (auto-splits via DISM for strict UEFI FAT32 boot), verifies `SHA256SUMS`, and reads back the first 16 MiB after raw DD-style writes.

## Features (v1)

- **Easy ISO Selection:** Omit the ISO path on any command (`inspect-iso`, `list-editions`, `verify-sha256`, `plan`, or `flash_windows.ps1`) to pop open the native Windows File Explorer browse dialog automatically — or use `find-isos` to scan `Downloads`/`Desktop`/`Documents`.
- **Safe Drive Picker:** `list-drives` shows only USB-eligible drives and explains why other disks are blocked.
- **Windows Edition Picker:** `list-editions <iso>` lists every edition (Home/Pro/Education/etc.); pass `--edition-index <N>` to export only one (faster & smaller USB) or `--unlock-all-editions` (`sources\ei.cfg`) to pick during Setup.
- **Simple GPT / MBR Toggle:** `--partition-scheme gpt` (modern UEFI, default) or `--partition-scheme mbr` (older Legacy BIOS + `bootsect`).
- **Live Progress Bar:** Inline console progress bar with `%`, GiB copied/total, speed (`MB/s`), and ETA for both Windows file copy and raw DD flashing.
- **Windows 11 Tweaks:** `make-unattend -o autounattend.xml` (optional TPM / Secure Boot / RAM / CPU / `BypassNRO` local account).
- **SHA-256 Verifier:** `verify-sha256 <iso> --checksum-file SHA256SUMS`.

## CLI Quick Reference

```powershell
python skills/usb-forge/scripts/usb_forge.py find-isos
python skills/usb-forge/scripts/usb_forge.py pick-iso
python skills/usb-forge/scripts/usb_forge.py list-drives
python skills/usb-forge/scripts/usb_forge.py inspect-iso "<path.iso>" --deep
python skills/usb-forge/scripts/usb_forge.py list-editions "<path.iso>"
python skills/usb-forge/scripts/usb_forge.py verify-sha256 "<path.iso>" --checksum-file SHA256SUMS
python skills/usb-forge/scripts/usb_forge.py make-unattend -o autounattend.xml
python skills/usb-forge/scripts/usb_forge.py plan --disk 2 --iso "<path.iso>" --partition-scheme gpt --deep
```

## Testing (Safe — Never Touches Real Drives)

```bash
python -m unittest discover -s tests -v
```

## Roadmap

- [x] **v1:** Safe Windows host workflow (ISO finder/picker, GPT/MBR, Windows edition selector, live progress bar, DISM `install.wim` split, raw DD mode + 16 MiB read-back verify, Windows 11 `autounattend.xml`, CI tests)
- [ ] **v2:** Linux (`lsblk` + `dd`/verify) and macOS (`diskutil` + `dd`) backends
- [ ] **v3:** Optional Ventoy multi-ISO bootable drive mode

## License

[MIT](LICENSE) — © 2026 [Gyanendu Anand](https://github.com/GyanenduAnand)
