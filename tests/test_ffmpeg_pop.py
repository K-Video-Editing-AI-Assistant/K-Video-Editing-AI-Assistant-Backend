import numpy as np
import pytest

from core.models import ShortsTemplate, SubtitleFont, Transcript, TranscriptSegment
from processing.ffmpeg import (
    _FONTS, FONTS_DIR, LANDSCAPE, SHORTS, FFmpegVideoEditor, SubtitleLook, build_ass, is_emphasis,
    is_shake, pick_emphasis, pop_lines, pop_text, split_words,
)
from test_ffmpeg_shorts import _demo_video, _size, make_plan, needs_ffmpeg


def test_split_words_by_length():
    assert split_words(0, 900, "가 나다 라마바") == [(0, 150, "가"), (150, 450, "나다"), (450, 900, "라마바")]
    assert split_words(0, 900, "   ") == []


def test_pop_lines_keeps_lines_short():
    lines = pop_lines([(0, 4000, "오늘은 정말 맛있는 김치찌개를 끓여 보겠습니다")], 11)
    assert [" ".join(w[2] for w in line) for line in lines] == ["오늘은 정말 맛있는", "김치찌개를 끓여", "보겠습니다"]
    assert lines[0][0][0] == 0 and lines[-1][-1][1] == 4000


@pytest.mark.parametrize("word, expected", [
    ("대박", True), ("진짜로", True), ("100만", True), ("3억", True), ("1,000만원", True),
    ("1000원", False), ("1개", False), ("뭐라고?", False), ("와!", True),
    ("와서", False), ("오늘은", False), ("평범한", False),
])
def test_is_emphasis(word, expected):
    assert is_emphasis(word) is expected


def test_pick_emphasis_uses_rules_then_loudness():
    line = [(0, 1, "그냥"), (1, 2, "대박"), (2, 3, "크게"), (3, 4, "작게")]
    assert pick_emphasis(line, [0, 0, 9, 0]) == {1, 2}
    assert pick_emphasis(line, [0, 0, 3, 0]) == {1}
    many = [(0, 1, "1만"), (1, 2, "2만"), (2, 3, "3만")]
    assert len(pick_emphasis(many, [0, 0, 0])) == 2


def test_pop_text_marks_emphasis():
    text = pop_text(["대박", "소식"], {0})
    first, second = text.split(" ")
    assert first.startswith("{\\c&H0000E5FF&") and "\\fscx125" in first and first.endswith("대박")
    assert second.startswith("{\\c&H00FFFFFF&") and "\\t(0,120," in second and second.endswith("소식")


def test_build_ass_pop_uses_font_and_loud_words():
    audio = np.zeros(16000 * 3, dtype=np.int16)
    audio[16000:32000] = 20000
    ass = build_ass([(0, 3000, "작은 큰소리 작은")], layout=LANDSCAPE, audio=audio)
    assert "Style: Default,Black Han Sans,28," in ass
    dialogue = next(line for line in ass.splitlines() if line.startswith("Dialogue:"))
    words = dialogue.split(",,", 1)[1].split(" ")
    assert ["&H0000E5FF" in w for w in words] == [False, True, False]


@pytest.mark.parametrize("word, expected", [
    ("뭐?", True), ("왜?", True), ("엥", True), ("진짜?", True), ("뭐", False), ("먹었어?", False),
])
def test_is_shake(word, expected):
    assert is_shake(word) is expected


def test_pop_text_shake_and_quiet():
    shake = pop_text(["뭐?"], set())
    assert "&H00FF8CC8&" in shake and "\\fax" in shake
    quiet = pop_text(["쉿", "조용히"], {0}, quiet=True)
    assert quiet.startswith("{\\fad(200,0)\\alpha&H70&\\fscx80\\fscy80}") and "&H0000E5FF" not in quiet


def test_build_ass_pop_quiet_line():
    audio = np.full(16000 * 4, 8000, dtype=np.int16)
    audio[16000 * 2:] = 500
    ass = build_ass([(0, 2000, "보통 목소리"), (2000, 4000, "작은 목소리")], layout=LANDSCAPE, audio=audio)
    normal, quiet = [line for line in ass.splitlines() if line.startswith("Dialogue:")]
    assert "\\alpha&H70&" not in normal and "\\alpha&H70&" in quiet


def test_build_ass_pop_scales_for_shorts():
    ass = build_ass([(0, 1000, "안녕")], layout=SHORTS)
    assert "Style: Default,Black Han Sans,62," in ass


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
    assert result.renderer_version == "ffmpeg-editor-pop-v2"


@pytest.mark.parametrize("font", list(SubtitleFont))
def test_every_font_has_file_and_license(font):
    filename, family, _ = _FONTS[font]
    assert (FONTS_DIR / filename).exists()
    assert any(FONTS_DIR.glob(f"OFL-{filename.split('-')[0]}.txt"))
    assert f"Style: Default,{family}," in build_ass([(0, 1000, "안녕")], SubtitleLook(font))