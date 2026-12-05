import numpy as np
import pytest

from core.models import ShortsTemplate, SubtitleFont, Transcript, TranscriptSegment
from processing.ffmpeg import (
    _FONTS, FONTS_DIR, LANDSCAPE, SHORTS, FFmpegVideoEditor, SubtitleLook, build_ass, is_emphasis,
    pick_emphasis, pop_lines, pop_text, split_words, topic_tokens,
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


@pytest.mark.parametrize("word, expected", [
    ("대박", True), ("진짜로", True), ("100만", False), ("3억", False),
    ("1000원", False), ("1개", False), ("뭐라고?", False), ("와!", True),
    ("와서", False), ("오늘은", False), ("평범한", False),
])
def test_is_emphasis(word, expected):
    assert is_emphasis(word) is expected


def test_pick_emphasis_uses_rules_then_loudness():
    line = [(0, 1, "그냥"), (1, 2, "대박"), (2, 3, "크게"), (3, 4, "작게")]
    assert pick_emphasis(line, [0, 0, 9, 0]) == {1, 2}
    assert pick_emphasis(line, [0, 0, 4, 0]) == {1}
    many = [(0, 1, "대박"), (1, 2, "진짜"), (2, 3, "최고")]
    assert len(pick_emphasis(many, [0, 0, 0])) == 2


@pytest.mark.parametrize("word, expected", [
    ("광합성은", True), ("광합성", True), ("탄소를", True), ("AI가", True), ("광고", False), ("오늘은", False),
])
def test_is_emphasis_topic_words(word, expected):
    topics = topic_tokens(("광합성", "탄소 흡수", "ai"))
    assert is_emphasis(word, topics) is expected


def test_topic_tokens_skip_short_words():
    assert topic_tokens(("기후 변화", "물", "  ")) == ("기후", "변화")


def test_pop_text_marks_emphasis():
    text = pop_text(["대박", "소식"], {0})
    assert text.startswith("{\\fad(150,100)}")
    first, second = text.removeprefix("{\\fad(150,100)}").split(" ")
    assert first.startswith("{\\c&H002E4DFF&\\fscx128") and "\\t(0,180,\\fscx140" in first and first.endswith("대박")
    assert second.startswith("{\\c&H00FFFFFF&\\fscx92") and "\\t(0,180,\\fscx100" in second and second.endswith("소식")


def test_build_ass_pop_uses_font_and_loud_words():
    audio = np.zeros(16000 * 3, dtype=np.int16)
    audio[16000:32000] = 20000
    ass = build_ass([(0, 3000, "작은 큰소리 작은")], layout=LANDSCAPE, audio=audio)
    assert "Style: Default,Black Han Sans,28," in ass
    dialogue = next(line for line in ass.splitlines() if line.startswith("Dialogue:"))
    words = dialogue.split(",,", 1)[1].split(" ")
    assert ["&H002E4DFF" in w and "\\fscx140" in w for w in words] == [False, True, False]


def test_pop_text_quiet():
    assert "\\fax" not in pop_text(["뭐?"], set())
    quiet = pop_text(["쉿", "조용히"], {0}, quiet=True)
    assert quiet.startswith("{\\fad(200,120)\\alpha&H60&\\c&H00E0C4A8&\\fscx65\\fscy65}")
    assert "&H0000E5FF" not in quiet


def test_pop_text_loud_line_and_word():
    text = pop_text(["진짜", "크게", "말함"], {0, 1}, loud_line=True)
    keyword, loud, normal = text.removeprefix("{\\fad(150,100)}").split(" ")
    assert "&H002E4DFF&" in keyword and "\\fscx140" in keyword
    assert "&H002E4DFF&" in loud and "\\fscx140" in loud
    assert "&H00FFFFFF&" in normal and "\\fscx115" in normal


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
    ass = build_ass([(0, 2000, "식물은 광합성을 합니다")], look)
    dialogue = next(line for line in ass.splitlines() if line.startswith("Dialogue:"))
    words = dialogue.split(",,", 1)[1].removeprefix("{\\fad(150,100)}").split(" ")
    assert ["&H002E4DFF" in w for w in words] == [False, True, False]


def test_plan_passes_highlight_words():
    plan = make_plan(None, (), ((0, 1000),)).model_copy(update={"highlight_words": ("광합성", "탄소")})
    assert SubtitleLook.of(plan).highlight == ("광합성", "탄소")