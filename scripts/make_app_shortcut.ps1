# Puts a "pmm" shortcut on the desktop that opens the app (app\target\release\pmm.exe) on a data_dir. Run once:
#   powershell -ExecutionPolicy Bypass -File scripts\make_app_shortcut.ps1 -DataDir D:\Tools\pmm-data
# The old pmm's shortcut ("pmm メニュー") is scripts\make_shortcut.ps1 (the way back to the old pmm).
param([Parameter(Mandatory = $true)][string]$DataDir)
$ErrorActionPreference = 'Stop'
$DataDir = (Resolve-Path -LiteralPath $DataDir).Path
$project = Split-Path -Parent $PSScriptRoot
$target = Join-Path $project 'app\target\release\pmm.exe'
if (-not (Test-Path -LiteralPath $target)) { Write-Error "pmm.exe が見つかりません: $target"; exit 1 }
if (-not (Test-Path -LiteralPath (Join-Path $DataDir 'pmm.sqlite'))) { Write-Error "pmm.sqlite がありません: $DataDir"; exit 1 }
$desktop = [Environment]::GetFolderPath('Desktop')
$link = Join-Path $desktop 'pmm.lnk'
$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut($link)
$sc.TargetPath = $target
$sc.Arguments = "--data-dir `"$DataDir`""
$sc.WorkingDirectory = $project
$sc.IconLocation = "$target,0"
$sc.Description = "pmm（$DataDir）"
$sc.Save()
Write-Output "デスクトップに「pmm」を作りました: $link"
