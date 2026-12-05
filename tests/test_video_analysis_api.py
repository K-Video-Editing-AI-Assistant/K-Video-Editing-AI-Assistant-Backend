from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from application.config import Settings
from core.models import Project, TopicSection, VideoAnalysis, VideoAsset, new_id


@pytest.fixture
def analysis_client(tmp_path):
    app = create_app(Settings(runtime_dir=tmp_path))
    with TestClient(app) as client:
        service = app.state.application_service
        project_id, video_id = new_id(), new_id()
        video = VideoAsset(
            id=video_id, project_id=project_id, filename="sample.mp4",
            source_path=service.store.video_dir(project_id, video_id) / "source.mp4",
            duration_ms=20000, sha256="0" * 64, has_audio=True,
        )
        service.store.save_project(Project(id=project_id, title="test", video_ids=(video_id,)))
        service.store.save_video(video)
        video.source_path.touch()
        service.prepare_video = Mock(side_effect=AssertionError("조회 중 분석 실행"))
        yield client, service, video
        service.prepare_video.assert_not_called()
        assert not service.scheduler.futures


@pytest.mark.parametrize("titles", [("산림의 탄소 흡수 작용 원리", "산림의 탄소 저장과 환경 보호"), ()])
def test_get_saved_analysis_topics(analysis_client, titles):
    client, service, video = analysis_client
    topics = tuple(
        TopicSection(
            id=new_id(), title=title, start_ms=index * 1000, end_ms=(index + 1) * 1000,
            source_segment_ids=(new_id(),),
        )
        for index, title in enumerate(titles)
    )
    service.store.save_video_data(video.project_id, video.id, "analysis", VideoAnalysis(
        id=new_id(), video_id=video.id, transcript_id=new_id(), processed_transcript_id=new_id(),
        analyzer_version="saved-version", topics=topics,
    ))

    response = client.get(f"/api/videos/{video.id}/analysis")

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "data": {"videoId": video.id, "suggestedKeywords": [], "topics": [
            {"topicId": topic.id, "title": topic.title, "query": topic.title} for topic in topics
        ]},
        "error": None,
    }


@pytest.mark.parametrize("target,status,code", [
    ("invalid", 400, "invalid_input"),
    ("missing", 404, "not_found"),
    ("pending", 409, "not_ready"),
])
def test_get_analysis_distinguishes_missing_video_and_pending_analysis(
    analysis_client, target, status, code,
):
    client, _, video = analysis_client
    video_id = {"invalid": "invalid", "missing": new_id(), "pending": video.id}[target]

    response = client.get(f"/api/videos/{video_id}/analysis")

    assert response.status_code == status
    assert response.json()["error"]["code"] == code
