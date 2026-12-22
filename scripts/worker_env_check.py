"""Check a worker environment (run with its own python): the CPU onnxruntime / opencv-python are absent and CUDA works.

scripts\\setup_env.ps1 runs it on worker\\.venv, scripts\\install_app.ps1 on the installed worker's .venv.
"""

import importlib.metadata as md
import sys

bad = []
for name in ("onnxruntime", "opencv-python"):
    try:
        md.distribution(name)
        bad.append(name)
    except md.PackageNotFoundError:
        pass
if bad:
    sys.exit("forbidden distributions present: " + ", ".join(bad))

# imported after the check above, so a CPU build is named rather than imported
import onnxruntime

onnxruntime.preload_dlls()
prov = onnxruntime.get_available_providers()
if "CUDAExecutionProvider" not in prov:
    sys.exit("CUDAExecutionProvider missing: " + repr(prov))
print("post-check OK:", prov, "onnxruntime-gpu", md.version("onnxruntime-gpu"))
