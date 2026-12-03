"""Write the built-in settings of the tester app into the app bundle at build time (R1).

The shared Google client (`client_secret.json`) and the Podcast Index key are never in the
repository. This script collects them, in this order (the first one found wins, per value):

1. environment variables:
     PR_GOOGLE_CLIENT_SECRET_FILE   path to the Desktop OAuth client JSON downloaded from Google Cloud
     PODCASTINDEX_KEY, PODCASTINDEX_SECRET
     PR_FEEDBACK_EMAIL              where "Send feedback" addresses its email (optional)
     PR_OLLAMA_URL, PR_OLLAMA_SHA256  pin the Ollama download (optional)
2. `packaging/build_config.local.json` (git-ignored; copy `build_config.example.json`),
3. the files the command line already uses: `~/.podcast-recall/client_secret.json` and
   `~/.podcast-recall/podcastindex.env`.

Usage: python3 packaging/bundle_secrets.py RESOURCES_DIR VERSION [--allow-missing]
`--allow-missing` (CI only) builds an app without the secrets; it cannot sign in or resolve.

Standard library only: it runs with the build machine's Python before the bundle exists.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOCAL_CONFIG = HERE / "build_config.local.json"
DATA_HOME = Path(os.environ.get("PODCAST_RECALL_HOME") or "~/.podcast-recall").expanduser()


class BuildError(Exception):
    pass


def _parse_env_file(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip().removeprefix("export ").strip()
        values[name] = value.strip().strip("'\"")
    return values


def collect(environ=None, local_config: Path = LOCAL_CONFIG, data_home: Path = DATA_HOME) -> dict:
    """The settings to build in. Values are None when not found anywhere."""
    env = os.environ if environ is None else environ
    local: dict = {}
    if local_config.is_file():
        try:
            local = json.loads(local_config.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise BuildError(f"{local_config.name} is not valid JSON: {exc}") from None
    pi_file: dict = {}
    pi_path = data_home / "podcastindex.env"
    if pi_path.is_file():
        pi_file = _parse_env_file(pi_path.read_text(encoding="utf-8"))

    def pick(env_name: str, local_name: str, fallback=None):
        return env.get(env_name) or local.get(local_name) or fallback

    client = pick("PR_GOOGLE_CLIENT_SECRET_FILE", "google_client_secret_file")
    if not client and (data_home / "client_secret.json").is_file():
        client = str(data_home / "client_secret.json")
    return {
        "google_client_secret_file": str(Path(client).expanduser()) if client else None,
        "podcastindex_key": pick("PODCASTINDEX_KEY", "podcastindex_key",
                                 pi_file.get("PODCASTINDEX_KEY")),
        "podcastindex_secret": pick("PODCASTINDEX_SECRET", "podcastindex_secret",
                                    pi_file.get("PODCASTINDEX_SECRET")),
        "feedback_email": pick("PR_FEEDBACK_EMAIL", "feedback_email", ""),
        "ollama_url": pick("PR_OLLAMA_URL", "ollama_url", ""),
        "ollama_sha256": pick("PR_OLLAMA_SHA256", "ollama_sha256", ""),
    }


def check_client_secret(path: Path) -> dict:
    """The file must be a Desktop-app OAuth client ("installed"), not a web client."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BuildError(f"Cannot read the Google client file {path}: {type(exc).__name__}") from None
    installed = data.get("installed") if isinstance(data, dict) else None
    if not isinstance(installed, dict) or not installed.get("client_id"):
        raise BuildError(
            "The Google client file is not a Desktop app client. In Google Cloud Console create "
            "an OAuth client of type 'Desktop app' and download its JSON."
        )
    return data


def write_bundle(resources: Path, version: str, settings: dict, allow_missing: bool = False) -> list[str]:
    """Write bundle_config.json (and client_secret.json) into `resources`. Returns warnings."""
    warnings: list[str] = []
    missing = []
    client = settings.get("google_client_secret_file")
    if not client or not Path(client).is_file():
        missing.append("the Google Desktop OAuth client (PR_GOOGLE_CLIENT_SECRET_FILE)")
    if not (settings.get("podcastindex_key") and settings.get("podcastindex_secret")):
        missing.append("the Podcast Index key and secret (PODCASTINDEX_KEY, PODCASTINDEX_SECRET)")
    if missing and not allow_missing:
        raise BuildError("Missing: " + "; ".join(missing) + ". See packaging/README.md.")
    warnings += [f"built without {m}" for m in missing]

    resources.mkdir(parents=True, exist_ok=True)
    if client and Path(client).is_file():
        data = check_client_secret(Path(client))
        target = resources / "client_secret.json"
        target.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(target, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
    config = {
        "app_version": version,
        "podcastindex_key": settings.get("podcastindex_key") or "",
        "podcastindex_secret": settings.get("podcastindex_secret") or "",
        "feedback_email": settings.get("feedback_email") or "",
        "ollama_url": settings.get("ollama_url") or "",
        "ollama_sha256": settings.get("ollama_sha256") or "",
    }
    (resources / "bundle_config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    return warnings


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    if len(args) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        warnings = write_bundle(Path(args[0]), args[1], collect(),
                                allow_missing="--allow-missing" in argv)
    except BuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)
    print("built-in settings written (values not shown)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
