"""R1: what happens when a tester double-clicks Podcast Recall.app.

The app's executable (`packaging/launcher.sh`) runs `python -m podcast_recall.desktop`. That is
the *launcher*: it lives for a few seconds only.

- If Podcast Recall is already running, it opens the chat in the default browser and exits.
- Otherwise it starts the *server* (`--serve`) as a separate background process, waits until it
  answers, opens the browser and exits. If the server does not come up, it shows a macOS alert
  that says where the log is.

Because the launcher exits, macOS never treats the app as "still open": a second double-click
(say, after the tester closed the tab) runs the launcher again and brings the chat back. The
server keeps running in the background until the tester clicks Quit in Settings.

The server applies the app settings (frozen v2, answer model by memory), puts the built-in ffmpeg
on PATH, starts the AI runtime setup (download or start Ollama and the models) unless the system
check fails, and resumes an unfinished library build.

Nothing secret is logged: logs go through `logging_setup`'s redacting formatter and the server's
own output is discarded.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from collections.abc import Callable
from pathlib import Path

from podcast_recall import appconfig, core, logging_setup, paths

log = logging.getLogger(__name__)

FIRST_PORT = 8765
INSTANCE_FILE = "app-instance.json"
START_TIMEOUT_S = 60.0
APP_NAME = "Podcast Recall"


# ---------------------------------------------------------------------------- the instance file


def instance_path() -> Path:
    return paths.data_home() / INSTANCE_FILE


def read_instance() -> dict | None:
    try:
        data = json.loads(instance_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("port"), int):
        return None
    return data


def write_instance(port: int, pid: int) -> None:
    home = paths.ensure_data_home()
    path = home / INSTANCE_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"port": port, "pid": pid}), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def clear_instance(pid: int) -> None:
    data = read_instance()
    if data is not None and data.get("pid") == pid:
        try:
            instance_path().unlink()
        except OSError:
            pass


def url_for(port: int) -> str:
    return f"http://127.0.0.1:{port}/"


def server_answers(port: int, timeout: float = 2.0) -> bool:
    """True if a Podcast Recall page is served on `port` (not some other program)."""
    try:
        with urllib.request.urlopen(url_for(port), timeout=timeout) as response:
            return response.status == 200 and b'name="recall-token"' in response.read(4096)
    except (OSError, ValueError):
        return False


def running_port(check: Callable[[int], bool] = server_answers) -> int | None:
    data = read_instance()
    if data is None:
        return None
    return data["port"] if check(data["port"]) else None


# ---------------------------------------------------------------------------- the launcher


def alert(message: str, runner: Callable = subprocess.run) -> None:
    """A plain macOS alert (the tester has no terminal to read)."""
    script = (
        f"display alert {json.dumps(APP_NAME)} message {json.dumps(message)} "
        'as critical buttons {"OK"} default button "OK"'
    )
    try:
        runner(["/usr/bin/osascript", "-e", script], check=False, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        pass


def server_command() -> list[str]:
    return [sys.executable, "-I", "-B", "-m", "podcast_recall.desktop", "--serve"]


def launch(
    *,
    open_url: Callable[[str], object] = webbrowser.open,
    spawn: Callable[[list[str]], object] | None = None,
    check: Callable[[int], bool] = server_answers,
    show_alert: Callable[[str], None] = alert,
    timeout_s: float = START_TIMEOUT_S,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    port = running_port(check)
    if port is not None:
        open_url(url_for(port))
        return 0

    if spawn is None:
        def spawn(command: list[str]):
            home = paths.ensure_data_home()
            return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True,
                                    close_fds=True, cwd=str(home))

    process = spawn(server_command())
    deadline = clock() + timeout_s
    while clock() < deadline:
        port = running_port(check)
        if port is not None:
            open_url(url_for(port))
            return 0
        if getattr(process, "poll", lambda: None)() is not None:
            break  # the server stopped before it was ready
        sleep(0.5)
    show_alert(
        "Podcast Recall could not start. Open it again; if this keeps happening, send Viram the "
        f"file {paths.log_dir() / 'podcast-recall.log'}."
    )
    return 1


# ---------------------------------------------------------------------------- the server


def _route_server_logs() -> None:
    """uvicorn's own messages go through the same redacting log file."""
    ours = logging.getLogger("podcast_recall").handlers
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers = list(ours)
        logger.propagate = False
    logging.getLogger("uvicorn.access").disabled = True  # request lines are not needed


def _install_crash_logging() -> None:
    def hook(exc_type, exc, tb):
        log.error("app crashed: %s", exc_type.__name__)  # the type only, no text

    def thread_hook(args):
        log.error("background task crashed: %s", args.exc_type.__name__)

    sys.excepthook = hook
    threading.excepthook = thread_hook


def prepare_environment(environ=None, ram_bytes: int | None = None) -> None:
    from podcast_recall import runtime

    env = os.environ if environ is None else environ
    env[appconfig.APP_MODE_ENV] = "1"
    # Never write .pyc files into the signed app (that would break its signature); this also
    # covers child processes such as the Whisper worker.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if not env.get("SSL_CERT_FILE"):
        cafile = certificate_file()
        if cafile:
            # The bundled Python's OpenSSL does not know where macOS keeps root certificates.
            env["SSL_CERT_FILE"] = cafile
    appconfig.apply_app_settings(env, ram_bytes=ram_bytes)
    runtime.ensure_ffmpeg(env)


def certificate_file() -> str | None:
    try:
        import certifi
    except ImportError:
        return None
    path = certifi.where()
    return path if os.path.isfile(path) else None


def serve(*, port: int | None = None, open_browser: bool = False) -> int:
    import uvicorn

    from podcast_recall import runtime, syscheck, web

    paths.ensure_data_home()
    logging_setup.setup_logging(paths.log_dir(), stderr=False)
    _route_server_logs()
    _install_crash_logging()

    if running_port() is not None:
        log.info("already running; not starting a second copy")
        return 0

    ram = appconfig.total_ram_bytes()
    prepare_environment(ram_bytes=ram)
    log.info("starting version %s, model %s, memory %s", appconfig.app_version(),
             paths.answer_model(), appconfig.ram_label(ram))

    port = port or runtime.free_port(FIRST_PORT)
    context = web.default_context(core.OWNER, ram_bytes=ram)
    app = web.create_app(user_id=core.OWNER, port=port, context=context)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", log_config=None,
                            access_log=False)
    server = uvicorn.Server(config)

    def quit_app() -> None:
        log.info("quit requested")
        try:
            context.ingest.stop(timeout=15)
        finally:
            context.runtime.stop()
            server.should_exit = True

    context.on_quit = quit_app

    def after_start() -> None:
        while not server.started and not server.should_exit:
            time.sleep(0.1)
        if server.should_exit:
            return
        write_instance(port, os.getpid())
        if open_browser:
            webbrowser.open(url_for(port))
        checks = syscheck.run_checks(ram_bytes=ram, answer_model=paths.answer_model())
        if syscheck.summary(checks) != "fail":
            context.runtime.start()
        try:
            context.ingest.resume_if_unfinished()
        except Exception as exc:  # noqa: BLE001 - the app must keep running; logged by type only
            log.error("could not resume the library build: %s", type(exc).__name__)

    threading.Thread(target=after_start, daemon=True, name="app-start").start()
    try:
        server.run()
    finally:
        clear_instance(os.getpid())
        context.runtime.stop()
        log.info("stopped")
    return 0


# ---------------------------------------------------------------------------- entry point


def self_check() -> int:
    """`--self-check`: import everything the app needs and print a short report. Used by the build
    script and CI on the finished bundle; touches no network and no Keychain."""
    import importlib

    from podcast_recall import runtime

    modules = ["fastapi", "uvicorn", "pydantic", "keyring", "sqlite_vec", "google_auth_oauthlib",
               "googleapiclient", "mlx_whisper", "podcast_recall.web", "podcast_recall.ingest"]
    failed = []
    for name in modules:
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001 - report every missing piece, not just the first
            failed.append(f"{name}: {type(exc).__name__}")
    env = dict(os.environ)
    ffmpeg = runtime.ensure_ffmpeg(env)
    bundle = appconfig.bundle_config()
    report = {
        "python": sys.version.split()[0],
        "certificates": certificate_file() is not None,
        "meaning_search": vector_search_available(),
        "version": appconfig.app_version(),
        "ffmpeg": bool(ffmpeg),
        "google_client_built_in": appconfig.bundled_client_secret() is not None,
        "podcast_index_key_built_in": bool(bundle.get("podcastindex_key")
                                           and bundle.get("podcastindex_secret")),
        "failed_imports": failed,
    }
    print(json.dumps(report, indent=2))
    ok = not failed and ffmpeg and report["certificates"] and report["meaning_search"]
    return 0 if ok else 1


def vector_search_available() -> bool:
    """True if this Python can load sqlite-vec. Some builds (python.org's macOS installer) ship
    SQLite without extension loading; the app would then silently fall back to keyword search."""
    import sqlite3

    from podcast_recall import vectors

    conn = sqlite3.connect(":memory:")
    try:
        return vectors.load(conn)
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="podcast-recall-app", description=__doc__.split("\n")[0])
    parser.add_argument("--serve", action="store_true", help="run the server (used by the app)")
    parser.add_argument("--port", type=int, default=None, help="with --serve: the port to use")
    parser.add_argument("--open", action="store_true", help="with --serve: open the browser")
    parser.add_argument("--self-check", action="store_true", help="check the bundle and exit")
    args = parser.parse_args(argv)
    if args.self_check:
        return self_check()
    if args.serve:
        return serve(port=args.port, open_browser=args.open)
    return launch()


if __name__ == "__main__":
    raise SystemExit(main())
