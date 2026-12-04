"""Explicit live smoke test; no video, API keys or private transcripts are logged."""
import argparse
from dataclasses import replace
from time import perf_counter

from pydantic import BaseModel, ConfigDict

from ai.config import AIProvider, AISettings
from ai.providers.factory import create_generator


class SmokeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: str


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=["gemini", "groq", "nim"])
    parser.add_argument("--live", action="store_true", help="make a real external API request")
    args = parser.parse_args()
    settings = AISettings.from_env()
    if args.provider:
        settings = replace(settings, provider=AIProvider(args.provider))
    print(f"provider={settings.provider.value}, model={settings.model}, key_set={bool(settings.api_key)}")
    if not args.live:
        return 0
    generator = None
    started = perf_counter()
    try:
        generator = create_generator(settings, thinking_level="low")
        result = generator.generate('JSON으로 answer 필드에 "정상"을 반환하세요.', SmokeResult)
        if result.answer != "정상":
            raise ValueError("unexpected smoke answer")
        print(f"OK ({perf_counter() - started:.3f}s)")
        return 0
    except Exception as exc:
        cause = exc.__cause__ or exc
        status = getattr(cause, "status_code", None) or getattr(cause, "code", None)
        print(f"FAILED: {type(exc).__name__}; cause={type(cause).__name__}; status={status if isinstance(status, int) else 'unknown'}")
        return 1
    finally:
        if generator is not None:
            generator.close()


if __name__ == "__main__":
    raise SystemExit(main())
