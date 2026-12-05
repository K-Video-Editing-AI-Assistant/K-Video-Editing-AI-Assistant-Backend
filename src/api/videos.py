from core.models import MAX_VIDEO_TOPICS, TOPIC_TITLE_MIN_LENGTH, TOPIC_TITLE_MAX_LENGTH, format_topic_title
"""Video intake and saved transcript and analysis retrieval."""

from fastapi import APIRouter, File, Request, UploadFile
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from api.responses import ApiResponse
from core.errors import AppError, ErrorCode
from processing import files

router = APIRouter(tags=["videos"])


class VideoUploadAccepted(BaseModel):
    videoId: str
    jobId: str


class TranscriptSegmentResponse(BaseModel):
    startSeconds: float
    endSeconds: float
    text: str


class TranscriptResponse(BaseModel):
    segments: list[TranscriptSegmentResponse]


class AnalysisTopicResponse(BaseModel):
    topicId: str
    title: str = Field(min_length=TOPIC_TITLE_MIN_LENGTH, max_length=TOPIC_TITLE_MAX_LENGTH)
    query: str


class AnalysisKeywordResponse(BaseModel):
    keyword: str
    topicIds: tuple[str, ...]


class VideoAnalysisResponse(BaseModel):
    videoId: str
    topics: list[AnalysisTopicResponse]
    suggestedKeywords: list[AnalysisKeywordResponse]


@router.get(
    "/api/videos/{videoId}/transcript",
    response_model=ApiResponse[TranscriptResponse],
    responses={code: {"model": ApiResponse[None]} for code in (400, 404, 500)},
    summary="영상 전체 자막 조회",
    description="저장된 전처리 자막을 시간순으로 반환합니다. 전처리 결과가 없으면 원본 자막을 사용합니다. 시간 단위는 초이며, "
                "음성 인식과 AI 처리를 재실행하지 않습니다. 자막이 아직 생성되지 않았으면 404를 반환합니다.",
)
def get_video_transcript(videoId: str, request: Request):
    transcript = request.app.state.application_service.get_transcript_by_video_id(videoId)
    return ApiResponse.ok(TranscriptResponse(segments=[
        TranscriptSegmentResponse(
            startSeconds=segment.start_ms / 1000,
            endSeconds=segment.end_ms / 1000,
            text=segment.text,
        )
        for segment in transcript.segments
    ]))


@router.get(
    "/api/videos/{videoId}/analysis",
    response_model=ApiResponse[VideoAnalysisResponse],
    responses={code: {"model": ApiResponse[None]} for code in (400, 404, 409, 500)},
    summary="영상 분석 추천 주제 조회",
    description="저장된 영상 분석 결과의 주제를 반환합니다. 주제가 없으면 빈 배열을 반환합니다. "
                "영상이 없으면 404, 영상은 있으나 분석 결과가 아직 없으면 409를 반환합니다.",
)
def get_video_analysis(videoId: str, request: Request):
    try:
        service = request.app.state.application_service
        video = service.get_video_by_id(videoId)
        analysis = service.get_analysis_by_video_id(videoId)
        keywords = service.get_video_topic_keywords(video.project_id, analysis)
    except (OSError, ValueError) as exc:
        raise AppError(ErrorCode.STORAGE_FAILED, "영상 분석 결과를 읽지 못했습니다.") from exc
    return ApiResponse.ok(VideoAnalysisResponse(
        videoId=analysis.video_id,
        suggestedKeywords=[
            AnalysisKeywordResponse(keyword=item.keyword, topicIds=item.topic_ids)
            for item in keywords
        ],
        topics=[
            AnalysisTopicResponse(
                topicId=topic.id, title=title, query=title,
            )
            for topic in analysis.topics[:MAX_VIDEO_TOPICS]
            if (title := format_topic_title(topic.title, topic.description)) is not None
        ],
    ))


@router.post(
    "/api/videos", status_code=202,
    response_model=ApiResponse[VideoUploadAccepted],
    responses={code: {"model": ApiResponse[None]} for code in (400, 413, 415, 500)},
    summary="영상 업로드 및 자막·분석 작업 시작",
)
async def upload_video(request: Request, file: UploadFile = File(...)):
    try:
        form = await request.form()
        if len(form.multi_items()) != 1 or form.multi_items()[0][0] != "file":
            raise AppError(ErrorCode.INVALID_INPUT, "file 필드에 영상 한 개만 보내주세요.")
        contents = await file.read(files.MAX_UPLOAD_SIZE + 1)
        service = request.app.state.application_service
        video, job = await run_in_threadpool(service.upload_and_prepare, file.filename or "", contents)
        return ApiResponse.ok(VideoUploadAccepted(videoId=video.id, jobId=job.id))
    finally:
        await file.close()
