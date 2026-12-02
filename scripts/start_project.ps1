param([switch]$NoBrowser)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$backend = Join-Path $root 'backend'
$frontend = Join-Path $root 'frontend'
$python = Join-Path $backend '.venv\Scripts\python.exe'
$logs = Join-Path $backend 'logs'
$dockerExe = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
$envFile = Join-Path $root '.env'
$compose = Join-Path $root 'deploy\docker-compose.yml'
New-Item -ItemType Directory -Path $logs -Force | Out-Null

function Test-Http([string]$Url, [string]$ExpectedApp = '') {
    try {
        $r = Invoke-WebRequest -Uri $Url -TimeoutSec 3 -UseBasicParsing
        if ($r.StatusCode -ne 200) { return $false }
        if ($ExpectedApp) { return ($r.Content | ConvertFrom-Json).data.app -eq $ExpectedApp }
        return $true
    } catch { return $false }
}
function Test-Port([int]$Port) {
    $client = [System.Net.Sockets.TcpClient]::new()
    try {
        $pending = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
        if (-not $pending.AsyncWaitHandle.WaitOne(700)) { return $false }
        $client.EndConnect($pending)
        return $true
    } catch { return $false } finally { $client.Close() }
}
function Test-DockerReady {
    # Windows PowerShell treats native stderr as an error under Stop even when redirected.
    # A stopped Docker engine is an expected state here, so inspect its exit code instead.
    $previous = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & $docker info --format '{{.ServerVersion}}' 2>$null | Out-Null
        return $LASTEXITCODE -eq 0
    } finally { $ErrorActionPreference = $previous }
}
function Wait-For([scriptblock]$Check, [int]$Seconds, [string]$Name) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    do {
        if (& $Check) { Write-Host "[OK] $Name"; return }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    throw "$Name 未能在 $Seconds 秒内就绪，请检查 $logs 中的日志。"
}
function Start-Hidden([string]$Exe, [string[]]$Arguments, [string]$Directory, [string]$Name) {
    Start-Process -FilePath $Exe -ArgumentList $Arguments -WorkingDirectory $Directory -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logs "$Name-launch.out.log") `
        -RedirectStandardError (Join-Path $logs "$Name-launch.err.log") | Out-Null
}

try {
    if (-not (Test-Path -LiteralPath $envFile)) { throw '缺少项目 .env 配置文件，请先按 README 准备配置。' }
    if (-not (Test-Path -LiteralPath $python)) { throw '缺少后端虚拟环境，请先按 README 安装依赖。' }
    if (-not (Test-Path -LiteralPath (Join-Path $frontend 'node_modules\vite\bin\vite.js'))) { throw '缺少前端依赖，请先在 frontend 目录执行 pnpm install。' }
    $node = Get-Command node.exe -ErrorAction Stop | Select-Object -ExpandProperty Source
    $docker = Get-Command docker.exe -ErrorAction Stop | Select-Object -ExpandProperty Source

    Write-Host '[1/5] 启动 MinIO'
    $minioPort = 9000
    $minioSetting = Get-Content -LiteralPath $envFile | Where-Object { $_ -match '^\s*MINIO_PORT\s*=\s*(\d+)\s*$' } | Select-Object -Last 1
    if ($minioSetting -match '^\s*MINIO_PORT\s*=\s*(\d+)\s*$') { $minioPort = [int]$Matches[1] }
    $minioHealth = "http://127.0.0.1:$minioPort/minio/health/live"
    if (-not (Test-Http $minioHealth)) {
        if (Test-Port $minioPort) { throw "端口 $minioPort 已被占用，且不是可用的 MinIO。" }
        Start-Hidden $python @('-u', 'scripts/setup_minio.py') $root 'minio'
        Wait-For { Test-Http $minioHealth } 60 'MinIO'
    } else { Write-Host '[OK] MinIO 已运行' }

    Write-Host '[2/5] 启动 Docker 基础设施'
    if (-not (Test-DockerReady)) {
        if (-not (Test-Path -LiteralPath $dockerExe)) { throw 'Docker Desktop 未安装或未找到。' }
        if (-not (Get-Process -Name 'Docker Desktop' -ErrorAction SilentlyContinue)) {
            Start-Process -FilePath $dockerExe -WindowStyle Hidden
        }
        Wait-For { Test-DockerReady } 180 'Docker 引擎'
    }
    & $docker compose -f $compose --env-file $envFile up -d --no-recreate mysql redis etcd milvus
    if ($LASTEXITCODE -ne 0) { throw 'Docker Compose 启动失败，请检查 Docker Desktop 和容器日志。' }
    Wait-For { Test-Http 'http://127.0.0.1:9091/healthz' } 180 'Milvus'

    Write-Host '[3/5] 启动后端'
    $apiPort = 8000
    if (-not (Test-Http 'http://127.0.0.1:8000/health' 'CampusAffairsQA') -and (Test-Port 8000)) {
        $apiPort = 8002
        Write-Host '[INFO] 8000 端口已被占用，校园问答后端使用 8002。'
    }
    $apiBase = "http://127.0.0.1:$apiPort"
    if (-not (Test-Http "$apiBase/health" 'CampusAffairsQA')) {
        if (Test-Port $apiPort) { throw "后端端口 $apiPort 已被其他服务占用，请先处理端口冲突。" }
        Start-Hidden $python @('-u', '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', "$apiPort") $backend 'api'
    }
    Wait-For { Test-Http "$apiBase/health/ready" 'CampusAffairsQA' } 120 '后端及核心依赖'

    Write-Host '[4/5] 启动前端'
    if (-not (Test-Http 'http://127.0.0.1:5173/api/v1/meta/knowledge')) {
        if (Test-Port 5173) { throw '5173 端口已被其他服务占用，或其 API 代理不可用。' }
        $previousProxy = $env:VITE_API_PROXY_TARGET
        try {
            $env:VITE_API_PROXY_TARGET = $apiBase
            Start-Hidden $node @('node_modules/vite/bin/vite.js', '--host', '127.0.0.1') $frontend 'web'
        } finally { $env:VITE_API_PROXY_TARGET = $previousProxy }
    }
    Wait-For { (Test-Http 'http://127.0.0.1:5173/login') -and (Test-Http 'http://127.0.0.1:5173/api/v1/meta/knowledge') } 60 '前端和接口代理'

    Write-Host '[5/5] 项目已就绪：http://127.0.0.1:5173/login' -ForegroundColor Green
    if (-not $NoBrowser) { Start-Process 'http://127.0.0.1:5173/login' }
    exit 0
} catch {
    Write-Host "启动失败：$($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
