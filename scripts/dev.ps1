param(
    [Parameter(Position = 0)]
    [ValidateSet("up", "start", "stop", "restart", "status", "logs", "open", "urls", "help")]
    [string]$Command = "help",

    [Parameter(Position = 1)]
    [ValidateSet("all", "backend", "frontend")]
    [string]$Target = "all",

    [switch]$OpenBrowser
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$RootDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$StateDir = if ($env:VIBE_DEV_STATE_DIR) { $env:VIBE_DEV_STATE_DIR } else { Join-Path $RootDir ".vibe-dev" }
$LogDir = Join-Path $StateDir "logs"
$PidDir = Join-Path $StateDir "pids"

$BackendHost = if ($env:VIBE_BACKEND_HOST) { $env:VIBE_BACKEND_HOST } else { "127.0.0.1" }
$BackendPort = if ($env:VIBE_BACKEND_PORT) { [int]$env:VIBE_BACKEND_PORT } else { 8899 }
$FrontendHost = if ($env:VIBE_FRONTEND_HOST) { $env:VIBE_FRONTEND_HOST } else { "127.0.0.1" }
$FrontendPort = if ($env:VIBE_FRONTEND_PORT) { [int]$env:VIBE_FRONTEND_PORT } else { 5899 }

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
New-Item -ItemType Directory -Force -Path $PidDir | Out-Null

function Resolve-PythonBin {
    if ($env:PYTHON -and (Test-Path $env:PYTHON)) { return $env:PYTHON }
    $venvPy = Join-Path $RootDir ".venv\Scripts\python.exe"
    if (Test-Path $venvPy) { return $venvPy }
    $agentVenvPy = Join-Path $RootDir "agent\.venv\Scripts\python.exe"
    if (Test-Path $agentVenvPy) { return $agentVenvPy }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    throw "Python executable not found. Expected .venv\Scripts\python.exe under $RootDir"
}

function Resolve-NodeBin {
    $cmd = Get-Command node -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    throw "Node.js (node.exe) not found in PATH."
}

function Resolve-NpmBin {
    $cmd = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $cmd2 = Get-Command npm -ErrorAction SilentlyContinue
    if ($cmd2) { return $cmd2.Source }
    throw "npm not found in PATH."
}

function Get-PidFile([string]$Service) {
    return Join-Path $PidDir "$Service.pid"
}

function Get-LogFile([string]$Service) {
    return Join-Path $LogDir "$Service.log"
}

function Get-ServiceUrl([string]$Service) {
    if ($Service -eq "backend") { return "http://$($BackendHost):$($BackendPort)/health" }
    if ($Service -eq "frontend") { return "http://$($FrontendHost):$($FrontendPort)" }
    throw "Unknown service: $Service"
}

function Test-ProcessAlive([int]$ProcessId) {
    if ($ProcessId -le 0) { return $false }
    $p = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    return ($null -ne $p -and -not $p.HasExited)
}

function Get-StoredPid([string]$Service) {
    $pf = Get-PidFile $Service
    if (-not (Test-Path $pf)) { return 0 }
    $raw = (Get-Content -Path $pf -ErrorAction SilentlyContinue | Select-Object -First 1)
    $parsed = 0
    if ([int]::TryParse("$raw".Trim(), [ref]$parsed)) { return $parsed }
    return 0
}

function Test-ServiceRunning([string]$Service) {
    $procId = Get-StoredPid $Service
    return (Test-ProcessAlive $procId)
}

function Test-UrlReady([string]$Url, [int]$TimeoutMs = 3000) {
    try {
        $req = [System.Net.HttpWebRequest]::Create($Url)
        $req.Method = "GET"
        $req.Timeout = $TimeoutMs
        $req.ReadWriteTimeout = $TimeoutMs
        $resp = $req.GetResponse()
        $code = [int]$resp.StatusCode
        $resp.Close()
        return ($code -ge 200 -and $code -lt 500)
    } catch {
        return $false
    }
}

function Test-ServiceHealthy([string]$Service, [int]$Attempts = 2, [int]$TimeoutMs = 3000) {
    $url = Get-ServiceUrl $Service
    for ($i = 1; $i -le $Attempts; $i++) {
        if (Test-UrlReady -Url $url -TimeoutMs $TimeoutMs) {
            return $true
        }
        if ($i -lt $Attempts) {
            Start-Sleep -Milliseconds 400
        }
    }
    return $false
}

function Find-RepoPortOwner([int]$Port) {
    $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if (-not $conns) { return @() }
    $pids = $conns | Select-Object -ExpandProperty OwningProcess -Unique
    $matched = @()
    $normRoot = $RootDir.ToLowerInvariant()
    foreach ($procId in $pids) {
        if ($procId -le 4) { continue }
        try {
            $wmi = Get-CimInstance Win32_Process -Filter "ProcessId = $procId" -ErrorAction SilentlyContinue
            $cmdLine = "$($wmi.CommandLine)".ToLowerInvariant()
            $exePath = "$($wmi.ExecutablePath)".ToLowerInvariant()
            if ($cmdLine.Contains($normRoot) -or $exePath.Contains($normRoot) -or $cmdLine.Contains("api_server.py") -or $cmdLine.Contains("vite")) {
                $matched += [int]$procId
            }
        } catch {
            # Ignore inaccessible system processes
        }
    }
    return $matched
}

function Start-DetachedViaPython {
    param(
        [string]$Service,
        [string]$WorkDir,
        [string[]]$CmdArgs,
        [hashtable]$ExtraEnv = @{}
    )
    $pyBin = Resolve-PythonBin
    $spawnerScript = Join-Path $PSScriptRoot "_win_spawn.py"
    $logPath = Get-LogFile $Service
    $pidPath = Get-PidFile $Service

    $payloadJson = @{
        cwd      = $WorkDir
        log_path = $logPath
        pid_path = $pidPath
        cmd      = $CmdArgs
        env      = $ExtraEnv
    } | ConvertTo-Json -Compress -Depth 5

    $payloadB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($payloadJson))
    $spawnedOut = & $pyBin $spawnerScript $payloadB64
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to spawn $Service (exit code $LASTEXITCODE)"
    }
    $parsedPid = 0
    if (-not [int]::TryParse("$spawnedOut".Trim(), [ref]$parsedPid) -or $parsedPid -le 0) {
        throw "Failed to obtain valid PID for $Service (got: '$spawnedOut')"
    }
    Write-Host ("  [OK] {0} started (PID={1}) -> log: {2}" -f $Service, $parsedPid, $logPath) -ForegroundColor Green
}

function Start-Backend {
    $url = Get-ServiceUrl "backend"
    $running = Test-ServiceRunning "backend"
    $portOwners = Find-RepoPortOwner -Port $BackendPort
    if ($running -or $portOwners.Count -gt 0) {
        if (Test-ServiceHealthy -Service "backend" -Attempts 2 -TimeoutMs 3000) {
            $pidLabel = if ($running) { Get-StoredPid "backend" } else { ($portOwners -join ",") }
            Write-Host ("  [SKIP] backend already running and healthy (PID={0})" -f $pidLabel) -ForegroundColor Yellow
            return
        }
        $staleLabel = if ($running) { Get-StoredPid "backend" } else { ($portOwners -join ",") }
        Write-Host ("  [WARN] backend process (PID={0}) is unresponsive on {1}; restarting..." -f $staleLabel, $url) -ForegroundColor Yellow
        Stop-ServiceByName "backend"
        Start-Sleep -Milliseconds 500
    } elseif (Test-UrlReady $url) {
        Write-Host ("  [SKIP] backend already reachable at {0}" -f $url) -ForegroundColor Yellow
        return
    }
    $pyBin = Resolve-PythonBin
    $agentDir = Join-Path $RootDir "agent"
    $apiScript = Join-Path $agentDir "api_server.py"
    Write-Host ("Starting backend on http://{0}:{1} ..." -f $BackendHost, $BackendPort) -ForegroundColor Cyan
    Start-DetachedViaPython -Service "backend" -WorkDir $agentDir -CmdArgs @(
        $pyBin, "-u", $apiScript, "--host", $BackendHost, "--port", "$BackendPort"
    ) -ExtraEnv @{
        PYTHONPATH       = $agentDir
        PYTHONUTF8       = "1"
        PYTHONIOENCODING = "utf-8"
    }
}

function Start-Frontend {
    $url = Get-ServiceUrl "frontend"
    $running = Test-ServiceRunning "frontend"
    $portOwners = Find-RepoPortOwner -Port $FrontendPort
    if ($running -or $portOwners.Count -gt 0) {
        if (Test-ServiceHealthy -Service "frontend" -Attempts 2 -TimeoutMs 3000) {
            $pidLabel = if ($running) { Get-StoredPid "frontend" } else { ($portOwners -join ",") }
            Write-Host ("  [SKIP] frontend already running and healthy (PID={0})" -f $pidLabel) -ForegroundColor Yellow
            return
        }
        $staleLabel = if ($running) { Get-StoredPid "frontend" } else { ($portOwners -join ",") }
        Write-Host ("  [WARN] frontend process (PID={0}) is unresponsive on {1}; restarting..." -f $staleLabel, $url) -ForegroundColor Yellow
        Stop-ServiceByName "frontend"
        Start-Sleep -Milliseconds 500
    } elseif (Test-UrlReady $url) {
        Write-Host ("  [SKIP] frontend already reachable at {0}" -f $url) -ForegroundColor Yellow
        return
    }
    $frontendDir = Join-Path $RootDir "frontend"
    $viteJs = Join-Path $frontendDir "node_modules\vite\bin\vite.js"
    if (-not (Test-Path $viteJs)) {
        $npmBin = Resolve-NpmBin
        Write-Host "Installing frontend dependencies (npm install)..." -ForegroundColor Cyan
        Push-Location $frontendDir
        try {
            & $npmBin install
        } finally {
            Pop-Location
        }
    }
    $nodeBin = Resolve-NodeBin
    $apiUrl = if ($env:VITE_API_URL) { $env:VITE_API_URL } else { "http://$($BackendHost):$($BackendPort)" }
    Write-Host ("Starting frontend on http://{0}:{1} (API -> {2}) ..." -f $FrontendHost, $FrontendPort, $apiUrl) -ForegroundColor Cyan
    Start-DetachedViaPython -Service "frontend" -WorkDir $frontendDir -CmdArgs @(
        $nodeBin, $viteJs, "--host", $FrontendHost, "--port", "$FrontendPort", "--strictPort"
    ) -ExtraEnv @{
        VITE_API_URL = $apiUrl
    }
}

function Wait-ServiceReady([string]$Service, [int]$MaxSeconds = 35) {
    $url = Get-ServiceUrl $Service
    Write-Host -NoNewline ("Waiting for {0} ({1})" -f $Service, $url)
    for ($i = 1; $i -le $MaxSeconds; $i++) {
        if (Test-UrlReady $url) {
            Write-Host " ready!" -ForegroundColor Green
            return $true
        }
        $storedPid = Get-StoredPid $Service
        if ($storedPid -gt 0 -and -not (Test-ProcessAlive $storedPid)) {
            Write-Host " exited early!" -ForegroundColor Red
            $logFile = Get-LogFile $Service
            if (Test-Path $logFile) {
                Write-Host ("--- Last 25 lines of {0} ---" -f $logFile) -ForegroundColor Yellow
                Get-Content -Path $logFile -Tail 25 | ForEach-Object { Write-Host "  $_" }
            }
            return $false
        }
        Write-Host -NoNewline "."
        Start-Sleep -Seconds 1
    }
    Write-Host (" timeout after {0}s (check {1})" -f $MaxSeconds, (Get-LogFile $Service)) -ForegroundColor Red
    $logFile = Get-LogFile $Service
    if (Test-Path $logFile) {
        Write-Host ("--- Last 25 lines of {0} ---" -f $logFile) -ForegroundColor Yellow
        Get-Content -Path $logFile -Tail 25 | ForEach-Object { Write-Host "  $_" }
    }
    return $false
}

function Stop-ProcessTree([int]$ProcId, [string]$Label) {
    if ($ProcId -le 0) { return }
    if (Test-ProcessAlive $ProcId) {
        Write-Host ("  Stopping {0} (PID={1}) ..." -f $Label, $ProcId) -ForegroundColor Cyan
        & taskkill.exe /PID $ProcId /T /F 2>&1 | Out-Null
    }
}

function Stop-ServiceByName([string]$Service) {
    $pf = Get-PidFile $Service
    $storedPid = Get-StoredPid $Service
    if ($storedPid -gt 0) {
        Stop-ProcessTree -ProcId $storedPid -Label $Service
    }
    if (Test-Path $pf) {
        Remove-Item -Force $pf -ErrorAction SilentlyContinue
    }
    $port = if ($Service -eq "backend") { $BackendPort } else { $FrontendPort }
    $extraPids = Find-RepoPortOwner -Port $port
    foreach ($ep in $extraPids) {
        if ($ep -ne $storedPid) {
            Stop-ProcessTree -ProcId $ep -Label ("{0} port-{1} listener" -f $Service, $port)
        }
    }
    Write-Host ("  [STOPPED] {0}" -f $Service) -ForegroundColor Green
}

function Show-Urls {
    Write-Host ""
    Write-Host "==========================================" -ForegroundColor DarkGray
    Write-Host ("  Frontend Web : http://{0}:{1}" -f $FrontendHost, $FrontendPort) -ForegroundColor Green
    Write-Host ("  Monitor Board: http://{0}:{1}/monitor" -f $FrontendHost, $FrontendPort) -ForegroundColor Cyan
    Write-Host ("  Backend API  : http://{0}:{1}" -f $BackendHost, $BackendPort) -ForegroundColor Gray
    Write-Host ("  Swagger Docs : http://{0}:{1}/docs" -f $BackendHost, $BackendPort) -ForegroundColor Gray
    Write-Host "==========================================" -ForegroundColor DarkGray
}

function Show-Status {
    foreach ($svc in @("backend", "frontend")) {
        $port = if ($svc -eq "backend") { $BackendPort } else { $FrontendPort }
        $url = Get-ServiceUrl $svc
        $storedPid = Get-StoredPid $svc
        $logPath = Get-LogFile $svc
        if ($storedPid -gt 0 -and (Test-ProcessAlive $storedPid)) {
            $healthy = if (Test-UrlReady $url) { "healthy" } else { "starting/unresponsive" }
            Write-Host ("{0,-10} RUNNING ({1})  PID={2}  Port={3}  Log={4}" -f $svc, $healthy, $storedPid, $port, $logPath) -ForegroundColor Green
        } elseif (Test-UrlReady $url) {
            $owners = (Find-RepoPortOwner -Port $port) -join ","
            Write-Host ("{0,-10} RUNNING (external PID={1})  URL={2}" -f $svc, $owners, $url) -ForegroundColor Yellow
        } else {
            Write-Host ("{0,-10} STOPPED  (Port {1} free)" -f $svc, $port) -ForegroundColor DarkGray
        }
    }
    Show-Urls
}

function Open-FrontendBrowser {
    $webUrl = "http://$($FrontendHost):$($FrontendPort)"
    Write-Host ("Opening browser: {0}" -f $webUrl) -ForegroundColor Cyan
    Start-Process $webUrl | Out-Null
}

switch ($Command) {
    { $_ -in @("up", "start") } {
        Start-Backend
        Start-Frontend
        $okBack = Wait-ServiceReady -Service "backend" -MaxSeconds 60
        $okFront = Wait-ServiceReady -Service "frontend" -MaxSeconds 40
        if (-not ($okBack -and $okFront)) {
            Write-Host "Startup failed; cleaning up failed service(s)..." -ForegroundColor Red
            if (-not $okFront) { Stop-ServiceByName "frontend" }
            if (-not $okBack)  { Stop-ServiceByName "backend" }
            exit 1
        }
        Show-Urls
        if ($OpenBrowser) {
            Open-FrontendBrowser
        }
    }
    "stop" {
        if ($Target -in @("all", "frontend")) { Stop-ServiceByName "frontend" }
        if ($Target -in @("all", "backend"))  { Stop-ServiceByName "backend" }
    }
    "restart" {
        if ($Target -in @("all", "frontend")) { Stop-ServiceByName "frontend" }
        if ($Target -in @("all", "backend"))  { Stop-ServiceByName "backend" }
        Start-Sleep -Milliseconds 500
        if ($Target -in @("all", "backend")) {
            Start-Backend
            if (-not (Wait-ServiceReady -Service "backend" -MaxSeconds 60)) { exit 1 }
        }
        if ($Target -in @("all", "frontend")) {
            Start-Frontend
            if (-not (Wait-ServiceReady -Service "frontend" -MaxSeconds 40)) { exit 1 }
        }
        Show-Urls
    }
    "status" {
        Show-Status
    }
    "logs" {
        $svc = if ($Target -eq "all") { "backend" } else { $Target }
        $lf = Get-LogFile $svc
        if (-not (Test-Path $lf)) { New-Item -ItemType File -Force -Path $lf | Out-Null }
        Write-Host ("Tailing {0} (Ctrl+C to exit)..." -f $lf) -ForegroundColor Cyan
        Get-Content -Path $lf -Tail 60 -Wait
    }
    "open" {
        Open-FrontendBrowser
    }
    "urls" {
        Show-Urls
    }
    default {
        Write-Host "Usage: .\scripts\dev.ps1 <up|stop|restart|status|logs|open|urls> [all|backend|frontend] [-OpenBrowser]"
    }
}
