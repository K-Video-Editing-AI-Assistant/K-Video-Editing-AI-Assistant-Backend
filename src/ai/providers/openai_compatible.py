"""Groq / NVIDIA NIM transport. Keep the original Pydantic output contract."""
import logging
from types import SimpleNamespace
from typing import Any

from pydantic import BaseModel

from ai.config import AIProvider, AISettings
from ai.providers.base import AIProcessingError, SchemaT
from ai.providers.gemini import BatchedTranscriptRefiner, _CorrectionResponse
from core.errors import AppError, ErrorCode

logger = logging.getLogger(__name__)
BASE_URLS = {
    AIProvider.GROQ: "https://api.groq.com/openai/v1",
    AIProvider.NIM: "https://integrate.api.nvidia.com/v1",
}
KEY_NAMES = {AIProvider.GROQ: "GROQ_API_KEY", AIProvider.NIM: "NVIDIA_API_KEY"}
GPT_OSS_MODELS = {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}


def _is_retryable(exc: Exception) -> bool:
    if BatchedTranscriptRefiner._is_retryable(exc):
        return True
    try:
        from openai import APIConnectionError
    except ImportError:
        return False
    return isinstance(exc, APIConnectionError)


def _api_schema(schema: type[BaseModel], *, strict: bool, omit_array_bounds: bool) -> dict:
    """Remove unsupported metadata; strict Groq schemas require all keys.

    Local validation always uses the untouched original model, including its
    reference and array limits. A strict request may require optional/defaulted
    fields to be emitted, which is valid for the original model.
    """
    raw = schema.model_json_schema()
    definitions = raw.get("$defs", {})

    def clean(node: dict) -> dict:
        if "$ref" in node:
            ref = node["$ref"]
            prefix = "#/$defs/"
            if not ref.startswith(prefix) or ref[len(prefix):] not in definitions:
                raise ValueError("unsupported schema reference")
            return clean(definitions[ref[len(prefix):]])
        result = {}
        for key, value in node.items():
            if key in {"title", "default", "examples", "$defs", "minLength", "maxLength"}:
                continue
            if (omit_array_bounds or strict) and key in {"minItems", "maxItems"}:
                continue
            if key == "properties":
                result[key] = {name: clean(child) for name, child in value.items()}
            elif key in {"anyOf", "oneOf", "allOf", "prefixItems"}:
                result[key] = [clean(child) for child in value]
            elif key == "items" and isinstance(value, dict):
                result[key] = clean(value)
            else:
                result[key] = value
        if strict and result.get("type") == "object":
            result["required"] = list(result.get("properties", {}))
            result["additionalProperties"] = False
        return result
    return clean(raw)


class OpenAICompatibleGenerator:
    def __init__(self, settings: AISettings, client: Any | None = None, *, thinking_level: str = "default"):
        if settings.provider not in BASE_URLS:
            raise ValueError("Groq 또는 NIM 설정이 필요합니다.")
        self.settings = settings
        self.thinking_level = thinking_level
        self._owns_client = client is None
        if client is not None:
            self.client = client
            return
        if not settings.api_key:
            raise AppError(ErrorCode.INVALID_INPUT, f"{KEY_NAMES[settings.provider]}를 설정하세요.")
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise AppError(ErrorCode.INVALID_INPUT, "OpenAI SDK가 없습니다. 프로젝트 의존성을 설치하세요.") from exc
        self.client = OpenAI(api_key=settings.api_key, base_url=BASE_URLS[settings.provider],
                             timeout=settings.timeout_seconds, max_retries=0)

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def request_text(self, prompt: str, schema: type[BaseModel], *, omit_array_bounds: bool = False) -> str:
        provider = self.settings.provider
        strict = provider == AIProvider.GROQ and self.settings.model in GPT_OSS_MODELS
        response_schema = _api_schema(schema, strict=strict, omit_array_bounds=omit_array_bounds)
        schema_options = {"name": schema.__name__.lstrip("_"), "schema": response_schema}
        options: dict[str, Any] = {}
        if provider == AIProvider.GROQ:
            schema_options["strict"] = strict
            options["max_completion_tokens"] = self.settings.output_tokens
            if self.settings.model in GPT_OSS_MODELS and self.thinking_level != "default":
                options["reasoning_effort"] = self.thinking_level
        else:
            options["max_tokens"] = self.settings.output_tokens

        response = self.client.chat.completions.create(
            model=self.settings.model, messages=[{"role": "user", "content": prompt}],
            stream=False, response_format={"type": "json_schema", "json_schema": schema_options}, **options,
        )
        usage = getattr(response, "usage", None)
        if usage is not None:
            logger.info("%s 토큰 사용 — 입력 %s / 출력 %s", provider.value,
                        getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None))
        if not response.choices:
            raise ValueError("empty choices")
        choice = response.choices[0]
        if choice.finish_reason != "stop" or not choice.message.content:
            raise ValueError("incomplete structured response")
        return choice.message.content

    def generate(self, prompt: str, schema: type[SchemaT], *, omit_array_bounds: bool = False) -> SchemaT:
        try:
            return schema.model_validate_json(self.request_text(prompt, schema, omit_array_bounds=omit_array_bounds))
        except Exception as exc:
            status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
            logger.warning("%s 구조화 요청 실패 — 모델 %s, 원인 %s, HTTP 코드 %s",
                           self.settings.provider.value, self.settings.model, type(exc).__name__,
                           status if isinstance(status, int) else "unknown")
            raise AIProcessingError(f"{self.settings.provider.value} 구조화 응답 생성 또는 검증에 실패했습니다.",
                                    retryable=_is_retryable(exc)) from exc


class OpenAICompatibleTranscriptRefiner(BatchedTranscriptRefiner):
    """Reuse original batching, order/ID checks, cancellation and retries."""
    def __init__(self, settings: AISettings, client: Any | None = None):
        self.provider_name = settings.provider.value
        generator = OpenAICompatibleGenerator(settings, client, thinking_level=settings.preprocessing_thinking_level)
        super().__init__(None, settings.model, generator,
                         max_concurrency=settings.preprocessing_concurrency,
                         max_retries=settings.preprocessing_max_retries,
                         thinking_level=settings.preprocessing_thinking_level,
                         timeout_seconds=settings.timeout_seconds,
                         batch_segments=settings.preprocessing_batch_segments,
                         batch_characters=settings.preprocessing_batch_characters)

    def close(self) -> None:
        self.client.close()

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        return _is_retryable(exc)

    def _send_batch(self, segments):
        return SimpleNamespace(text=self.client.request_text(self._make_prompt(segments), _CorrectionResponse))
