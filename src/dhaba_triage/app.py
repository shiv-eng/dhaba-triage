"""HTTP surface: POST /triage and GET /healthz."""

from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .config import Settings
from .logging_setup import configure, log_event
from .models import Ticket, TriageResult
from .service import IdempotencyConflict, TriageInProgress, TriageService

log = logging.getLogger("dhaba_triage.http")


def create_app(settings: Settings | None = None, service: TriageService | None = None) -> FastAPI:
    configure()
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.service = service or TriageService(settings)
        log_event(log, "startup", mode=settings.llm_mode)
        yield

    app = FastAPI(title="Dhaba ticket triage", version="0.1.0", lifespan=lifespan)

    @app.middleware("http")
    async def access_log(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["x-request-id"] = request_id
        log_event(log, "http.request", request_id=request_id, method=request.method, path=request.url.path,
                  status_code=response.status_code, latency_ms=round((time.perf_counter() - started) * 1000, 1))
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_ticket(_: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default 422 body echoes the offending input; return locations only.
        errors = [{"loc": list(e["loc"]), "type": e["type"]} for e in exc.errors()]
        log_event(log, "http.invalid_ticket", logging.WARNING, error_count=len(errors))
        return JSONResponse(status_code=422, content={"error": "invalid_ticket", "details": errors})

    @app.post("/triage", response_model=TriageResult)
    async def triage(ticket: Ticket, request: Request) -> TriageResult | JSONResponse:
        svc: TriageService = request.app.state.service
        try:
            return await svc.triage(ticket)
        except IdempotencyConflict:
            return JSONResponse(status_code=409, content={
                "error": "idempotency_conflict",
                "detail": "This ticket id was already triaged with different content.",
            })
        except TriageInProgress:
            return JSONResponse(status_code=409, headers={"Retry-After": "2"}, content={
                "error": "in_progress", "detail": "This ticket id is being triaged by another request.",
            })

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "llm_mode": settings.llm_mode}

    return app


app = create_app()
