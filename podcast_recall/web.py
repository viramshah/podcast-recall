"""The local web chat: a small FastAPI app that only listens on this computer (decision D19).

There is no login, so the app protects itself from other web pages open in the same browser:
- the Host header must be this computer's own address and port (blocks DNS rebinding),
- a request that carries an Origin header must come from this same address (blocks other sites),
- every /api call must carry the per-run token, which only the served page knows.
All transcript text is shown as text by the page, never as HTML, and links are built only from
validated video IDs. Nothing here is meant to be reachable from a network.
"""

from __future__ import annotations

import hmac
import logging
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass
from importlib import resources

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from podcast_recall import core, embeddings, exporter, llm, paths, retrieval, schemas, store
from podcast_recall.answering import AnswerServices
from podcast_recall.errors import ApiError, ConfigError, NotSignedIn, PodcastRecallError
from podcast_recall.golden import format_time

log = logging.getLogger(__name__)

TOKEN_HEADER = "x-recall-token"
MAX_WINDOW_S = 120.0  # the transcript endpoint serves a short window, never a whole transcript
MAX_SEARCH_LIMIT = 20
_TOKEN_MARK = "__RECALL_TOKEN__"


def _json_error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"detail": message}, status_code=status)


class LocalOnly:
    """Refuse any request that does not come from this computer's own page (a pure ASGI layer, so it
    runs before routing and covers every path)."""

    def __init__(self, app, port: int, token: str) -> None:
        self.app = app
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
        self.token = token

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        problem = None
        if headers.get("host", "") not in self.hosts:
            problem = "This address is not allowed."
        elif "origin" in headers and headers["origin"] not in self.origins:
            problem = "Requests from other sites are not allowed."
        elif scope["path"].startswith("/api/") and not hmac.compare_digest(
            headers.get(TOKEN_HEADER, ""), self.token
        ):
            problem = "A valid token is required. Reload the page."
        if problem:
            await _json_error(403, problem)(scope, receive, send)
            return
        await self.app(scope, receive, send)


GENERIC_ERROR = (
    "Something went wrong. Try again; if it keeps happening, open Settings and use Send feedback."
)


class SourceToggle(BaseModel):
    source: str = Field(min_length=1, max_length=200)
    enabled: bool


class DeleteRequest(BaseModel):
    confirm: bool
    remove_models: bool = False


class AppFeedbackRequest(BaseModel):
    message: str = Field(default="", max_length=2000)


@dataclass
class AppContext:
    """The R1 tester-app parts: AI runtime setup, Google connect, the library build.
    `on_quit` is set by the desktop launcher."""

    runtime: object
    connect: object
    ingest: object
    ram_bytes: int | None = None
    on_quit: Callable[[], None] | None = None


def default_context(user_id: str, ram_bytes: int | None = None) -> AppContext:
    from podcast_recall import connect, ingest, runtime

    setup = runtime.RuntimeSetup()

    def runtime_ready() -> bool:
        return bool(setup.status()["ready"])

    job = ingest.IngestJob(user_id, open_db=core.open_db, runtime_ready=runtime_ready)
    flow = connect.ConnectFlow(user_id, on_connected=lambda: job.start("connected"))
    return AppContext(runtime=setup, connect=flow, ingest=job, ram_bytes=ram_bytes)


def page_html(token: str) -> str:
    html = (resources.files("podcast_recall") / "static" / "index.html").read_text(encoding="utf-8")
    return html.replace(_TOKEN_MARK, token)


def create_app(
    user_id: str = core.OWNER,
    port: int = 8000,
    services: AnswerServices | None = None,
    token: str | None = None,
    video_ids=None,
    context: AppContext | None = None,
) -> LocalOnly:
    token = token or secrets.token_urlsafe(24)
    context = context or default_context(user_id)
    services = services or AnswerServices()
    model_lock = threading.Lock()  # one model call at a time
    app = FastAPI(title="Podcast Recall", docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(NotSignedIn)
    async def _not_signed_in(request: Request, exc: NotSignedIn):
        return _json_error(401, str(exc))

    @app.exception_handler(llm.ModelUnavailable)
    async def _model_unavailable(request: Request, exc: llm.ModelUnavailable):
        return _json_error(503, str(exc))

    @app.exception_handler(embeddings.EmbeddingUnavailable)
    async def _embedding_unavailable(request: Request, exc: embeddings.EmbeddingUnavailable):
        return _json_error(503, str(exc))

    @app.exception_handler(ConfigError)
    async def _config_error(request: Request, exc: ConfigError):
        return _json_error(400, str(exc))

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError):
        return _json_error(502, str(exc))

    @app.exception_handler(PodcastRecallError)
    async def _other_known(request: Request, exc: PodcastRecallError):
        return _json_error(400, str(exc))

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception):
        log.error("unexpected error in the web app: %s", type(exc).__name__)  # the type only, no text
        return _json_error(500, GENERIC_ERROR)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return page_html(token)

    @app.get("/api/health", response_model=schemas.HealthResponse)
    def health():
        conn = core.open_db()
        try:
            indexed = conn.execute("SELECT COUNT(*) FROM index_state").fetchone()[0]
        finally:
            conn.close()
        return schemas.HealthResponse(ok=True, model=paths.answer_model(), indexed_episodes=indexed)

    @app.post("/api/ask", response_model=schemas.AskResponse)
    def ask(body: schemas.AskRequest):
        with model_lock:
            result = core.ask(
                body.question, user_id, show=body.show, since=body.since, until=body.until,
                video_ids=video_ids, services=services,
            )
        return schemas.ask_response(result)

    @app.get("/api/search", response_model=schemas.SearchResponse)
    def search(
        q: str = Query(min_length=1, max_length=schemas.MAX_QUESTION),
        show: str | None = Query(default=None, max_length=200),
        since: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
        until: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
        limit: int = Query(default=8, ge=1, le=MAX_SEARCH_LIMIT),
    ):
        result = core.search_episodes(
            q, user_id, show=show, since=since, until=until, limit=limit, video_ids=video_ids,
            services=services.index,
        )
        return schemas.SearchResponse(
            hits=[schemas.hit_model(h) for h in result.hits], warnings=result.warnings
        )

    @app.get("/api/transcript/{episode_id}", response_model=schemas.TranscriptWindowResponse)
    def transcript_window(
        episode_id: int,
        at: float = Query(ge=0),
        window: float = Query(default=30.0, gt=0, le=MAX_WINDOW_S),
    ):
        conn = core.open_db()
        try:
            if episode_id not in set(retrieval.library_episode_ids(conn, user_id, video_ids)):
                return _json_error(404, "That episode is not in your library.")
        finally:
            conn.close()
        shown = core.show_transcript(episode_id, at, window)
        return schemas.TranscriptWindowResponse(
            episode_id=episode_id, at_s=at, window_s=window,
            segments=[
                schemas.SegmentModel(start_s=start, time=format_time(start), text=text)
                for start, _end, text in shown.text_before_and_after
            ],
        )

    @app.post("/api/feedback", response_model=schemas.IdResponse)
    def feedback(body: schemas.FeedbackRequest):
        return schemas.IdResponse(id=core.record_feedback(body.request_id, body.thumbs, body.note, user_id))

    @app.post("/api/findings", response_model=schemas.IdResponse)
    def findings(body: schemas.FindingRequest):
        return schemas.IdResponse(id=core.save_finding(body.request_id, body.note, user_id))

    @app.get("/api/findings", response_model=schemas.FindingsResponse)
    def list_findings():
        return schemas.FindingsResponse(findings=[
            schemas.FindingModel(finding_id=r["finding_id"], question=r["question"], note=r["note"], saved_at=r["saved_at"])
            for r in core.list_findings(user_id)
        ])

    @app.get("/api/findings/export")
    def export_findings(
        format: str = Query(default="md", pattern=r"^(md|html)$"),
        since: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
        show: str | None = Query(default=None, max_length=200),
    ):
        text = exporter.render(core.finding_items(user_id, since=since, show=show), format)
        kind = "text/markdown" if format == "md" else "text/html"
        name = exporter.file_name(format, since, show)
        return Response(
            text, media_type=f"{kind}; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{name}"', "X-Content-Type-Options": "nosniff"},
        )

    @app.put("/api/findings/{finding_id}", response_model=schemas.IdResponse)
    def change_finding_note(finding_id: int, body: schemas.FindingNoteRequest):
        core.update_finding_note(finding_id, body.note, user_id)
        return schemas.IdResponse(id=finding_id)

    @app.delete("/api/findings/{finding_id}", response_model=schemas.IdResponse)
    def remove_finding(finding_id: int):
        core.delete_finding(finding_id, user_id)
        return schemas.IdResponse(id=finding_id)

    # ------------------------------------------------------------------ R1 tester app

    def google_state() -> dict:
        conn = core.open_db()
        try:
            user = store.get_user(conn, user_id)
        finally:
            conn.close()
        return {"connected": user is not None,
                "channel": user["youtube_channel_title"] if user is not None else "",
                "flow": context.connect.state()}

    def app_state() -> dict:
        from podcast_recall import appconfig, syscheck

        checks = syscheck.run_checks(ram_bytes=context.ram_bytes, answer_model=paths.answer_model())
        return {
            "version": appconfig.app_version(),
            "in_app": appconfig.in_app(),
            "model": paths.answer_model(),
            "ram": appconfig.ram_label(context.ram_bytes),
            "checks": checks,
            "check_summary": syscheck.summary(checks),
            "setup": context.runtime.status(),
            "google": google_state(),
            "library": context.ingest.status(),
            "can_quit": context.on_quit is not None,
        }

    @app.get("/api/app/state")
    def get_app_state():
        return app_state()

    @app.post("/api/app/setup")
    def start_setup():
        context.runtime.start()
        return context.runtime.status()

    @app.post("/api/app/connect")
    def start_connect():
        return context.connect.start()

    @app.get("/api/app/sources")
    def get_sources():
        from podcast_recall import sources

        conn = core.open_db()
        try:
            core._require_user(conn, user_id)
            return {"sources": sources.list_sources(conn, user_id)}
        finally:
            conn.close()

    @app.put("/api/app/sources")
    def put_source(body: SourceToggle):
        from podcast_recall import sources

        conn = core.open_db()
        try:
            core._require_user(conn, user_id)
            sources.set_source_enabled(conn, user_id, body.source, body.enabled, store.utc_now())
            return {"sources": sources.list_sources(conn, user_id)}
        finally:
            conn.close()

    @app.post("/api/app/library/sync")
    def start_sync():
        started = context.ingest.start("re-sync")
        return {"started": started, "library": context.ingest.status()}

    @app.get("/api/app/examples")
    def examples():
        from podcast_recall import appdata

        conn = core.open_db()
        try:
            return {"examples": appdata.example_questions(conn, user_id)}
        finally:
            conn.close()

    @app.post("/api/app/delete")
    def delete_data(body: DeleteRequest):
        from podcast_recall import appdata

        if not body.confirm:
            return _json_error(400, "Please confirm that you want to delete your data.")

        def stop_work() -> None:
            context.ingest.stop()
            if body.remove_models:
                context.runtime.stop()

        result = appdata.delete_my_data(user_id, remove_models=body.remove_models, stop_work=stop_work)
        context.connect.reset()
        return {"warnings": result["warnings"], "models_removed": result["models_removed"]}

    @app.post("/api/app/feedback")
    def send_feedback(body: AppFeedbackRequest):
        from podcast_recall import appdata

        text = appdata.feedback_report(body.message, app_state())
        appdata.save_feedback(text, store.utc_now())
        return {"mailto": appdata.mailto_link(text), "text": text}

    @app.post("/api/app/quit")
    def quit_app():
        if context.on_quit is None:
            return _json_error(400, "Quit is only available in the app.")
        threading.Timer(0.5, context.on_quit).start()
        return {"ok": True}

    return LocalOnly(app, port, token)

