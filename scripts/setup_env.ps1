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

# --locked: stop if uv.lock does not match pyproject.toml (run `uv lock` after editing the dependencies by hand)
Invoke-Checked { uv sync --locked }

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
