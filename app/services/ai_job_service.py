from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session_factory
from app.models import SystemSetting, utcnow
from app.schemas.llm import DetectedBox, LLMCaptureResult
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
    plugin_type: str = "electronics"
    storage_location_id: int | None = None
    target_language: Literal["en", "de"] = "en"
    staged_image_url: str | None = None
    image_meta: ProcessedCaptureImage | None = None
    outcome: CaptureInferenceOutcome | None = None
    fp_resolved: dict[str, Any] | None = None
    fp_map: dict[int, dict[str, Any] | None] = field(default_factory=dict)
    inspector_state: dict[str, Any] | None = None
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

    @property
    def review_part_count(self) -> int:
        if isinstance(self.inspector_state, dict):
            saved_items = self.inspector_state.get("items")
            if isinstance(saved_items, list) and len(saved_items) > 0:
                return len(saved_items)
        if self.outcome is not None:
            return max(1, len(self.outcome.items))
        return 0

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "stage": self.stage,
            "progress_pct": self.progress_pct,
            "elapsed_ms": self.elapsed_ms,
            "elapsed_seconds": self.elapsed_seconds,
            "prompt_text": self.prompt_text,
            "plugin_type": self.plugin_type,
            "storage_location_id": self.storage_location_id,
            "staged_image_url": self.staged_image_url,
            "error_message": self.error_message,
            "consumed": self.consumed,
            "inspector_state": self.inspector_state,
            "result": self.outcome.result.model_dump() if self.outcome else None,
            "items": [it.model_dump() for it in self.outcome.items] if self.outcome else [],
            "detections": [d.model_dump() for d in self.outcome.detections] if self.outcome else [],
            "provider_used": self.outcome.provider_used if self.outcome else None,
            "prompt_tokens": self.outcome.prompt_tokens if self.outcome else 0,
            "completion_tokens": self.outcome.completion_tokens if self.outcome else 0,
            "total_tokens": self.outcome.total_tokens if self.outcome else 0,
        }

    def to_persisted_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "user_id": self.user_id,
            "status": self.status,
            "stage": self.stage,
            "progress_pct": self.progress_pct,
            "prompt_text": self.prompt_text,
            "plugin_type": self.plugin_type,
            "storage_location_id": self.storage_location_id,
            "target_language": self.target_language,
            "staged_image_url": self.staged_image_url,
            "image_meta": (
                {
                    "width": self.image_meta.width,
                    "height": self.image_meta.height,
                    "size_kb": self.image_meta.size_kb,
                    "mime_type": self.image_meta.mime_type,
                }
                if self.image_meta is not None
                else None
            ),
            "outcome": (
                {
                    "result": self.outcome.result.model_dump(),
                    "provider_used": self.outcome.provider_used,
                    "items": [it.model_dump() for it in self.outcome.items],
                    "detections": [d.model_dump() for d in self.outcome.detections],
                    "latency_ms": self.outcome.latency_ms,
                    "prompt_tokens": self.outcome.prompt_tokens,
                    "completion_tokens": self.outcome.completion_tokens,
                    "total_tokens": self.outcome.total_tokens,
                    "job_id": self.outcome.job_id,
                    "used_fallback": self.outcome.used_fallback,
                    "warning": self.outcome.warning,
                    "warning_en": self.outcome.warning_en,
                }
                if self.outcome is not None
                else None
            ),
            "fp_resolved": self.fp_resolved,
            "fp_map": {str(k): v for k, v in self.fp_map.items()},
            "inspector_state": self.inspector_state,
            "error_message": self.error_message,
            "created_at_iso": self.created_at_iso,
            "consumed": self.consumed,
        }

    @classmethod
    def from_persisted_dict(cls, data: dict[str, Any]) -> AiCaptureJob | None:
        try:
            job_id = str(data.get("job_id") or "").strip()
            if not job_id:
                return None
            raw_outcome = data.get("outcome")
            outcome: CaptureInferenceOutcome | None = None
            if isinstance(raw_outcome, dict) and isinstance(raw_outcome.get("result"), dict):
                res_obj = LLMCaptureResult.model_validate(raw_outcome["result"])
                raw_items = raw_outcome.get("items") or []
                items_list = [
                    LLMCaptureResult.model_validate(it)
                    for it in raw_items
                    if isinstance(it, dict)
                ] or [res_obj]
                raw_dets = raw_outcome.get("detections") or []
                dets_list = [
                    DetectedBox.model_validate(d)
                    for d in raw_dets
                    if isinstance(d, dict)
                ]
                outcome = CaptureInferenceOutcome(
                    result=res_obj,
                    provider_used=str(raw_outcome.get("provider_used") or "local"),
                    items=items_list,
                    detections=dets_list,
                    latency_ms=int(raw_outcome.get("latency_ms") or 0),
                    prompt_tokens=int(raw_outcome.get("prompt_tokens") or 0),
                    completion_tokens=int(raw_outcome.get("completion_tokens") or 0),
                    total_tokens=int(raw_outcome.get("total_tokens") or 0),
                    job_id=raw_outcome.get("job_id"),
                    used_fallback=bool(raw_outcome.get("used_fallback")),
                    warning=raw_outcome.get("warning"),
                    warning_en=raw_outcome.get("warning_en"),
                )

            raw_meta = data.get("image_meta")
            image_meta: ProcessedCaptureImage | None = None
            if isinstance(raw_meta, dict) and raw_meta.get("width") and raw_meta.get("height"):
                image_meta = ProcessedCaptureImage(
                    jpeg_bytes=b"",
                    width=int(raw_meta["width"]),
                    height=int(raw_meta["height"]),
                    size_kb=float(raw_meta.get("size_kb") or 0.0),
                    mime_type=str(raw_meta.get("mime_type") or "image/jpeg"),
                )

            raw_fp_map = data.get("fp_map") or {}
            fp_map: dict[int, dict[str, Any] | None] = {}
            if isinstance(raw_fp_map, dict):
                for k, v in raw_fp_map.items():
                    if str(k).isdigit():
                        fp_map[int(k)] = v if isinstance(v, dict) else None

            now_m = time.monotonic()
            target_lang: Literal["en", "de"] = (
                "de" if data.get("target_language") == "de" else "en"
            )
            status_val = data.get("status")
            status_lit: Literal["running", "completed", "cancelled", "failed"] = (
                status_val if status_val in ("completed", "cancelled", "failed") else "completed"
            )
            stage_val = data.get("stage")
            stage_lit: Literal[
                "preparing", "calling_llm", "matching_footprints", "completed", "cancelled", "failed"
            ] = (
                stage_val
                if stage_val
                in ("preparing", "calling_llm", "matching_footprints", "completed", "cancelled", "failed")
                else "completed"
            )
            raw_state = data.get("inspector_state")
            return cls(
                job_id=job_id,
                user_id=int(data.get("user_id") or 1),
                status=status_lit,
                stage=stage_lit,
                progress_pct=int(data.get("progress_pct") or 100),
                prompt_text=str(data.get("prompt_text") or ""),
                plugin_type=str(data.get("plugin_type") or (outcome.result.plugin_type if outcome else "electronics") or "electronics"),
                storage_location_id=(
                    int(data["storage_location_id"])
                    if data.get("storage_location_id") is not None
                    else None
                ),
                target_language=target_lang,
                staged_image_url=data.get("staged_image_url"),
                image_meta=image_meta,
                outcome=outcome,
                fp_resolved=data.get("fp_resolved") if isinstance(data.get("fp_resolved"), dict) else None,
                fp_map=fp_map,
                inspector_state=raw_state if isinstance(raw_state, dict) else None,
                error_message=data.get("error_message"),
                started_monotonic=now_m,
                finished_monotonic=now_m,
                created_at_iso=str(data.get("created_at_iso") or utcnow().isoformat()),
                consumed=bool(data.get("consumed")),
            )
        except Exception:
            return None


class AiJobService:
    """In-process cancellable asyncio background job manager for Multimodal AI Capture."""

    _jobs: dict[str, AiCaptureJob] = {}
    _latest_by_user: dict[int, str] = {}
    _max_retained_jobs: int = 100

    @staticmethod
    def _session_setting_key(user_id: int) -> str:
        return f"capture.inspector_session.{user_id}"

    @classmethod
    async def _save_session_row(cls, session: AsyncSession, job: AiCaptureJob) -> None:
        key = cls._session_setting_key(job.user_id)
        payload = job.to_persisted_dict()
        existing = await session.get(SystemSetting, key)
        if existing is None:
            session.add(
                SystemSetting(
                    key=key,
                    value_json=payload,
                    is_secret=False,
                    updated_by_user_id=job.user_id,
                )
            )
        else:
            existing.value_json = payload
            existing.updated_by_user_id = job.user_id
            existing.updated_at = utcnow()
            session.add(existing)
        await session.commit()

    @classmethod
    async def clear_persisted_session_for_user(cls, session: AsyncSession, user_id: int) -> None:
        key = cls._session_setting_key(user_id)
        existing = await session.get(SystemSetting, key)
        if existing is not None:
            await session.delete(existing)
            await session.commit()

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
    async def get_or_restore_unconsumed_job_for_user(
        cls,
        session: AsyncSession,
        user_id: int,
    ) -> AiCaptureJob | None:
        mem_job = cls.get_active_or_unconsumed_job_for_user(user_id)
        if mem_job is not None:
            return mem_job
        key = cls._session_setting_key(user_id)
        row = await session.get(SystemSetting, key)
        if row is None or not isinstance(row.value_json, dict):
            return None
        restored = AiCaptureJob.from_persisted_dict(row.value_json)
        if restored is None or restored.consumed or restored.status != "completed" or restored.outcome is None:
            return None
        cls._jobs[restored.job_id] = restored
        cls._latest_by_user[user_id] = restored.job_id
        return restored

    @classmethod
    async def get_or_restore_job(
        cls,
        session: AsyncSession,
        job_id: str,
        user_id: int,
    ) -> AiCaptureJob | None:
        mem_job = cls.get_job(job_id)
        if mem_job is not None:
            return mem_job
        restored = await cls.get_or_restore_unconsumed_job_for_user(session, user_id)
        if restored is not None and restored.job_id == job_id:
            return restored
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
    async def consume_for_user(
        cls,
        session: AsyncSession,
        user_id: int,
        job_id: str | None = None,
    ) -> None:
        cls.mark_consumed_for_user(user_id, job_id=job_id)
        await cls.clear_persisted_session_for_user(session, user_id)

    @classmethod
    async def register_completed_job(
        cls,
        session: AsyncSession,
        *,
        user_id: int,
        prompt_text: str = "",
        plugin_type: str = "electronics",
        storage_location_id: int | None = None,
        target_language: Literal["en", "de"] = "en",
        staged_image_url: str | None = None,
        image_meta: ProcessedCaptureImage | None = None,
        outcome: CaptureInferenceOutcome,
        fp_resolved: dict[str, Any] | None = None,
        fp_map: dict[int, dict[str, Any] | None] | None = None,
    ) -> AiCaptureJob:
        cls.mark_consumed_for_user(user_id)
        now_m = time.monotonic()
        job_id = outcome.job_id or uuid.uuid4().hex[:12]
        eff_plugin = (outcome.result.plugin_type if outcome and outcome.result else plugin_type) or "electronics"
        job = AiCaptureJob(
            job_id=job_id,
            user_id=user_id,
            status="completed",
            stage="completed",
            progress_pct=100,
            prompt_text=prompt_text,
            plugin_type=eff_plugin,
            storage_location_id=storage_location_id,
            target_language=target_language,
            staged_image_url=staged_image_url,
            image_meta=image_meta,
            outcome=outcome,
            fp_resolved=fp_resolved,
            fp_map=dict(fp_map or {}),
            started_monotonic=now_m,
            finished_monotonic=now_m,
        )
        cls._jobs[job_id] = job
        cls._latest_by_user[user_id] = job_id
        with contextlib.suppress(Exception):
            await cls._save_session_row(session, job)
        return job

    @classmethod
    async def save_inspector_state(
        cls,
        session: AsyncSession,
        *,
        user_id: int,
        job_id: str,
        state: dict[str, Any],
    ) -> AiCaptureJob | None:
        job = await cls.get_or_restore_job(session, job_id, user_id)
        if job is None:
            return None
        if job.user_id != user_id and user_id != 1:
            return None
        if job.consumed or job.status != "completed":
            return None
        clean_state = dict(state)
        clean_state["jobId"] = job.job_id
        if not isinstance(clean_state.get("updatedAt"), (int, float)):
            clean_state["updatedAt"] = int(time.time() * 1000)
        job.inspector_state = clean_state
        await cls._save_session_row(session, job)
        return job

    @classmethod
    def start_job(
        cls,
        *,
        user_id: int,
        prompt_text: str = "",
        plugin_type: str = "electronics",
        storage_location_id: int | None = None,
        target_language: Literal["en", "de"] = "en",
        staged_image_url: str | None = None,
        image_meta: ProcessedCaptureImage | None = None,
        image_bytes: bytes | None = None,
        provider_override: str | None = None,
        model_override: str | None = None,
    ) -> AiCaptureJob:
        existing_running = cls.get_running_job_for_user(user_id)
        if existing_running is not None:
            return existing_running

        cls.mark_consumed_for_user(user_id)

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
            plugin_type=(plugin_type or "electronics").strip().lower() or "electronics",
            storage_location_id=storage_location_id,
            target_language=target_language,
            staged_image_url=staged_image_url,
            image_meta=image_meta,
        )
        cls._jobs[job_id] = job
        cls._latest_by_user[user_id] = job_id
        job.task = asyncio.create_task(
            cls._run_background(
                job,
                image_bytes=image_bytes,
                provider_override=provider_override,
                model_override=model_override,
            ),
            name=f"beaker-ai-capture-{job_id}",
        )
        return job

    @classmethod
    async def _run_background(
        cls,
        job: AiCaptureJob,
        *,
        image_bytes: bytes | None = None,
        provider_override: str | None = None,
        model_override: str | None = None,
    ) -> None:
        try:
            job.stage = "calling_llm"
            job.progress_pct = 45
            session_factory = get_session_factory()
            override_kwargs: dict[str, Any] = {}
            if provider_override:
                override_kwargs["provider_override"] = provider_override
            if model_override:
                override_kwargs["model_override"] = model_override
            if job.plugin_type and job.plugin_type != "electronics":
                override_kwargs["plugin_type"] = job.plugin_type
            async with session_factory() as bg_session:
                outcome = await LLMService.capture_multimodal(
                    session=bg_session,
                    prompt_text=job.prompt_text,
                    image_bytes=image_bytes,
                    mime_type="image/jpeg",
                    target_language=job.target_language,
                    job_id=job.job_id,
                    record_usage=True,
                    **override_kwargs,
                )

            job.stage = "matching_footprints"
            job.progress_pct = 88
            if outcome.result and outcome.result.plugin_type:
                job.plugin_type = outcome.result.plugin_type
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
            with contextlib.suppress(Exception):
                async with session_factory() as persist_session:
                    await cls._save_session_row(persist_session, job)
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
