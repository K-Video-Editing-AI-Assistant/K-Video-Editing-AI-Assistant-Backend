"""AI 모듈 전용 실행 설정.

API 키와 제공자 선택은 환경변수 또는 프로젝트 루트의 .env에서 읽습니다.
프로젝트의 다른 패키지나 bootstrap.py를 수정하지 않습니다.
"""

import os
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from dotenv import dotenv_values


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class AIProvider(StrEnum):
    """Gemini, Groq, NIM 및 규칙 기반 처리. OpenAI와 Ollama는 예약 값입니다."""

    RULE_BASED = "rule_based"
    GEMINI = "gemini"
    GROQ = "groq"
    NIM = "nim"
    OPENAI = "openai"
    OLLAMA = "ollama"


class AIFallbackPolicy(StrEnum):
    """AI 요청 또는 응답 검증 실패 시 적용할 정책."""

    RAISE = "raise"
    RULE_BASED = "rule_based"


@dataclass(frozen=True)
class AISettings:
    """AI-01 설정. 기본 제공자는 Gemini, 실패 시 규칙 기반으로 전환합니다."""

    provider: AIProvider = AIProvider.GEMINI
    fallback: AIFallbackPolicy = AIFallbackPolicy.RULE_BASED
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.8-flash"
    preprocessing_concurrency: int = 3
    preprocessing_max_retries: int = 2
    preprocessing_thinking_level: str = "low"
    analysis_thinking_level: str = "medium"
    preprocessing_batch_segments: int = 16
    preprocessing_batch_characters: int = 6000
    gemini_timeout_seconds: int = 300
    groq_api_key: str | None = None
    groq_model: str = "openai/gpt-oss-120b"
    groq_timeout_seconds: int = 300
    groq_max_output_tokens: int = 4096
    nim_api_key: str | None = None
    nim_model: str = "nvidia/nemotron-3.5-lightning-30b-a3b"
    nim_timeout_seconds: int = 300
    nim_max_output_tokens: int = 16384

    def __post_init__(self) -> None:
        if not isinstance(self.provider, AIProvider):
            raise ValueError("provider는 AIProvider 열거형이어야 합니다.")
        if not isinstance(self.fallback, AIFallbackPolicy):
            raise ValueError("fallback은 AIFallbackPolicy 열거형이어야 합니다.")
        if type(self.preprocessing_concurrency) is not int or not 1 <= self.preprocessing_concurrency <= 8:
            raise ValueError("PREPROCESSING_CONCURRENCY는 1~8 정수여야 합니다.")
        if type(self.preprocessing_max_retries) is not int or not 0 <= self.preprocessing_max_retries <= 5:
            raise ValueError("PREPROCESSING_MAX_RETRIES는 0~5 정수여야 합니다.")
        for level in (self.preprocessing_thinking_level, self.analysis_thinking_level):
            if level not in {"default", "low", "medium", "high"}:
                raise ValueError("thinking level은 default/low/medium/high 중 하나여야 합니다.")
        for name, value, upper in (
            ("PREPROCESSING_BATCH_SEGMENTS", self.preprocessing_batch_segments, 128),
            ("PREPROCESSING_BATCH_CHARACTERS", self.preprocessing_batch_characters, 20000),
            ("GEMINI_TIMEOUT_SECONDS", self.gemini_timeout_seconds, 600),
            ("GROQ_TIMEOUT_SECONDS", self.groq_timeout_seconds, 600),
            ("NIM_TIMEOUT_SECONDS", self.nim_timeout_seconds, 600),
            ("GROQ_MAX_OUTPUT_TOKENS", self.groq_max_output_tokens, 65536),
            ("NIM_MAX_OUTPUT_TOKENS", self.nim_max_output_tokens, 65536),
        ):
            if type(value) is not int or not 1 <= value <= upper:
                raise ValueError(f"{name}은 1~{upper} 정수여야 합니다.")
        for model in (self.gemini_model, self.groq_model, self.nim_model):
            if not model.strip():
                raise ValueError("AI 모델명은 비어 있을 수 없습니다.")

    @property
    def model(self) -> str:
        return {AIProvider.GROQ: self.groq_model, AIProvider.NIM: self.nim_model}.get(self.provider, self.gemini_model)

    @property
    def api_key(self) -> str | None:
        return {AIProvider.GROQ: self.groq_api_key, AIProvider.NIM: self.nim_api_key}.get(self.provider, self.gemini_api_key)

    @property
    def timeout_seconds(self) -> int:
        return {AIProvider.GROQ: self.groq_timeout_seconds, AIProvider.NIM: self.nim_timeout_seconds}.get(
            self.provider, self.gemini_timeout_seconds,
        )

    @property
    def output_tokens(self) -> int:
        return self.nim_max_output_tokens if self.provider == AIProvider.NIM else self.groq_max_output_tokens

    @property
    def uses_llm(self) -> bool:
        return self.provider in (AIProvider.GEMINI, AIProvider.GROQ, AIProvider.NIM)

    def version_prefix(self, gemini_version: str) -> str:
        return f"{self.provider.value}-{gemini_version.removeprefix('gemini-')}"

    def fallback_version(self, gemini_version: str) -> str:
        return gemini_version.replace(":gemini-fallback", f":{self.provider.value}-fallback")

    @classmethod
    def from_env(cls) -> "AISettings":
        """운영체제 환경변수 > 프로젝트 .env > 코드 기본값 순서로 읽습니다."""
        file_values = dotenv_values(PROJECT_ROOT / ".env")

        def read(name: str) -> str | None:
            value = os.environ.get(name)
            if value is None:
                value = file_values.get(name)
            return value.strip() if isinstance(value, str) else None

        provider_value = read("AI_PROVIDER") or AIProvider.GEMINI.value
        fallback_value = read("AI_FALLBACK") or AIFallbackPolicy.RULE_BASED.value
        try:
            provider = AIProvider(provider_value.lower())
            fallback = AIFallbackPolicy(fallback_value.lower())
        except ValueError as exc:
            raise ValueError("AI_PROVIDER 또는 AI_FALLBACK 설정값이 올바르지 않습니다.") from exc

        return cls(
            provider=provider,
            fallback=fallback,
            gemini_api_key=read("GEMINI_API_KEY") or read("GOOGLE_API_KEY"),
            gemini_model=read("GEMINI_MODEL") or cls.gemini_model,
            preprocessing_concurrency=int(read("PREPROCESSING_CONCURRENCY") or cls.preprocessing_concurrency),
            preprocessing_max_retries=int(read("PREPROCESSING_MAX_RETRIES") or cls.preprocessing_max_retries),
            preprocessing_thinking_level=(read("PREPROCESSING_THINKING_LEVEL") or cls.preprocessing_thinking_level).lower(),
            analysis_thinking_level=(read("ANALYSIS_THINKING_LEVEL") or cls.analysis_thinking_level).lower(),
            preprocessing_batch_segments=int(read("PREPROCESSING_BATCH_SEGMENTS") or cls.preprocessing_batch_segments),
            preprocessing_batch_characters=int(read("PREPROCESSING_BATCH_CHARACTERS") or cls.preprocessing_batch_characters),
            gemini_timeout_seconds=int(read("GEMINI_TIMEOUT_SECONDS") or cls.gemini_timeout_seconds),
            groq_api_key=read("GROQ_API_KEY"),
            groq_model=read("GROQ_MODEL") or cls.groq_model,
            groq_timeout_seconds=int(read("GROQ_TIMEOUT_SECONDS") or cls.groq_timeout_seconds),
            groq_max_output_tokens=int(read("GROQ_MAX_OUTPUT_TOKENS") or cls.groq_max_output_tokens),
            nim_api_key=read("NVIDIA_API_KEY") or read("NIM_API_KEY"),
            nim_model=read("NIM_MODEL") or cls.nim_model,
            nim_timeout_seconds=int(read("NIM_TIMEOUT_SECONDS") or cls.nim_timeout_seconds),
            nim_max_output_tokens=int(read("NIM_MAX_OUTPUT_TOKENS") or cls.nim_max_output_tokens),
        )
