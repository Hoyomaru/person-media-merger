#Requires -Version 7
# Create or update .venv exactly as uv.lock says (pmm itself editable, tests/lint tools included), then check it.
# ALWAYS use this script to (re)build the environment. uv.lock never contains the CPU onnxruntime / opencv-python
# that insightface depends on ([tool.uv] exclude-dependencies in pyproject.toml); the post-check below makes sure.
# To add a dependency: uv add <name> (uv add --dev <name> for tests/lint), then run this script.
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

function Invoke-Checked([scriptblock]$Cmd) {
    & $Cmd
    if ($LASTEXITCODE -ne 0) { throw "Command failed ($LASTEXITCODE): $Cmd" }
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "uv がありません。次のコマンドで入れてから、新しい PowerShell でもう一度実行してください：" -ForegroundColor Red
    Write-Host "  winget install astral-sh.uv"
    exit 2
}

# The Rust workspace of the rewrite (app/) needs rustup; it then installs the Rust that app/rust-toolchain.toml pins
# (with rustfmt and clippy, which scripts\check.ps1 runs).
if (-not (Get-Command rustup -ErrorAction SilentlyContinue)) {
    Write-Host "rustup（Rust）がありません。次のコマンドで入れてから、新しい PowerShell でもう一度実行してください：" -ForegroundColor Red
    Write-Host "  winget install Rustlang.Rustup"
    Write-Host "  （Visual Studio の C++ ビルドツールも要ります。無ければ rustup の案内に従って入れてください）"
    exit 2
}
Push-Location app
try { Invoke-Checked { rustup toolchain install } } finally { Pop-Location }

# --locked: stop if uv.lock does not match pyproject.toml (run `uv lock` after editing the dependencies by hand)
Invoke-Checked { uv sync --locked }
# The rewrite's Python worker is a uv project of its own (worker/.venv, worker/uv.lock); add to it with
# `uv add <name>` inside worker\, then run this script.
Push-Location worker
try { Invoke-Checked { uv sync --locked } } finally { Pop-Location }

$py = ".venv\Scripts\python.exe"
# Post-check: fail loudly if the environment is not as required.
$check = @'
import importlib.metadata as md, sys
bad = []
for name in ("onnxruntime", "opencv-python"):
    try:
        md.distribution(name)
        bad.append(name)
    except md.PackageNotFoundError:
        pass
if bad:
    sys.exit("forbidden distributions present: " + ", ".join(bad))
import onnxruntime
onnxruntime.preload_dlls()
prov = onnxruntime.get_available_providers()
if "CUDAExecutionProvider" not in prov:
    sys.exit("CUDAExecutionProvider missing: " + repr(prov))
print("post-check OK:", prov, "onnxruntime-gpu", md.version("onnxruntime-gpu"))
'@
Invoke-Checked { & $py -c $check }

# The pre-push hook (.githooks/pre-push) runs scripts\check.ps1 before every push.
if (Test-Path ".git") { Invoke-Checked { git config core.hooksPath .githooks } }
Write-Host "Environment ready."
