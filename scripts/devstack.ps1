<#
.SYNOPSIS
  Local dev stack (Postgres, Redis, MinIO) without Docker or admin rights.
  Binaries are pip-installed (pgserver) or downloaded once into .devstack/ (gitignored).

.USAGE
  powershell -File scripts/devstack.ps1 up
  powershell -File scripts/devstack.ps1 down
  powershell -File scripts/devstack.ps1 status
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet("up", "down", "status")]
    [string]$Action = "status"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Dev = Join-Path $Root ".devstack"
$PidDir = Join-Path $Dev "pids"

# Must match src/percival/config.py defaults.
$PgPort = 55432
$PgSuperuser = "postgres"
$PgAppUser = "percival"
$PgAppPass = "percival"
$PgAppDb = "percival"

$RedisPort = 56379
$RedisReleaseApi = "https://api.github.com/repos/tporadowski/redis/releases/latest"

$MinioPort = 59000
$MinioConsolePort = 59001
$MinioUser = "percival"
$MinioPass = "percival-dev-secret"
$MinioUrl = "https://dl.min.io/server/minio/release/windows-amd64/minio.exe"

function Ensure-Dir([string]$Path) {
    if (-not (Test-Path $Path)) { New-Item -ItemType Directory -Force $Path | Out-Null }
}

Ensure-Dir $Dev
Ensure-Dir $PidDir

# ---------------------------------------------------------------- Postgres --

function Get-PgBinDir {
    $venvPy = Join-Path $Root ".venv\Scripts\python.exe"
    if (-not (Test-Path $venvPy)) {
        throw "venv not found. Run: py -3.12 -m venv .venv; .venv\Scripts\python -m pip install -e `".[dev]`" pgserver"
    }
    $site = & $venvPy -c "import pgserver, os; print(os.path.dirname(pgserver.__file__))"
    if (-not $site) { throw "pgserver not installed. Run: .venv\Scripts\python -m pip install pgserver" }
    return (Join-Path $site.Trim() "pginstall\bin")
}

function Test-TcpPort([string]$HostName, [int]$Port, [int]$TimeoutMs = 1000) {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $ok = $client.ConnectAsync($HostName, $Port).Wait($TimeoutMs)
        $client.Close()
        return $ok
    } catch { return $false }
}

# NOTE: we launch postgres.exe directly (not via pg_ctl start). In this
# non-interactive automation environment, `pg_ctl start` on Windows hangs
# indefinitely waiting to detach a console it never gets. Direct Start-Process
# + a pidfile (same pattern as Redis/MinIO below) avoids that entirely.
function Start-Pg {
    $bin = Get-PgBinDir
    $data = Join-Path $Dev "pgdata"
    $log = Join-Path $Dev "pg.log"
    $pidFile = Join-Path $PidDir "postgres.pid"

    if (-not (Test-Path (Join-Path $data "PG_VERSION"))) {
        Ensure-Dir $data
        Write-Host "[postgres] initializing data dir ($data)..."
        & "$bin\initdb.exe" -D $data -U $PgSuperuser -A trust --locale=C --encoding=UTF8 *> $null
    }

    if ((Test-Path $pidFile) -and (Get-Process -Id (Get-Content $pidFile) -ErrorAction SilentlyContinue)) {
        Write-Host "[postgres] already running"
    } elseif (Test-TcpPort "127.0.0.1" $PgPort 300) {
        Write-Host "[postgres] already running (port $PgPort open, untracked pid)"
    } else {
        Write-Host "[postgres] starting on 127.0.0.1:$PgPort..."
        $proc = Start-Process -FilePath "$bin\postgres.exe" `
            -ArgumentList @("-D", $data, "-p", $PgPort, "-h", "127.0.0.1") `
            -WindowStyle Hidden -PassThru -RedirectStandardOutput $log -RedirectStandardError "$log.err"
        Set-Content -Path $pidFile -Value $proc.Id
    }

    $ready = $false
    for ($i = 0; $i -lt 30; $i++) {
        if (Test-TcpPort "127.0.0.1" $PgPort 500) { $ready = $true; break }
        Start-Sleep -Milliseconds 500
    }
    if (-not $ready) { throw "[postgres] did not become ready on port $PgPort" }

    # NOT superuser: superusers (and, without FORCE ROW LEVEL SECURITY, table
    # owners) bypass Postgres row-level security entirely. The app role must
    # be an ordinary role for RLS policies (task 1.5) to mean anything.
    [string]$roleExists = & "$bin\psql.exe" -h 127.0.0.1 -p $PgPort -U $PgSuperuser -d postgres -tAc `
        "SELECT 1 FROM pg_roles WHERE rolname='$PgAppUser'"
    if ($roleExists.Trim() -ne "1") {
        Write-Host "[postgres] creating role '$PgAppUser'..."
        & "$bin\psql.exe" -h 127.0.0.1 -p $PgPort -U $PgSuperuser -d postgres -c `
            "CREATE ROLE $PgAppUser LOGIN PASSWORD '$PgAppPass' NOSUPERUSER" *> $null
    }
    [string]$dbExists = & "$bin\psql.exe" -h 127.0.0.1 -p $PgPort -U $PgSuperuser -d postgres -tAc `
        "SELECT 1 FROM pg_database WHERE datname='$PgAppDb'"
    if ($dbExists.Trim() -ne "1") {
        Write-Host "[postgres] creating database '$PgAppDb'..."
        & "$bin\createdb.exe" -h 127.0.0.1 -p $PgPort -U $PgSuperuser -O $PgAppUser $PgAppDb *> $null
    }
    & "$bin\psql.exe" -h 127.0.0.1 -p $PgPort -U $PgSuperuser -d $PgAppDb -c `
        "GRANT ALL ON SCHEMA public TO $PgAppUser" *> $null
    Write-Host "[postgres] ready - postgresql+asyncpg://${PgAppUser}:${PgAppPass}@127.0.0.1:${PgPort}/${PgAppDb}"
}

function Stop-Pg {
    $pidFile = Join-Path $PidDir "postgres.pid"
    if (Test-Path $pidFile) {
        $procId = Get-Content $pidFile
        if (Get-Process -Id $procId -ErrorAction SilentlyContinue) {
            Write-Host "[postgres] stopping (pid $procId)..."
            Stop-Process -Id $procId -Force
        }
        Remove-Item $pidFile -Force
    }
    # Fallback: any postgres.exe launched from our devstack bin dir (e.g. an
    # instance started outside this pidfile's tracking) is also ours to stop.
    Get-Process -Name postgres -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -like "*pgserver*" } |
        Stop-Process -Force -ErrorAction SilentlyContinue
}

function Status-Pg {
    $pidFile = Join-Path $PidDir "postgres.pid"
    if ((Test-Path $pidFile) -and (Get-Process -Id (Get-Content $pidFile) -ErrorAction SilentlyContinue)) {
        Write-Host "[postgres] running (pid $(Get-Content $pidFile))"
    } elseif (Test-TcpPort "127.0.0.1" $PgPort 300) {
        Write-Host "[postgres] port $PgPort open (untracked pid)"
    } else {
        Write-Host "[postgres] not running"
    }
}

# ------------------------------------------------------------------ Redis --

function Get-RedisDir { Join-Path $Dev "redis" }

function Ensure-RedisBinary {
    $dir = Get-RedisDir
    $exe = Join-Path $dir "redis-server.exe"
    if (Test-Path $exe) { return $exe }

    Write-Host "[redis] downloading (tporadowski/redis, Windows build)..."
    $rel = Invoke-WebRequest -Uri $RedisReleaseApi -TimeoutSec 30 -UseBasicParsing `
        -Headers @{ "User-Agent" = "percival-devstack" } | ConvertFrom-Json
    $asset = $rel.assets | Where-Object { $_.name -like "*x64*.zip" } | Select-Object -First 1
    if (-not $asset) { throw "[redis] no Windows x64 zip asset found in latest release" }

    $zipPath = Join-Path $Dev "redis-download.zip"
    Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $zipPath -TimeoutSec 120 -UseBasicParsing
    Ensure-Dir $dir
    Expand-Archive -Path $zipPath -DestinationPath $dir -Force
    Remove-Item $zipPath -Force
    if (-not (Test-Path $exe)) { throw "[redis] extraction did not produce redis-server.exe" }
    return $exe
}

function Start-Redis {
    $pidFile = Join-Path $PidDir "redis.pid"
    if ((Test-Path $pidFile) -and (Get-Process -Id (Get-Content $pidFile) -ErrorAction SilentlyContinue)) {
        Write-Host "[redis] already running"
        return
    }
    $exe = Ensure-RedisBinary
    $data = Join-Path $Dev "redisdata"
    Ensure-Dir $data
    $log = Join-Path $Dev "redis.log"
    Write-Host "[redis] starting on 127.0.0.1:$RedisPort..."
    $proc = Start-Process -FilePath $exe `
        -ArgumentList @("--port", $RedisPort, "--dir", $data, "--bind", "127.0.0.1") `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput $log -RedirectStandardError "$log.err"
    Set-Content -Path $pidFile -Value $proc.Id
    Start-Sleep -Seconds 1
    Write-Host "[redis] ready - redis://127.0.0.1:$RedisPort/0 (pid $($proc.Id))"
}

function Stop-Redis {
    $pidFile = Join-Path $PidDir "redis.pid"
    if (Test-Path $pidFile) {
        $procId = Get-Content $pidFile
        if (Get-Process -Id $procId -ErrorAction SilentlyContinue) {
            Write-Host "[redis] stopping (pid $procId)..."
            Stop-Process -Id $procId -Force
        }
        Remove-Item $pidFile -Force
    }
}

function Status-Redis {
    $pidFile = Join-Path $PidDir "redis.pid"
    if ((Test-Path $pidFile) -and (Get-Process -Id (Get-Content $pidFile) -ErrorAction SilentlyContinue)) {
        Write-Host "[redis] running (pid $(Get-Content $pidFile))"
    } else {
        Write-Host "[redis] not running"
    }
}

# ------------------------------------------------------------------ MinIO --

function Ensure-MinioBinary {
    $dir = Join-Path $Dev "minio"
    Ensure-Dir $dir
    $exe = Join-Path $dir "minio.exe"
    if (-not (Test-Path $exe)) {
        Write-Host "[minio] downloading..."
        Invoke-WebRequest -Uri $MinioUrl -OutFile $exe -TimeoutSec 120 -UseBasicParsing
    }
    return $exe
}

function Start-Minio {
    $pidFile = Join-Path $PidDir "minio.pid"
    if ((Test-Path $pidFile) -and (Get-Process -Id (Get-Content $pidFile) -ErrorAction SilentlyContinue)) {
        Write-Host "[minio] already running"
        return
    }
    $exe = Ensure-MinioBinary
    $data = Join-Path $Dev "miniodata"
    Ensure-Dir $data
    $log = Join-Path $Dev "minio.log"

    $env:MINIO_ROOT_USER = $MinioUser
    $env:MINIO_ROOT_PASSWORD = $MinioPass
    Write-Host "[minio] starting on 127.0.0.1:$MinioPort (console $MinioConsolePort)..."
    $proc = Start-Process -FilePath $exe `
        -ArgumentList @("server", $data, "--address", ":$MinioPort", "--console-address", ":$MinioConsolePort") `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput $log -RedirectStandardError "$log.err"
    Set-Content -Path $pidFile -Value $proc.Id
    Start-Sleep -Seconds 1
    Write-Host "[minio] ready - http://127.0.0.1:$MinioPort (console http://127.0.0.1:$MinioConsolePort, pid $($proc.Id))"
}

function Stop-Minio {
    $pidFile = Join-Path $PidDir "minio.pid"
    if (Test-Path $pidFile) {
        $procId = Get-Content $pidFile
        if (Get-Process -Id $procId -ErrorAction SilentlyContinue) {
            Write-Host "[minio] stopping (pid $procId)..."
            Stop-Process -Id $procId -Force
        }
        Remove-Item $pidFile -Force
    }
}

function Status-Minio {
    $pidFile = Join-Path $PidDir "minio.pid"
    if ((Test-Path $pidFile) -and (Get-Process -Id (Get-Content $pidFile) -ErrorAction SilentlyContinue)) {
        Write-Host "[minio] running (pid $(Get-Content $pidFile))"
    } else {
        Write-Host "[minio] not running"
    }
}

# ------------------------------------------------------------------- Main --

switch ($Action) {
    "up" {
        try { Start-Pg } catch { Write-Warning "[postgres] $($_.Exception.Message)" }
        try { Start-Redis } catch { Write-Warning "[redis] $($_.Exception.Message)" }
        try { Start-Minio } catch { Write-Warning "[minio] $($_.Exception.Message)" }
    }
    "down" {
        try { Stop-Minio } catch { Write-Warning $_.Exception.Message }
        try { Stop-Redis } catch { Write-Warning $_.Exception.Message }
        try { Stop-Pg } catch { Write-Warning $_.Exception.Message }
    }
    "status" {
        Status-Pg
        Status-Redis
        Status-Minio
    }
}
