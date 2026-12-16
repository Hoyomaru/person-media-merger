#Requires -Version 7
# The checks to pass before pushing: ruff (the old pmm and worker/); cargo fmt, clippy and test for the Rust
# workspace in app/; then the tests that need neither the GPU nor both drives, and worker/'s tests
# (about 1-2 min once app/target is built).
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

# The rewrite's Python worker (worker/) is a uv project of its own with its own .venv and ruff settings.
$wpy = "worker\.venv\Scripts\python.exe"
if (-not (Test-Path $wpy)) { Write-Error "worker\.venv がありません。先に pwsh -File scripts\setup_env.ps1 を実行してください"; exit 2 }
Write-Host "== ruff（worker/）" -ForegroundColor Cyan
& $wpy -m ruff check worker
if ($LASTEXITCODE -ne 0) { Write-Host "ruff の指摘があります（worker/。上を見てください）" -ForegroundColor Red; exit 1 }

# The Rust workspace of the rewrite (app/). app/target is kept between runs: the first build takes minutes,
# later ones only rebuild our own crates. --locked: stop if Cargo.lock does not match the manifests.
if (-not (Get-Command cargo -ErrorAction SilentlyContinue)) { Write-Error "cargo がありません。先に pwsh -File scripts\setup_env.ps1 を実行してください"; exit 2 }
$rust = [Diagnostics.Stopwatch]::StartNew()
Push-Location app
try {
    Write-Host "== cargo fmt（app/）" -ForegroundColor Cyan
    cargo fmt --all --check
    if ($LASTEXITCODE -ne 0) { Write-Host "cargo fmt に合わない所があります（app\ で cargo fmt --all を実行してください）" -ForegroundColor Red; exit 1 }
    Write-Host "== cargo clippy（app/）" -ForegroundColor Cyan
    cargo clippy --workspace --all-targets --locked -- -D warnings
    if ($LASTEXITCODE -ne 0) { Write-Host "clippy の指摘があります（上を見てください）" -ForegroundColor Red; exit 1 }
    Write-Host "== cargo test（app/）" -ForegroundColor Cyan
    cargo test --workspace --locked -q
    if ($LASTEXITCODE -ne 0) { Write-Host "Rust のテストが通りません（上を見てください）" -ForegroundColor Red; exit 1 }
} finally { Pop-Location }
Write-Host ("   Rust の分: {0:N0} 秒" -f $rust.Elapsed.TotalSeconds)

Write-Host "== pytest（gpu・twodrives 以外、8 並列）" -ForegroundColor Cyan
# 8 workers (pytest-xdist): about 70 s instead of 285 s one by one; 8-14 workers all take about the same, more is slower.
# worksteal: an idle worker takes tests from a busy one, so the slow video tests do not pile up on one worker.
# One thread per worker for the numeric libraries: each would otherwise start a thread per CPU in every worker
# (with -n auto on 20 CPUs the workers ran out of threads: "can't start new thread").
foreach ($v in "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS") { Set-Item "env:$v" "1" }
& $py -m pytest -m "not gpu and not twodrives" -q -p no:cacheprovider -n 8 --dist worksteal --durations=10  # the slowest ten, to watch
if ($LASTEXITCODE -ne 0) { Write-Host "テストが通りません（上を見てください）" -ForegroundColor Red; exit 1 }

Write-Host "== golden（tests/golden が旧 pmm の答えと同じか）" -ForegroundColor Cyan
& $py scripts\export_golden.py --check
if ($LASTEXITCODE -ne 0) { Write-Host "tests/golden が旧 pmm の答えと違います（上を見てください）" -ForegroundColor Red; exit 1 }

Write-Host "== pytest（worker/、gpu 以外）" -ForegroundColor Cyan
# pytest reads worker\pyproject.toml (rootdir worker\) for the gpu marker
& $wpy -m pytest worker\tests -m "not gpu" -q -p no:cacheprovider
if ($LASTEXITCODE -ne 0) { Write-Host "ワーカーのテストが通りません（上を見てください）" -ForegroundColor Red; exit 1 }

Write-Host ("== 全部通りました（{0:N0} 秒）" -f $sw.Elapsed.TotalSeconds) -ForegroundColor Green
exit 0
