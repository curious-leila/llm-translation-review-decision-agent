"""FastAPI application factory for the standalone Review Triage demo."""

from __future__ import annotations

import mimetypes
from collections.abc import Callable
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from review_triage.demo.contracts import ReviewResultDTO, to_review_result
from review_triage.demo.rate_limit import RateLimiter
from review_triage.schemas import ReviewCaseInput, WorkflowState


STATIC_DIRECTORY = Path(__file__).with_name("static")
mimetypes.add_type("image/webp", ".webp")
MAX_FIELD_LENGTH = 2000
GITHUB_PAGES_ORIGIN = "https://curious-leila.github.io"


class ReviewProcessor(Protocol):
    def process_case(
        self,
        *,
        eval_run_id: str,
        raw_input: ReviewCaseInput,
        run_mode: str = "DEVELOPMENT",
    ) -> WorkflowState: ...


def create_app(
    *,
    service_provider: Callable[[], ReviewProcessor],
    eval_run_id_factory: Callable[[], str] | None = None,
    shutdown_callback: Callable[[], None] | None = None,
    rate_limiter: RateLimiter | None = None,
    runtime_mode: str = "demo",
) -> FastAPI:
    """Create the review API with compatibility static serving."""

    app = FastAPI(
        title="Review Decision Agent API",
        version="0.2.0",
        description=(
            "A fail-closed translation review triage API with controlled "
            "evidence retrieval and human-review routing."
        ),
    )
    limiter = rate_limiter or RateLimiter()

    @app.middleware("http")
    async def add_security_and_trace_headers(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or str(uuid4())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; "
            "style-src 'self' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; "
            "connect-src 'self' https://llm-translation-review-decision-agent.onrender.com; "
            "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.middleware("http")
    async def enforce_demo_rate_limit(request: Request, call_next):
        if request.method == "POST" and request.url.path == "/api/review":
            if not limiter.allow(limiter.client_key(request)):
                return JSONResponse(
                    status_code=429,
                    content={
                        "error": {
                            "code": "RATE_LIMITED",
                            "message": "提交过于频繁，请稍后重试",
                        }
                    },
                )
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[GITHUB_PAGES_ORIGIN],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Request-ID"],
        expose_headers=["X-Request-ID"],
    )

    @app.get("/api/health", tags=["system"])
    async def health() -> dict[str, object]:
        """Return non-sensitive readiness and capability metadata."""

        return {
            "status": "ok",
            "service": "review-decision-agent",
            "version": app.version,
            "runtime_mode": runtime_mode,
            "capabilities": {
                "controlled_evidence": True,
                "fail_closed_routing": True,
                "human_review": True,
                "human_validated_case_memory": True,
                "trajectory_contract": "review-agent-trajectory/v1",
            },
        }

    @app.exception_handler(RequestValidationError)
    async def validation_error(
        _request: Request, error: RequestValidationError
    ) -> JSONResponse:
        details = [
            {
                "location": [str(part) for part in item["loc"]],
                "type": item["type"],
                "message": item["msg"],
            }
            for item in error.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "INVALID_REQUEST",
                    "message": "请求字段无效",
                    "details": details,
                }
            },
        )

    create_eval_run_id = eval_run_id_factory or (lambda: str(uuid4()))

    @app.post("/api/review", response_model=ReviewResultDTO)
    async def review(request: ReviewCaseInput) -> ReviewResultDTO:
        if (
            len(request.source_text) > MAX_FIELD_LENGTH
            or len(request.translation) > MAX_FIELD_LENGTH
        ):
            return JSONResponse(
                status_code=422,
                content={
                    "error": {
                        "code": "TEXT_TOO_LONG",
                        "message": "原文与译文长度需在 2000 字符以内",
                    }
                },
            )
        service = service_provider()
        state = service.process_case(
            eval_run_id=create_eval_run_id(),
            raw_input=request,
            run_mode="DEVELOPMENT",
        )
        return to_review_result(state)

    if shutdown_callback is not None:
        app.router.on_shutdown.append(shutdown_callback)

    app.mount("/assets", StaticFiles(directory=STATIC_DIRECTORY), name="assets")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIRECTORY / "index.html")

    # Keep the source static directory directly publishable by GitHub Pages while
    # preserving the legacy /assets URLs on the Render-hosted app.
    app.mount("/", StaticFiles(directory=STATIC_DIRECTORY, html=True), name="static")

    return app
