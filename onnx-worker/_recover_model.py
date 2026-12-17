"""Recover the deleted shared ONNX model by re-downloading the pinned variant
through the plugin's own manifest-verified downloader. Writes into the
profile plugin-data model dir (== the global path via the junction)."""
from __future__ import annotations

import os
import sys

REPO = r"D:\work\its-in-your-head"
sys.path.insert(0, REPO)
MODEL_DIR = (r"C:\Users\user\AppData\Local\hermes\profiles\plugin-studio"
             r"\plugin-data\its-in-your-head\models"
             r"\onnx-community--paraphrase-multilingual-MiniLM-L12-v2-ONNX")

from perception import encoder  # noqa: E402

variant = sys.argv[1] if len(sys.argv) > 1 else "int8"
print(f"downloading variant={variant} into {MODEL_DIR}")
result = encoder.download_tier1_model(MODEL_DIR, confirm=True, variant=variant)
print("install result:", {k: (v.get("sha256", "")[:12] + f" ({v.get('size')} b)"
                              if isinstance(v, dict) else v) for k, v in result.items()})
print("OK variant:", variant)
