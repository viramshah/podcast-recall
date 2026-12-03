"""R1: "Continue with Google" from the web page.

The page cannot run Google's Desktop-app flow itself, so the server runs it in a background
thread: Google's consent page opens in a new browser tab, Google redirects back to a one-time
local port, and the token goes straight to the Keychain (`core.sign_in`, unchanged: read-only
scope only, refused if Google grants anything else). The page polls `state()`.

Nothing here logs or returns a token.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from podcast_recall import auth, core
from podcast_recall.errors import ApiError, DifferentAccount, PodcastRecallError

log = logging.getLogger(__name__)

FLOW_TIMEOUT_S = 300
DIFFERENT_ACCOUNT_MESSAGE = (
    "This is a different YouTube account from the one this app is set up with. To switch "
    "accounts, open Settings and use Delete my data first, then connect again."
)
NO_CHANNEL_MESSAGE = (
    "This Google account has no YouTube channel, so there are no likes, playlists or "
    "subscriptions to read. Connect with the Google account you use on YouTube."
)


def friendly(exc: PodcastRecallError) -> str:
    if isinstance(exc, DifferentAccount):
        return DIFFERENT_ACCOUNT_MESSAGE
    if isinstance(exc, ApiError) and "No YouTube channel" in str(exc):
        return NO_CHANNEL_MESSAGE
    return str(exc)


class ConnectFlow:
    """One Google sign-in at a time. state: idle, waiting, connected or error."""

    def __init__(
        self,
        user_id: str = core.OWNER,
        *,
        sign_in: Callable[[], object] | None = None,
        on_connected: Callable[[], None] | None = None,
    ) -> None:
        self.user_id = user_id
        self._sign_in = sign_in or self._real_sign_in
        self._on_connected = on_connected
        self._lock = threading.Lock()
        self._state = {"state": "idle", "message": "", "channel": ""}
        self._thread: threading.Thread | None = None

    def _real_sign_in(self):
        return core.sign_in(
            self.user_id, run_flow=lambda: auth.run_installed_flow(timeout_s=FLOW_TIMEOUT_S)
        )

    def start(self) -> dict:
        with self._lock:
            if self._state["state"] == "waiting":
                return dict(self._state)
            self._state = {"state": "waiting", "message": "", "channel": ""}
            self._thread = threading.Thread(target=self._run, daemon=True, name="google-connect")
            self._thread.start()
            return dict(self._state)

    def state(self) -> dict:
        with self._lock:
            return dict(self._state)

    def reset(self) -> None:
        """Forget a finished sign-in (after Delete my data)."""
        with self._lock:
            if self._state["state"] != "waiting":
                self._state = {"state": "idle", "message": "", "channel": ""}

    def wait(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _run(self) -> None:
        try:
            result = self._sign_in()
        except PodcastRecallError as exc:
            self._finish("error", friendly(exc))
            return
        except Exception as exc:  # noqa: BLE001 - any sign-in failure becomes a friendly message
            log.error("Google connect failed: %s", type(exc).__name__)
            self._finish("error", auth.describe_flow_error(exc))
            return
        self._finish("connected", "", getattr(result, "channel_title", ""))
        if self._on_connected:
            try:
                self._on_connected()
            except Exception as exc:  # noqa: BLE001 - starting the build must not undo the sign-in
                log.error("after connect: %s", type(exc).__name__)

    def _finish(self, state: str, message: str, channel: str = "") -> None:
        with self._lock:
            self._state = {"state": state, "message": message, "channel": channel}
