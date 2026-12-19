param(
    [string]$BindHost = '127.0.0.1',
    [int]$Port = 5200,
    [int]$Threads = 8,
    [switch]$Foreground,
    [switch]$Auth
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$pythonExe = Join-Path $projectRoot 'venv312\python.exe'
$browsersDir = Join-Path $projectRoot 'ms-playwright'
$dataDir = Join-Path $projectRoot 'data'
$logDir = Join-Path $projectRoot 'logs'
$pidFile = Join-Path $dataDir 'server.pid'

if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "缺少虚拟环境解释器：$pythonExe"
}

New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$env:PLAYWRIGHT_BROWSERS_PATH = $browsersDir
$env:PYTHONUNBUFFERED = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'

# 非回环监听（局域网/公网暴露）→ 服务端部署形态，强制启用管理面板登录
# （waitress 直接加载 app:app，不经过 app.py 的 main()，需在此显式设置）
if ($BindHost.Trim().ToLower() -notin @('127.0.0.1', 'localhost', '::1') -or $Auth) {
    $env:WMP_SERVER_MODE = '1'
}

$chrome = Get-ChildItem -LiteralPath $browsersDir -Recurse -Filter 'chrome.exe' -File -ErrorAction SilentlyContinue |
    Where-Object { $_.FullName -like '*chrome-win*' } |
    Select-Object -First 1
if ($chrome) {
    $env:CHROME_PATH = $chrome.FullName
}

$waitressArgs = @(
    '-m', 'waitress',
    ("--host={0}" -f $BindHost),
    ("--port={0}" -f $Port),
    ("--threads={0}" -f $Threads),
    'app:app'
)

if ($Foreground) {
    Write-Host ("前台启动：http://{0}:{1}" -f $BindHost, $Port)
    & $pythonExe @waitressArgs
    exit $LASTEXITCODE
}

if (Test-Path -LiteralPath $pidFile) {
    $oldPid = (Get-Content -LiteralPath $pidFile -Raw).Trim()
    if ($oldPid -match '^\d+$') {
        $oldProc = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f [int]$oldPid) -ErrorAction SilentlyContinue
        if ($oldProc -and $oldProc.CommandLine -like '*waitress*app:app*') {
            Write-Host ("服务已在运行，PID={0}" -f $oldPid)
            exit 0
        }
    }
    Remove-Item -LiteralPath $pidFile -Force
}

$outLog = Join-Path $logDir 'server.out.log'
$errLog = Join-Path $logDir 'server.err.log'
$proc = Start-Process -FilePath $pythonExe -ArgumentList $waitressArgs -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput $outLog -RedirectStandardError $errLog
Set-Content -LiteralPath $pidFile -Value ([string]$proc.Id) -Encoding ASCII

Write-Host ("服务已启动：http://{0}:{1}" -f $BindHost, $Port)
Write-Host ("PID: {0}" -f $proc.Id)
Write-Host ("日志: {0}" -f $errLog)
