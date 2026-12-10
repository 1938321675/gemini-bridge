[CmdletBinding()]
param(
    [string]$Origin = 'https://rdd-2.tail25e4ff.ts.net',
    [int]$Port = 47645
)
# Gemini Bridge 后台启动器：开机自启与手动双击共用，失败时弹窗提示。
$ErrorActionPreference = 'Stop'

$install = if ($env:GEMINI_BRIDGE_INSTALL_DIR) { $env:GEMINI_BRIDGE_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA 'GeminiBridge\install' }
$pythonw = Join-Path $install 'venv\Scripts\pythonw.exe'
$python = Join-Path $install 'venv\Scripts\python.exe'
$state = if ($env:GEMINI_BRIDGE_STATE_DIR) { $env:GEMINI_BRIDGE_STATE_DIR } else { Join-Path $env:LOCALAPPDATA 'GeminiBridge' }
$logDir = Join-Path $state 'logs'
$log = Join-Path $logDir 'bridge.log'

function Show-Failure([string]$message) {
    try {
        $ws = New-Object -ComObject WScript.Shell
        $ws.Popup($message, 0, 'Gemini Bridge 启动失败', 16) | Out-Null
    } catch {
        Write-Host $message -ForegroundColor Red
    }
}

function Test-BridgeReady([int]$probePort) {
    try {
        $reply = Invoke-WebRequest "http://127.0.0.1:$probePort/healthz" -UseBasicParsing -TimeoutSec 3
        return $reply.StatusCode -eq 200
    } catch {
        return $false
    }
}

# 先确认安装完整，避免把缺文件误报成已运行。
if (!(Test-Path -LiteralPath $python -PathType Leaf) -or !(Test-Path -LiteralPath $pythonw -PathType Leaf)) {
    Show-Failure "未找到已安装的 Gemini Bridge：`n$install`n`n请先运行 scripts/install.ps1 完成安装。"
    exit 1
}

# 已在运行则直接退出，避免端口冲突提示。
if (Test-BridgeReady $Port) { exit 0 }

New-Item -ItemType Directory -Force -Path $logDir | Out-Null

# Funnel 指向本机端口；Tailscale 未就绪时只记录，不阻断启动。
$tailscale = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
if (Test-Path -LiteralPath $tailscale -PathType Leaf) {
    try {
        $funnel = & $tailscale funnel status 2>&1 | Out-String
        if ($funnel -notmatch [regex]::Escape("127.0.0.1:$Port")) {
            & $tailscale funnel --bg $Port 2>&1 | Out-Null
        }
    } catch {
        "Funnel 配置跳过：$($_.Exception.Message)" | Out-File -FilePath $log -Append -Encoding utf8
    }
}

# 用 cmd start 拉起无窗口进程；桥接常驻，因此不能等待进程结束。
$commandLine = '"{0}" -m gemini_bridge.cli serve --port {1}{2} >> "{3}" 2>&1' -f `
    $pythonw, $Port, $(if ($Origin) { " --origin $Origin" } else { '' }), $log
Start-Process -FilePath $env:ComSpec `
    -ArgumentList @('/c', 'start', '""', '/b', $commandLine) `
    -WindowStyle Hidden | Out-Null

# 轮询等待就绪，超时则给出可读提示。
$deadline = (Get-Date).AddSeconds(40)
while ((Get-Date) -lt $deadline) {
    if (Test-BridgeReady $Port) { exit 0 }
    Start-Sleep -Milliseconds 500
}

$detail = ''
if (Test-Path -LiteralPath $log) {
    $tail = Get-Content -LiteralPath $log -Tail 12 -ErrorAction SilentlyContinue
    if ($tail) { $detail = "`n`n--- bridge.log 末尾 ---`n" + ($tail -join "`n") }
}
Show-Failure "服务在 40 秒内未就绪（端口 $Port）。`n`n日志目录：$logDir$detail"
exit 1
