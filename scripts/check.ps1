#Requires -Version 7
# The checks to pass before pushing: ruff; then, side by side, cargo fmt, clippy and test for the Rust workspace in
# app/, and worker/'s tests that need no GPU (under a minute once app/target is built).
#   pwsh -File scripts\check.ps1 [-All]
# The pre-push hook (.githooks/pre-push, turned on by scripts\setup_env.ps1) runs this and stops the push if it fails.
# A half (Rust, worker) that passed within the last day on the very same files is left out: the push right after a check
# would only do it all again. -All runs both whatever passed before (say, after changing what is not in the repository:
# ffmpeg, worker\.venv).
param([switch]$All)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

# What each half reads. The Rust tests run the real worker on the demo, so worker\ is in both.
$reads = @{
    rust   = "app", "worker", "schema", "tests", "scripts/check.ps1"
    worker = "worker", "schema", "tests", "scripts"
}

# One hash of the files under $paths as they are now, uncommitted ones too (not the ignored ones). git does it, on a
# copy of its index, so the real one is left alone and only the files that changed are read.
function Get-FilesKey([string[]]$paths) {
    $index = New-TemporaryFile
    try {
        Copy-Item (git rev-parse --git-path index) $index -Force
        $env:GIT_INDEX_FILE = $index
        git add -A -- $paths 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        $text = (git ls-files -s -- $paths) -join "`n"
        return [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($text)))
    } finally {
        Remove-Item Env:GIT_INDEX_FILE -ErrorAction SilentlyContinue
        Remove-Item $index -Force -ErrorAction SilentlyContinue
    }
}

# The halves that passed, a line each: name, key, when (Unix seconds). In .git, so never committed.
$passedFile = git rev-parse --git-path pmm-check-passed
function Test-Passed([string]$half, $key) {
    if ($All -or -not $key -or -not (Test-Path $passedFile)) { return $false }
    $since = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - 86400
    foreach ($line in Get-Content $passedFile) {
        $name, $k, $at = $line -split " "
        if ($name -eq $half -and $k -eq $key -and [long]$at -ge $since) { return $true }
    }
    return $false
}
function Save-Passed([string]$half, $key) {
    # a file saved while the tests ran may not be what they saw
    if (-not $key -or (Get-FilesKey $reads[$half]) -ne $key) { return }
    $old = if (Test-Path $passedFile) { Get-Content $passedFile -Tail 40 }
    @($old) + "$half $key $([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())" | Where-Object { $_ } | Set-Content $passedFile
}

$py = "worker\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) { Write-Error "worker\.venv がありません。先に pwsh -File scripts\setup_env.ps1 を実行してください"; exit 2 }

$sw = [Diagnostics.Stopwatch]::StartNew()
Write-Host "== ruff" -ForegroundColor Cyan
& $py -m ruff check --config worker\pyproject.toml worker scripts
if ($LASTEXITCODE -ne 0) { Write-Host "ruff の指摘があります（上を見てください）" -ForegroundColor Red; exit 1 }

$rustKey = Get-FilesKey $reads.rust
$workerKey = Get-FilesKey $reads.worker
$skipRust = Test-Passed rust $rustKey
$skipWorker = Test-Passed worker $workerKey

# worker/'s tests, in the background while cargo runs; their output is shown after it. The last thing the job gives is
# the exit code. 6 processes (pytest-xdist): the cores are shared with cargo. worksteal: an idle one takes tests from a
# busy one. One thread each for the numeric libraries, which would otherwise start one per core in every process.
# pytest reads worker\pyproject.toml (rootdir worker\) for the gpu marker.
$tests = if (-not $skipWorker) { Start-ThreadJob -ArgumentList $py, $PWD.Path {
    param($py, $root)
    Set-Location $root
    foreach ($v in "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS") { Set-Item "env:$v" "1" }
    & $py -m pytest worker\tests -m "not gpu" -q -p no:cacheprovider -n 6 --dist worksteal 2>&1 | ForEach-Object { "$_" }
    $LASTEXITCODE
} }

# The Rust workspace (app/). app/target is kept between runs: the first build takes minutes,
# later ones only rebuild our own crates. --locked: stop if Cargo.lock does not match the manifests.
if ($skipRust) {
    Write-Host "== app/ は、同じ中身で通っているので飛ばします（全部回すには -All）" -ForegroundColor Cyan
} else {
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
    Save-Passed rust $rustKey
}

if ($skipWorker) {
    Write-Host "== worker/ は、同じ中身で通っているので飛ばします（全部回すには -All）" -ForegroundColor Cyan
} else {
    Write-Host "== pytest（worker/、gpu 以外）" -ForegroundColor Cyan
    $out = Receive-Job $tests -Wait
    $out | Select-Object -SkipLast 1 | Out-Host
    if ($out[-1] -ne 0) { Write-Host "ワーカーのテストが通りません（上を見てください）" -ForegroundColor Red; exit 1 }
    Save-Passed worker $workerKey
}

Write-Host ("== 全部通りました（{0:N0} 秒）" -f $sw.Elapsed.TotalSeconds) -ForegroundColor Green
exit 0
