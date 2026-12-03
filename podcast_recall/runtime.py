"""R1: the local AI runtime of the tester app. Ollama, its models, Whisper's models and ffmpeg.

On first run the app downloads, with progress shown in the page:
1. Ollama, unless one is already running on this Mac (then that one is used). The downloaded
   copy lives in `~/.podcast-recall/runtime/ollama/` and runs on its own port (11435), with its
   models in `~/.podcast-recall/runtime/ollama-models/`, so it never touches an Ollama the tester
   may install later.
2. The answer model chosen by memory and the embedding model (`ollama pull`, streamed progress).
3. The Whisper models (from Hugging Face, as mlx-whisper would on first use).

ffmpeg is built into the app (`packaging/build_app.sh`); `ensure_ffmpeg` puts it on PATH so both
the audio check and mlx-whisper find it.

Everything that touches the network or starts a process is injectable for tests.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import socket
import subprocess
import tarfile
import threading
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from podcast_recall import appconfig, paths
from podcast_recall.errors import ConfigError

log = logging.getLogger(__name__)

SYSTEM_OLLAMA = "http://127.0.0.1:11434"
MANAGED_PORT = 11435
DEFAULT_OLLAMA_DOWNLOAD = "https://github.com/ollama/ollama/releases/latest/download/ollama-darwin.tgz"
WHISPER_SIZES = {  # approximate download sizes, for the progress bar only
    "mlx-community/whisper-small-mlx": 480_000_000,
    "mlx-community/whisper-large-v3-turbo": 1_610_000_000,
}
MODEL_LABELS = {
    appconfig.LARGE_MODEL: "Answer model (large, about 9 GB)",
    appconfig.SMALL_MODEL: "Answer model (about 4.7 GB)",
    appconfig.EMBED_MODEL: "Search model (about 270 MB)",
}


def runtime_dir() -> Path:
    return paths.data_home() / "runtime"


# ---------------------------------------------------------------------------- ffmpeg


def ensure_ffmpeg(environ: dict | None = None) -> str | None:
    """Make sure `ffmpeg` is on PATH. Order: already on PATH, built into the app
    (Resources/bin), the `imageio-ffmpeg` package (linked as runtime/bin/ffmpeg). Returns its
    path, or None if there is none."""
    env = os.environ if environ is None else environ
    found = shutil.which("ffmpeg", path=env.get("PATH"))
    if found:
        return found
    folders: list[Path] = []
    bundle = appconfig.bundle_dir(env)
    if bundle is not None and (bundle / "bin" / "ffmpeg").is_file():
        folders.append(bundle / "bin")
    else:
        try:
            import imageio_ffmpeg  # type: ignore[import-not-found]

            exe = Path(imageio_ffmpeg.get_ffmpeg_exe())
        except Exception:  # noqa: BLE001 - not installed or no binary for this Mac: no ffmpeg
            exe = None
        if exe is not None and exe.is_file():
            link_dir = runtime_dir() / "bin"
            link_dir.mkdir(parents=True, exist_ok=True)
            link = link_dir / "ffmpeg"
            if link.is_symlink() or link.exists():
                link.unlink()
            link.symlink_to(exe)
            folders.append(link_dir)
    if not folders:
        return None
    env["PATH"] = os.pathsep.join([str(f) for f in folders] + [env.get("PATH", "")])
    return shutil.which("ffmpeg", path=env["PATH"])


# ---------------------------------------------------------------------------- small HTTP helpers


def _get_json(url: str, timeout: float = 3.0) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")
    except (OSError, ValueError):
        return None


def ollama_alive(base_url: str, get_json: Callable = _get_json) -> bool:
    return get_json(f"{base_url}/api/version") is not None


def installed_models(base_url: str, get_json: Callable = _get_json) -> set[str]:
    data = get_json(f"{base_url}/api/tags") or {}
    names: set[str] = set()
    for model in data.get("models") or []:
        name = model.get("name") or model.get("model") or ""
        names.add(name)
        if name.endswith(":latest"):
            names.add(name[: -len(":latest")])
    return names


def stream_pull(base_url: str, model: str, timeout: float = 120.0):
    """POST /api/pull and yield each progress message (a dict)."""
    body = json.dumps({"model": model, "stream": True}).encode()
    request = urllib.request.Request(f"{base_url}/api/pull", data=body,
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        for line in response:
            line = line.strip()
            if line:
                yield json.loads(line)


def download_file(url: str, dest: Path, on_bytes: Callable[[int, int | None], None],
                  timeout: float = 60.0) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_suffix(dest.suffix + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "podcast-recall-app"})
    with urllib.request.urlopen(request, timeout=timeout) as response, open(partial, "wb") as out:
        total = int(response.headers.get("Content-Length") or 0) or None
        done = 0
        while True:
            block = response.read(1 << 20)
            if not block:
                break
            out.write(block)
            done += len(block)
            on_bytes(done, total)
    partial.replace(dest)


def free_port(start: int) -> int:
    for port in range(start, start + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise ConfigError("No free local port was found for the AI runtime.")


# ---------------------------------------------------------------------------- the setup job


@dataclass
class Item:
    key: str
    label: str
    state: str = "waiting"  # waiting, working, done, error
    done_bytes: int = 0
    total_bytes: int | None = None
    message: str = ""

    def as_dict(self) -> dict:
        percent = None
        if self.state == "done":
            percent = 100
        elif self.total_bytes:
            percent = min(99, int(100 * self.done_bytes / self.total_bytes))
        return {"key": self.key, "label": self.label, "state": self.state, "percent": percent,
                "done_bytes": self.done_bytes, "total_bytes": self.total_bytes,
                "message": self.message}


@dataclass
class Hooks:
    """Everything external, replaceable in tests."""

    get_json: Callable = _get_json
    pull: Callable = stream_pull
    download: Callable = download_file
    popen: Callable = subprocess.Popen
    whisper_fetch: Callable[[str], None] | None = None  # downloads one Hugging Face repo
    whisper_size: Callable[[str], int] | None = None  # bytes downloaded so far for a repo
    sleep: Callable[[float], None] = time.sleep
    environ: dict = field(default_factory=lambda: os.environ)  # type: ignore[assignment]


def _hf_folder(repo: str) -> Path:
    base = os.environ.get("HF_HUB_CACHE") or os.path.join(
        os.environ.get("HF_HOME") or os.path.expanduser("~/.cache/huggingface"), "hub")
    return Path(base) / ("models--" + repo.replace("/", "--"))


def _folder_size(folder: Path) -> int:
    if not folder.exists():
        return 0
    return sum(p.stat().st_size for p in folder.rglob("*") if p.is_file() and not p.is_symlink())


def _real_whisper_fetch(repo: str) -> None:
    try:
        from huggingface_hub import snapshot_download
    except ImportError as exc:
        raise ConfigError("Whisper is not installed in this copy of the app.") from exc
    snapshot_download(repo_id=repo)


class RuntimeSetup:
    """Downloads and starts what answering and transcription need. One run at a time."""

    def __init__(self, models: list[str] | None = None, whisper_models: list[str] | None = None,
                 hooks: Hooks | None = None) -> None:
        self.hooks = hooks or Hooks()
        env = self.hooks.environ
        self.models = models or appconfig.required_models(env)
        if whisper_models is None:
            fallback = paths.whisper_fallback_model()
            whisper_models = [paths.whisper_model()] + ([fallback] if fallback else [])
        self.whisper_models = list(dict.fromkeys(whisper_models))
        self.items: dict[str, Item] = {"ollama": Item("ollama", "AI runtime (Ollama)")}
        for m in self.models:
            self.items[f"model:{m}"] = Item(f"model:{m}", MODEL_LABELS.get(m, f"Model {m}"))
        for w in self.whisper_models:
            short = w.rsplit("/", 1)[-1]
            self.items[f"whisper:{w}"] = Item(f"whisper:{w}", f"Transcription model ({short})",
                                              total_bytes=WHISPER_SIZES.get(w))
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._process = None
        self.base_url: str | None = None
        self.running = False

    # -- status -----------------------------------------------------------------------------

    def status(self) -> dict:
        with self._lock:
            items = [i.as_dict() for i in self.items.values()]
        ready_ai = all(i["state"] == "done" for i in items if not i["key"].startswith("whisper:"))
        return {
            "running": self.running,
            "items": items,
            "ready": all(i["state"] == "done" for i in items),
            "ready_to_answer": ready_ai,
            "error": next((i["message"] for i in items if i["state"] == "error"), ""),
        }

    def _update(self, key: str, **fields) -> None:
        with self._lock:
            for k, v in fields.items():
                setattr(self.items[key], k, v)

    # -- control ----------------------------------------------------------------------------

    def start(self, *, wait: bool = False) -> bool:
        with self._lock:
            if self.running:
                return False
            self.running = True
            for item in self.items.values():
                if item.state == "error":
                    item.state, item.message = "waiting", ""
            self._thread = threading.Thread(target=self._run, daemon=True, name="runtime-setup")
            self._thread.start()
        if wait:
            self._thread.join()
        return True

    def stop(self) -> None:
        """Stop the Ollama this app started (not one the tester runs themselves)."""
        if self._process is not None:
            try:
                self._process.terminate()
                self._process.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    self._process.kill()
                except OSError as exc:
                    log.info("could not stop the AI runtime: %s", type(exc).__name__)
            self._process = None

    def _run(self) -> None:
        try:
            if self._ollama():
                for model in self.models:
                    self._model(model)
            for repo in self.whisper_models:
                self._whisper(repo)
        finally:
            self.running = False

    # -- steps ------------------------------------------------------------------------------

    def _ollama(self) -> bool:
        key = "ollama"
        h = self.hooks
        self._update(key, state="working", message="Checking for Ollama")
        configured = h.environ.get("PODCAST_RECALL_OLLAMA_URL")
        for url in ([configured] if configured else []) + [SYSTEM_OLLAMA]:
            if ollama_alive(url.rstrip("/"), h.get_json):
                self._use(url.rstrip("/"))
                self._update(key, state="done", message="Using the Ollama already on this Mac")
                return True
        try:
            binary = self._ollama_binary()
            port = free_port(MANAGED_PORT)
            url = f"http://127.0.0.1:{port}"
            models_dir = runtime_dir() / "ollama-models"
            models_dir.mkdir(parents=True, exist_ok=True)
            env = dict(h.environ)
            env.update({"OLLAMA_HOST": f"127.0.0.1:{port}", "OLLAMA_MODELS": str(models_dir)})
            paths.log_dir().mkdir(parents=True, exist_ok=True)
            # The child keeps its own copy of the log file handle; the parent closes its copy.
            with open(paths.log_dir() / "ollama.log", "ab") as log_file:
                self._process = h.popen([str(binary), "serve"], env=env, stdout=log_file,
                                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            self._update(key, message="Starting the AI runtime")
            for _ in range(60):
                if ollama_alive(url, h.get_json):
                    self._use(url)
                    self._update(key, state="done", message="Ready")
                    return True
                h.sleep(0.5)
            raise ConfigError("The AI runtime did not start. Quit the app and open it again.")
        except ConfigError as exc:
            self._update(key, state="error", message=str(exc))
        except OSError as exc:
            log.error("ollama setup: %s", type(exc).__name__)
            self._update(key, state="error",
                         message="Could not download the AI runtime. Check your internet connection.")
        return False

    def _use(self, url: str) -> None:
        self.base_url = url
        self.hooks.environ["PODCAST_RECALL_OLLAMA_URL"] = url

    def _ollama_binary(self) -> Path:
        folder = runtime_dir() / "ollama"
        existing = self._find_binary(folder)
        if existing is not None:
            return existing
        config = appconfig.bundle_config(self.hooks.environ)
        url = config.get("ollama_url") or DEFAULT_OLLAMA_DOWNLOAD
        expected = (config.get("ollama_sha256") or "").lower()
        archive = runtime_dir() / "ollama-darwin.tgz"
        self._update("ollama", message="Downloading the AI runtime")
        self.hooks.download(url, archive,
                            lambda done, total: self._update("ollama", done_bytes=done, total_bytes=total))
        if expected:
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            if digest != expected:
                archive.unlink(missing_ok=True)
                raise ConfigError("The downloaded AI runtime was damaged. Try again.")
        folder.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive) as tar:
            tar.extractall(folder, filter="data")
        archive.unlink(missing_ok=True)
        binary = self._find_binary(folder)
        if binary is None:
            raise ConfigError("The AI runtime download did not contain Ollama.")
        return binary

    @staticmethod
    def _find_binary(folder: Path) -> Path | None:
        if not folder.is_dir():
            return None
        for candidate in sorted(folder.rglob("ollama")):
            if candidate.is_file():
                candidate.chmod(candidate.stat().st_mode | 0o700)
                return candidate
        return None

    def _model(self, model: str) -> None:
        key = f"model:{model}"
        h = self.hooks
        if model in installed_models(self.base_url, h.get_json):
            self._update(key, state="done", message="Already downloaded")
            return
        self._update(key, state="working", message="Downloading")
        layers: dict[str, tuple[int, int]] = {}
        try:
            for event in h.pull(self.base_url, model):
                if event.get("error"):
                    raise ConfigError(f"Could not download {model}: {event['error']}")
                if event.get("digest") and event.get("total"):
                    layers[event["digest"]] = (int(event.get("completed") or 0), int(event["total"]))
                    done = sum(c for c, _t in layers.values())
                    total = sum(t for _c, t in layers.values())
                    self._update(key, done_bytes=done, total_bytes=total)
                if event.get("status") == "success":
                    self._update(key, state="done", message="Downloaded")
                    return
            raise ConfigError(f"The download of {model} stopped early. Try again.")
        except ConfigError as exc:
            self._update(key, state="error", message=str(exc))
        except (OSError, ValueError) as exc:
            log.error("model pull: %s", type(exc).__name__)
            self._update(key, state="error",
                         message="The model download was interrupted. Check your internet connection.")

    def _whisper(self, repo: str) -> None:
        key = f"whisper:{repo}"
        h = self.hooks
        fetch = h.whisper_fetch or _real_whisper_fetch
        size = h.whisper_size or (lambda r: _folder_size(_hf_folder(r)))
        self._update(key, state="working", message="Downloading")
        done = threading.Event()
        errors: list[Exception] = []

        def worker() -> None:
            try:
                fetch(repo)
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)
            finally:
                done.set()

        threading.Thread(target=worker, daemon=True).start()
        while not done.wait(1.0):
            self._update(key, done_bytes=size(repo))
        if errors:
            exc = errors[0]
            message = str(exc) if isinstance(exc, ConfigError) else (
                "The transcription model download was interrupted. Check your internet connection.")
            log.error("whisper download: %s", type(exc).__name__)
            self._update(key, state="error", message=message)
        else:
            self._update(key, state="done", message="Downloaded", done_bytes=size(repo))
