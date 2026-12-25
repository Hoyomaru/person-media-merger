#Requires -Version 7
# The checks to pass before pushing: ruff; then, side by side, cargo fmt, clippy and test for the Rust workspace in
# app/, and worker/'s tests that need no GPU (under a minute once app/target is built).
#   pwsh -File scripts\check.ps1
# The pre-push hook (.githooks/pre-push, turned on by scripts\setup_env.ps1) runs this and stops the push if it fails.
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)
$py = "worker\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) { Write-Error "worker\.venv がありません。先に pwsh -File scripts\setup_env.ps1 を実行してください"; exit 2 }

$sw = [Diagnostics.Stopwatch]::StartNew()
Write-Host "== ruff" -ForegroundColor Cyan
& $py -m ruff check --config worker\pyproject.toml worker scripts
if ($LASTEXITCODE -ne 0) { Write-Host "ruff の指摘があります（上を見てください）" -ForegroundColor Red; exit 1 }

# worker/'s tests, in the background while cargo runs; their output is shown after it. The last thing the job gives is
# the exit code. 6 processes (pytest-xdist): the cores are shared with cargo. worksteal: an idle one takes tests from a
# busy one. One thread each for the numeric libraries, which would otherwise start one per core in every process.
# pytest reads worker\pyproject.toml (rootdir worker\) for the gpu marker.
$tests = Start-ThreadJob -ArgumentList $py, $PWD.Path {
    param($py, $root)
    Set-Location $root
    foreach ($v in "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS") { Set-Item "env:$v" "1" }
    & $py -m pytest worker\tests -m "not gpu" -q -p no:cacheprovider -n 6 --dist worksteal 2>&1 | ForEach-Object { "$_" }
    $LASTEXITCODE
}

# The Rust workspace (app/). app/target is kept between runs: the first build takes minutes,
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

Write-Host "== pytest（worker/、gpu 以外）" -ForegroundColor Cyan
$out = Receive-Job $tests -Wait
$out | Select-Object -SkipLast 1 | Out-Host
if ($out[-1] -ne 0) { Write-Host "ワーカーのテストが通りません（上を見てください）" -ForegroundColor Red; exit 1 }

Write-Host ("== 全部通りました（{0:N0} 秒）" -f $sw.Elapsed.TotalSeconds) -ForegroundColor Green
exit 0
