<#
.SYNOPSIS
  One-command launcher for the live browser demo (web/consulta.html): API,
  job worker and a local web server for the page, on this laptop.

.USAGE
  powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 up [-Mode scripted|real] [-ApiPort 8040] [-WebPort 8041] [-NoBrowser]
  powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 status
  powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 down

  up      Starts the dev stack (scripts/devstack.ps1), migrates the database,
          starts the API (uvicorn), the worker (arq) and a static server for
          web/, sets up the demo tenant / API key / clinic template (once,
          reused later: scripts/demo_setup.py), writes web/demo.local.js and
          opens the page. Restarts the demo processes if they are running.
  down    Stops exactly the processes "up" started (API, worker, web server).
          The dev stack (Postgres, Redis, MinIO) keeps running.
  status  Shows what is running.

  -Mode scripted (default): every model role on the scripted stand-ins
          (percival.fakes.consultation.SCRIPTED_MODEL_ROLES). No model is
          called; the content is the bundled synthetic consultation.
  -Mode real: no role override -- the roles of .env / the catalog apply
          (real providers, real cost). Needs funded keys.

  The demo uses Redis database 1 (the test suite uses 0 and assumes no worker
  consumes it). Logs and PIDs: .demo\ (gitignored).

  Windows PowerShell 5.1 compatible (no &&, no ternary, no ??).
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet("up", "down", "status")]
    [string]$Action = "status",
    [ValidateSet("scripted", "real")]
    [string]$Mode = "scripted",
    [int]$ApiPort = 8040,
    [int]$WebPort = 8041,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$DemoDir = Join-Path $Root ".demo"
$PidDir = Join-Path $DemoDir "pids"
$LogDir = Join-Path $DemoDir "logs"
$RunFile = Join-Path $DemoDir "run.json"
$StateFile = Join-Path $DemoDir "state.json"
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$DemoRedisUrl = "redis://127.0.0.1:56379/1"
$Names = @("api", "worker", "web")

function Ensure-Dir([string]$Path) {
    if (-not (Test-Path $Path)) { New-Item -ItemType Directory -Force $Path | Out-Null }
}

function Test-TcpPort([int]$Port, [int]$TimeoutMs = 400) {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $ok = $client.ConnectAsync("127.0.0.1", $Port).Wait($TimeoutMs)
        $client.Close()
        return $ok
    } catch { return $false }
}

function Get-Tracked([string]$Name) {
    # The process "up" recorded under $Name, if it is still that process
    # (same PID *and* same start time: a reused PID is not ours).
    $file = Join-Path $PidDir "$Name.json"
    if (-not (Test-Path $file)) { return $null }
    try { $rec = Get-Content $file -Raw | ConvertFrom-Json } catch { return $null }
    $proc = Get-Process -Id $rec.pid -ErrorAction SilentlyContinue
    if ($null -eq $proc) { return $null }
    try { $started = $proc.StartTime.ToUniversalTime().ToString("o") } catch { return $null }
    if ($started -ne $rec.start_utc) { return $null }
    return $proc
}

function Stop-Tracked([string]$Name) {
    $file = Join-Path $PidDir "$Name.json"
    $proc = Get-Tracked $Name
    if ($null -ne $proc) {
        Write-Host "[demo] stopping $Name (pid $($proc.Id))..."
        # /T: the venv's python.exe is a launcher with the interpreter as a
        # child process -- stop the whole tree.
        & taskkill.exe /PID $proc.Id /T /F | Out-Null
        for ($i = 0; $i -lt 20; $i++) {
            if ($null -eq (Get-Process -Id $proc.Id -ErrorAction SilentlyContinue)) { break }
            Start-Sleep -Milliseconds 250
        }
    }
    if (Test-Path $file) { Remove-Item $file -Force }
}

function Start-Tracked([string]$Name, [string[]]$Arguments) {
    $out = Join-Path $LogDir "$Name.out.log"
    $err = Join-Path $LogDir "$Name.err.log"
    $proc = Start-Process -FilePath $Python -ArgumentList $Arguments -WorkingDirectory $Root `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput $out -RedirectStandardError $err
    $rec = @{
        name      = $Name
        pid       = $proc.Id
        start_utc = $proc.StartTime.ToUniversalTime().ToString("o")
        args      = ($Arguments -join " ")
    }
    Set-Content -Path (Join-Path $PidDir "$Name.json") -Value ($rec | ConvertTo-Json) -Encoding ASCII
    Write-Host "[demo] $Name started (pid $($proc.Id)); logs: .demo\logs\$Name.*.log"
    return $proc
}

function Show-LogTail([string]$Name) {
    $err = Join-Path $LogDir "$Name.err.log"
    if (Test-Path $err) {
        Write-Host "---- last lines of .demo\logs\$Name.err.log ----"
        Get-Content $err -Tail 25 | ForEach-Object { Write-Host "  $_" }
    }
}

function Stop-Demo {
    foreach ($name in $Names) { Stop-Tracked $name }
    if (Test-Path $RunFile) { Remove-Item $RunFile -Force }
}

function Assert-PortFree([int]$Port, [string]$What, [string]$Flag) {
    if (Test-TcpPort $Port) {
        throw ("Port $Port ($What) is already in use by another program. Close that program, " +
            "or choose another port with $Flag <port>.")
    }
}

function Wait-Http([string]$Url, [int]$Seconds, $Proc, [string]$Name) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if ($Proc.HasExited) {
            Show-LogTail $Name
            throw "$Name exited during startup (see .demo\logs\$Name.err.log)."
        }
        try {
            $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 3
            if ($r.StatusCode -eq 200) { return }
        } catch { }
        Start-Sleep -Milliseconds 500
    }
    Show-LogTail $Name
    throw "$Name did not answer on $Url within $Seconds s."
}

function Wait-WorkerReady($Proc, [int]$Seconds) {
    $err = Join-Path $LogDir "worker.err.log"
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if ($Proc.HasExited) {
            Show-LogTail "worker"
            throw "The worker exited during startup (see .demo\logs\worker.err.log)."
        }
        if ((Test-Path $err) -and (Select-String -Path $err -Pattern "Starting worker" -Quiet)) { return }
        Start-Sleep -Milliseconds 500
    }
    Write-Warning "[demo] the worker has not reported 'Starting worker' yet; check .demo\logs\worker.err.log"
}

function Set-ChildEnv([string]$Mode) {
    # Start-Process (5.1) has no -Environment: children inherit this
    # process's environment, so set it here and restore it afterwards.
    $saved = @{
        PERCIVAL_REDIS_URL   = $env:PERCIVAL_REDIS_URL
        PERCIVAL_MODEL_ROLES = $env:PERCIVAL_MODEL_ROLES
        PYTHONIOENCODING     = $env:PYTHONIOENCODING
    }
    $env:PERCIVAL_REDIS_URL = $DemoRedisUrl
    $env:PYTHONIOENCODING = "utf-8"
    if ($Mode -eq "scripted") {
        # All seven roles: an env var deep-merges with .env per role, so a
        # role left out would keep .env's (real) profile.
        $roles = & $Python -c "import json; from percival.fakes.consultation import SCRIPTED_MODEL_ROLES as r; print(json.dumps(r))"
        if ($LASTEXITCODE -ne 0 -or -not $roles) { throw "Could not read SCRIPTED_MODEL_ROLES." }
        $env:PERCIVAL_MODEL_ROLES = ($roles | Select-Object -Last 1).Trim()
    } else {
        Remove-Item Env:PERCIVAL_MODEL_ROLES -ErrorAction SilentlyContinue
    }
    return $saved
}

function Restore-Env($Saved) {
    foreach ($key in $Saved.Keys) {
        if ($null -eq $Saved[$key]) {
            Remove-Item "Env:$key" -ErrorAction SilentlyContinue
        } else {
            Set-Item "Env:$key" $Saved[$key]
        }
    }
}

function Start-Demo {
    if (-not (Test-Path $Python)) {
        throw "venv not found ($Python). See README > Development."
    }
    Ensure-Dir $DemoDir
    Ensure-Dir $PidDir
    Ensure-Dir $LogDir

    # A previous run of ours (any mode) is restarted, not duplicated.
    Stop-Demo

    Assert-PortFree $ApiPort "API" "-ApiPort"
    Assert-PortFree $WebPort "demo page" "-WebPort"

    Write-Host "[demo] dev stack (Postgres, Redis, MinIO)..."
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "devstack.ps1") up
    if (-not (Test-TcpPort 55432 1000)) { throw "Postgres is not reachable on port 55432." }
    if (-not (Test-TcpPort 56379 1000)) { throw "Redis is not reachable on port 56379." }
    if (-not (Test-TcpPort 59000 1000)) { throw "MinIO is not reachable on port 59000." }

    Write-Host "[demo] database migrations (alembic upgrade head)..."
    Push-Location $Root
    try {
        & $Python -m alembic upgrade head
        if ($LASTEXITCODE -ne 0) { throw "alembic upgrade head failed (exit $LASTEXITCODE)." }
    } finally { Pop-Location }

    $saved = Set-ChildEnv $Mode
    try {
        $api = Start-Tracked "api" @("-m", "uvicorn", "percival.app:app", "--app-dir", "src",
            "--host", "127.0.0.1", "--port", "$ApiPort")
        $worker = Start-Tracked "worker" @("-m", "arq", "percival.platform.queue.WorkerSettings")
        # Relative to the working directory ($Root): Start-Process (5.1) does
        # not quote arguments, so no absolute path that could hold a space.
        $web = Start-Tracked "web" @("-m", "http.server", "$WebPort", "--bind", "127.0.0.1",
            "--directory", "web")
    } finally {
        Restore-Env $saved
    }

    try {
        Wait-Http "http://127.0.0.1:$ApiPort/v1/health" 60 $api "api"
        Wait-WorkerReady $worker 30
        Wait-Http "http://127.0.0.1:$WebPort/consulta.html" 20 $web "web"

        Write-Host "[demo] demo tenant, key and clinic template..."
        & $Python (Join-Path $PSScriptRoot "demo_setup.py") --api-base "http://127.0.0.1:$ApiPort" `
            --mode $Mode --state $StateFile --out (Join-Path $Root "web\demo.local.js")
        if ($LASTEXITCODE -ne 0) { throw "Demo setup failed (exit $LASTEXITCODE)." }
    } catch {
        Write-Warning "[demo] startup failed; stopping what was started."
        Stop-Demo
        throw
    }

    $run = @{ mode = $Mode; api_port = $ApiPort; web_port = $WebPort; redis = $DemoRedisUrl;
        started_utc = (Get-Date).ToUniversalTime().ToString("o") }
    Set-Content -Path $RunFile -Value ($run | ConvertTo-Json) -Encoding ASCII

    $url = "http://127.0.0.1:$WebPort/consulta.html"
    Write-Host ""
    Write-Host "[demo] ready ($Mode mode): $url"
    if ($Mode -eq "scripted") {
        Write-Host "[demo] scripted mode: every model is a scripted stand-in; the page says so."
    } else {
        Write-Host "[demo] real mode: real providers from .env -- every consultation costs money."
    }
    Write-Host "[demo] stop with: powershell -ExecutionPolicy Bypass -File scripts\demo.ps1 down"
    if (-not $NoBrowser) { Start-Process $url }
}

function Show-Status {
    $mode = "-"
    $apiPort = $ApiPort
    $webPort = $WebPort
    if (Test-Path $RunFile) {
        $run = Get-Content $RunFile -Raw | ConvertFrom-Json
        $mode = $run.mode
        $apiPort = $run.api_port
        $webPort = $run.web_port
    }
    Write-Host "[demo] mode: $mode"
    foreach ($name in $Names) {
        $proc = Get-Tracked $name
        if ($null -ne $proc) {
            Write-Host "[demo] $name running (pid $($proc.Id))"
        } else {
            Write-Host "[demo] $name not running"
        }
    }
    if (Test-TcpPort $apiPort) { Write-Host "[demo] API port $apiPort open" }
    if (Test-TcpPort $webPort) { Write-Host "[demo] page: http://127.0.0.1:$webPort/consulta.html" }
    if (Test-Path $StateFile) {
        $state = Get-Content $StateFile -Raw | ConvertFrom-Json
        Write-Host "[demo] tenant $($state.tenant_id), template $($state.template) v$($state.template_version)"
    }
}

switch ($Action) {
    "up" { Start-Demo }
    "down" {
        Stop-Demo
        Write-Host "[demo] stopped (the dev stack keeps running; scripts\devstack.ps1 down stops it)."
    }
    "status" { Show-Status }
}
