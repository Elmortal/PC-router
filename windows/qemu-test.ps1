<#Requires -Version 5.1
.SYNOPSIS
    PC-router: тест образа OpenWrt в QEMU на Windows — без стирания дисков.

.DESCRIPTION
    Windows-аналог scripts/qemu-test.sh: распаковывает .img.gz во временный
    диск, запускает QEMU в snapshot-режиме (запись идёт во временный overlay,
    исходный образ не портится), пробрасывает SSH/LuCI/HA/FileBrowser на
    локальные порты и проверяет, что LuCI и панель отвечают.
    WiFi в QEMU не эмулируется — проверяются загрузка, Ethernet, веб-интерфейсы
    и службы. Для настоящего роутера образ пишется на носитель и ПК грузится с него.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\qemu-test.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\qemu-test.ps1 -RequireHA -TimeoutSec 900

.NOTES
    Нужен QEMU для Windows:
      winget install SoftwareFreedomConservancy.QEMU
    или скачать с qemu.org и установить в C:\Program Files\qemu.
    WHPX-ускорение (Windows Hypervisor Platform) используется, если доступно,
    иначе — программная эмуляция TCG (медленнее, но работает везде).
#>
[CmdletBinding()]
param(
    [string]$Image = "",
    [int]$TimeoutSec = 240,
    [switch]$RequireHA,
    [int]$MemoryMB = 3072,
    [int]$Cpus = 2,
    [int]$SshPort = 2222,
    [int]$HttpPort = 18080,
    [int]$HaPort = 18123,
    [int]$FbPort = 18082
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$workDir = Join-Path $repoRoot "build\windows-qemu-test"

function Find-Qemu {
    $cmd = Get-Command "qemu-system-x86_64.exe" -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($p in @("C:\Program Files\qemu\qemu-system-x86_64.exe",
                     "C:\Program Files (x86)\qemu\qemu-system-x86_64.exe")) {
        if (Test-Path $p) { return $p }
    }
    return $null
}

function Expand-GzipFile([string]$Src, [string]$Dst) {
    $inStream = [System.IO.File]::OpenRead($Src)
    $gz = New-Object System.IO.Compression.GZipStream($inStream, [System.IO.Compression.CompressionMode]::Decompress)
    $outStream = [System.IO.File]::Create($Dst)
    try { $gz.CopyTo($outStream) }
    finally { $outStream.Dispose(); $gz.Dispose(); $inStream.Dispose() }
}

function Test-PortFree([int]$Port) {
    $listeners = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    foreach ($ep in $listeners) { if ($ep.Port -eq $Port) { return $false } }
    return $true
}

function Test-TcpPort([int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne(1500)) { return $false }
        $client.EndConnect($iar)
        return $true
    }
    catch { return $false }
    finally { $client.Close() }
}

function Get-HttpCode([string]$Url) {
    # curl.exe есть в Windows 10/11 из коробки — паритет с bash-версией
    if (Get-Command curl.exe -ErrorAction SilentlyContinue) {
        $code = (& curl.exe -s -o NUL -w "%{http_code}" -m 5 $Url 2>$null)
        if ($code) { return $code.Trim() }
        return "000"
    }
    try {
        $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 5 -MaximumRedirection 0 -ErrorAction Stop
        return [string]$r.StatusCode
    }
    catch {
        if ($_.Exception.Response -and $_.Exception.Response.StatusCode) {
            return [string][int]$_.Exception.Response.StatusCode
        }
        return "000"
    }
}

$qemuExe = Find-Qemu
if (-not $qemuExe) {
    throw @"
qemu-system-x86_64.exe не найден. Поставьте QEMU для Windows:
  winget install SoftwareFreedomConservancy.QEMU
или скачайте установщик с https://www.qemu.org/download/#windows
"@
}
Write-Host "QEMU: $qemuExe"

if (-not $Image) {
    $outDir = Join-Path $repoRoot "out"
    foreach ($pattern in @("pc-router-*combined-efi.img.gz", "pc-router-*combined.img.gz", "*.img.gz")) {
        $found = Get-ChildItem -Path $outDir -Filter $pattern -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { $Image = $found.FullName; break }
    }
}
if (-not $Image -or -not (Test-Path $Image)) {
    throw "Образ не найден. Сначала соберите: .\windows\build-image.ps1  (или укажите -Image путь к .img.gz)"
}
Write-Host "Образ: $Image"

foreach ($port in @($SshPort, $HttpPort, $HaPort, $FbPort)) {
    if (-not (Test-PortFree $port)) {
        throw "Порт $port уже занят на этом компьютере. Укажите другой: -SshPort/-HttpPort/-HaPort/-FbPort"
    }
}

New-Item -ItemType Directory -Force -Path $workDir | Out-Null
$disk = Join-Path $workDir "disk.img"
$serialLog = Join-Path $workDir "qemu-serial.log"
$stdoutLog = Join-Path $workDir "qemu-stdout.log"
$stderrLog = Join-Path $workDir "qemu-stderr.log"

Write-Host "Распаковка образа в $disk ..."
if ($Image -like "*.img.gz") {
    Expand-GzipFile $Image $disk
} elseif ($Image -like "*.img") {
    Copy-Item $Image $disk -Force
} else {
    throw "Поддерживаются .img.gz и .img (для .img.xz распакуйте в WSL: xz -dk). Получено: $Image"
}

$driveArg = "`"file=$disk,format=raw,if=ide,snapshot=on`""
$netdevArg = "user,id=net0,hostfwd=tcp::${SshPort}-:22,hostfwd=tcp::${HttpPort}-:80,hostfwd=tcp::${HaPort}-:8123,hostfwd=tcp::${FbPort}-:8082"
$qemuArgs = @(
    "-machine", "q35,accel=whpx:tcg",
    "-cpu", "max",
    "-m", "$MemoryMB",
    "-smp", "$Cpus",
    "-drive", $driveArg,
    "-netdev", $netdevArg,
    "-device", "e1000,netdev=net0",
    "-display", "none",
    "-serial", "file:$serialLog",
    "-monitor", "none"
)
Write-Host "Запуск QEMU (snapshot, WHPX если доступен): ssh -p $SshPort root@127.0.0.1, LuCI http://127.0.0.1:$HttpPort/"
Write-Host "Serial-лог: $serialLog"

$proc = Start-Process -FilePath $qemuExe -ArgumentList $qemuArgs `
    -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog `
    -PassThru -NoNewWindow

try {
    # --- SSH ---
    Write-Host "Ожидание SSH на порту $SshPort (до $TimeoutSec сек)..."
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    $sshOk = $false
    while ((Get-Date) -lt $deadline) {
        if ($proc.HasExited) { throw "QEMU завершился раньше времени (код $($proc.ExitCode)). Лог: $stderrLog" }
        if (Test-TcpPort $SshPort) { $sshOk = $true; break }
        Start-Sleep -Seconds 2
    }
    if (-not $sshOk) {
        throw "SSH не поднялся за $TimeoutSec сек. Хвост serial-лога:`n$((Get-Content $serialLog -Tail 60 -ErrorAction SilentlyContinue) -join "`n")"
    }
    Write-Host "SSH порт отвечает."

    # --- LuCI ---
    Write-Host "Ожидание LuCI на http://127.0.0.1:$HttpPort/ ..."
    $deadline = (Get-Date).AddSeconds(120)
    $luciOk = $false; $code = "000"
    while ((Get-Date) -lt $deadline) {
        $code = Get-HttpCode "http://127.0.0.1:$HttpPort/"
        if ($code -in @("200", "301", "302")) { $luciOk = $true; break }
        Start-Sleep -Seconds 3
    }
    if (-not $luciOk) {
        throw "LuCI не отвечает (последний HTTP-код: $code). Хвост serial-лога:`n$((Get-Content $serialLog -Tail 60 -ErrorAction SilentlyContinue) -join "`n")"
    }
    Write-Host "LuCI отвечает (HTTP $code)."

    # --- панель ---
    $dash = ""
    if (Get-Command curl.exe -ErrorAction SilentlyContinue) {
        $dash = (& curl.exe -s -m 10 "http://127.0.0.1:$HttpPort/pc-router.html" 2>$null) -join "`n"
    }
    if ($dash -like "*PC-router*") {
        Write-Host "Дашборд /pc-router.html отвечает."
    } else {
        Write-Warning "Дашборд не содержит 'PC-router' (проверьте overlay в образе)"
    }

    # --- Home Assistant (опционально строго) ---
    if ($RequireHA) {
        Write-Host "Ожидание Home Assistant на :$HaPort (до $TimeoutSec сек; первый pull образа в VM может быть долгим)..."
        $deadline = (Get-Date).AddSeconds($TimeoutSec)
        $haOk = $false; $haCode = "000"
        while ((Get-Date) -lt $deadline) {
            $haCode = Get-HttpCode "http://127.0.0.1:$HaPort/"
            if ($haCode -in @("200", "301", "302")) { $haOk = $true; break }
            Start-Sleep -Seconds 10
        }
        if (-not $haOk) { throw "HA не поднялся за $TimeoutSec сек (первый запуск тянет образ; под TCG это долго)." }
        Write-Host "Home Assistant отвечает (HTTP $haCode)."
    } else {
        $haCode = Get-HttpCode "http://127.0.0.1:$HaPort/"
        Write-Host "HA сейчас: HTTP $haCode (при первом старте образ может ещё скачиваться; строго: -RequireHA)"
    }

    Write-Host "`nSMOKE-ТЕСТ ПРОЙДЕН: SSH + LuCI (+ панель) работают в QEMU на Windows."
    Write-Host "Serial-лог: $serialLog"
}
finally {
    if ($proc -and -not $proc.HasExited) {
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
        $proc.WaitForExit(10000) | Out-Null
    }
}
