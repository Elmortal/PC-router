<#Requires -Version 5.1
.SYNOPSIS
    PC-router: ПОЛНАЯ замена основной ОС (Windows -> OpenWrt) — подготовка из Windows.

.DESCRIPTION
    Сценарий «компьютер становится роутером навсегда»:
      1) Этот скрипт (от администратора) записывает готовый образ на USB-флешку
         (используется тот же механизм, что в write-to-computer.ps1).
      2) Компьютер перезагружается с флешки (boot-меню F8-F12).
      3) В загрузившейся OpenWrt одной командой образ пишется на ВНУТРЕННИЙ диск:
             pc-router-install-to-disk --from-github --device /dev/<внутренний_диск>
         (или --image <файл>, если образ лежит на отдельной FAT-флешке).
      4) После перезагрузки ПК грузится с внутреннего диска уже только в OpenWrt:
         Windows на этом диске полностью заменена. Флешки больше не нужны.

    Почему нельзя просто «перезаписать системный диск из-под работающей Windows»:
    Windows держит системный диск занятым — запись будет повреждённой. Поэтому
    запись выполняется из загруженной с флешки OpenWrt (там диск свободен,
    а скрипт-установщик откажется писать на саму загрузочную флешку).

    Прежние варианты никуда не деваются: второй диск с сохранением Windows
    (write-to-computer.ps1), временная загрузка с флешки, QEMU-тест.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\install-replace-main-os.ps1 -DryRun

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\install-replace-main-os.ps1

.NOTES
    - Запуск от администратора (для реальной записи на флешку; -DryRun — без него).
    - Нужна USB-флешка от 8 ГБ (ЕРЁТ все её данные).
    - Если готового образа в out\ нет — скрипт сам запустит сборку в WSL
      (windows\build-image.ps1), это долго в первый раз.
    - Для шага 3 нужен интернет у OpenWrt (WiFi-аплинк из собранного образа
      или кабель) либо образ на отдельной FAT-флешке.
#>
[CmdletBinding()]
param(
    [string]$Image = "",
    [int]$UsbDiskNumber = -1,
    [switch]$Yes,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

function Find-Image {
    $outDir = Join-Path $repoRoot "out"
    foreach ($pattern in @("pc-router-*combined-efi.img.gz", "pc-router-*combined.img.gz", "*.img.gz")) {
        $found = Get-ChildItem -Path $outDir -Filter $pattern -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { return $found.FullName }
    }
    return $null
}

$Image = Find-Image -ErrorAction SilentlyContinue
if (-not $Image) {
    Write-Host "Готового образа в out\ нет — запускаю сборку в WSL (windows\build-image.ps1)..."
    if ($DryRun) {
        Write-Host "[dry-run] Здесь была бы сборка образа через WSL, затем запись на USB."
        Write-Host "[dry-run] Больше ничего не выполняю."
        exit 0
    }
    & (Join-Path $PSScriptRoot "build-image.ps1")
    if ($LASTEXITCODE -ne 0) { throw "Сборка образа в WSL завершилась с ошибкой (код $LASTEXITCODE)" }
    $Image = Find-Image
    if (-not $Image) { throw "После сборки образ в out\ не найден: $repoRoot\out" }
}
Write-Host "Образ: $Image"

# --- USB-диски (только они могут быть установщиком; внутренние не трогаем) ---
$usbDisks = @(Get-Disk | Where-Object { $_.BusType -eq "USB" -or $_.IsRemovable } | Sort-Object Number)
if ($usbDisks.Count -eq 0) {
    throw "USB-флешка не найдена. Вставьте флешку от 8 ГБ (на ней сотрутся все данные) и повторите."
}
Write-Host "`nНайденные USB-диски:"
foreach ($d in $usbDisks) {
    Write-Host ("  Диск {0}: {1}  {2:N0} ГБ" -f $d.Number, $d.FriendlyName, ($d.Size / 1GB))
}

if ($UsbDiskNumber -lt 0) {
    if ($DryRun) {
        Write-Host "`n[dry-run] План: записать образ на выбранную USB-флешку, затем перезагрузиться с неё и выполнить внутри OpenWrt:"
        Write-Host "  pc-router-install-to-disk --from-github --device /dev/<внутренний_диск>   (имя диска — по lsblk)"
        Write-Host "[dry-run] Больше ничего не выполняю."
        exit 0
    }
    $answer = Read-Host "`nНомер USB-диска для ЗАПИСЫВАЕМОГО установщика (данные на нём будут стёрты)"
    $parsed = 0
    if (-not [int]::TryParse(($answer | Out-String).Trim(), [ref]$parsed)) { throw "Некорректный номер диска: '$answer'" }
    $UsbDiskNumber = $parsed
}

$usbDisk = $usbDisks | Where-Object { $_.Number -eq $UsbDiskNumber } | Select-Object -First 1
if (-not $usbDisk) { throw "USB-диск $UsbDiskNumber не найден в списке выше" }

Write-Host "`nПлан полной замены ОС:"
Write-Host "  1) Записать образ на USB Диск $UsbDiskNumber ($($usbDisk.FriendlyName)) — данные флешки будут стёрты."
Write-Host "  2) Перезагрузить ПК, в boot-меню (F8-F12) выбрать эту флешку."
Write-Host "  3) В OpenWrt (SSH: root@192.168.5.1):  lsblk  — найти ВНУТРЕННИЙ диск (не флешку!) и выполнить:"
Write-Host "       pc-router-install-to-disk --from-github --device /dev/<имя_внутреннего_диска>"
Write-Host "  4) poweroff -> вынуть флешки -> включить: ПК грузится с внутреннего диска уже только в OpenWrt."
Write-Host "     Windows и все её данные на внутреннем диске при этом будут стёрты."

if ($DryRun) {
    Write-Host "`n[dry-run] Реальная запись на USB не выполняется."
    exit 0
}

if (-not $Yes) {
    $confirm = Read-Host "`nПодтвердите: флешка будет стёрта, а затем этот ПК станет роутером вместо Windows. Введите REPLACE"
    if ($confirm -ne "REPLACE") { throw "Подтверждение не совпало — отмена." }
}

Write-Host "`nЗаписываю образ на USB-диск $UsbDiskNumber через write-to-computer.ps1..."
$writer = Join-Path $PSScriptRoot "write-to-computer.ps1"
& $writer -Image $Image -DiskNumber $UsbDiskNumber -Yes
if ($LASTEXITCODE -ne 0) { throw "Запись на USB завершилась с ошибкой (код $LASTEXITCODE)" }

Write-Host @"

Установщик на флешке готов. Дальше вручную (шаги 2-4 напечатаны выше):
  1) Перезагрузите ЭТОТ компьютер, в boot-меню F8-F12 выберите USB-флешку.
  2) Подключитесь к загрузившейся OpenWrt (кабель в LAN-порт или её WiFi):
       ssh root@192.168.5.1
     (пароль root — заданный при сборке образа; если собирали через WSL мастером —
      тот самый пароль root, который вы вводили)
  3) Узнайте имя внутреннего диска и запишите образ на него — ЭТО СОТРЁТ WINDOWS:
       lsblk
       pc-router-install-to-disk --from-github --device /dev/<внутренний_диск>
  4) poweroff, выньте флешки, включите ПК — он загрузится с внутреннего диска в OpenWrt.
     Если BIOS снова тянется к USB — поправьте Boot Order (внутренний диск первым).

Если интернет у загруженной с флешки OpenWrt не поднимается (например, WiFi не завёлся),
альтернатива шагу 3: тот же --image с отдельной FAT-флешки, куда заранее скопирован .img.gz:
       pc-router-install-to-disk --image /mnt/data/<имя_файла>.img.gz --device /dev/<внутренний_диск>
"@
