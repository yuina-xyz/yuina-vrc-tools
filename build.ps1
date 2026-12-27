# インストーラーとコードの zip を dist\ に作る(doc_v2/build/01_packaging.md §6)。中身は installer\build.py
#   prototype\build.ps1               土台は、材料が変わっていなければ前回のものを使う
#   prototype\build.ps1 -Clean        土台を作り直す
#   prototype\build.ps1 -Fast         圧縮を弱くして早く作る(試すとき用)
#   prototype\build.ps1 -Tool <id>    ツールの zip を1つ作る
#   prototype\build.ps1 -Dev          開発用のアプリのインストーラーと、更新用の zip を作る
#   prototype\build.ps1 -Dev -CodeOnly   更新用の zip だけを作る
param([switch]$Clean, [switch]$Fast, [string]$Tool, [switch]$Dev, [switch]$CodeOnly)
$ErrorActionPreference = 'Stop'
$argv = @()
if ($Clean) { $argv += '--clean' }
if ($Fast) { $argv += '--fast' }
if ($Tool) { $argv += @('--tool', $Tool) }
if ($Dev) { $argv += '--dev' }
if ($CodeOnly) { $argv += '--code-only' }
python (Join-Path $PSScriptRoot 'installer\build.py') @argv
exit $LASTEXITCODE
