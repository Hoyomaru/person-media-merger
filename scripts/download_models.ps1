# Download ONNX models into <DataDir>\models. Existing files are skipped.
# buffalo_l is fetched by InsightFace on first use (into models\insightface), not here.
param([string]$DataDir = "D:\Tools\person-media-merger-data")
$ErrorActionPreference = "Stop"

$files = @(
    @{ Repo = "onnx-community/dinov2-small"; Remote = "onnx/model.onnx";      Local = "dinov2-small\model.onnx" },
    @{ Repo = "onnx-community/dinov2-small"; Remote = "onnx/model_fp16.onnx"; Local = "dinov2-small\model_fp16.onnx" },
    @{ Repo = "onnx-community/siglip2-base-patch16-224-ONNX"; Remote = "onnx/vision_model.onnx"; Local = "siglip2\vision_model.onnx" },
    @{ Repo = "onnx-community/siglip2-base-patch16-224-ONNX"; Remote = "onnx/text_model.onnx"; Local = "siglip2\text_model.onnx" },
    @{ Repo = "onnx-community/siglip2-base-patch16-224-ONNX"; Remote = "tokenizer.json"; Local = "siglip2\tokenizer.json" },
    # joint model: used once to derive logit.json (scale and bias), then not used again
    @{ Repo = "onnx-community/siglip2-base-patch16-224-ONNX"; Remote = "onnx/model.onnx"; Local = "siglip2\model.onnx" }
)

foreach ($f in $files) {
    $dest = Join-Path (Join-Path $DataDir "models") $f.Local
    if (Test-Path $dest) { Write-Host "skip (exists): $dest"; continue }
    New-Item -ItemType Directory -Force -Path (Split-Path $dest) | Out-Null
    $url = "https://huggingface.co/$($f.Repo)/resolve/main/$($f.Remote)"
    $tmp = "$dest.part"
    Write-Host "download: $url"
    Invoke-WebRequest -Uri $url -OutFile $tmp -UseBasicParsing
    Move-Item -LiteralPath $tmp -Destination $dest
    Write-Host ("done: {0} ({1:N0} bytes)" -f $dest, (Get-Item $dest).Length)
}
