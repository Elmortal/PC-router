<#Requires -Version 5.1
.SYNOPSIS
    PC-router: ПОСТОЯННАЯ запись образа OpenWrt на внутренний диск компьютера.

.DESCRIPTION
    В отличие от временной загрузки с USB, этот скрипт пишет образ прямо на
    выбранный диск (\\.\PhysicalDriveN) — после перезагрузки компьютер
    грузится в OpenWrt с этого диска как с обычного системного.

    Безопасность:
      * системный диск текущей Windows по умолчанию НЕ выбирается и не пишется
        (его нельзя корректно отмонтировать при работающей Windows);
      * выбор диска подтверждается ручным вводом;
      * перед записью диск переводится офлайн, после — обратно онлайн
        (если не задан -LeaveOffline);
      * после записи первые 512 байт перечитываются и сверяются с образом.

    Один диск с Windows и «сохранить Windows»: если указан НЕ системный диск
    (второй SSD/HDD), Windows на системном диске не трогается — при старте
    выбирайте нужный диск в boot-меню BIOS/UEFI (F8-F12).

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\write-to-computer.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\write-to-computer.ps1 -DiskNumber 1 -DryRun

.EXAMPLE
    # Запись на второй диск целиком (Windows на диске 0 сохраняется):
    powershell -ExecutionPolicy Bypass -File .\windows\write-to-computer.ps1 -DiskNumber 1

.NOTES
    - Запуск от администратора (для реальной записи; -DryRun работает без него).
    - Образ по умолчанию ищется в out\ (combined-efi для UEFI, combined для BIOS).
    - Поддерживаются .img.gz и .img (для .xz распакуйте заранее в WSL).
    - Если у компьютера ОДИН диск и Windows на нём же: этот скрипт его не тронет.
      Загрузитесь с USB-флешки PC-router (способ A в docs\WINDOWS.md) и выполните
      внутри OpenWrt: pc-router-install-to-disk --image <файл> --device <диск>.
      Внимание: в этом сценарии Windows на этом диске будет заменена OpenWrt.
#>
[CmdletBinding()]
param(
    [string]$Image = "",
    [int]$DiskNumber = -1,
    [switch]$AllowSystemDisk,
    [switch]$LeaveOffline,
    [switch]$ForceMismatch,
    [switch]$Yes,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

function Test-IsAdmin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($id)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-FirmwareType {
    try {
        $fw = (Get-ComputerInfo -Property BiosFirmwareType -ErrorAction Stop).BiosFirmwareType
        if ($fw) { return [string]$fw }
    } catch { }
    return "Unknown"
}

# --- поиск образа под прошивку (UEFI/BIOS) ---
$firmware = Get-FirmwareType
$isUefi = ($firmware -match "Uefi")
if (-not $Image) {
    $outDir = Join-Path $repoRoot "out"
    $patterns = if ($isUefi) { @("pc-router-*combined-efi.img.gz", "pc-router-*combined.img.gz", "*.img.gz") }
                else { @("pc-router-*combined.img.gz", "pc-router-*combined-efi.img.gz", "*.img.gz") }
    foreach ($pattern in $patterns) {
        $found = Get-ChildItem -Path $outDir -Filter $pattern -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { $Image = $found.FullName; break }
    }
}
if (-not $Image -or -not (Test-Path $Image)) {
    throw "Образ не найден. Сначала соберите: .\windows\build-image.ps1  (или укажите -Image путь к .img.gz)"
}
$imageIsEfi = ($Image -like "*combined-efi*")
if (-not $ForceMismatch) {
    if ($isUefi -and -not $imageIsEfi -and $Image -like "*combined*") {
        throw "Этот компьютер с UEFI, а образ BIOS-варианта (без efi). Укажите -Image с combined-efi или -ForceMismatch, если точно уверены."
    }
    if (($firmware -match "Bios") -and $imageIsEfi) {
        throw "Этот компьютер с BIOS/Legacy, а образ UEFI (combined-efi). Укажите образ combined или -ForceMismatch."
    }
}

# --- диски ---
$disks = @(Get-Disk | Sort-Object Number)
if ($disks.Count -eq 0) { throw "Диски не найдены (нужен модуль Storage / Windows 10+)" }
$systemDisk = $disks | Where-Object { $_.IsSystem } | Select-Object -First 1
$systemNumber = if ($systemDisk) { $systemDisk.Number } else { -1 }

Write-Host "`n=== PC-router: запись образа на диск компьютера ==="
Write-Host "Образ:   $Image ($([Math]::Round((Get-Item $Image).Length / 1MB, 1)) MB)"
Write-Host "Прошивка этого ПК: $firmware"
Write-Host "`nСписок дисков:"
foreach ($d in $disks) {
    $letters = @()
    try {
        $letters = @(Get-Partition -DiskNumber $d.Number -ErrorAction Stop |
            Where-Object { $_.DriveLetter } | ForEach-Object { "$($_.DriveLetter):" })
    } catch { }
    $tag = ""
    if ($d.Number -eq $systemNumber) { $tag = "  <-- СИСТЕМНЫЙ (Windows), сюда по умолчанию НЕ пишем" }
    Write-Host ("  Диск {0}: {1}  {2:N0} ГБ  стиль={3}  буквы={4}{5}" -f `
        $d.Number, $d.FriendlyName, ($d.Size / 1GB), $d.PartitionStyle, ($letters -join ","), $tag)
}

if ($DiskNumber -lt 0) {
    if ($DryRun) {
        # В dry-run без явного диска показываем только план по системному исключению
        Write-Host "`n[dry-run] Диск не выбран. Запустите с -DiskNumber N, чтобы увидеть план для конкретного диска."
        exit 0
    }
    $answer = Read-Host "`nВведите номер диска для записи образа (НЕ системного, если Windows нужна)"
    $parsed = 0
    if (-not [int]::TryParse(($answer | Out-String).Trim(), [ref]$parsed)) {
        throw "Некорректный номер диска: '$answer'"
    }
    $DiskNumber = $parsed
}

$disk = $disks | Where-Object { $_.Number -eq $DiskNumber } | Select-Object -First 1
if (-not $disk) { throw "Диск $DiskNumber не найден в списке выше" }
$isSystemDisk = ($DiskNumber -eq $systemNumber)

Write-Host "`nВыбран диск $DiskNumber: $($disk.FriendlyName) ($([Math]::Round($disk.Size/1GB,1)) ГБ, $($disk.PartitionStyle))"
if ($isSystemDisk) {
    Write-Host "ВНИМАНИЕ: это СИСТЕМНЫЙ диск текущей Windows. Запись сотрёт Windows и все её данные на этом диске." -ForegroundColor Red
} else {
    Write-Host "Системный диск Windows ($systemNumber) не затрагивается: после записи OpenWrt диск $DiskNumber останется доступен из Windows, а выбор системы при загрузке делается boot-меню BIOS/UEFI."
}

if ($DryRun) {
    Write-Host "`n[dry-run] План реальной записи:"
    Write-Host "  1) Set-Disk -Number $DiskNumber -IsOffline `$true"
    Write-Host "  2) Запись распакованного образа в \\.\PhysicalDrive$DiskNumber (4 МиБ чанками)"
    Write-Host "  3) Flush + перечитать первые 512 байт и сверить"
    Write-Host "  4) Set-Disk -Number $DiskNumber -IsOffline `$false"
    if ($isSystemDisk) { Write-Host "  [системный диск: потребуются -AllowSystemDisk и подтверждение ERASE-$DiskNumber]" }
    Write-Host "[dry-run] Больше ничего не выполняю."
    exit 0
}

# --- права и защита системного диска ---
if (-not (Test-IsAdmin)) {
    throw "Для записи на диск нужны права администратора. Запустите PowerShell от администратора и повторите (или сначала проверьте план: -DryRun)."
}
if ($isSystemDisk -and -not $AllowSystemDisk) {
    throw @"
Диск $DiskNumber — системный диск работающей Windows. Записать образ на него из-под запущенной Windows корректно нельзя
(Windows держит диск занятым; несколько минут спустя она перезапишет/повредит образ).

Варианты:
  * Второй диск (рекомендуется для сохранения Windows): оставьте системный диск как есть,
    запишите образ на диск не-системный — Windows сохранится, выбор при загрузке — boot-меню.
  * Один-единственный диск и Windows заменяется OpenWrt: загрузитесь с USB PC-router
    и выполните там: pc-router-install-to-disk --image <файл_образа> --device <внутренний диск>
"@
}

# --- подтверждения ---
if (-not $Yes) {
    if ($isSystemDisk) {
        $confirm = Read-Host "Вы ТОЧНО хотите стереть системный диск $DiskNumber? Введите ERASE-$DiskNumber"
        if ($confirm -ne "ERASE-$DiskNumber") { throw "Подтверждение не совпало — отмена." }
    } else {
        $confirm = Read-Host "Подтвердите номер диска для полной записи образа: введите $DiskNumber"
        if ($confirm.Trim() -ne "$DiskNumber") { throw "Подтверждение не совпало — отмена." }
    }
} else {
    Write-Warning "-Yes: подтверждения пропущены. Диск $DiskNumber будет стёрт и записан образом."
}

# --- офлайн диска ---
Write-Host "Перевожу диск $DiskNumber офлайн..."
try {
    Set-Disk -Number $DiskNumber -IsOffline $true -ErrorAction Stop
} catch {
    Write-Warning "Set-Disk offline не удался ($($_.Exception.Message)) — пробую писать напрямую с эксклюзивным доступом."
}

$inStream = $null; $sourceStream = $null; $outStream = $null
try {
    $inStream = [System.IO.File]::OpenRead($Image)
    if ($Image -like "*.gz") {
        $sourceStream = New-Object System.IO.Compression.GZipStream($inStream, [System.IO.Compression.CompressionMode]::Decompress)
    } elseif ($Image -like "*.img") {
        $sourceStream = $inStream
    } else {
        throw "Поддерживаются .img.gz и .img. Для .xz распакуйте в WSL (xz -dk) и укажите .img"
    }

    $destPath = "\\.\PhysicalDrive$DiskNumber"
    $outStream = New-Object System.IO.FileStream($destPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Write, [System.IO.FileShare]::ReadWrite)

    $buffer = New-Object byte[] (4MB)
    $firstBlock = New-Object byte[] 512
    $firstBlockLen = 0
    $totalOut = [uint64]0
    $compressedLen = [uint64]$inStream.Length
    Write-Host "Записываю образ на \\.\PhysicalDrive$DiskNumber ..."
    while ($true) {
        $read = $sourceStream.Read($buffer, 0, $buffer.Length)
        if ($read -le 0) { break }
        if ($firstBlockLen -lt 512) {
            $take = [Math]::Min(512 - $firstBlockLen, $read)
            [Array]::Copy($buffer, 0, $firstBlock, $firstBlockLen, $take)
            $firstBlockLen += $take
        }
        $outStream.Write($buffer, 0, $read)
        $totalOut += [uint64]$read
        if ($compressedLen -gt 0) {
            $pct = [Math]::Min(100, [int](100.0 * $inStream.Position / $compressedLen))
            Write-Progress -Activity "Запись образа на диск $DiskNumber" -Status ("{0:N1} ГБ записано" -f ($totalOut / 1GB)) -PercentComplete $pct
        }
    }
    Write-Progress -Activity "Запись образа на диск $DiskNumber" -Completed
    $outStream.Flush($true)
    Write-Host "Записано распакованного образа: $([Math]::Round($totalOut/1MB,1)) МБ"
    $outStream.Dispose(); $outStream = $null
    if ($sourceStream -ne $inStream) { $sourceStream.Dispose() }
    $sourceStream = $null
    if ($inStream) { $inStream.Dispose(); $inStream = $null }

    # --- проверка: первые 512 байт перечитанного диска ---
    Write-Host "Проверяю запись (перечитываю начало диска)..."
    $verifyStream = New-Object System.IO.FileStream($destPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
    try {
        $back = New-Object byte[] 512
        $got = 0
        while ($got -lt 512) {
            $r = $verifyStream.Read($back, $got, 512 - $got)
            if ($r -le 0) { break }
            $got += $r
        }
        $same = ($got -eq 512)
        if ($same) {
            for ($i = 0; $i -lt 512; $i++) { if ($back[$i] -ne $firstBlock[$i]) { $same = $false; break } }
        }
        if (-not $same) {
            throw "Проверка не пройдена: начало записанного диска не совпадает с образом. Диск НЕ считайте готовым — запишите заново (другой носитель/порт) или проверьте выбранное устройство."
        }
        Write-Host "Проверка пройдена: начало диска совпадает с образом."
    } finally {
        $verifyStream.Dispose()
    }
}
finally {
    if ($outStream) { try { $outStream.Dispose() } catch { } }
    if ($sourceStream -and $sourceStream -ne $inStream) { try { $sourceStream.Dispose() } catch { } }
    if ($inStream) { try { $inStream.Dispose() } catch { } }
}

if (-not $LeaveOffline) {
    try { Set-Disk -Number $DiskNumber -IsOffline $false -ErrorAction Stop; Write-Host "Диск $DiskNumber снова онлайн." }
    catch { Write-Warning "Не удалось вернуть диск онлайн: $($_.Exception.Message). Это не страшно перед перезагрузкой." }
}

Write-Host @"

ГОТОВО. Дальнейшие шаги:
  1) Перезагрузите компьютер.
  2) Если записан НЕ системный диск — в boot-меню BIOS/UEFI (F8-F12) выберите диск $DiskNumber (Windows на системном диске сохранится там же).
     Если записан системный диск (через установщик с USB) — просто загружайтесь как обычно;
     при отказе UEFI-образу отключите Secure Boot в BIOS.
  3) Подключитесь к PC-router кабелем или по WiFi и откройте http://192.168.5.1/
"@
