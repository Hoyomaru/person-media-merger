# Puts a "pmm メニュー" shortcut on the desktop that opens menu.cmd in this project folder. Run once:
#   powershell -ExecutionPolicy Bypass -File scripts\make_shortcut.ps1
$project = Split-Path -Parent $PSScriptRoot
$target = Join-Path $project "menu.cmd"
if (-not (Test-Path $target)) { Write-Error "menu.cmd が見つかりません: $target"; exit 1 }
$desktop = [Environment]::GetFolderPath("Desktop")
$link = Join-Path $desktop "pmm メニュー.lnk"
$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut($link)
$sc.TargetPath = $target
$sc.WorkingDirectory = $project
$sc.Description = "pmm のメニュー"
$sc.Save()
Write-Output "デスクトップに「pmm メニュー」を作りました: $link"
