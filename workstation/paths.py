"""
paths.py — the single source of truth for every filesystem location
Shell-Mind writes to: model cache, offload scratch, uploads, the audit
database and the VRAM timeline.

Everything resolves relative to the repository root, so the server
behaves identically no matter which directory it was launched from.

Overrides (set before starting the server):
    SHELL_MIND_MODELS_DIR   model cache root (default: <repo>/models)
    SHELL_MIND_DB           audit log path   (default: <repo>/shell_mind_history.db)

Compatibility: 0.x releases anchored the model cache one level ABOVE the
repo (a parents[2] bug). Sibling directories are no longer adopted
automatically (L-07). To keep using a legacy cache without re-downloading
weights, set SHELL_MIND_MODELS_DIR to that directory or move it into
<repo>/models.

User model configuration lives in models.json at the repo root
(see models.example.json and the load_registry() logic in model_zoo.py).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger("shell-mind.paths")

REPO_ROOT = Path(__file__).resolve().parents[1]

_env_models = os.environ.get("SHELL_MIND_MODELS_DIR", "").strip()
MODELS_DIR = (
    Path(_env_models).expanduser().resolve()
    if _env_models
    else (REPO_ROOT / "models")
)
HF_HOME = MODELS_DIR / "hf_cache"
HF_HUB_CACHE = HF_HOME / "hub"

OFFLOAD_DIR = REPO_ROOT / "offload_cache"
UPLOADS_DIR = REPO_ROOT / "uploads"
DB_PATH = Path(os.environ.get("SHELL_MIND_DB",
                              REPO_ROOT / "shell_mind_history.db"))
TIMELINE_PATH = REPO_ROOT / "vram_timeline.json"
# User model-configuration overlay (parsed by model_zoo.load_registry).
# Copy models.example.json → models.json and edit freely.
CONFIG_PATH = REPO_ROOT / "models.json"


def log_resolved_paths() -> None:
    """Log the active model cache root at INFO level (L-07)."""
    log.info("model cache root: %s (hf_cache=%s)", MODELS_DIR, HF_HUB_CACHE)
    legacy_models = REPO_ROOT.parent / "models"
    if not _env_models and not MODELS_DIR.exists() and legacy_models.exists():
        log.info(
            "ignoring sibling directory %s; set SHELL_MIND_MODELS_DIR=%s to opt in",
            legacy_models,
            legacy_models,
        )


log_resolved_paths()