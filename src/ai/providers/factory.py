"""Create only the selected provider. Existing Gemini injection remains supported."""
from typing import Any

from ai.config import AIProvider, AISettings
from ai.providers.base import StructuredGenerator
from ai.providers.gemini import GeminiStructuredGenerator, GeminiTranscriptRefiner
from ai.providers.openai_compatible import OpenAICompatibleGenerator, OpenAICompatibleTranscriptRefiner
from core.errors import AppError, ErrorCode


def create_generator(settings: AISettings, client: Any | None = None, *, thinking_level: str = "default",
                     gemini_factory=GeminiStructuredGenerator) -> StructuredGenerator:
    if settings.provider == AIProvider.GEMINI:
        return gemini_factory(settings.gemini_api_key, settings.gemini_model, client,
                              thinking_level=thinking_level, timeout_seconds=settings.gemini_timeout_seconds)
    if settings.provider in (AIProvider.GROQ, AIProvider.NIM):
        return OpenAICompatibleGenerator(settings, client, thinking_level=thinking_level)
    raise AppError(ErrorCode.INVALID_INPUT, f"AI 제공자 '{settings.provider.value}'는 아직 구현되지 않았습니다.")


def create_refiner(settings: AISettings, client: Any | None = None, *, gemini_factory=GeminiTranscriptRefiner):
    if settings.provider == AIProvider.GEMINI:
        return gemini_factory(api_key=settings.gemini_api_key, model=settings.gemini_model, client=client,
                              max_concurrency=settings.preprocessing_concurrency,
                              max_retries=settings.preprocessing_max_retries,
                              thinking_level=settings.preprocessing_thinking_level,
                              timeout_seconds=settings.gemini_timeout_seconds,
                              batch_segments=settings.preprocessing_batch_segments,
                              batch_characters=settings.preprocessing_batch_characters)
    if settings.provider in (AIProvider.GROQ, AIProvider.NIM):
        return OpenAICompatibleTranscriptRefiner(settings, client)
    raise AppError(ErrorCode.INVALID_INPUT, f"AI 제공자 '{settings.provider.value}'는 아직 구현되지 않았습니다.")
