# Puts a "pmm" shortcut on the desktop that opens the app on a data_dir: the pmm.exe of the install whose scripts
# folder this is (scripts\install_app.ps1), or else the repository's app\target\release\pmm.exe. Run once:
#   powershell -ExecutionPolicy Bypass -File E:\Apps\pmm\scripts\make_app_shortcut.ps1 -DataDir E:\Apps\pmm\data
param([Parameter(Mandatory = $true)][string]$DataDir)
$ErrorActionPreference = 'Stop'
# "...\data\" would escape the quote after it on a command line; "X:" alone means another folder than "X:\"
function Get-ArgumentPath([string]$path) {
  $p = $path.TrimEnd('\')
  if ($p.EndsWith(':')) { return "$p\." }
  return $p
}
$DataDir = Get-ArgumentPath (Resolve-Path -LiteralPath $DataDir).ProviderPath
$project = Split-Path -Parent $PSScriptRoot
$target = Join-Path $project 'pmm.exe'  # an install made by scripts\install_app.ps1
if (-not (Test-Path -LiteralPath $target)) { $target = Join-Path $project 'app\target\release\pmm.exe' }  # the repository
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
