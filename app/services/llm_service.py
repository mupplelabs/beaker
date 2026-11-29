from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.schemas.llm import ElectronicsAttributes, LLMCaptureResult
from app.services.footprint_service import get_footprint_service
from app.services.inventory_service import InventoryService
from app.services.settings_service import SECRET_MASK, EffectiveLLMConfig, SettingsService

DEFAULT_VISION_PROMPT = (
    "Identify the electronic component shown in this image, transcribe any printed part markings "
    "into ocr_text, determine its package/footprint and electrical ratings, and return the JSON record."
)

FALLBACK_MODELS_BY_PROVIDER: dict[str, list[str]] = {
    "openai_compatible": [
        "qwen2.5-vl-7b-instruct",
        "qwen2.5-14b-instruct",
        "llama3.2-vision:11b",
        "gemma3:12b",
        "smolvlm2-2.2b-instruct",
        "gpt-4o-mini",
        "gpt-4o",
    ],
    "gemini": [
        "gemini-2.5-flash",
        "gemini-2.5-pro",
        "gemini-2.5-flash-lite",
        "gemini-2.0-flash",
    ],
    "anthropic": [
        "claude-sonnet-4-20250514",
        "claude-3-7-sonnet-latest",
        "claude-3-5-sonnet-latest",
        "claude-3-5-haiku-latest",
    ],
}


@dataclass
class CaptureInferenceOutcome:
    result: LLMCaptureResult
    provider_used: str
    used_fallback: bool = False
    warning: str | None = None


@dataclass
class LLMConnectionTestOutcome:
    ok: bool
    provider: str
    model: str
    latency_ms: int
    message: str
    sample_name: str | None = None


@dataclass
class ProviderModelsOutcome:
    provider: Literal["openai_compatible", "gemini", "anthropic"]
    models: list[str]
    selected_model: str
    source: Literal["live", "fallback"]
    message: str | None = None


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        return {}
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if fence:
        text = fence.group(1).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        pass
    idx = text.find("{")
    if idx != -1:
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[idx:])
            return obj if isinstance(obj, dict) else {}
        except json.JSONDecodeError:
            pass
    return {}


class LLMService:
    """Dual-mode Multimodal Vision-LLM & Text-LLM inference service."""

    @classmethod
    def _build_system_prompt(
        cls,
        target_language: Literal["en", "de"],
        existing_paths: list[list[str]],
    ) -> str:
        settings = get_settings()
        prompt_file = settings.repo_root / "plugins" / "electronics" / "prompt.txt"
        template = (
            prompt_file.read_text(encoding="utf-8")
            if prompt_file.exists()
            else "Extract structured electronics metadata as JSON in {language_label}."
        )
        language_label = "German (Deutsch)" if target_language == "de" else "English"
        formatted_paths = (
            "\n".join(f"- {' > '.join(p)}" for p in existing_paths)
            if existing_paths
            else "- (None yet)"
        )
        schema_example = {
            "suggested_name": "ESP32-WROOM-32D",
            "description": (
                "Wi-Fi + Bluetooth MCU-Modul, 4MB Flash"
                if target_language == "de"
                else "Wi-Fi + Bluetooth + BLE MCU module, 4MB Flash"
            ),
            "category_path": (
                ["Elektronik", "Mikrocontroller", "ESP32"]
                if target_language == "de"
                else ["Electronics", "Microcontrollers", "ESP32"]
            ),
            "is_new_category": True,
            "suggested_unit": "pcs",
            "attributes": {
                "manufacturer": "Espressif",
                "mpn": "ESP32-WROOM-32D",
                "package": "SMD-38",
                "footprint": "RF_Module:ESP32-WROOM-32",
                "voltage": "3.3V",
                "value": "",
            },
            "ocr_text": "ESP32-WROOM-32D",
            "confidence": 0.94,
        }
        return (
            template.format(
                target_language=target_language,
                language_label=language_label,
                existing_categories=formatted_paths,
            )
            + "\n\nRequired JSON output contract:\n"
            + json.dumps(schema_example, ensure_ascii=False, indent=2)
        )

    @classmethod
    async def capture_from_text(
        cls,
        session: AsyncSession,
        prompt_text: str,
        target_language: Literal["en", "de"] = "en",
    ) -> CaptureInferenceOutcome:
        return await cls.capture_multimodal(
            session=session,
            prompt_text=prompt_text,
            image_bytes=None,
            target_language=target_language,
        )

    @classmethod
    async def capture_multimodal(
        cls,
        session: AsyncSession,
        prompt_text: str = "",
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
        target_language: Literal["en", "de"] = "en",
    ) -> CaptureInferenceOutcome:
        llm_cfg = await SettingsService.get_effective_llm_config(session)
        cat_paths_map = await InventoryService.build_category_paths(session)
        existing_paths = sorted(cat_paths_map.values(), key=lambda p: " > ".join(p))
        system_prompt = cls._build_system_prompt(target_language, existing_paths)

        clean_prompt = (prompt_text or "").strip()
        effective_user_text = clean_prompt or DEFAULT_VISION_PROMPT

        provider = llm_cfg.provider
        raw_payload: dict[str, Any] | None = None
        warning_msg: str | None = None
        used_fallback = False

        try:
            raw_payload = await cls._dispatch_provider(
                llm_cfg,
                system_prompt,
                effective_user_text,
                image_bytes=image_bytes,
                mime_type=mime_type,
            )
        except Exception as exc:
            used_fallback = True
            warning_msg = str(exc)
            raw_payload = cls._heuristic_fallback(
                clean_prompt,
                target_language,
                has_image=bool(image_bytes),
            )

        validated = cls._postprocess_result(
            raw_payload or {},
            clean_prompt,
            target_language,
            existing_paths,
            has_image=bool(image_bytes),
        )
        return CaptureInferenceOutcome(
            result=validated,
            provider_used="heuristic_fallback" if used_fallback else f"{provider}:{llm_cfg.model}",
            used_fallback=used_fallback,
            warning=warning_msg,
        )

    @staticmethod
    def get_initial_model_options(
        provider: str,
        current_model: str | None = None,
    ) -> list[str]:
        prov = provider if provider in FALLBACK_MODELS_BY_PROVIDER else "openai_compatible"
        options = list(FALLBACK_MODELS_BY_PROVIDER[prov])
        clean_curr = (current_model or "").strip()
        if clean_curr and clean_curr not in options:
            options.insert(0, clean_curr)
        return options

    @classmethod
    async def list_provider_models(
        cls,
        session: AsyncSession,
        *,
        provider: Literal["openai_compatible", "gemini", "anthropic"] | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        preferred_model: str | None = None,
    ) -> ProviderModelsOutcome:
        """Fetch selectable models dynamically from the configured provider with safe fallback."""
        stored = await SettingsService.get_effective_llm_config(session)
        eff_provider: Literal["openai_compatible", "gemini", "anthropic"] = (
            provider if provider in ("openai_compatible", "gemini", "anthropic") else stored.provider
        )
        profile = await SettingsService.get_provider_profile(session, eff_provider)

        eff_base_url = (
            base_url.strip() if (base_url and base_url.strip()) else profile.base_url
        )
        if api_key is None or api_key.strip() == "" or api_key.strip() == SECRET_MASK:
            eff_api_key = profile.api_key
        else:
            eff_api_key = api_key.strip()

        source: Literal["live", "fallback"] = "live"
        message: str | None = None
        models: list[str] = []

        try:
            if eff_provider == "openai_compatible":
                models = await cls._fetch_openai_models(eff_base_url, eff_api_key)
            elif eff_provider == "gemini":
                models = await cls._fetch_gemini_models(eff_api_key)
            elif eff_provider == "anthropic":
                models = await cls._fetch_anthropic_models(eff_api_key)
        except Exception as exc:
            source = "fallback"
            message = str(exc)

        if not models:
            source = "fallback"
            models = list(FALLBACK_MODELS_BY_PROVIDER[eff_provider])

        # Deduplicate while preserving order
        seen: set[str] = set()
        deduped: list[str] = []
        for m in models:
            clean_m = m.strip()
            if clean_m and clean_m not in seen:
                seen.add(clean_m)
                deduped.append(clean_m)
        models = deduped

        explicit_pref = (preferred_model or "").strip()
        target_model = explicit_pref or profile.model

        if explicit_pref or profile.has_saved_model:
            selected_model = target_model
            if selected_model and selected_model not in models:
                models.insert(0, selected_model)
        else:
            selected_model = target_model if target_model in models else models[0]

        return ProviderModelsOutcome(
            provider=eff_provider,
            models=models,
            selected_model=selected_model,
            source=source,
            message=message,
        )

    @staticmethod
    async def _fetch_openai_models(
        base_url: str,
        api_key: str | None = None,
        timeout_seconds: float = 4.0,
    ) -> list[str]:
        eff_url = base_url.rstrip("/")
        headers: dict[str, str] = {}
        if api_key and api_key.strip() and api_key.strip() != "not-needed":
            headers["Authorization"] = f"Bearer {api_key.strip()}"

        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds, connect=2.5)) as client:
            resp = await client.get(f"{eff_url}/models", headers=headers)
            resp.raise_for_status()
            payload = resp.json()

        raw_items = payload.get("data") or payload.get("models") or []
        all_ids: list[str] = []
        for item in raw_items:
            if isinstance(item, dict):
                mid = str(item.get("id") or item.get("name") or "").strip()
                if mid:
                    all_ids.append(mid)
            elif isinstance(item, str) and item.strip():
                all_ids.append(item.strip())

        if not all_ids:
            raise RuntimeError(f"No models reported by {eff_url}/models.")

        filtered = [
            m
            for m in all_ids
            if not any(
                skip in m.lower()
                for skip in ("embedding", "embed-", "text-embedding", "whisper", "tts-", "dall-e")
            )
        ]
        return filtered or all_ids

    @staticmethod
    async def _fetch_gemini_models(
        api_key: str | None = None,
        timeout_seconds: float = 4.5,
    ) -> list[str]:
        clean_key = (api_key or "").strip()
        if not clean_key or clean_key == "not-needed":
            raise RuntimeError("Gemini API key is not configured yet.")

        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds, connect=3.0)) as client:
            resp = await client.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                params={"pageSize": 100},
                headers={"x-goog-api-key": clean_key},
            )
            resp.raise_for_status()
            payload = resp.json()

        raw_models = payload.get("models") or []
        discovered: list[str] = []
        for entry in raw_models:
            if not isinstance(entry, dict):
                continue
            methods = entry.get("supportedGenerationMethods") or []
            if methods and "generateContent" not in methods:
                continue
            name = str(entry.get("name") or "").removeprefix("models/").strip()
            low = name.lower()
            if not name or any(skip in low for skip in ("embedding", "aqa", "-tts", "imagen", "veo")):
                continue
            discovered.append(name)

        if not discovered:
            raise RuntimeError("No generative Gemini models returned by API.")

        def _gemini_rank(model_id: str) -> tuple[int, str]:
            low = model_id.lower()
            if low.startswith("gemini-2.5"):
                return (0, model_id)
            if low.startswith("gemini-2.0"):
                return (1, model_id)
            if low.startswith("gemini-"):
                return (2, model_id)
            return (3, model_id)

        discovered.sort(key=_gemini_rank)
        return discovered

    @staticmethod
    async def _fetch_anthropic_models(
        api_key: str | None = None,
        timeout_seconds: float = 4.5,
    ) -> list[str]:
        clean_key = (api_key or "").strip()
        if not clean_key or clean_key == "not-needed":
            raise RuntimeError("Anthropic API key is not configured yet.")

        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds, connect=3.0)) as client:
            resp = await client.get(
                "https://api.anthropic.com/v1/models",
                params={"limit": 100},
                headers={
                    "x-api-key": clean_key,
                    "anthropic-version": "2023-06-01",
                },
            )
            resp.raise_for_status()
            payload = resp.json()

        raw_data = payload.get("data") or []
        discovered = [
            str(entry.get("id")).strip()
            for entry in raw_data
            if isinstance(entry, dict) and entry.get("id")
        ]
        if not discovered:
            raise RuntimeError("No Anthropic models returned by API.")
        return discovered

    @classmethod
    async def test_connection(
        cls,
        session: AsyncSession,
        *,
        provider: Literal["openai_compatible", "gemini", "anthropic"] | None = None,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
    ) -> LLMConnectionTestOutcome:
        """Execute a live structured-output health check against the configured/draft LLM endpoint."""
        stored = await SettingsService.get_effective_llm_config(session)
        eff_provider: Literal["openai_compatible", "gemini", "anthropic"] = (
            provider if provider in ("openai_compatible", "gemini", "anthropic") else stored.provider
        )
        profile = await SettingsService.get_provider_profile(session, eff_provider)
        eff_base_url = base_url.strip() if base_url and base_url.strip() else profile.base_url
        eff_model = model.strip() if model and model.strip() else profile.model

        if api_key is None or api_key.strip() == "" or api_key.strip() == SECRET_MASK:
            eff_api_key = profile.api_key
        else:
            eff_api_key = api_key.strip()

        probe_cfg = EffectiveLLMConfig(
            provider=eff_provider,
            base_url=eff_base_url,
            model=eff_model,
            api_key=eff_api_key,
            has_secret_key=bool(eff_api_key and eff_api_key != "not-needed"),
            masked_api_key=SECRET_MASK if eff_api_key else "",
            timeout_seconds=10.0,
        )

        system_prompt = cls._build_system_prompt("en", [["Electronics", "Resistors"]])
        probe_input = "10k 0805 1% SMD resistor"
        t0 = time.perf_counter()
        try:
            raw_payload = await cls._dispatch_provider(probe_cfg, system_prompt, probe_input)
            validated = LLMCaptureResult.model_validate(raw_payload)
            elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
            return LLMConnectionTestOutcome(
                ok=True,
                provider=eff_provider,
                model=eff_model,
                latency_ms=elapsed_ms,
                message=f"Connected to {eff_provider} ({eff_model}) in {elapsed_ms} ms.",
                sample_name=validated.suggested_name,
            )
        except Exception as exc:
            elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
            return LLMConnectionTestOutcome(
                ok=False,
                provider=eff_provider,
                model=eff_model,
                latency_ms=elapsed_ms,
                message=str(exc),
                sample_name=None,
            )

    @classmethod
    async def _dispatch_provider(
        cls,
        cfg: EffectiveLLMConfig,
        system_prompt: str,
        user_text: str,
        *,
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
    ) -> dict[str, Any]:
        media_kwargs: dict[str, Any] = (
            {"image_bytes": image_bytes, "mime_type": mime_type}
            if image_bytes is not None
            else {}
        )
        if cfg.provider == "openai_compatible":
            return await cls._call_openai_compatible(
                system_prompt,
                user_text,
                base_url=cfg.base_url,
                model=cfg.model,
                api_key=cfg.api_key,
                timeout_seconds=cfg.timeout_seconds,
                **media_kwargs,
            )
        if cfg.provider == "gemini":
            return await cls._call_gemini(
                system_prompt,
                user_text,
                model=cfg.model,
                api_key=cfg.api_key,
                **media_kwargs,
            )
        if cfg.provider == "anthropic":
            return await cls._call_anthropic(
                system_prompt,
                user_text,
                model=cfg.model,
                api_key=cfg.api_key,
                **media_kwargs,
            )
        raise ValueError(f"Unsupported LLM_PROVIDER: {cfg.provider}")

    @classmethod
    def _postprocess_result(
        cls,
        raw: dict[str, Any],
        prompt_text: str,
        target_language: Literal["en", "de"],
        existing_paths: list[list[str]],
        *,
        has_image: bool = False,
    ) -> LLMCaptureResult:
        if not raw.get("suggested_name"):
            raw = cls._heuristic_fallback(prompt_text, target_language, has_image=has_image)

        result = LLMCaptureResult.model_validate(raw)

        attrs = ElectronicsAttributes.model_validate(result.attributes or {}).to_clean_dict()
        fp_query = attrs.get("footprint") or attrs.get("package")
        if fp_query:
            matched_fp = get_footprint_service().resolve_one(str(fp_query))
            if matched_fp and not attrs.get("footprint"):
                attrs["footprint"] = matched_fp["id"]
            elif matched_fp and ":" not in str(attrs.get("footprint", "")):
                attrs["footprint"] = matched_fp["id"]
        result.attributes = attrs

        existing_tuples = {tuple(p.lower() for p in path) for path in existing_paths}
        target_tuple = tuple(p.lower() for p in result.category_path)
        result.is_new_category = target_tuple not in existing_tuples
        return result

    @staticmethod
    async def _call_openai_compatible(
        system_prompt: str,
        user_text: str,
        *,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float | None = None,
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
    ) -> dict[str, Any]:
        settings = get_settings()
        eff_url = (base_url or settings.llm_base_url).rstrip("/")
        eff_model = model or settings.llm_model
        eff_key = api_key if api_key is not None else settings.llm_api_key
        eff_timeout = timeout_seconds or settings.llm_timeout_seconds

        headers = {"Content-Type": "application/json"}
        if eff_key and eff_key != "not-needed":
            headers["Authorization"] = f"Bearer {eff_key}"

        user_content: str | list[dict[str, Any]]
        if image_bytes:
            b64_str = base64.b64encode(image_bytes).decode("ascii")
            user_content = [
                {"type": "text", "text": user_text},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{b64_str}"},
                },
            ]
        else:
            user_content = user_text

        json_schema = LLMCaptureResult.model_json_schema()
        payload: dict[str, Any] = {
            "model": eff_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.1,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "LLMCaptureResult", "schema": json_schema},
            },
        }

        timeout = httpx.Timeout(eff_timeout, connect=3.5)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{eff_url}/chat/completions", headers=headers, json=payload)
            if resp.status_code == 400:
                payload["response_format"] = {"type": "json_object"}
                resp = await client.post(f"{eff_url}/chat/completions", headers=headers, json=payload)
            if resp.status_code == 400:
                payload.pop("response_format", None)
                resp = await client.post(f"{eff_url}/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            choices = data.get("choices") or []
            content = choices[0].get("message", {}).get("content", "") if choices else ""
            parsed = _extract_json_object(content)
            if not parsed:
                raise RuntimeError("LLM returned empty or non-JSON content.")
            return parsed

    @staticmethod
    async def _call_gemini(
        system_prompt: str,
        user_text: str,
        *,
        model: str | None = None,
        api_key: str | None = None,
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
    ) -> dict[str, Any]:
        settings = get_settings()
        eff_key = api_key if api_key is not None else settings.llm_api_key
        eff_model = model or settings.llm_model or "gemini-2.5-flash"
        if not eff_key or eff_key == "not-needed":
            raise RuntimeError("Gemini API key is not configured.")

        from google import genai
        from google.genai import types

        client = genai.Client(api_key=eff_key)
        prompt_combined = f"{system_prompt}\n\nUser input:\n{user_text}"
        contents: Any
        if image_bytes:
            contents = [
                types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                prompt_combined,
            ]
        else:
            contents = prompt_combined

        response = await client.aio.models.generate_content(
            model=eff_model,
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=LLMCaptureResult,
                temperature=0.1,
            ),
        )
        parsed = _extract_json_object(response.text or "")
        if not parsed:
            raise RuntimeError("Gemini returned empty JSON output.")
        return parsed

    @staticmethod
    async def _call_anthropic(
        system_prompt: str,
        user_text: str,
        *,
        model: str | None = None,
        api_key: str | None = None,
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
    ) -> dict[str, Any]:
        settings = get_settings()
        eff_key = api_key if api_key is not None else settings.llm_api_key
        eff_model = model or settings.llm_model or "claude-3-5-haiku-latest"
        if not eff_key or eff_key == "not-needed":
            raise RuntimeError("Anthropic API key is not configured.")

        from anthropic import AsyncAnthropic

        client = AsyncAnthropic(api_key=eff_key)
        msg_content: list[dict[str, Any]] = []
        if image_bytes:
            b64_str = base64.b64encode(image_bytes).decode("ascii")
            msg_content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": mime_type,
                        "data": b64_str,
                    },
                }
            )
        msg_content.append({"type": "text", "text": user_text})

        msg = await client.messages.create(
            model=eff_model,
            max_tokens=1024,
            temperature=0.1,
            system=system_prompt,
            messages=[{"role": "user", "content": msg_content}],
        )
        text_blocks = [b.text for b in msg.content if hasattr(b, "text")]
        parsed = _extract_json_object("\n".join(text_blocks))
        if not parsed:
            raise RuntimeError("Anthropic returned empty JSON output.")
        return parsed

    @staticmethod
    def _heuristic_fallback(
        text: str,
        target_language: Literal["en", "de"],
        *,
        has_image: bool = False,
    ) -> dict[str, Any]:
        """Offline rule-based parser used when no local/cloud LLM endpoint is reachable."""
        clean = (text or "").strip()
        de = target_language == "de"

        if not clean and has_image:
            return {
                "suggested_name": "Erfasstes Bauteil" if de else "Captured Component",
                "description": (
                    "Aus Foto erfasst (Offline-Entwurf — bitte Felder ergänzen)"
                    if de
                    else "Captured from photo (offline draft — please review fields)"
                ),
                "category_path": ["Elektronik", "Integrierte Schaltkreise"]
                if de
                else ["Electronics", "Integrated Circuits"],
                "is_new_category": False,
                "suggested_unit": "pcs",
                "attributes": {},
                "ocr_text": None,
                "confidence": 0.5,
            }

        upper = clean.upper()

        package_match = re.search(
            r"\b(0201|0402|0603|0805|1206|1210|DIP-\d+|SOIC-\d+|SOT-\d+|TO-\d+|QFP-\d+|QFN-\d+|SMD-\d+)\b",
            upper,
        )
        package = package_match.group(1) if package_match else None

        voltage_match = re.search(r"\b(\d+(?:[.,]\d+)?\s*V(?:DC|AC)?)\b", clean, re.IGNORECASE)
        voltage = voltage_match.group(1).replace(",", ".").replace(" ", "") if voltage_match else None

        val_match = re.search(
            r"\b(\d+(?:[.,]\d+)?\s*(?:pF|nF|uF|µF|mF|mΩ|Ω|Ohm|kΩ|kOhm|MΩ|MOhm|nH|uH|µH|mH))\b",
            clean,
            re.IGNORECASE,
        )
        if not val_match:
            val_match = re.search(r"\b(\d+[kKmMrR]\d+|\d+(?:\.\d+)?[kKmM])\b", clean)
        value = val_match.group(1) if val_match else None

        mpn_match = re.search(
            r"\b(ESP32-[A-Z0-9-]+|STM32[A-Z0-9]+|ATMEGA[A-Z0-9]+|NE555[A-Z]*|LM\d{3,4}[A-Z]*|1N\d{4}|2N\d{4}[A-Z]*|BC\d{3}[A-Z]*|IRF[A-Z0-9]+|CD40\d{2}[A-Z]*|74HC\d{2,4}[A-Z]*)\b",
            upper,
        )
        mpn = mpn_match.group(1) if mpn_match else None

        lower = clean.lower()
        if any(k in lower for k in ("resistor", "widerstand", "ohm", "kω", "kohm")) or (
            value and any(u in value.lower() for u in ("ohm", "ω", "k")) and "uf" not in lower and "nf" not in lower
        ):
            cat_path = ["Elektronik", "Widerstände"] if de else ["Electronics", "Resistors"]
            desc = "Widerstand (Offline-Entwurf)" if de else "Resistor component (offline draft)"
        elif any(k in lower for k in ("capacitor", "kondensator", "elko", "mlcc", "nf", "uf", "µf", "pf")):
            cat_path = ["Elektronik", "Kondensatoren"] if de else ["Electronics", "Capacitors"]
            desc = "Kondensator (Offline-Entwurf)" if de else "Capacitor component (offline draft)"
        elif any(k in lower for k in ("esp32", "stm32", "atmega", "rp2040", "mcu", "arduino")):
            cat_path = ["Elektronik", "Mikrocontroller"] if de else ["Electronics", "Microcontrollers"]
            desc = "Mikrocontroller / Modul (Offline-Entwurf)" if de else "Microcontroller / module (offline draft)"
        elif any(k in lower for k in ("mosfet", "transistor", "bjt", "2n", "bc5", "irfz")):
            cat_path = (
                ["Elektronik", "Halbleiter", "Transistoren"]
                if de
                else ["Electronics", "Semiconductors", "Transistors"]
            )
            desc = "Transistor / Halbleiter (Offline-Entwurf)" if de else "Transistor / semiconductor (offline draft)"
        elif any(k in lower for k in ("led", "diode", "1n4")):
            cat_path = (
                ["Elektronik", "Halbleiter", "Dioden & LEDs"]
                if de
                else ["Electronics", "Semiconductors", "Diodes & LEDs"]
            )
            desc = "Diode / LED (Offline-Entwurf)" if de else "Diode / LED (offline draft)"
        else:
            cat_path = ["Elektronik", "Integrierte Schaltkreise"] if de else ["Electronics", "Integrated Circuits"]
            desc = clean or ("Erfasstes Bauteil" if de else "Captured component")

        suggested_name = mpn or clean[:80] or ("Erfasstes Bauteil" if de else "Captured Component")
        if value and package and not mpn:
            suggested_name = f"{value} {package}"

        return {
            "suggested_name": suggested_name,
            "description": desc,
            "category_path": cat_path,
            "is_new_category": False,
            "suggested_unit": "pcs",
            "attributes": {
                "mpn": mpn,
                "package": package,
                "footprint": package,
                "voltage": voltage,
                "value": value,
            },
            "ocr_text": mpn,
            "confidence": 0.62,
        }
