"""R1: the first-run system check shown on the welcome screen.

Each check gives `ok`, `warn` or `fail` with a sentence a non-technical tester can act on.
`fail` means the app cannot work on this Mac; `warn` means it works with a limitation.
"""

from __future__ import annotations

import platform
import shutil
from collections.abc import Callable

from podcast_recall import appconfig, paths

MIN_MACOS = (13, 5)  # mlx (used by mlx-whisper) needs macOS 13.5 or later
NEEDED_BYTES = {appconfig.LARGE_MODEL: 15_000_000_000, appconfig.SMALL_MODEL: 9_000_000_000}


def _macos_version(mac_ver: Callable[[], tuple] = platform.mac_ver) -> tuple[int, ...] | None:
    release = (mac_ver() or ("",))[0]
    try:
        return tuple(int(p) for p in release.split(".") if p != "")
    except ValueError:
        return None


def run_checks(
    *,
    machine: Callable[[], str] = platform.machine,
    mac_ver: Callable[[], tuple] = platform.mac_ver,
    ram_bytes: int | None = None,
    free_bytes: Callable[[str], int] | None = None,
    answer_model: str | None = None,
    has_ffmpeg: bool | None = None,
) -> list[dict]:
    checks: list[dict] = []

    def add(key: str, label: str, status: str, detail: str) -> None:
        checks.append({"key": key, "label": label, "status": status, "detail": detail})

    arch = machine()
    if arch == "arm64":
        add("chip", "Apple Silicon", "ok", "This Mac has an Apple chip (M1 or later).")
    else:
        add("chip", "Apple Silicon", "fail",
            "Podcast Recall needs a Mac with an Apple chip (M1 or later). This Mac has an Intel chip.")

    version = _macos_version(mac_ver)
    shown = ".".join(str(v) for v in version) if version else "unknown"
    if version is None:
        add("macos", "macOS version", "warn", "Could not read the macOS version.")
    elif version >= MIN_MACOS:
        add("macos", "macOS version", "ok", f"macOS {shown}.")
    else:
        add("macos", "macOS version", "fail",
            f"macOS {shown} is too old. Update to macOS 13.5 or later in System Settings.")

    model = answer_model or appconfig.choose_answer_model(ram_bytes)
    if ram_bytes is None:
        add("memory", "Memory", "warn", f"Could not read the memory size; using {model}.")
    elif model == appconfig.LARGE_MODEL:
        add("memory", "Memory", "ok",
            f"{appconfig.ram_label(ram_bytes)}: answers use the larger, more accurate model.")
    else:
        add("memory", "Memory", "warn",
            f"{appconfig.ram_label(ram_bytes)}: answers use a smaller model, which is faster but "
            "less accurate. 16 GB or more gets the larger model.")

    home = paths.data_home()
    probe = str(home if home.exists() else home.parent if home.parent.exists() else "/")
    free = (free_bytes or (lambda p: shutil.disk_usage(p).free))(probe)
    need = NEEDED_BYTES.get(model, 9_000_000_000)

    def gb(n: float) -> str:
        return f"{n / 1e9:.0f} GB"

    if free >= need:
        add("disk", "Free disk space", "ok", f"{gb(free)} free; about {gb(need)} is needed.")
    else:
        add("disk", "Free disk space", "fail",
            f"Only {gb(free)} free; about {gb(need)} is needed for the AI models and transcripts. "
            "Free some space and open the app again.")

    if has_ffmpeg is None:
        has_ffmpeg = shutil.which("ffmpeg") is not None
    if has_ffmpeg:
        add("ffmpeg", "Audio tools", "ok", "Ready to read podcast audio.")
    else:
        add("ffmpeg", "Audio tools", "warn",
            "ffmpeg was not found, so episodes without a publisher transcript cannot be "
            "transcribed. Reinstall the app.")
    return checks


def summary(checks: list[dict]) -> str:
    if any(c["status"] == "fail" for c in checks):
        return "fail"
    return "warn" if any(c["status"] == "warn" for c in checks) else "ok"
