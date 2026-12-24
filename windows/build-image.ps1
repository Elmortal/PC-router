<#Requires -Version 5.1
.SYNOPSIS
    PC-router: сборка образа OpenWrt из Windows через WSL2.

.DESCRIPTION
    Image Builder от OpenWrt — это Linux-инструменты, поэтому сборка честно
    выполняется внутри WSL (Ubuntu), а запуск делается из PowerShell одной
    командой. Мастер настройки при первом запуске спрашивает параметры
    прямо в этом окне. Готовый .img.gz возвращается в папку out\ репозитория.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\build-image.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\build-image.ps1 -Wizard -DryRun

.NOTES
    - Нужен включённый WSL2 с дистрибутивом (по умолчанию Ubuntu):
        wsl --install -d Ubuntu
      После установки дистрибутива его нужно один раз запустить (создастся
      пользователь Linux) и перезагрузить Windows, если попросит установщик.
    - Первый запуск качает пакеты и образ OpenWrt — это минуты/десятки минут
      и гигабайты трафика до папки сборки внутри WSL.
    - Скрипт ничего не пишет на физические диски Windows: только читает
      репозиторий и кладёт результат в out\.
#>
[CmdletBinding()]
param(
    [string]$Distro = "Ubuntu",
    [switch]$Wizard,
    [switch]$DryRun,
    [string]$OpenWrtVersion = ""
)

$ErrorActionPreference = "Stop"

function Assert-LastExitCode([string]$What) {
    if ($LASTEXITCODE -ne 0) {
        throw "$What завершилось с ошибкой (код $LASTEXITCODE)"
    }
}

# --- WSL есть? ---
if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) {
    throw @"
wsl.exe не найден. Включите WSL2 в PowerShell от администратора:
  wsl --install -d Ubuntu
Затем перезагрузите компьютер и один раз запустите Ubuntu из меню Пуск
(создание пользователя Linux), после этого повторите этот скрипт.
"@
}

$distros = @(& wsl.exe --list --quiet 2>$null | ForEach-Object { $_.Trim() } | Where-Object { $_ })
if ($LASTEXITCODE -ne 0 -or $distros.Count -eq 0) {
    throw "WSL установлен, но дистрибутивов не видно. Поставьте Ubuntu:  wsl --install -d Ubuntu"
}
if ($distros -notcontains $Distro) {
    throw @"
Дистрибутив '$Distro' не найден. Доступные: $($distros -join ', ').
Поставьте нужный:  wsl --install -d $Distro
Или запустите с другим:  .\windows\build-image.ps1 -Distro <имя>
"@
}
Write-Host "WSL-дистрибутив: $Distro"

# --- путь репозитория в формате Linux (/mnt/c/...) ---
$winRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
# -u root: не зависит от того, создан ли обычный пользователь Linux при первом запуске
$wslWinRoot = (& wsl.exe -d $Distro -u root -- wslpath -a $winRoot).Trim()
if (-not $wslWinRoot) {
    throw "Не удалось получить Linux-путь для $winRoot через wslpath"
}
Write-Host "Репозиторий: $winRoot  ->  $wslWinRoot"

# --- зависимости внутри WSL (ставит только отсутствующее) ---
Write-Host "Проверяю/ставлю зависимости в WSL (apt)..."
& wsl.exe -d $Distro -u root -- bash -lc "apt-get update -qq && apt-get install -y -qq rsync zstd xz-utils make python3 curl perl gawk gzip coreutils ca-certificates"
Assert-LastExitCode "Установка зависимостей в WSL"

# --- собственно сборка: скрипт внутри WSL сам синхронизирует исходники,
#     при необходимости запускает мастер (интерактивно, в этом же окне)
#     и копирует результат обратно в out\ на Windows ---
$wslArgs = @()
if ($Wizard) { $wslArgs += "--wizard" }
if ($DryRun) { $wslArgs += "--dry-run" }
if ($OpenWrtVersion) { $wslArgs += @("--version", $OpenWrtVersion) }

Write-Host "`n=== Сборка образа OpenWrt в WSL ==="
& wsl.exe -d $Distro -u root -- "$wslWinRoot/windows/build-in-wsl.sh" @wslArgs
Assert-LastExitCode "Сборка образа в WSL"

$outDir = Join-Path $winRoot "out"
Write-Host "`nГотово. Образы лежат в: $outDir"
Get-ChildItem -Path $outDir -Filter "*.img.gz" -ErrorAction SilentlyContinue |
    ForEach-Object { Write-Host ("  {0}  ({1:N1} MB)" -f $_.Name, ($_.Length / 1MB)) }
Write-Host @"
Дальше (docs\WINDOWS.md):
  1) Rufus или balenaEtcher -> выбрать .img.gz -> USB -> в Rufus режим DD.
  2) Загрузить целевой ПК с этой флешки (UEFI-образ для UEFI).
  Или сначала проверить в виртуалке: .\windows\qemu-test.ps1
"@
