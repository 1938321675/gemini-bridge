[CmdletBinding()]
param(
    [ValidateSet('serve', 'tunnel')][string]$Mode = 'serve',
    [string]$Origin,
    [int]$Port
)
$ErrorActionPreference = 'Stop'
$install = if ($env:GEMINI_BRIDGE_INSTALL_DIR) { $env:GEMINI_BRIDGE_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA 'GeminiBridge\install' }
$bridge = Join-Path $install 'venv\Scripts\gemini-bridge.exe'
if (!(Test-Path -LiteralPath $bridge -PathType Leaf)) {
    throw '未找到当前安装目录的 Gemini Bridge，请先运行 scripts/install.ps1。'
}
$arguments = @($Mode)
if ($Origin) { $arguments += @('--origin', $Origin) }
if ($PSBoundParameters.ContainsKey('Port')) { $arguments += @('--port', $Port) }

# 在前台运行当前安装的桥接服务；端口占用由服务报告，不停止其他进程。
& $bridge @arguments
exit $LASTEXITCODE
