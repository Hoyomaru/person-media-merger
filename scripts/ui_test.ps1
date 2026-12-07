#Requires -Version 7
# Browser tests of the review app (tools/ui/tests, Playwright): each test module starts its own demo
# (scripts/ui_demo.py: made-up data only, never real photos, config.toml or the NAS) and drives it in Chromium.
#   pwsh -File scripts\ui_test.ps1 [pytest arguments, e.g. -k undo or --headed]
# Playwright stays out of the app's environment: tools\ui is its own uv project (tools\ui\uv.lock, tools\ui\.venv).
# The browser is Playwright's own Chromium (%LOCALAPPDATA%\ms-playwright); the first run downloads it if it is missing.
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)
if (-not (Test-Path ".venv\Scripts\python.exe")) { Write-Error ".venv がありません。先に pwsh -File scripts\setup_env.ps1 を実行してください"; exit 2 }

Push-Location tools\ui
try {
    uv sync --locked --quiet
    if ($LASTEXITCODE -ne 0) { Write-Host "tools\ui の環境を作れませんでした" -ForegroundColor Red; exit 1 }
    & .venv\Scripts\python.exe -m playwright install chromium
    if ($LASTEXITCODE -ne 0) { Write-Host "Chromium を用意できませんでした" -ForegroundColor Red; exit 1 }
    & .venv\Scripts\python.exe -m pytest -q @args
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
