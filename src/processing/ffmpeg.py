"""영상처리 담당: 승인된 구간을 잘라 이어 붙이고 자막을 합성합니다.

자막은 계획에 사용자 편집 자막(plan.subtitles)이 있으면 우선 사용하고, 없으면 Whisper 자막을 사용합니다.
"""

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from core.errors import AppError, ErrorCode
from core.interfaces import VideoEditor
from core.models import (
    ApprovedEditPlan, PlanClip, PlanSubtitle, RenderResult, ShortsTemplate, SubtitleFont,
    Transcript, VideoAsset, new_id,
)
from processing.files import probe_video

SubtitleEvent = tuple[int, int, str]

FONTS_DIR = Path(__file__).resolve().parent / "fonts"
TITLE_FONT = FONTS_DIR / "BlackHanSans-Regular.ttf"
_FONTS = {
    SubtitleFont.BLACK_HAN_SANS: ("BlackHanSans-Regular.ttf", "Black Han Sans", 1.0),
    SubtitleFont.DO_HYEON: ("DoHyeon-Regular.ttf", "Do Hyeon", 0.95),
    SubtitleFont.JUA: ("Jua-Regular.ttf", "Jua", 0.98),
    SubtitleFont.SUNFLOWER: ("Sunflower-Bold.ttf", "Sunflower", 0.78),
    SubtitleFont.BAGEL: ("BagelFatOne-Regular.ttf", "Bagel Fat One", 1.24),
    SubtitleFont.GOWUN_DODUM: ("GowunDodum-Regular.ttf", "Gowun Dodum", 1.17),
    SubtitleFont.NANUM_GOTHIC: ("NanumGothic-Bold.ttf", "NanumGothic", 0.86),
    SubtitleFont.NANUM_MYEONGJO: ("NanumMyeongjo-Bold.ttf", "NanumMyeongjo", 0.91),
}


@dataclass(frozen=True)
class Layout:
    width: int
    height: int
    scale: float
    margin_v: int
    pop_chars: int
    align: int = 2


@dataclass(frozen=True)
class SubtitleLook:
    font: SubtitleFont = SubtitleFont.BLACK_HAN_SANS
    size: int = 28
    bold: bool = False
    box: bool = False
    highlight: tuple[str, ...] = ()

    @classmethod
    def of(cls, plan: ApprovedEditPlan) -> "SubtitleLook":
        return cls(plan.subtitle_font, plan.subtitle_size, plan.subtitle_bold, plan.subtitle_box, plan.highlight_words)


LANDSCAPE = Layout(640, 360, 1.0, 18, 16)
SHORTS = Layout(720, 1280, 1.65, (1280 + 720 * 9 // 16) // 2 + 30, 13, align=8)

_TEMPLATES = {
    ShortsTemplate.BLACK: dict(bg="0x000000", title=("0xFFFFFF", "0xFFE500"), box="&H80FFFFFF"),
    ShortsTemplate.WHITE: dict(bg="0xFFFFFF", title=("0x000000", "0xE61E1E"), box="&H50000000"),
    ShortsTemplate.NAVY: dict(bg="0x14213D", title=("0xFFFFFF", "0xFFE500"), box="&H80FFFFFF"),
}
_TITLE_SIZE = 72
_TITLE_Y = (245, 330)

_POP_COLOR = "&H002E4DFF&"
_POP_SCALE = 140
_LOUD_LINE_SCALE = 115
_QUIET_COLOR = "&H00E0C4A8&"
_QUIET_SCALE = 65
_POP_MAX = 2
_LOUD_DB = 5.0
_LOUD_LINE_DB = 5.0
_QUIET_DB = -8.0
_EMPHASIS_PREFIX = (
    "대박", "진짜", "완전", "최고", "정말", "엄청", "미쳤", "역대급", "레전드",
    "최악", "충격", "소름", "감동", "놀라", "신기", "인생", "무조건", "절대",
    "강추", "꿀팁", "필수", "짱", "장난아니", "어마어마", "실화",
)
_EMPHASIS_EXACT = {"와", "우와", "헐", "오", "세상에", "어머", "대애박"}
_PUNCT = "!?.,~…\"'"


def subtitle_events(clip: PlanClip, transcript: Transcript | None) -> list[SubtitleEvent]:
    if transcript is None:
        return []
    return _slice(((s.start_ms, s.end_ms, s.text) for s in transcript.segments),
                  clip.start_ms, clip.end_ms)


def edited_subtitle_events(
    clips: tuple[PlanClip, ...], subtitles: tuple[PlanSubtitle, ...],
) -> list[list[SubtitleEvent]]:
    result = []
    offset = 0
    for clip in clips:
        length = clip.end_ms - clip.start_ms
        result.append(_slice(((s.start_ms, s.end_ms, s.text) for s in subtitles),
                             offset, offset + length))
        offset += length
    return result


def _slice(items, start_ms: int, end_ms: int) -> list[SubtitleEvent]:
    events = []
    for item_start, item_end, text in items:
        start = max(item_start, start_ms)
        end = min(item_end, end_ms)
        if start < end:
            events.append((start - start_ms, end - start_ms, text))
    return events


def split_words(start: int, end: int, text: str) -> list[SubtitleEvent]:
    words = text.split()
    total = sum(len(w) for w in words)
    if not total:
        return []
    result = []
    used = 0
    for word in words:
        word_start = start + (end - start) * used // total
        used += len(word)
        result.append((word_start, start + (end - start) * used // total, word))
    return result


def pop_lines(events: list[SubtitleEvent], max_chars: int) -> list[list[SubtitleEvent]]:
    lines = []
    for start, end, text in events:
        current: list[SubtitleEvent] = []
        for word in split_words(start, end, text):
            if current and sum(len(w[2]) + 1 for w in current) + len(word[2]) > max_chars:
                lines.append(current)
                current = []
            current.append(word)
        if current:
            lines.append(current)
    return lines


def topic_tokens(highlight: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(token for phrase in highlight for token in phrase.split() if len(token) >= 2)


def is_emphasis(word: str, topics: tuple[str, ...] = ()) -> bool:
    core = word.strip(_PUNCT)
    return (
        word.endswith("!")
        or core in _EMPHASIS_EXACT
        or core.startswith(_EMPHASIS_PREFIX)
        or (bool(topics) and core.lower().startswith(tuple(t.lower() for t in topics)))
    )


def word_levels(words: list[SubtitleEvent], audio: np.ndarray, rate: int = 16000) -> list[float]:
    levels = []
    for start, end, _ in words:
        chunk = audio[start * rate // 1000:end * rate // 1000]
        rms = float(np.sqrt(np.mean(chunk.astype(np.float64) ** 2))) if chunk.size else 0.0
        levels.append(20 * np.log10(rms + 1e-6))
    return levels


def pick_emphasis(line: list[SubtitleEvent], loud: list[float], topics: tuple[str, ...] = ()) -> set[int]:
    ranked = sorted(range(len(line)), key=lambda i: (not is_emphasis(line[i][2], topics), -loud[i]))
    chosen = {i for i in ranked if is_emphasis(line[i][2], topics) or loud[i] >= _LOUD_DB}
    return set(sorted(chosen, key=ranked.index)[:_POP_MAX])


def pop_text(
    words: list[str], emphasized: set[int], quiet: bool = False, loud_line: bool = False,
) -> str:
    if quiet:
        return (f"{{\\fad(200,120)\\alpha&H60&\\c{_QUIET_COLOR}\\fscx{_QUIET_SCALE}\\fscy{_QUIET_SCALE}}}"
                + " ".join(_ass_text(w) for w in words))
    base = _LOUD_LINE_SCALE if loud_line else 100
    parts = []
    for i, word in enumerate(words):
        if i in emphasized:
            size, color = _POP_SCALE, _POP_COLOR
        else:
            size, color = base, "&H00FFFFFF&"
        start = size * 92 // 100
        parts.append(f"{{\\c{color}\\fscx{start}\\fscy{start}\\t(0,180,\\fscx{size}\\fscy{size})}}"
                     + _ass_text(word))
    return "{\\fad(150,100)}" + " ".join(parts)


def _pop_dialogues(
    events: list[SubtitleEvent], max_chars: int, audio: np.ndarray | None, topics: tuple[str, ...] = (),
) -> list[str]:
    lines = pop_lines(events, max_chars)
    words = [w for line in lines for w in line]
    levels = word_levels(words, audio) if audio is not None and audio.size and words else []
    median = float(np.median(levels)) if len(levels) >= 3 else None
    result = []
    index = 0
    for line in lines:
        loud = [levels[index + i] - median if median is not None else 0.0 for i in range(len(line))]
        index += len(line)
        average = sum(loud) / len(loud)
        quiet = median is not None and average <= _QUIET_DB
        loud_line = median is not None and average >= _LOUD_LINE_DB
        emphasized = set() if quiet else pick_emphasis(line, loud, topics)
        text = pop_text([w[2] for w in line], emphasized, quiet, loud_line)
        result.append(f"Dialogue: 0,{_ass_time(line[0][0])},{_ass_time(line[-1][1])},Default,,0,0,0,,{text}")
    return result


def build_ass(
    events: list[SubtitleEvent], look: SubtitleLook = SubtitleLook(), layout: Layout = LANDSCAPE,
    audio: np.ndarray | None = None, box_color: str = "&H50000000",
) -> str:
    _, family, fit = _FONTS[look.font]
    ratio = look.size / 28 * layout.scale
    outline = f"{3 * ratio:g}"
    shadow = f"{(6 if look.box else 1.5) * ratio:g}"
    border = 4 if look.box else 1
    back = box_color if look.box else "&H64000000"
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {layout.width}",
        f"PlayResY: {layout.height}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, Bold, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV",
        f"Style: Default,{family},{round(look.size * fit * layout.scale)},&H00FFFFFF,&H00151515,"
        f"{back},{-1 if look.bold else 0},{border},{outline},{shadow},{layout.align},20,20,{layout.margin_v}",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    max_chars = max(4, layout.pop_chars * 28 // look.size)
    return "\n".join(lines + _pop_dialogues(events, max_chars, audio, topic_tokens(look.highlight))) + "\n"


def _ass_time(ms: int) -> str:
    cs = ms // 10
    hours, cs = divmod(cs, 360_000)
    minutes, cs = divmod(cs, 6_000)
    seconds, cs = divmod(cs, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{cs:02d}"


def _ass_text(text: str) -> str:
    text = text.replace("\\", "＼").replace("{", "(").replace("}", ")")
    return " ".join(text.split())


def title_filters(template: ShortsTemplate, title_lines: tuple[str, ...]) -> list[str]:
    colors = _TEMPLATES[template]["title"]
    bg = _TEMPLATES[template]["bg"]
    return [
        f"drawtext=fontfile=title.ttf:textfile=title_{i}.txt:expansion=none:fontsize={_TITLE_SIZE}"
        f":fontcolor={colors[i]}:borderw=2:bordercolor={bg}:x=(w-text_w)/2:y={_TITLE_Y[i]}"
        for i in range(len(title_lines))
    ]


def _clip_audio(video: VideoAsset, clip: PlanClip) -> np.ndarray | None:
    try:
        result = subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-ss", f"{clip.start_ms / 1000:.3f}", "-t", f"{(clip.end_ms - clip.start_ms) / 1000:.3f}",
            "-i", str(Path(video.source_path).resolve()),
            "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-",
        ], capture_output=True, check=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        return None
    return np.frombuffer(result.stdout, dtype=np.int16)


class FFmpegVideoEditor(VideoEditor):
    VERSION = "ffmpeg-editor-pop-v3"

    def render(
        self, videos: tuple[VideoAsset, ...], transcripts: tuple[Transcript, ...],
        plan: ApprovedEditPlan, output_path: Path,
    ) -> RenderResult:
        by_id = {video.id: video for video in videos}
        transcript_by_video = {t.video_id: t for t in transcripts if t is not None}
        if not plan.clips or any(clip.video_id not in by_id for clip in plan.clips):
            raise AppError(ErrorCode.INVALID_PLAN, "편집 계획의 원본 영상이 없습니다.")
        if plan.subtitles is not None:
            events_by_clip = edited_subtitle_events(plan.clips, plan.subtitles)
        else:
            events_by_clip = [
                subtitle_events(clip, transcript_by_video.get(clip.video_id)) for clip in plan.clips
            ]
        template = plan.shorts_template
        layout = SHORTS if template is not None else LANDSCAPE
        background = _TEMPLATES[template]["bg"] if template is not None else "0x000000"
        look = SubtitleLook.of(plan)
        box_color = _TEMPLATES[template]["box"] if template is not None else "&H50000000"
        output_path = Path(output_path).resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="ai-video-assistant-render-") as tmp:
            folder = Path(tmp)
            (folder / "fonts").mkdir()
            shutil.copyfile(FONTS_DIR / _FONTS[look.font][0], folder / "fonts" / _FONTS[look.font][0])
            titles: list[str] = []
            if template is not None and plan.title_lines:
                shutil.copyfile(TITLE_FONT, folder / "title.ttf")
                for i, line in enumerate(plan.title_lines):
                    (folder / f"title_{i}.txt").write_text(line.strip(), encoding="utf-8")
                titles = title_filters(template, plan.title_lines)
            pieces = []
            for index, clip in enumerate(plan.clips):
                video = by_id[clip.video_id]
                if clip.end_ms > video.duration_ms:
                    raise AppError(ErrorCode.INVALID_PLAN, "클립 시간이 원본 영상을 초과합니다.")
                w, h = layout.width, layout.height
                video_filter = ",".join([
                    f"scale={w}:{h}:force_original_aspect_ratio=decrease",
                    f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color={background}",
                    "fps=30", "format=yuv420p", *titles,
                ])
                events = events_by_clip[index]
                if events:
                    audio = _clip_audio(video, clip) if video.has_audio else None
                    subtitle_name = f"sub_{index:04d}.ass"
                    (folder / subtitle_name).write_text(build_ass(events, look, layout, audio, box_color), encoding="utf-8")
                    video_filter += f",ass={subtitle_name}:fontsdir=fonts"

                duration = (clip.end_ms - clip.start_ms) / 1000
                piece = folder / f"piece_{index:04d}.mp4"
                cmd = [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", f"{clip.start_ms / 1000:.3f}", "-i", str(Path(video.source_path).resolve()),
                ]
                if not video.has_audio:
                    cmd.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])
                cmd.extend(["-t", f"{duration:.3f}", "-map", "0:v:0",
                            "-map", "0:a:0" if video.has_audio else "1:a:0",
                            "-vf", video_filter,
                            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                            "-ar", "44100", "-ac", "2", "-movflags", "+faststart", str(piece)])
                self._run(cmd, folder)
                if not piece.exists() or piece.stat().st_size == 0:
                    raise AppError(ErrorCode.OUTPUT_INVALID, "추출 클립 파일이 생성되지 않았습니다.")
                pieces.append(piece)
            manifest = folder / "concat.txt"
            manifest.write_text("".join(f"file '{p.name}'\n" for p in pieces), encoding="utf-8")
            self._run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "concat", "-safe", "0", "-i", str(manifest),
                "-c", "copy", "-movflags", "+faststart", str(output_path),
            ], folder)
        duration_ms, _ = probe_video(output_path)
        return RenderResult(
            id=new_id(), project_id=plan.project_id, plan_id=plan.id,
            plan_version=plan.version, output_path=output_path, duration_ms=duration_ms,
            used_clip_ids=tuple(clip.id for clip in plan.clips),
            renderer_version=self.VERSION, is_stub=False,
        )

    @staticmethod
    def _run(args: list[str], cwd: Path) -> None:
        """Do not invoke a shell or execute LLM-generated commands."""
        try:
            subprocess.run(args, capture_output=True, text=True, check=True, timeout=300, cwd=cwd)
        except (OSError, subprocess.SubprocessError) as exc:
            detail = getattr(exc, "stderr", "") or str(exc)
            raise AppError(ErrorCode.RENDER_FAILED, f"FFmpeg 실행 실패: {detail[-500:]}") from exc