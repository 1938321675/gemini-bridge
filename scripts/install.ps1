[CmdletBinding()]
param([string[]]$ChromeId = @(), [switch]$Desktop, [switch]$Shortcut, [string]$PythonExe = '')
$ErrorActionPreference = 'Stop'
function Run([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program exited with code $LASTEXITCODE" }
}
function Select-PythonCommand([string]$Preferred) {
    if ($Preferred) { return @{ Exe = $Preferred; Args = @() } }
    if (Get-Command py -ErrorAction SilentlyContinue) {
        # 校验 py --list-paths 中解释器路径真实存在，跳过已卸载残留条目
        $lines = & py --list-paths 2>$null
        foreach ($line in $lines) {
            if ($line -match '^\s*-V:([^\s]+)\s+\*?\s*(.+?\.exe)\s*$') {
                $exe = $Matches[2].Trim()
                if (Test-Path $exe) {
                    return @{ Exe = $exe; Args = @() }
                }
            }
        }
        return @{ Exe = 'py'; Args = @('-3') }
    }
    return @{ Exe = 'python'; Args = @() }
}
$repo = Split-Path $PSScriptRoot
$install = if ($env:GEMINI_BRIDGE_INSTALL_DIR) { $env:GEMINI_BRIDGE_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA 'GeminiBridge\install' }
$venv = Join-Path $install 'venv'
$bin = Join-Path $venv 'Scripts'
$python = Join-Path $bin 'python.exe'
if (!(Test-Path $python)) {
    $pySpec = Select-PythonCommand $PythonExe
    Run $pySpec.Exe ($pySpec.Args + @('-c', 'import sys; sys.exit("Python 3.11 or later is required.") if sys.version_info < (3, 11) else None'))
    Run $pySpec.Exe ($pySpec.Args + @('-m', 'venv', $venv))
}
$backendSpec = if ($Desktop) { (Join-Path $repo 'backend') + '[desktop]' } else { Join-Path $repo 'backend' }
Run $python @('-m', 'pip', 'install', $backendSpec)
if ($Desktop) {
    # 同步桌面伴侣所需的侧栏静态资源
    $pkgRoot = (& $python -c "import gemini_bridge, pathlib; print(pathlib.Path(gemini_bridge.__file__).parent)").Trim()
    $uiDest = Join-Path $pkgRoot 'ui_assets'
    New-Item -ItemType Directory -Force (Join-Path $uiDest 'icons') | Out-Null
    foreach ($rel in @('api.js','client.js','index.html','panel.js','renderers.js','style.css','icons\icon.svg','icons\icon.ico','icons\icon-16.png','icons\icon-32.png','icons\icon-48.png','icons\icon-128.png','icons\icon-256.png')) {
        $src = Join-Path (Join-Path $repo 'extension\src') $rel
        if (Test-Path $src) {
            Copy-Item $src (Join-Path $uiDest $rel) -Force
        }
    }
}
$bridge = Join-Path $bin 'gemini-bridge.exe'
Run $bridge @('init')
$arguments = @('install-host')
foreach ($id in ($ChromeId -split ',' | Where-Object { $_ })) { $arguments += @('--chrome-id', $id) }
Run $bridge $arguments
$cliDir = Join-Path $install 'bin'
New-Item -ItemType Directory -Force $cliDir | Out-Null
Copy-Item $bridge (Join-Path $cliDir 'gemini-bridge.exe') -Force
$userPath = [Environment]::GetEnvironmentVariable('Path','User')
if ($cliDir -notin ($userPath -split ';')) {
    [Environment]::SetEnvironmentVariable('Path', (($userPath, $cliDir | Where-Object { $_ }) -join ';'), 'User')
}
if ($Desktop -and $Shortcut) {
    $desktopPath = [Environment]::GetFolderPath('Desktop')
    $lnkPath = Join-Path $desktopPath 'Gemini Bridge.lnk'
    $wsh = New-Object -ComObject WScript.Shell
    $sc = $wsh.CreateShortcut($lnkPath)
    $sc.TargetPath = Join-Path $bin 'pythonw.exe'
    $sc.Arguments = '-m gemini_bridge.cli desktop'
    $sc.WorkingDirectory = $env:USERPROFILE
    $icoPath = Join-Path $uiDest 'icons\icon.ico'
    if (Test-Path $icoPath) {
        $sc.IconLocation = "$icoPath,0"
    }
    $sc.Description = 'Gemini Bridge 独立桌面审批伴侣（配合官方 Gemini 桌面客户端）'
    $sc.Save()
    Write-Output "Created desktop shortcut: $lnkPath"
}
Write-Output "已安装 $bridge。打开新终端后可使用 gemini-bridge。"
if ($Desktop) {
    Write-Output '运行 gemini-bridge desktop 打开本地审批界面；也可用 gemini-bridge app --mode serve 管理回环服务。'
}
if (!(Get-Command cloudflared -ErrorAction SilentlyContinue)) {
    Write-Output '如需使用 gemini-bridge tunnel，请另行安装 cloudflared。'
}
