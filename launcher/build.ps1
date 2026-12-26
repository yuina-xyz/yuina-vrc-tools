# 起動用の exe をビルドする(doc_v2/build/01_packaging.md §6)
#   powershell -File prototype\launcher\build.ps1 [-Out <出力先の exe>]
param([string]$Out = (Join-Path $PSScriptRoot '..\..\dist\YuinaVrcTools.exe'))
$ErrorActionPreference = 'Stop'
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$icon = Join-Path $PSScriptRoot '..\app\core\data\icon.ico'
$Out = [IO.Path]::GetFullPath($Out)
New-Item -ItemType Directory -Force (Split-Path $Out) | Out-Null
& $csc /nologo /target:winexe /platform:x64 /optimize+ /codepage:65001 "/win32icon:$icon" /reference:System.Windows.Forms.dll "/out:$Out" (Join-Path $PSScriptRoot 'YuinaVrcTools.cs')
if ($LASTEXITCODE -ne 0) { throw "csc failed ($LASTEXITCODE)" }
Write-Host "built: $Out"
