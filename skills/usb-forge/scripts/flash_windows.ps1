<#
.SYNOPSIS
    Guarded Windows bootable USB flasher for usb-forge.
.DESCRIPTION
    Dry-run by default. Refuses non-USB, system, boot, offline, read-only,
    OS-drive-letter, undersized, and >256 GiB disks (unless -AllowLargeUsb).
    Supports:
      - GPT (modern UEFI) and MBR (older Legacy BIOS) partition schemes
      - Live inline console progress bar with %, size, speed (MB/s), and ETA
      - Optional Windows edition export (-EditionIndex) and sources\ei.cfg (-UnlockAllEditions)
      - Automatic DISM WIM splitting (>4 GiB) for native FAT32 UEFI boot
      - Raw DD-style sector write for hybrid Linux ISOs with 16 MiB SHA-256 read-back check
    Requires -Execute AND typing "ERASE DISK <N>" interactively to erase a drive.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [int]$DiskNumber,

    [string]$IsoPath = "",

    [ValidateSet("windows", "raw")]
    [string]$Mode = "windows",

    [ValidateSet("GPT", "MBR")]
    [string]$PartitionScheme = "GPT",

    [ValidateSet("AUTO", "FAT32", "NTFS")]
    [string]$FileSystem = "AUTO",

    [ValidatePattern("^[A-Za-z0-9_ -]{1,11}$")]
    [string]$Label = "USB_BOOT",

    [ValidateRange(0, 99)]
    [int]$EditionIndex = 0,

    [switch]$UnlockAllEditions,

    [string]$UnattendXml = "",

    [switch]$AllowLargeUsb,

    [switch]$Execute
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Fat32MaxBytes = 4294967295L          # 4 GiB - 1 byte
$DefaultMaxUsbBytes = 274877906944L   # 256 GiB safety cap
$MinOverheadBytes = 134217728L        # 128 MiB overhead

function Assert-Admin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw "Administrator privileges are required to erase and write a USB drive. Re-run PowerShell as Administrator."
    }
}

function Assert-SafeUsbDisk {
    param(
        [Parameter(Mandatory = $true)]$Disk,
        [Parameter(Mandatory = $true)][int64]$MinBytes
    )
    $sysLetter = $env:SystemDrive.TrimEnd(':', '\', '/').ToUpperInvariant()
    $parts = Get-Partition -DiskNumber $Disk.Number -ErrorAction SilentlyContinue
    $letters = @($parts | Where-Object { $_.DriveLetter } | ForEach-Object { ([string]$_.DriveLetter).ToUpperInvariant() })

    if (([string]$Disk.BusType).ToUpperInvariant() -ne "USB") {
        throw "SAFETY BLOCK: Disk $($Disk.Number) BusType is '$($Disk.BusType)', not USB."
    }
    if ($Disk.IsSystem) {
        throw "SAFETY BLOCK: Disk $($Disk.Number) is marked as a System disk."
    }
    if ($Disk.IsBoot) {
        throw "SAFETY BLOCK: Disk $($Disk.Number) is marked as a Boot disk."
    }
    if ($Disk.IsOffline) {
        throw "SAFETY BLOCK: Disk $($Disk.Number) is Offline."
    }
    if ($Disk.IsReadOnly) {
        throw "SAFETY BLOCK: Disk $($Disk.Number) is Read-Only."
    }
    if ($letters -contains $sysLetter) {
        throw "SAFETY BLOCK: Disk $($Disk.Number) contains the OS drive letter (${sysLetter}:)."
    }
    if ([int64]$Disk.Size -lt $MinBytes) {
        $haveGiB = [math]::Round($Disk.Size / 1GB, 2)
        $needGiB = [math]::Round($MinBytes / 1GB, 2)
        throw "SAFETY BLOCK: Disk $($Disk.Number) is too small (${haveGiB} GiB < ${needGiB} GiB)."
    }
    if (-not $AllowLargeUsb -and [int64]$Disk.Size -gt $DefaultMaxUsbBytes) {
        $haveGiB = [math]::Round($Disk.Size / 1GB, 2)
        throw "SAFETY BLOCK: Disk $($Disk.Number) is ${haveGiB} GiB (> 256 GiB cap). Pass -AllowLargeUsb only if you are 100% sure it is a USB flash drive."
    }
    return ,$letters
}

function Write-InlineProgressBar {
    param(
        [int64]$CurrentBytes,
        [int64]$TotalBytes,
        [double]$ElapsedSeconds,
        [string]$Prefix = "Progress"
    )
    $barWidth = 24
    $ratio = if ($TotalBytes -gt 0) { [math]::Min(1.0, [math]::Max(0.0, $CurrentBytes / [double]$TotalBytes)) } else { 0.0 }
    $filled = [int][math]::Round($ratio * $barWidth)
    $bar = ("#" * $filled) + ("-" * ($barWidth - $filled))
    $pct = [math]::Round($ratio * 100, 1).ToString("0.0").PadLeft(5)
    $curGiB = ($CurrentBytes / 1GB).ToString("0.00")
    $totGiB = ($TotalBytes / 1GB).ToString("0.00")
    $mbPerSec = if ($ElapsedSeconds -gt 0.25) { ($CurrentBytes / 1MB) / $ElapsedSeconds } else { 0.0 }
    $speedText = $mbPerSec.ToString("0.0")
    $etaText = "--:--"
    if ($mbPerSec -gt 0.1 -and $CurrentBytes -lt $TotalBytes) {
        $remSec = [int][math]::Round((($TotalBytes - $CurrentBytes) / 1MB) / $mbPerSec)
        $ts = [TimeSpan]::FromSeconds($remSec)
        $etaText = if ($ts.Hours -gt 0) { $ts.ToString("h\:mm\:ss") } else { $ts.ToString("m\:ss") }
    } elseif ($CurrentBytes -ge $TotalBytes) {
        $etaText = "0:00"
    }
    Write-Host -NoNewline "`r$Prefix [$bar] $pct% ($curGiB/$totGiB GiB) | $speedText MB/s | ETA $etaText   "
}

function Copy-TreeWithProgress {
    param(
        [Parameter(Mandatory = $true)][string]$SourceRoot,
        [Parameter(Mandatory = $true)][string]$DestRoot,
        [string[]]$ExcludeRelPaths = @()
    )
    $excludeNorm = @($ExcludeRelPaths | ForEach-Object { $_.TrimStart('\', '/').ToLowerInvariant() })
    $allFiles = @(Get-ChildItem -LiteralPath $SourceRoot -Recurse -File)
    $selected = @()
    $totalBytes = 0L
    foreach ($f in $allFiles) {
        $rel = $f.FullName.Substring($SourceRoot.Length).TrimStart('\', '/')
        if ($excludeNorm -contains $rel.ToLowerInvariant()) { continue }
        $selected += [PSCustomObject]@{ File = $f; Rel = $rel }
        $totalBytes += [int64]$f.Length
    }

    $copiedBytes = 0L
    $bufSize = 4 * 1024 * 1024
    $buffer = New-Object byte[] $bufSize
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $lastDraw = 0L

    foreach ($entry in $selected) {
        $destFile = Join-Path $DestRoot $entry.Rel
        $destDir = Split-Path -Parent $destFile
        if (-not (Test-Path -LiteralPath $destDir)) {
            New-Item -ItemType Directory -Path $destDir -Force | Out-Null
        }

        $inFs = $null
        $outFs = $null
        try {
            $inFs = [System.IO.File]::Open($entry.File.FullName, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read)
            $outFs = [System.IO.File]::Open($destFile, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
            while (($read = $inFs.Read($buffer, 0, $bufSize)) -gt 0) {
                $outFs.Write($buffer, 0, $read)
                $copiedBytes += $read
                if (($sw.ElapsedMilliseconds - $lastDraw) -ge 150) {
                    Write-InlineProgressBar -CurrentBytes $copiedBytes -TotalBytes $totalBytes -ElapsedSeconds $sw.Elapsed.TotalSeconds -Prefix "Copying"
                    $lastDraw = $sw.ElapsedMilliseconds
                }
            }
        } catch {
            Write-Host ""
            throw "Failed copying '$($entry.Rel)': $($_.Exception.Message)"
        } finally {
            if ($outFs) { $outFs.Close() }
            if ($inFs) { $inFs.Close() }
        }
        # Clear read-only attribute inherited from mounted ISO files
        try { [System.IO.File]::SetAttributes($destFile, [System.IO.FileAttributes]::Normal) } catch {}
    }

    $sw.Stop()
    Write-InlineProgressBar -CurrentBytes $totalBytes -TotalBytes $totalBytes -ElapsedSeconds $sw.Elapsed.TotalSeconds -Prefix "Copying"
    Write-Host ""
}

function Invoke-DismSplitWithNotice {
    param(
        [Parameter(Mandatory = $true)][string]$ImageFile,
        [Parameter(Mandatory = $true)][string]$SwmFile,
        [int]$FileSizeMb = 3800
    )
    Write-Host "Splitting install.wim into <=${FileSizeMb} MiB parts for FAT32..." -ForegroundColor Cyan
    $shownWait = $false
    & dism /Split-Image "/ImageFile:$ImageFile" "/SWMFile:$SwmFile" "/FileSize:$FileSizeMb" | ForEach-Object {
        Write-Host $_
        if (-not $shownWait -and $_ -match '^Version:') {
            $shownWait = $true
            Write-Host ""
            Write-Host ">>> PLEASE WAIT: DISM is splitting install.wim onto your USB (no % bar is shown)." -ForegroundColor Yellow
            Write-Host ">>> This usually takes 5-15 minutes depending on USB speed." -ForegroundColor Yellow
            Write-Host ">>> Do NOT close PowerShell or unplug your USB until you see 'DONE!'." -ForegroundColor Yellow
        }
    }
    $dismExit = $LASTEXITCODE
    if (-not $shownWait) {
        Write-Host ">>> PLEASE WAIT completed (DISM exited with code $dismExit)." -ForegroundColor Yellow
    }
    if ($dismExit -ne 0) {
        throw "DISM /Split-Image failed with exit code $dismExit"
    }
}

# 1. Validate inputs (open native File Explorer picker automatically if -IsoPath is omitted)
if (-not $IsoPath) {
    Add-Type -AssemblyName System.Windows.Forms
    $dlg = New-Object System.Windows.Forms.OpenFileDialog
    $dlg.Title = "Select Windows or Linux ISO Image"
    $dlg.Filter = "ISO Images (*.iso)|*.iso|All Files (*.*)|*.*"
    $dlg.InitialDirectory = Join-Path ([Environment]::GetFolderPath('UserProfile')) 'Downloads'
    if ($dlg.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) {
        Write-Host "Cancelled (no ISO selected)." -ForegroundColor Yellow
        exit 0
    }
    $IsoPath = $dlg.FileName
}
if (-not (Test-Path -LiteralPath $IsoPath -PathType Leaf)) {
    throw "ISO file not found: $IsoPath"
}
$isoItem = Get-Item -LiteralPath $IsoPath
$isoFull = $isoItem.FullName
$isoBytes = [int64]$isoItem.Length

if ($UnattendXml -and -not (Test-Path -LiteralPath $UnattendXml -PathType Leaf)) {
    throw "autounattend.xml not found: $UnattendXml"
}

# 2. Fetch and strictly validate target disk
$disk = Get-Disk -Number $DiskNumber -ErrorAction Stop
$minNeeded = $isoBytes + $MinOverheadBytes
$letters = @(Assert-SafeUsbDisk -Disk $disk -MinBytes $minNeeded)
$letters = @($letters | ForEach-Object { $_ } | Where-Object { $_ })
$letterDisplay = if ($letters.Count -gt 0) { ($letters | ForEach-Object { "${_}:" }) -join ", " } else { "(no drive letter)" }
$sizeGiB = [math]::Round($disk.Size / 1GB, 2)
$isoGiB = [math]::Round($isoBytes / 1GB, 2)

Write-Host "=== usb-forge target check ===" -ForegroundColor Cyan
Write-Host "  Target    : Disk $DiskNumber - $($disk.FriendlyName) (${sizeGiB} GiB, BusType=$($disk.BusType), Letters=$letterDisplay)"
Write-Host "  Serial    : $($disk.SerialNumber)"
Write-Host "  ISO       : $($isoItem.Name) (${isoGiB} GiB)"
Write-Host "  Mode      : $Mode"
if ($Mode -eq "windows") {
    $schemeHint = if ($PartitionScheme -eq "GPT") { "GPT (modern UEFI)" } else { "MBR (older Legacy BIOS)" }
    Write-Host "  Partition : $schemeHint | FileSystem: $FileSystem | Label: $Label"
    if ($EditionIndex -gt 0) { Write-Host "  Edition   : Export ONLY index $EditionIndex via DISM" }
    if ($UnlockAllEditions) { Write-Host "  Editions  : Unlock picker via sources\ei.cfg" }
    if ($UnattendXml) { Write-Host "  Unattend  : Copy autounattend.xml -> USB root" }
}

if (-not $Execute) {
    Write-Host ""
    Write-Host "[DRY RUN] All safety checks PASSED. No disk was modified." -ForegroundColor Green
    Write-Host "To execute, run in an Administrator PowerShell with -Execute."
    exit 0
}

# 3. Require admin + explicit typed confirmation
Assert-Admin
Write-Host ""
Write-Host "WARNING: ALL DATA on Disk $DiskNumber ($($disk.FriendlyName), ${sizeGiB} GiB) will be PERMANENTLY ERASED!" -ForegroundColor Red
$confirm = Read-Host "Type exactly 'ERASE DISK $DiskNumber' to continue"
if ($confirm -cne "ERASE DISK $DiskNumber") {
    Write-Host "Cancelled. No changes were made." -ForegroundColor Yellow
    exit 1
}

# 4. Re-validate immediately before destructive action
$disk = Get-Disk -Number $DiskNumber -ErrorAction Stop
$null = Assert-SafeUsbDisk -Disk $disk -MinBytes $minNeeded

if ($Mode -eq "windows") {
    # Decide FAT32 vs NTFS safely before erasing disk (mount ISO read-only to check >4 GiB install.esd)
    $resolvedFs = $FileSystem
    if ($resolvedFs -eq "AUTO") {
        $resolvedFs = "FAT32"
        $probeImg = Mount-DiskImage -ImagePath $isoFull -Access ReadOnly -PassThru
        try {
            Start-Sleep -Milliseconds 300
            $probeVol = $probeImg | Get-Volume | Where-Object { $_.DriveLetter } | Select-Object -First 1
            if ($probeVol) {
                $probeEsd = Join-Path "$($probeVol.DriveLetter):\" "sources\install.esd"
                if ($EditionIndex -eq 0 -and (Test-Path -LiteralPath $probeEsd) -and ((Get-Item -LiteralPath $probeEsd).Length -gt $Fat32MaxBytes)) {
                    $resolvedFs = "NTFS"
                    Write-Host "Auto-selected NTFS because sources\install.esd > 4 GiB (keeps all editions without converting)." -ForegroundColor Yellow
                }
            }
        } finally {
            Dismount-DiskImage -ImagePath $isoFull -ErrorAction SilentlyContinue | Out-Null
        }
    }

    Write-Host "Cleaning Disk $DiskNumber and creating $PartitionScheme + $resolvedFs partition..." -ForegroundColor Cyan
    Clear-Disk -Number $DiskNumber -RemoveData -RemoveOEM -Confirm:$false -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 500
    $disk = Get-Disk -Number $DiskNumber -ErrorAction Stop
    $null = Assert-SafeUsbDisk -Disk $disk -MinBytes $minNeeded
    $curStyle = ([string]$disk.PartitionStyle).ToUpperInvariant()
    if ($curStyle -eq "RAW") {
        Initialize-Disk -Number $DiskNumber -PartitionStyle $PartitionScheme
    } elseif ($curStyle -ne $PartitionScheme) {
        $dpStyle = if ($PartitionScheme -eq "GPT") { "gpt" } else { "mbr" }
        Write-Host "Converting Disk $DiskNumber from $curStyle to $PartitionScheme..." -ForegroundColor Cyan
        $dpOut = "select disk $DiskNumber`nclean`nconvert $dpStyle`n" | diskpart
        if ($LASTEXITCODE -ne 0) { throw "diskpart clean/convert $dpStyle failed:`n$dpOut" }
        Start-Sleep -Milliseconds 500
    } else {
        Write-Host "Disk $DiskNumber is already initialized as $PartitionScheme; creating partition..." -ForegroundColor Gray
    }
    $fat32MaxVolBytes = 34252364185L  # ~31.9 GiB safe cap (avoids 32 GiB FAT32 limit in Windows Format-Volume)
    $useCappedSize = ($resolvedFs -eq "FAT32" -and [int64]$disk.Size -gt 32GB)
    if ($useCappedSize) {
        Write-Host "Note: USB is larger than 32 GiB. Creating a 31.9 GiB FAT32 partition for universal Windows 10/11 compatibility." -ForegroundColor Yellow
        if ($PartitionScheme -eq "MBR") {
            $part = New-Partition -DiskNumber $DiskNumber -Size $fat32MaxVolBytes -AssignDriveLetter -IsActive
        } else {
            $part = New-Partition -DiskNumber $DiskNumber -Size $fat32MaxVolBytes -AssignDriveLetter
        }
    } else {
        if ($PartitionScheme -eq "MBR") {
            $part = New-Partition -DiskNumber $DiskNumber -UseMaximumSize -AssignDriveLetter -IsActive
        } else {
            $part = New-Partition -DiskNumber $DiskNumber -UseMaximumSize -AssignDriveLetter
        }
    }
    $null = Format-Volume -Partition $part -FileSystem $resolvedFs -NewFileSystemLabel $Label -Confirm:$false
    $driveLetter = $part.DriveLetter
    $usbRoot = "${driveLetter}:\"

    Write-Host "Mounting ISO read-only: $isoFull" -ForegroundColor Cyan
    $img = Mount-DiskImage -ImagePath $isoFull -Access ReadOnly -PassThru
    $tempExportDir = $null
    try {
        Start-Sleep -Milliseconds 500
        $isoVol = $img | Get-Volume | Where-Object { $_.DriveLetter } | Select-Object -First 1
        if (-not $isoVol) { throw "Failed to get drive letter for mounted ISO." }
        $isoRoot = "$($isoVol.DriveLetter):\"

        $installWim = Join-Path $isoRoot "sources\install.wim"
        $installEsd = Join-Path $isoRoot "sources\install.esd"
        $sourceImg = if (Test-Path -LiteralPath $installWim) { $installWim } elseif (Test-Path -LiteralPath $installEsd) { $installEsd } else { "" }
        $sourceImgRel = if ($sourceImg -eq $installWim) { "sources\install.wim" } elseif ($sourceImg -eq $installEsd) { "sources\install.esd" } else { "" }

        if ($EditionIndex -gt 0 -and $sourceImg) {
            Write-Host "Copying base ISO files (excluding $sourceImgRel) with progress..." -ForegroundColor Cyan
            Copy-TreeWithProgress -SourceRoot $isoRoot -DestRoot $usbRoot -ExcludeRelPaths @($sourceImgRel)

            New-Item -ItemType Directory -Path (Join-Path $usbRoot "sources") -Force | Out-Null
            $tempExportDir = Join-Path ([System.IO.Path]::GetTempPath()) ("usbforge_" + [Guid]::NewGuid().ToString("N"))
            New-Item -ItemType Directory -Path $tempExportDir -Force | Out-Null
            $exportedWim = Join-Path $tempExportDir "install.wim"

            Write-Host "Exporting Windows edition index $EditionIndex via DISM (this shows live progress)..." -ForegroundColor Cyan
            dism /Export-Image "/SourceImageFile:$sourceImg" "/SourceIndex:$EditionIndex" "/DestinationImageFile:$exportedWim" /CheckIntegrity
            if ($LASTEXITCODE -ne 0) { throw "DISM /Export-Image failed with exit code $LASTEXITCODE" }

            $expLen = (Get-Item -LiteralPath $exportedWim).Length
            if ($resolvedFs -eq "FAT32" -and $expLen -gt $Fat32MaxBytes) {
                Write-Host "Exported install.wim > 4 GiB. Splitting into <=3800 MiB install.swm parts for FAT32..." -ForegroundColor Yellow
                Invoke-DismSplitWithNotice -ImageFile $exportedWim -SwmFile (Join-Path $usbRoot 'sources\install.swm') -FileSizeMb 3800
            } else {
                Copy-Item -LiteralPath $exportedWim -Destination (Join-Path $usbRoot "sources\install.wim") -Force
            }
        } elseif ($resolvedFs -eq "FAT32" -and (Test-Path -LiteralPath $installWim) -and ((Get-Item -LiteralPath $installWim).Length -gt $Fat32MaxBytes)) {
            Write-Host "Detected sources\install.wim > 4 GiB. Copying base files with progress, then splitting via DISM..." -ForegroundColor Yellow
            Copy-TreeWithProgress -SourceRoot $isoRoot -DestRoot $usbRoot -ExcludeRelPaths @("sources\install.wim")

            $targetSwm = Join-Path $usbRoot "sources\install.swm"
            New-Item -ItemType Directory -Path (Split-Path $targetSwm) -Force | Out-Null
            Invoke-DismSplitWithNotice -ImageFile $installWim -SwmFile $targetSwm -FileSizeMb 3800
        } elseif ($resolvedFs -eq "FAT32" -and (Test-Path -LiteralPath $installEsd) -and ((Get-Item -LiteralPath $installEsd).Length -gt $Fat32MaxBytes)) {
            throw "sources\install.esd exceeds FAT32's 4 GiB limit! Re-run with -FileSystem NTFS (to keep all editions) OR pass -EditionIndex <N> (to export one edition for FAT32)."
        } else {
            Write-Host "Copying ISO contents to $usbRoot ..." -ForegroundColor Cyan
            Copy-TreeWithProgress -SourceRoot $isoRoot -DestRoot $usbRoot
        }

        if ($UnlockAllEditions) {
            $sourcesDir = Join-Path $usbRoot "sources"
            New-Item -ItemType Directory -Path $sourcesDir -Force | Out-Null
            $eiContent = "[Channel]`r`nRetail`r`n[VL]`r`n0`r`n"
            [System.IO.File]::WriteAllText((Join-Path $sourcesDir "ei.cfg"), $eiContent, [System.Text.Encoding]::ASCII)
            Write-Host "Wrote sources\ei.cfg (unlocks edition picker during Setup)." -ForegroundColor Green
        }

        if ($UnattendXml) {
            Copy-Item -LiteralPath $UnattendXml -Destination (Join-Path $usbRoot "autounattend.xml") -Force
            Write-Host "Copied autounattend.xml to USB root." -ForegroundColor Green
        }

        if ($PartitionScheme -eq "MBR") {
            $isoBootsect = Join-Path $isoRoot "boot\bootsect.exe"
            $bootsect = if (Test-Path -LiteralPath $isoBootsect) { $isoBootsect } else { (Get-Command bootsect.exe -ErrorAction SilentlyContinue).Source }
            if ($bootsect) {
                Write-Host "Writing Legacy BIOS boot sector (MBR)..." -ForegroundColor Cyan
                & $bootsect /nt60 "${driveLetter}:" /mbr | Out-Host
                if ($LASTEXITCODE -ne 0) {
                    Write-Warning "bootsect returned exit code $LASTEXITCODE; UEFI boot may still work, check Legacy BIOS boot."
                }
            } else {
                Write-Warning "bootsect.exe not found in ISO or PATH; MBR partition is marked Active, but Legacy BIOS bootcode was not updated."
            }
        }
    } finally {
        if ($tempExportDir -and (Test-Path -LiteralPath $tempExportDir)) {
            Remove-Item -LiteralPath $tempExportDir -Recurse -Force -ErrorAction SilentlyContinue
        }
        Dismount-DiskImage -ImagePath $isoFull -ErrorAction SilentlyContinue | Out-Null
    }

    Write-Host "Flushing file system buffers..." -ForegroundColor Cyan
    Write-VolumeCache -DriveLetter $driveLetter -ErrorAction SilentlyContinue
    Write-Host "DONE! Bootable Windows USB ($PartitionScheme + $resolvedFs) ready at $usbRoot" -ForegroundColor Green
} else {
    # Raw DD-style sector write for hybrid Linux ISOs
    Write-Host "Clearing partition table on Disk $DiskNumber via diskpart so Windows releases volume locks..." -ForegroundColor Cyan
    $dpScript = "select disk $DiskNumber`nclean`n"
    $dpOut = $dpScript | diskpart
    if ($LASTEXITCODE -ne 0) {
        throw "diskpart clean failed:`n$dpOut"
    }
    Start-Sleep -Seconds 1

    # Re-verify USB immediately before opening physical device
    $disk = Get-Disk -Number $DiskNumber -ErrorAction Stop
    $null = Assert-SafeUsbDisk -Disk $disk -MinBytes $minNeeded

    $physPath = "\\.\PhysicalDrive$DiskNumber"
    Write-Host "Writing raw image to $physPath ..." -ForegroundColor Cyan
    $bufSize = 4 * 1024 * 1024  # 4 MiB aligned buffer
    $buffer = New-Object byte[] $bufSize
    $totalWritten = 0L
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $lastDraw = 0L

    $inStream = [System.IO.File]::Open($isoFull, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read)
    $outStream = New-Object System.IO.FileStream($physPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Write, [System.IO.FileShare]::ReadWrite, $bufSize, [System.IO.FileOptions]::WriteThrough)
    try {
        while (($read = $inStream.Read($buffer, 0, $bufSize)) -gt 0) {
            $writeLen = $read
            $rem = $writeLen % 512
            if ($rem -ne 0) {
                $pad = 512 - $rem
                [Array]::Clear($buffer, $writeLen, $pad)
                $writeLen += $pad
            }
            $outStream.Write($buffer, 0, $writeLen)
            $totalWritten += $read
            if (($sw.ElapsedMilliseconds - $lastDraw) -ge 150) {
                Write-InlineProgressBar -CurrentBytes $totalWritten -TotalBytes $isoBytes -ElapsedSeconds $sw.Elapsed.TotalSeconds -Prefix "Flashing"
                $lastDraw = $sw.ElapsedMilliseconds
            }
        }
        $outStream.Flush()
    } finally {
        $outStream.Close()
        $inStream.Close()
        $sw.Stop()
    }
    Write-InlineProgressBar -CurrentBytes $isoBytes -TotalBytes $isoBytes -ElapsedSeconds $sw.Elapsed.TotalSeconds -Prefix "Flashing"
    Write-Host ""

    # Verify first 16 MiB read-back SHA-256 against source ISO
    Write-Host "Verifying first 16 MiB read-back..." -ForegroundColor Cyan
    $checkLen = [int][math]::Min(16L * 1024 * 1024, $isoBytes)
    $srcBuf = New-Object byte[] $checkLen
    $dstBuf = New-Object byte[] $checkLen

    $sIn = [System.IO.File]::Open($isoFull, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read)
    $dIn = [System.IO.File]::Open($physPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
    try {
        $null = $sIn.Read($srcBuf, 0, $checkLen)
        $null = $dIn.Read($dstBuf, 0, $checkLen)
    } finally {
        $sIn.Close()
        $dIn.Close()
    }

    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $h1 = [BitConverter]::ToString($sha.ComputeHash($srcBuf)).Replace("-", "").ToLowerInvariant()
        $h2 = [BitConverter]::ToString($sha.ComputeHash($dstBuf)).Replace("-", "").ToLowerInvariant()
    } finally {
        $sha.Dispose()
    }

    if ($h1 -ne $h2) {
        throw "VERIFICATION FAILED: Read-back hash ($h2) does not match source ($h1)."
    }
    Write-Host "DONE! Raw image written and first 16 MiB verified (SHA-256: $h1)." -ForegroundColor Green
}
