param()

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$pythonExe = Join-Path $projectRoot 'venv312\python.exe'
$pidFile = Join-Path $projectRoot 'data\server.pid'

if (-not (Test-Path -LiteralPath $pidFile)) {
    Write-Host '未找到 server.pid，服务可能未运行。'
    exit 0
}

$procIdText = (Get-Content -LiteralPath $pidFile -Raw).Trim()
if ($procIdText -notmatch '^\d+$') {
    Remove-Item -LiteralPath $pidFile -Force
    Write-Host 'PID 文件无效，已清理。'
    exit 0
}

$procId = [int]$procIdText
$proc = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f $procId) -ErrorAction SilentlyContinue
if (-not $proc) {
    Remove-Item -LiteralPath $pidFile -Force
    Write-Host '进程不存在，已清理 PID 文件。'
    exit 0
}

$isExpected = ($proc.ExecutablePath -eq $pythonExe) -and ($proc.CommandLine -like '*waitress*app:app*')
if (-not $isExpected) {
    throw "PID=$procId 不是本项目启动的 waitress 进程，未执行停止操作。"
}

Stop-Process -Id $procId
Remove-Item -LiteralPath $pidFile -Force
Write-Host ("已停止服务，PID={0}" -f $procId)
