$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$repo = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent

& (Join-Path $repo 'scripts\install.ps1')
Write-Host '安装完成。浏览器扩展请按 README 手动加载；Chromium 扩展加载后需登记其 ID。'
Write-Host '双击同目录的「启动 Gemini Bridge.bat」可在本机启动服务；公网隧道需显式启动。'
