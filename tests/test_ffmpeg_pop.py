import numpy as np
import pytest

from core.models import ShortsTemplate, SubtitleFont, Transcript, TranscriptSegment
from processing.ffmpeg import (
    _FONTS, FONTS_DIR, LANDSCAPE, SHORTS, FFmpegVideoEditor, SubtitleLook, build_ass, pop_lines, split_words,
)
from test_ffmpeg_shorts import _demo_video, _size, make_plan, needs_ffmpeg


def test_split_words_by_length():
    assert split_words(0, 900, "가 나다 라마바") == [(0, 150, "가"), (150, 450, "나다"), (450, 900, "라마바")]
    assert split_words(0, 900, "   ") == []


def test_pop_lines_keeps_lines_short():
    lines = pop_lines([(0, 4000, "이번 발표에서는 영상 편집 자동화 기능을 소개하겠습니다")], 11)
    assert [" ".join(w[2] for w in line) for line in lines] == [
        "이번 발표에서는 영상", "편집 자동화 기능을", "소개하겠습니다",
    ]
    assert lines[0][0][0] == 0 and lines[-1][-1][1] == 4000


def test_build_ass_highlights_only_complete_keywords_without_per_line_limit():
    look = SubtitleLook(highlight=("고용 유지", "취업", "AI"))
    ass = build_ass([(0, 3000, "고용 유지, 취업 AI!")], look)
    assert ass.count("&H002E4DFF&") == 4

    ass = build_ass([(0, 3000, "고용 증가 취업자 진짜!")], look)
    assert "&H002E4DFF&" not in ass


def test_build_ass_ignores_stopwords_from_saved_highlight_keywords():
    look = SubtitleLook(highlight=("이", "반면", "그리고", "취업", "고용 유지"))
    ass = build_ass([(0, 5000, "이, 반면! 그리고 취업 및 고용 유지")], look)

    assert ass.count("&H002E4DFF&") == 3
    for word in ("이,", "반면!", "그리고", "및"):
        assert rf"{{\alpha&H00&}}{{\c&H00FFFFFF&}}{word}" in ass


def test_build_ass_matches_phrase_across_display_lines():
    look = SubtitleLook(highlight=("고용 유지",))
    ass = build_ass([(0, 3000, "앞부분 가나다라 마바사아 고용 유지")], look)
    assert ass.count("Dialogue:") == 2
    assert ass.count("&H002E4DFF&") == 2


def test_build_ass_loudness_changes_only_alpha():
    audio = np.full(16000 * 3, 8000, dtype=np.int16)
    audio[:16000] = 100
    audio[16000:32000] = 22000
    look = SubtitleLook(highlight=("조용",))
    ass = build_ass([(0, 3000, "조용 크게 보통")], look, audio=audio)
    assert "Style: Default,Black Han Sans,28," in ass
    assert r"{\alpha&H60&}{\c&H00FFFFFF&}{\c&H002E4DFF&}조용" in ass
    assert r"{\alpha&H00&}{\c&H00FFFFFF&}크게" in ass
    assert r"\fscx" not in ass


def test_build_ass_pop_quiet_line():
    audio = np.full(16000 * 4, 8000, dtype=np.int16)
    audio[16000 * 2:] = 500
    ass = build_ass([(0, 2000, "보통 목소리"), (2000, 4000, "작은 목소리")], layout=LANDSCAPE, audio=audio)
    normal, quiet = [line for line in ass.splitlines() if line.startswith("Dialogue:")]
    assert "\\alpha&H60&" not in normal and "\\alpha&H60&" in quiet


def test_build_ass_pop_scales_for_shorts():
    ass = build_ass([(0, 1000, "안녕")], layout=SHORTS)
    assert "Style: Default,Black Han Sans,46," in ass


@needs_ffmpeg
@pytest.mark.parametrize("template", [None, ShortsTemplate.BLACK])
def test_render_pop(tmp_path, template):
    transcript = Transcript(
        id="t1", video_id="v1", transcriber_version="test",
        segments=(TranscriptSegment(id="s0", start_ms=0, end_ms=1500, text="대박 진짜 100만 원!"),),
    )
    plan = make_plan(template, (), ((0, 1000), (1200, 2000)))
    output = tmp_path / "out.mp4"

    result = FFmpegVideoEditor().render((_demo_video(),), (transcript,), plan, output)

    assert _size(output) == ((720, 1280) if template else (640, 360))
    assert result.renderer_version == "ffmpeg-editor-pop-v3"


@pytest.mark.parametrize("font", list(SubtitleFont))
def test_every_font_has_file_and_license(font):
    filename, family, _ = _FONTS[font]
    assert (FONTS_DIR / filename).exists()
    assert any(FONTS_DIR.glob(f"OFL-{filename.split('-')[0]}.txt"))
    assert f"Style: Default,{family}," in build_ass([(0, 1000, "안녕")], SubtitleLook(font))

def test_build_ass_highlights_topic_words():
    look = SubtitleLook(highlight=("광합성",))
    ass = build_ass([(0, 2000, "식물은 광합성 중입니다")], look)
    dialogue = next(line for line in ass.splitlines() if line.startswith("Dialogue:"))
    words = dialogue.split(",,", 1)[1].removeprefix("{\\fad(150,100)}").split(" ")
    assert ["&H002E4DFF" in w for w in words] == [False, True, False]


def test_plan_passes_highlight_words():
    plan = make_plan(None, (), ((0, 1000),)).model_copy(update={"highlight_words": ("광합성", "탄소")})
    assert SubtitleLook.of(plan).highlight == ("광합성", "탄소")
