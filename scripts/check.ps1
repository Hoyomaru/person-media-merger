#Requires -Version 7
# The checks to pass before pushing: ruff, then the tests that need neither the GPU nor both drives (about 5 min).
#   pwsh -File scripts\check.ps1
# The pre-push hook (.githooks/pre-push, turned on by scripts\setup_env.ps1) runs this and stops the push if it fails.
# To push once without it (e.g. a docs-only fix while the NAS is away): git push --no-verify
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)
$py = ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { Write-Error ".venv がありません。先に pwsh -File scripts\setup_env.ps1 を実行してください"; exit 2 }

$sw = [Diagnostics.Stopwatch]::StartNew()
Write-Host "== ruff" -ForegroundColor Cyan
& $py -m ruff check src tests scripts tools
if ($LASTEXITCODE -ne 0) { Write-Host "ruff の指摘があります（上を見てください）" -ForegroundColor Red; exit 1 }

Write-Host "== pytest（gpu・twodrives 以外）" -ForegroundColor Cyan
& $py -m pytest -m "not gpu and not twodrives" -q -p no:cacheprovider --durations=10  # the slowest ten, to watch
if ($LASTEXITCODE -ne 0) { Write-Host "テストが通りません（上を見てください）" -ForegroundColor Red; exit 1 }

Write-Host ("== 全部通りました（{0:N0} 秒）" -f $sw.Elapsed.TotalSeconds) -ForegroundColor Green
exit 0
