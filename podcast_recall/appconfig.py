"""Settings for the packaged tester app (R1).

The tester app is the same code as the command line, started by `desktop.py` inside a Mac `.app`.
This module decides the settings the app runs with:

- the frozen version 2 quality settings (`evals/frozen_config.env`), applied as defaults,
- the answer model, chosen by the Mac's memory (16 GB or more: the frozen 14B model),
- the files built into the app: the shared Google client and the Podcast Index key. They are
  injected by `packaging/build_app.sh` at build time and are never in the repository.

Anything already set in the environment wins, so a developer can still override every setting.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, MutableMapping
from pathlib import Path

from podcast_recall.errors import ConfigError

LARGE_MODEL = "qwen2.5:14b-instruct"  # frozen v2 (evals/frozen_config.env, E8)
SMALL_MODEL = "qwen2.5:7b-instruct"  # the Week 3 default; fits a Mac with less than 16 GB
EMBED_MODEL = "nomic-embed-text"
GIB = 1024**3
# A "16 GB" Mac reports exactly 16 GiB. Allow a little slack so a machine that reports a few
# megabytes less (some virtual machines do) still gets the large model.
LARGE_MODEL_MIN_BYTES = int(15.5 * GIB)

# The frozen version 2 settings (evals/frozen_config.env). A test checks that this copy matches
# the file, so the two cannot drift apart. The answer model is chosen by memory instead.
FROZEN_V2 = {
    "PODCAST_RECALL_INTRO_WEIGHT": "0.5",
    "PODCAST_RECALL_PASSAGES": "4",
    "PODCAST_RECALL_ANSWER_TIMEOUT_S": "600",
    "PODCAST_RECALL_ANSWER_CHECK": "0",
    "PODCAST_RECALL_PREMISE_STEP": "0",
    "PODCAST_RECALL_UNIT_TOP": "0",
    "PODCAST_RECALL_EMBED_MODEL": EMBED_MODEL,
    "PODCAST_RECALL_CHUNK_SECONDS": "120",
    "PODCAST_RECALL_CHUNK_OVERLAP_SECONDS": "24",
}

BUNDLE_DIR_ENV = "PODCAST_RECALL_BUNDLE_DIR"
BUNDLE_CONFIG = "bundle_config.json"
BUNDLE_CLIENT_SECRET = "client_secret.json"
APP_MODE_ENV = "PODCAST_RECALL_APP"


# ---------------------------------------------------------------------------- the machine


def total_ram_bytes(runner: Callable = subprocess.run) -> int | None:
    """The Mac's memory in bytes (`sysctl -n hw.memsize`), or None if it cannot be read."""
    try:
        done = runner(["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True, text=True,
                      timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    try:
        return int((done.stdout or "").strip())
    except ValueError:
        return None


def choose_answer_model(ram_bytes: int | None) -> str:
    """16 GB or more gets frozen v2 (14B). Less, or unknown, gets the smaller 7B model."""
    if ram_bytes is not None and ram_bytes >= LARGE_MODEL_MIN_BYTES:
        return LARGE_MODEL
    return SMALL_MODEL


def ram_label(ram_bytes: int | None) -> str:
    return "unknown" if ram_bytes is None else f"{round(ram_bytes / GIB)} GB"


# ---------------------------------------------------------------------------- built-in files


def bundle_dir(environ: MutableMapping[str, str] | None = None) -> Path | None:
    env = os.environ if environ is None else environ
    value = env.get(BUNDLE_DIR_ENV)
    return Path(value) if value else None


def bundle_config(environ: MutableMapping[str, str] | None = None) -> dict:
    """The build-time settings file inside the app (`bundle_config.json`), or {} outside the app.
    Keys: podcastindex_key, podcastindex_secret, feedback_email, app_version, ollama_version,
    ollama_url, ollama_sha256."""
    folder = bundle_dir(environ)
    if folder is None:
        return {}
    path = folder / BUNDLE_CONFIG
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError("The app's built-in settings file is damaged. Download the app again.") from exc
    return data if isinstance(data, dict) else {}


def bundled_client_secret(environ: MutableMapping[str, str] | None = None) -> Path | None:
    folder = bundle_dir(environ)
    if folder is None:
        return None
    path = folder / BUNDLE_CLIENT_SECRET
    return path if path.is_file() else None


def app_version(environ: MutableMapping[str, str] | None = None) -> str:
    return str(bundle_config(environ).get("app_version") or "dev")


def in_app(environ: MutableMapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return env.get(APP_MODE_ENV) == "1"


# ---------------------------------------------------------------------------- applying settings


def apply_app_settings(
    environ: MutableMapping[str, str] | None = None, ram_bytes: int | None = None
) -> dict[str, str]:
    """Set the frozen v2 settings and the memory-based answer model as defaults in `environ`
    (values already present are kept). Returns the settings that were added."""
    env = os.environ if environ is None else environ
    added: dict[str, str] = {}
    wanted = dict(FROZEN_V2)
    wanted["PODCAST_RECALL_ANSWER_MODEL"] = choose_answer_model(ram_bytes)
    for name, value in wanted.items():
        if not env.get(name):
            env[name] = value
            added[name] = value
    return added


def required_models(environ: MutableMapping[str, str] | None = None) -> list[str]:
    """The Ollama models the app needs: the answer model and the embedding model."""
    env = os.environ if environ is None else environ
    answer = env.get("PODCAST_RECALL_ANSWER_MODEL") or SMALL_MODEL
    embed = env.get("PODCAST_RECALL_EMBED_MODEL") or EMBED_MODEL
    return list(dict.fromkeys([answer, embed]))
