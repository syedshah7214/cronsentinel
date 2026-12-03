"""CronSentinel HTTP API + dashboard.  Run: uvicorn cronsentinel.api:app --port 8402"""

from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from .analyzer import analyze
from .cron import CronError

HERE = Path(__file__).resolve().parent
SAMPLES = HERE / "samples"
MAX_BODY = 1_200_000

app = FastAPI(
    title="CronSentinel",
    version=__version__,
    description="Cron collision, overlap and DST analysis with a re-timing plan.",
)


@app.middleware("http")
async def guard(request: Request, call_next):
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY:
        return JSONResponse({"detail": "request is too large (max 1 MB)"}, status_code=413)
    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path == "/":
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' data:"
        )
    return response


class CheckRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1_000_000)
    start: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


def _start(s: str | None) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=UTC) if s else datetime(2026, 12, 7, tzinfo=UTC)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": __version__}


@app.get("/api/samples")
def samples() -> list[dict]:
    return [{"name": p.name, "text": p.read_text(encoding="utf-8")} for p in sorted(SAMPLES.iterdir()) if p.is_file()]


@app.post("/api/check")
def check(body: CheckRequest) -> dict:
    try:
        return analyze(body.text, _start(body.start))
    except (CronError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(HERE / "static" / "index.html")
