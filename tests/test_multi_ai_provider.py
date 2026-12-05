import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import BaseModel, ConfigDict

from ai.analyzer import LLMContentAnalyzer, LLMProjectAnalyzer
from ai.config import AIFallbackPolicy, AIProvider, AISettings
from ai.preprocessing import AITranscriptPreprocessor, RuleBasedTranscriptPreprocessor
from ai.providers.base import AIProcessingError
from ai.providers.factory import create_generator
from ai.providers.openai_compatible import BASE_URLS, _api_schema
from ai.recommender import LLMSegmentRecommender
from ai.stub import StubProjectAnalyzer
from core.errors import AppError, ErrorCode
from core.models import Project, SearchRequest, Transcript, TranscriptSegment


class Output(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str
    optional: str = ""


def reply(payload, finish="stop"):
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish,
        message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))], usage=None)


def transcript():
    return Transcript(id="transcript", video_id="video", transcriber_version="test", segments=(
        TranscriptSegment(id="source", start_ms=1000, end_ms=5000, text="탄소 흡수 원리"),
    ))


@pytest.mark.parametrize("provider", [AIProvider.GROQ, AIProvider.NIM])
def test_settings_select_only_active_provider(monkeypatch, provider):
    monkeypatch.setenv("AI_PROVIDER", provider.value)
    monkeypatch.setenv("GROQ_API_KEY", "groq-test")
    monkeypatch.setenv("NVIDIA_API_KEY", "nim-test")
    monkeypatch.setenv("GROQ_MODEL", "groq-model")
    monkeypatch.setenv("NIM_MODEL", "nim-model")
    settings = AISettings.from_env()
    assert settings.provider == provider
    assert settings.model == f"{provider.value}-model"
    assert settings.api_key == f"{provider.value}-test"


def test_strict_schema_does_not_change_original_model():
    before = Output.model_json_schema()
    strict = _api_schema(Output, strict=True, omit_array_bounds=False)
    assert strict["additionalProperties"] is False
    assert set(strict["required"]) == {"text", "optional"}
    assert "default" not in strict["properties"]["optional"]
    assert Output.model_json_schema() == before
    assert Output(text="ok").optional == ""


@pytest.mark.parametrize("provider", [AIProvider.GROQ, AIProvider.NIM])
def test_generator_uses_selected_endpoint(monkeypatch, provider):
    import openai
    client = Mock()
    client.chat.completions.create.return_value = reply({"text": "정상", "optional": ""})
    constructor = Mock(return_value=client)
    monkeypatch.setattr(openai, "OpenAI", constructor)
    settings = AISettings(provider=provider, groq_api_key="groq-test", nim_api_key="nim-test")
    generator = create_generator(settings, thinking_level="low")
    try:
        assert generator.generate("test", Output).text == "정상"
        assert constructor.call_args.kwargs["base_url"] == BASE_URLS[provider]
        assert constructor.call_args.kwargs["api_key"] == settings.api_key
        assert constructor.call_args.kwargs["max_retries"] == 0
        params = client.chat.completions.create.call_args.kwargs
        assert params["model"] == settings.model
        assert params["stream"] is False
        assert params["response_format"]["type"] == "json_schema"
        if provider == AIProvider.GROQ:
            assert params["reasoning_effort"] == "low"
            assert params["response_format"]["json_schema"]["strict"] is True
            assert params["max_completion_tokens"] == settings.output_tokens
        else:
            assert "reasoning_effort" not in params
            assert params["max_tokens"] == settings.output_tokens
    finally:
        generator.close()
    client.close.assert_called_once()


@pytest.mark.parametrize("provider", [AIProvider.GROQ, AIProvider.NIM])
@pytest.mark.parametrize("payload,finish", [({"wrong": "value"}, "stop"), ({"text": "ok"}, "length")])
def test_invalid_response_is_rejected(provider, payload, finish):
    client = Mock()
    client.chat.completions.create.return_value = reply(payload, finish)
    generator = create_generator(AISettings(provider=provider), client)
    with pytest.raises(AIProcessingError) as caught:
        generator.generate("test", Output)
    assert not caught.value.retryable
    generator.close()
    client.close.assert_not_called()


@pytest.mark.parametrize("provider", [AIProvider.GROQ, AIProvider.NIM])
def test_full_ai_flow_keeps_original_references(provider):
    settings = AISettings(provider=provider, fallback=AIFallbackPolicy.RAISE)
    client = Mock()
    client.chat.completions.create.side_effect = [
        reply({"segments": [{"id": "0", "text": "탄소 흡수 원리."}]}),
        reply({"summary": "탄소 흡수", "topics": [
            {"title": "산림의 탄소 흡수 작용 원리", "description": "원리", "processed_segment_ids": ["0"]},
        ]}),
        reply({"suggested_title": "탄소 흡수", "clips": [
            {"video_id": "video", "segment_ids": ["source"], "reason": "핵심"},
        ], "groups": []}),
    ]
    raw = transcript()
    pre = AITranscriptPreprocessor(settings=settings, gemini_client=client)
    analyzer = LLMContentAnalyzer(settings, gemini_client=client)
    recommender = LLMSegmentRecommender(settings, gemini_client=client)
    try:
        processed = pre.preprocess(raw)
        assert processed.segments[0].source_segment_ids == ("source",)
        assert processed.segments[0].text == "탄소 흡수 원리."
        assert processed.preprocessing_version.startswith(provider.value + "-")
        analysis = analyzer.analyze(processed)
        assert analysis.analyzer_version.startswith(provider.value + "-")
        assert (analysis.topics[0].start_ms, analysis.topics[0].end_ms) == (1000, 5000)
        project = Project(id="project", title="test", video_ids=("video",))
        project_analysis = StubProjectAnalyzer().analyze_project(project, (analysis,))
        request = SearchRequest(id="request", project_id="project", video_ids=("video",),
                                query="원리", target_duration_ms=4000)
        result = recommender.recommend(request, (raw,), (analysis,), project_analysis)
        assert result.recommender_version in recommender.result_versions
        assert result.recommender_version.startswith(provider.value + "-")
        assert result.clips[0].source_segment_ids == ("source",)
        assert (result.clips[0].start_ms, result.clips[0].end_ms) == (1000, 5000)
        assert client.chat.completions.create.call_count == 3
    finally:
        pre.close()
        analyzer.close()


@pytest.mark.parametrize("provider", [AIProvider.GROQ, AIProvider.NIM])
def test_missing_selected_key(provider):
    with pytest.raises(AppError) as caught:
        create_generator(AISettings(provider=provider))
    assert caught.value.code == ErrorCode.INVALID_INPUT


@pytest.mark.parametrize("provider", [AIProvider.GROQ, AIProvider.NIM])
@pytest.mark.parametrize("policy", [AIFallbackPolicy.RAISE, AIFallbackPolicy.RULE_BASED])
def test_unknown_segment_id_not_accepted(provider, policy):
    client = Mock()
    client.chat.completions.create.return_value = reply({"summary": "요약", "topics": [
        {"title": "제목", "description": "설명", "processed_segment_ids": ["not-an-input-id"]},
    ]})
    settings = AISettings(provider=provider, fallback=policy)
    data = RuleBasedTranscriptPreprocessor().preprocess(transcript())
    analyzer = LLMContentAnalyzer(settings, gemini_client=client)
    try:
        if policy == AIFallbackPolicy.RAISE:
            with pytest.raises(AppError) as caught:
                analyzer.analyze(data)
            assert caught.value.code == ErrorCode.ANALYSIS_FAILED
        else:
            assert analyzer.analyze(data).analyzer_version.endswith(f":{provider.value}-fallback")
    finally:
        analyzer.close()


@pytest.mark.parametrize("provider", [AIProvider.GROQ, AIProvider.NIM])
def test_refiner_retries_transient_error_and_preserves_order(monkeypatch, provider):
    class RateLimited(Exception):
        status_code = 429
    client = Mock()
    client.chat.completions.create.side_effect = [RateLimited("private detail"),
        reply({"segments": [{"id": "0", "text": "교정 문장"}]})]
    monkeypatch.setattr("ai.providers.gemini.sleep", lambda seconds: None)
    pre = AITranscriptPreprocessor(settings=AISettings(provider=provider, preprocessing_concurrency=1,
        preprocessing_max_retries=1, fallback=AIFallbackPolicy.RAISE), gemini_client=client)
    try:
        result = pre.preprocess(transcript())
        assert result.segments[0].text == "교정 문장"
        assert client.chat.completions.create.call_count == 2
    finally:
        pre.close()


def test_versions_are_isolated_and_gemini_compatible():
    settings = [AISettings(provider=p) for p in (AIProvider.GEMINI, AIProvider.GROQ, AIProvider.NIM)]
    assert len({LLMContentAnalyzer(s).cache_version for s in settings}) == 3
    assert len({AITranscriptPreprocessor(settings=s).cache_version for s in settings}) == 3
    assert len({LLMSegmentRecommender(s).llm_version for s in settings}) == 3
    assert LLMContentAnalyzer(settings[0]).cache_version == f"{LLMContentAnalyzer.GEMINI_VERSION}:{settings[0].gemini_model}:medium"
    assert LLMContentAnalyzer(settings[0]).cache_version != LLMContentAnalyzer(replace(settings[0], gemini_model="other")).cache_version
    assert RuleBasedTranscriptPreprocessor().settings.provider == AIProvider.RULE_BASED


@pytest.mark.parametrize("provider", [AIProvider.GROQ, AIProvider.NIM])
def test_project_analyzer_can_use_selected_provider(provider):
    settings = AISettings(provider=provider, fallback=AIFallbackPolicy.RAISE)
    raw = transcript()
    analysis_client = Mock()
    analysis_client.chat.completions.create.return_value = reply({"summary": "요약", "topics": [
        {"title": "산림의 탄소 흡수 작용 원리", "description": "원리", "processed_segment_ids": ["0"]},
    ]})
    analyzer = LLMContentAnalyzer(settings, gemini_client=analysis_client)
    try:
        analysis = analyzer.analyze(RuleBasedTranscriptPreprocessor().preprocess(raw))
        topic_id = analysis.topics[0].id
        project = Project(id="project", title="test", video_ids=(raw.video_id,))
        client = Mock()
        client.chat.completions.create.return_value = reply({"keywords": [
            {"keyword": "탄소", "reason": "핵심", "topic_ids": [topic_id]},
        ]})
        result = LLMProjectAnalyzer(settings, gemini_client=client).analyze_project(project, (analysis,))
        assert result.suggested_keywords[0].topic_ids == (topic_id,)
        assert client.chat.completions.create.call_count == 1
    finally:
        analyzer.close()
