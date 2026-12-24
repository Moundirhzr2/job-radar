"""The two models of the search in their published 8-bit versions: 0.9 GB instead of 3.4, so
that the demo fits in a small server. They are stored under the names the app looks for."""

import os
import sys
from pathlib import Path

from huggingface_hub import hf_hub_download

TARGET = Path(sys.argv[1] if len(sys.argv) > 1 else os.environ["RADAR_MODELS_DIR"])
TEXTS = ["config.json", "special_tokens_map.json", "tokenizer.json", "tokenizer_config.json"]
MODELS = [
    # (repository, revision, compressed file, folder and file the app expects)
    ("Xenova/multilingual-e5-large", "00fc3aeb3dbb95842de2ac1961d33c6319acf57b",
     "onnx/model_quantized.onnx", "qdrant__multilingual-e5-large-onnx", "model.onnx"),
    ("jinaai/jina-reranker-v2-base-multilingual", "9cfeff2df7d40d1b78e75e5e9cebec92a99813c9",
     "onnx/model_int8.onnx", "jinaai__jina-reranker-v2-base-multilingual", "onnx/model.onnx"),
]  # fmt: skip

for repo, revision, weights, folder, name in MODELS:
    for file, saved_as in [(t, t) for t in TEXTS] + [(weights, name)]:
        path = TARGET / folder / saved_as
        got = hf_hub_download(repo, file, revision=revision, local_dir=TARGET / ".download")
        path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(got, path)
# The full-size model keeps its weights in a second file, which the app checks for.
(TARGET / "qdrant__multilingual-e5-large-onnx" / "model.onnx_data").touch()
