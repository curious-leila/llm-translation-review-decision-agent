"""Process-local usage cap for the engineering-only live server.

This module intentionally carries no provider, database, or environment side
effects.  Keeping the pure usage-cap logic here lets it be imported and tested
without API credentials or a live configuration.
"""

from __future__ import annotations

from threading import Lock
from typing import TYPE_CHECKING

from fastapi import HTTPException

if TYPE_CHECKING:
    from review_triage.schemas import ReviewCaseInput, WorkflowState
    from review_triage.service import ReviewTriageService


class SingleUseLiveProcessor:
    """Server-side usage cap for live-case executions per process.

    ``max_uses=None`` disables the cap; the public demo deployment relies on
    the per-IP rate limiter instead of a process-wide one-shot guard.
    """

    def __init__(
        self, service: ReviewTriageService, max_uses: int | None = 1
    ) -> None:
        self.service = service
        self._lock = Lock()
        self._uses = 0
        self._max_uses = max_uses

    def process_case(
        self,
        *,
        eval_run_id: str,
        raw_input: ReviewCaseInput,
        run_mode: str = "DEVELOPMENT",
    ) -> WorkflowState:
        with self._lock:
            if self._max_uses is not None and self._uses >= self._max_uses:
                raise HTTPException(
                    status_code=409,
                    detail="This live server has reached its case cap.",
                )
            self._uses += 1
        return self.service.process_case(
            eval_run_id=eval_run_id,
            raw_input=raw_input,
            run_mode=run_mode,
        )
