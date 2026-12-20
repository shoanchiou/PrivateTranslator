# -*- coding: utf-8 -*-
"""Modal Serverless GPU OpenAI-compatible llama-server for PrivateTranslator (Order A).

Usage (run manually when ready to deploy to Modal):
  1. pip install modal
  2. modal setup
  3. modal secret create privatetranslator-auth API_KEY=<your-strong-secret>
  4. modal deploy cloud/modal_server.py

Optional environment variables at deploy time:
  - PT_LLAMA_IMAGE       Pin a specific digest/tag of ghcr.io/ggml-org/llama.cpp:server-cuda
  - PT_MODEL_REPO        HuggingFace repo id (default: SakuraLLM/Sakura-14B-Qwen2.5-v1.0-GGUF)
  - PT_MODEL_FILE        GGUF filename (default: sakura-14b-qwen2.5-v1.0-iq4xs.gguf)
  - PT_MODEL_REVISION    Optional HF commit SHA / tag to pin model weights
  - PT_MODEL_ALIAS       Alias served via OpenAI API (default: sakura-14b)
  - PT_CTX_SIZE          Context size (default: 4096)
  - PT_MODAL_GPU         GPU type (default: L4)
  - PT_MODAL_PROXY_AUTH  Set to "1" to enforce Modal Proxy Auth BEFORE waking GPU containers

Important limits & billing notes:
  - Docker ENTRYPOINT is explicitly cleared (.entrypoint([])) so Modal can boot its Python runtime.
  - max_containers=1 limits personal usage to a single concurrent GPU container.
  - Auto-scales to 0 after 5 min idle (scaledown_window=300) -> $0 idle cost.
  - Modal Web Functions enforce a 150-second HTTP request ceiling regardless of `timeout=600`.
    Long batch jobs should translate line-by-line (PrivateTranslator M2/M3 already does this).
  - Official L4 rate (~$0.000206/s) gives ~40.5 GPU hrs/mo on a $30 credit (before overhead/idle tail).
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import modal

APP_NAME = "privatetranslator-llm"
MODEL_VOLUME_NAME = "privatetranslator-models"
SECRET_NAME = "privatetranslator-auth"

DEFAULT_LLAMA_IMAGE = os.environ.get("PT_LLAMA_IMAGE", "ghcr.io/ggml-org/llama.cpp:server-cuda")
DEFAULT_MODEL_REPO = os.environ.get("PT_MODEL_REPO", "SakuraLLM/Sakura-14B-Qwen2.5-v1.0-GGUF")
DEFAULT_MODEL_FILE = os.environ.get("PT_MODEL_FILE", "sakura-14b-qwen2.5-v1.0-iq4xs.gguf")
DEFAULT_MODEL_REVISION = os.environ.get("PT_MODEL_REVISION", "").strip() or None
DEFAULT_MODEL_ALIAS = os.environ.get("PT_MODEL_ALIAS", "sakura-14b")
DEFAULT_CTX_SIZE = int(os.environ.get("PT_CTX_SIZE", "4096"))
DEFAULT_GPU = os.environ.get("PT_MODAL_GPU", "L4")
REQUIRE_PROXY_AUTH = os.environ.get("PT_MODAL_PROXY_AUTH", "0").strip().lower() in ("1", "true", "yes")

MODEL_DIR = Path("/models")

app = modal.App(APP_NAME)
model_volume = modal.Volume.from_name(MODEL_VOLUME_NAME, create_if_missing=True)

image = (
    modal.Image.from_registry(
        DEFAULT_LLAMA_IMAGE,
        add_python="3.12",
    )
    .entrypoint([])
    .pip_install("huggingface_hub[hf_transfer]")
    .env({"HF_HUB_ENABLE_HF_TRANSFER": "1"})
)


@app.function(
    image=image,
    gpu=DEFAULT_GPU,
    volumes={str(MODEL_DIR): model_volume},
    secrets=[modal.Secret.from_name(SECRET_NAME)],
    scaledown_window=300,
    timeout=600,
    max_containers=1,
)
@modal.concurrent(max_inputs=8)
@modal.web_server(8000, startup_timeout=300, requires_proxy_auth=REQUIRE_PROXY_AUTH)
def serve() -> None:
    """Download GGUF once into Volume and launch OpenAI-compatible llama-server with Bearer auth."""
    from huggingface_hub import hf_hub_download

    api_key = os.environ.get("API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing API_KEY in Modal Secret 'privatetranslator-auth'")

    model_path = MODEL_DIR / DEFAULT_MODEL_FILE
    if not model_path.is_file():
        print(
            f"Downloading {DEFAULT_MODEL_REPO} / {DEFAULT_MODEL_FILE} "
            f"(revision={DEFAULT_MODEL_REVISION or 'default'}) into Modal Volume..."
        )
        downloaded = hf_hub_download(
            repo_id=DEFAULT_MODEL_REPO,
            filename=DEFAULT_MODEL_FILE,
            revision=DEFAULT_MODEL_REVISION,
            local_dir=str(MODEL_DIR),
        )
        model_path = Path(downloaded)
        model_volume.commit()
    else:
        print(f"Using cached model in Volume: {model_path}")

    cmd = [
        "/app/llama-server",
        "--model",
        str(model_path),
        "--alias",
        DEFAULT_MODEL_ALIAS,
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--ctx-size",
        str(DEFAULT_CTX_SIZE),
        "--n-gpu-layers",
        "99",
        "--api-key",
        api_key,
    ]
    print("Starting llama-server:", " ".join(c if c != api_key else "***" for c in cmd))
    subprocess.Popen(cmd)
