from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from app.database import get_session_factory
from app.models import utcnow
from app.services.footprint_service import get_footprint_service
from app.services.image_service import ProcessedCaptureImage
from app.services.llm_service import CaptureInferenceOutcome, LLMService


@dataclass
class AiCaptureJob:
    job_id: str
    user_id: int
    status: Literal["running", "completed", "cancelled", "failed"] = "running"
    stage: Literal["preparing", "calling_llm", "matching_footprints", "completed", "cancelled", "failed"] = "preparing"
    progress_pct: int = 15
    prompt_text: str = ""
    storage_location_id: int | None = None
    target_language: Literal["en", "de"] = "en"
    staged_image_url: str | None = None
    image_meta: ProcessedCaptureImage | None = None
    outcome: CaptureInferenceOutcome | None = None
    fp_resolved: dict[str, Any] | None = None
    fp_map: dict[int, dict[str, Any] | None] = field(default_factory=dict)
    error_message: str | None = None
    started_monotonic: float = field(default_factory=time.monotonic)
    finished_monotonic: float | None = None
    created_at_iso: str = field(default_factory=lambda: utcnow().isoformat())
    consumed: bool = False
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    @property
    def elapsed_ms(self) -> int:
        end_t = self.finished_monotonic if self.finished_monotonic is not None else time.monotonic()
        return max(1, int((end_t - self.started_monotonic) * 1000))

    @property
    def elapsed_seconds(self) -> float:
        return round(self.elapsed_ms / 1000.0, 1)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "stage": self.stage,
            "progress_pct": self.progress_pct,
            "elapsed_ms": self.elapsed_ms,
            "elapsed_seconds": self.elapsed_seconds,
            "prompt_text": self.prompt_text,
            "storage_location_id": self.storage_location_id,
            "staged_image_url": self.staged_image_url,
            "error_message": self.error_message,
            "consumed": self.consumed,
            "result": self.outcome.result.model_dump() if self.outcome else None,
            "items": [it.model_dump() for it in self.outcome.items] if self.outcome else [],
            "detections": [d.model_dump() for d in self.outcome.detections] if self.outcome else [],
            "provider_used": self.outcome.provider_used if self.outcome else None,
            "prompt_tokens": self.outcome.prompt_tokens if self.outcome else 0,
            "completion_tokens": self.outcome.completion_tokens if self.outcome else 0,
            "total_tokens": self.outcome.total_tokens if self.outcome else 0,
        }


class AiJobService:
    """In-process cancellable asyncio background job manager for Multimodal AI Capture."""

    _jobs: dict[str, AiCaptureJob] = {}
    _latest_by_user: dict[int, str] = {}
    _max_retained_jobs: int = 100

    @classmethod
    def get_job(cls, job_id: str) -> AiCaptureJob | None:
        return cls._jobs.get(job_id)

    @classmethod
    def get_running_job_for_user(cls, user_id: int) -> AiCaptureJob | None:
        jid = cls._latest_by_user.get(user_id)
        if jid:
            job = cls._jobs.get(jid)
            if job and job.status == "running":
                return job
        for job in reversed(list(cls._jobs.values())):
            if job.user_id == user_id and job.status == "running":
                return job
        return None

    @classmethod
    def get_active_or_unconsumed_job_for_user(cls, user_id: int) -> AiCaptureJob | None:
        running = cls.get_running_job_for_user(user_id)
        if running is not None:
            return running
        jid = cls._latest_by_user.get(user_id)
        if not jid:
            return None
        job = cls._jobs.get(jid)
        if job and not job.consumed and job.status in ("completed", "failed"):
            return job
        return None

    @classmethod
    def mark_consumed_for_user(cls, user_id: int, job_id: str | None = None) -> None:
        if job_id and job_id in cls._jobs:
            cls._jobs[job_id].consumed = True
        latest_id = cls._latest_by_user.get(user_id)
        if latest_id and latest_id in cls._jobs:
            if cls._jobs[latest_id].status != "running":
                cls._jobs[latest_id].consumed = True

    @classmethod
    def start_job(
        cls,
        *,
        user_id: int,
        prompt_text: str = "",
        storage_location_id: int | None = None,
        target_language: Literal["en", "de"] = "en",
        staged_image_url: str | None = None,
        image_meta: ProcessedCaptureImage | None = None,
        image_bytes: bytes | None = None,
    ) -> AiCaptureJob:
        existing_running = cls.get_running_job_for_user(user_id)
        if existing_running is not None:
            return existing_running

        # Prune oldest terminal jobs to bound memory
        if len(cls._jobs) >= cls._max_retained_jobs:
            terminal_keys = [k for k, v in cls._jobs.items() if v.status != "running"]
            for old_key in terminal_keys[:25]:
                cls._jobs.pop(old_key, None)

        job_id = uuid.uuid4().hex[:12]
        job = AiCaptureJob(
            job_id=job_id,
            user_id=user_id,
            status="running",
            stage="calling_llm",
            progress_pct=35,
            prompt_text=prompt_text,
            storage_location_id=storage_location_id,
            target_language=target_language,
            staged_image_url=staged_image_url,
            image_meta=image_meta,
        )
        cls._jobs[job_id] = job
        cls._latest_by_user[user_id] = job_id
        job.task = asyncio.create_task(
            cls._run_background(job, image_bytes=image_bytes),
            name=f"beaker-ai-capture-{job_id}",
        )
        return job

    @classmethod
    async def _run_background(cls, job: AiCaptureJob, *, image_bytes: bytes | None = None) -> None:
        try:
            job.stage = "calling_llm"
            job.progress_pct = 45
            session_factory = get_session_factory()
            async with session_factory() as bg_session:
                outcome = await LLMService.capture_multimodal(
                    session=bg_session,
                    prompt_text=job.prompt_text,
                    image_bytes=image_bytes,
                    mime_type="image/jpeg",
                    target_language=job.target_language,
                    job_id=job.job_id,
                    record_usage=True,
                )

            job.stage = "matching_footprints"
            job.progress_pct = 88
            fp_srv = get_footprint_service()
            fp_resolved = fp_srv.resolve_one(
                outcome.result.attributes.get("footprint")
                or outcome.result.attributes.get("package")
            )
            fp_map: dict[int, dict[str, Any] | None] = {}
            for idx, ditem in enumerate(outcome.items):
                fp_map[idx] = fp_srv.resolve_one(
                    ditem.attributes.get("footprint") or ditem.attributes.get("package")
                )

            job.outcome = outcome
            job.fp_resolved = fp_resolved
            job.fp_map = fp_map
            job.progress_pct = 100
            job.stage = "completed"
            job.status = "completed"
            job.finished_monotonic = time.monotonic()
        except asyncio.CancelledError:
            job.status = "cancelled"
            job.stage = "cancelled"
            job.finished_monotonic = time.monotonic()
            job.consumed = True
            raise
        except Exception as exc:
            job.status = "failed"
            job.stage = "failed"
            job.error_message = str(exc)
            job.finished_monotonic = time.monotonic()

    @classmethod
    async def cancel_job(cls, job_id: str, user_id: int | None = None) -> AiCaptureJob | None:
        job = cls._jobs.get(job_id)
        if job is None:
            return None
        if user_id is not None and job.user_id != user_id and user_id != 1:
            return None
        if job.status == "running" and job.task is not None and not job.task.done():
            job.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await job.task
        if job.status == "running":
            job.status = "cancelled"
            job.stage = "cancelled"
            job.finished_monotonic = time.monotonic()
        job.consumed = True
        return job

    @classmethod
    async def clear_all_jobs(cls) -> None:
        for job in list(cls._jobs.values()):
            if job.task is not None and not job.task.done():
                job.task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await job.task
        cls._jobs.clear()
        cls._latest_by_user.clear()
