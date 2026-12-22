#Requires -Version 7
<#
.SYNOPSIS
  Installs pmm for everyday use into one folder, apart from the repository (design doc 6.6).

.DESCRIPTION
  Builds the app (release) and puts into -To:
    pmm.exe          the app
    worker\          the worker's pyproject.toml, uv.lock and src\, and a .venv made there (no test/lint tools)
    schema\          what the worker reads at run time (the app has it built in)
    scripts\         nightly_app.ps1, register_nightly_app.ps1, make_app_shortcut.ps1 (they use the pmm.exe above them)
    installed.json   the commit and the time of this install
  The app finds the worker above itself (worker\.venv\Scripts\pmm-worker.exe), so the install uses its own worker.
  The app, the worker and the schema all come from one commit, so their versions always agree.
  Nothing else in -To is touched: the data_dir (e.g. -To\data) stays as it is. Until this is run again, changes in
  the repository do not reach the install.
  It stops while a pmm.exe or worker of the install runs, and when the working tree has uncommitted changes
  (-AllowDirty installs anyway).

.EXAMPLE
  pwsh -File scripts\install_app.ps1 -To D:\Apps\pmm
#>
param(
  [Parameter(Mandatory = $true)][string]$To,
  [switch]$AllowDirty
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot

function Invoke-Checked([scriptblock]$Cmd) {
  & $Cmd
  if ($LASTEXITCODE -ne 0) { throw "Command failed ($LASTEXITCODE): $Cmd" }
}
function Test-Inside([string]$path, [string]$dir) {
  $p = $path.TrimEnd('\') + '\'
  $d = $dir.TrimEnd('\') + '\'
  return $p.StartsWith($d, [StringComparison]::OrdinalIgnoreCase)
}
# Copies the folder $from to $dest exactly (files gone from $from go from $dest too); program files only.
function Copy-Mirror([string]$from, [string]$dest) {
  & robocopy $from $dest /MIR /XD __pycache__ /NFL /NDL /NJH /NJS /NP | Out-Null
  if ($LASTEXITCODE -ge 8) { throw "robocopy failed ($LASTEXITCODE): $from -> $dest" }
  $global:LASTEXITCODE = 0
}

$To = [IO.Path]::GetFullPath($To)
if ((Test-Inside $To $repo) -or (Test-Inside $repo $To)) {
  Write-Error "入れる先はリポジトリの外にしてください: $To"; exit 1
}

$dirty = @(git -C $repo status --porcelain)
if ($LASTEXITCODE -ne 0) { Write-Error 'git の状態を読めません'; exit 1 }
if ($dirty.Count -and -not $AllowDirty) {
  Write-Error "リポジトリにコミットしていない変更があります（入れるなら -AllowDirty）:`n$($dirty -join "`n")"; exit 1
}
$commit = (git -C $repo rev-parse HEAD).Trim()
$branch = (git -C $repo rev-parse --abbrev-ref HEAD).Trim()

$running = @(Get-CimInstance Win32_Process |
  Where-Object { $_.ExecutablePath -and (Test-Inside $_.ExecutablePath $To) })
if ($running.Count) {
  $list = ($running | ForEach-Object { "$($_.Name)（pid $($_.ProcessId)）" }) -join '、'
  Write-Error "入れる先のものが動いています。閉じてから、もう一度実行してください: $list"; exit 1
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { Write-Error 'uv がありません（scripts\setup_env.ps1 を参照）'; exit 2 }

Write-Host 'アプリを作ります（cargo build --release）…'
Push-Location (Join-Path $repo 'app')
try { Invoke-Checked { cargo build --release -p pmm-app } } finally { Pop-Location }

Write-Host "写します: $To"
New-Item -ItemType Directory -Force -Path $To, (Join-Path $To 'worker'), (Join-Path $To 'scripts') | Out-Null
Copy-Item -LiteralPath (Join-Path $repo 'app\target\release\pmm.exe') -Destination (Join-Path $To 'pmm.exe') -Force
Copy-Mirror (Join-Path $repo 'schema') (Join-Path $To 'schema')
Copy-Mirror (Join-Path $repo 'worker\src') (Join-Path $To 'worker\src')
foreach ($f in 'pyproject.toml', 'uv.lock') {
  Copy-Item -LiteralPath (Join-Path $repo "worker\$f") -Destination (Join-Path $To "worker\$f") -Force
}
foreach ($f in 'nightly_app.ps1', 'register_nightly_app.ps1', 'make_app_shortcut.ps1') {
  Copy-Item -LiteralPath (Join-Path $repo "scripts\$f") -Destination (Join-Path $To "scripts\$f") -Force
}

Write-Host 'ワーカーの環境を作ります（uv sync）…'
$env:UV_PROJECT_ENVIRONMENT = $null
$env:VIRTUAL_ENV = $null
Push-Location (Join-Path $To 'worker')
try { Invoke-Checked { uv sync --locked --no-dev } } finally { Pop-Location }

$py = Join-Path $To 'worker\.venv\Scripts\python.exe'
Invoke-Checked { & $py (Join-Path $repo 'scripts\worker_env_check.py') }
# The installed worker must read its own copies (schema\ and worker\src\), not the repository's.
$where = @'
import sys
from pathlib import Path
import pmm_worker.config as c
import pmm_worker.db as d
to = Path(sys.argv[1]).resolve()
for p in (Path(d.__file__), d.SCHEMA_SQL_PATH, c.DEFAULTS_PATH):
    if not (p.resolve().is_relative_to(to) and p.is_file()):
        sys.exit(f"not in the install: {p}")
print("worker OK: schema", d.SCHEMA_VERSION)
'@
Invoke-Checked { & $py -c $where $To }
if (-not (Test-Path -LiteralPath (Join-Path $To 'worker\.venv\Scripts\pmm-worker.exe'))) {
  Write-Error 'worker\.venv\Scripts\pmm-worker.exe ができていません'; exit 1
}

$info = [ordered]@{
  commit       = $commit
  branch       = $branch
  dirty        = [bool]$dirty.Count
  installed_at = (Get-Date).ToString('s')
  from         = $repo
}
[IO.File]::WriteAllText((Join-Path $To 'installed.json'), ($info | ConvertTo-Json), (New-Object Text.UTF8Encoding $false))
Write-Host "入れました: $To（$branch $($commit.Substring(0, 9))）"
