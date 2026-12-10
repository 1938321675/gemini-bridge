[CmdletBinding()]
param(
    [ValidateSet('serve', 'tunnel')][string]$Mode = 'serve',
    [string]$Origin = 'https://rdd-2.tail25e4ff.ts.net',
    [int]$Port = 47645
)
$ErrorActionPreference = 'Stop'
$install = if ($env:GEMINI_BRIDGE_INSTALL_DIR) { $env:GEMINI_BRIDGE_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA 'GeminiBridge\install' }
$bridge = Join-Path $install 'venv\Scripts\gemini-bridge.exe'
if (!(Test-Path -LiteralPath $bridge -PathType Leaf)) {
    throw '未找到当前安装目录的 Gemini Bridge，请先运行 scripts/install.ps1。'
}

# 固定域名经 Tailscale Funnel 对外提供；Funnel 未指向本机端口时先补齐配置。
$tailscale = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
if ($Mode -eq 'serve' -and $Origin -and (Test-Path -LiteralPath $tailscale -PathType Leaf)) {
    $funnel = & $tailscale funnel status 2>&1 | Out-String
    if ($funnel -notmatch [regex]::Escape("127.0.0.1:$Port")) {
        & $tailscale funnel --bg $Port 2>&1 | Out-Null
        Write-Host "Funnel 已指向 127.0.0.1:$Port" -ForegroundColor Cyan
    }
}

$arguments = @($Mode)
if ($Origin) { $arguments += @('--origin', $Origin) }
$arguments += @('--port', $Port)
Write-Host "本机服务：http://127.0.0.1:$Port" -ForegroundColor Green
if ($Mode -eq 'serve' -and $Origin) { Write-Host "公网地址：$Origin/mcp" -ForegroundColor Green }

# 在前台运行当前安装的桥接服务；端口占用由服务报告，不停止其他进程。
& $bridge @arguments
exit $LASTEXITCODE
