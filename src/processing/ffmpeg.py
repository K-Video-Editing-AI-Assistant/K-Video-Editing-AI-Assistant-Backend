"""영상처리 담당: 승인된 구간을 잘라 이어 붙이고 자막을 합성합니다.

자막은 계획에 사용자 편집 자막(plan.subtitles)이 있으면 우선 사용하고, 없으면 Whisper 자막을 사용합니다.
"""

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Callable

import numpy as np

from core.errors import AppError, ErrorCode
from core.interfaces import VideoEditor
from core.keywords import matching_keyword_tokens, normalize_keyword_word
from core.models import (
    ApprovedEditPlan, PlanClip, PlanSubtitle, RenderResult, ShortsTemplate, SubtitleFont,
    TitleRunLine, Transcript, VideoAsset, new_id,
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


_REGULAR_FONTS = {
    SubtitleFont.SUNFLOWER: "Sunflower-Medium.ttf",
    SubtitleFont.NANUM_GOTHIC: "NanumGothic-Regular.ttf",
    SubtitleFont.NANUM_MYEONGJO: "NanumMyeongjo-Regular.ttf",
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

    @property
    def font_file(self) -> str:
        default_file = _FONTS[self.font][0]
        return default_file if self.bold else _REGULAR_FONTS.get(self.font, default_file)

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
_LOUD_DB = 5.0
_QUIET_DB = -8.0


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


def keyword_positions(words: list[SubtitleEvent], keywords: set[tuple[str, ...]]) -> dict[int, int]:
    raw = [word for _, _, word in words]
    positions: dict[int, int] = {}
    for start in range(len(raw)):
        for keyword in keywords:
            for offset, length in enumerate(matching_keyword_tokens(raw, start, keyword)):
                index = start + offset
                positions[index] = max(positions.get(index, 0), length)
    return positions


def word_levels(words: list[SubtitleEvent], audio: np.ndarray, rate: int = 16000) -> list[float]:
    levels = []
    for start, end, _ in words:
        chunk = audio[start * rate // 1000:end * rate // 1000]
        rms = float(np.sqrt(np.mean(chunk.astype(np.float64) ** 2))) if chunk.size else 0.0
        levels.append(20 * np.log10(rms + 1e-6))
    return levels


def _pop_dialogues(
    events: list[SubtitleEvent], max_chars: int, audio: np.ndarray | None, topics: tuple[str, ...] = (),
) -> list[str]:
    keywords = {tuple(map(normalize_keyword_word, topic.split())) for topic in topics}
    keywords = {keyword for keyword in keywords if keyword and all(keyword)}
    lines = []
    emphasized = {}
    words = []
    for event in events:
        event_lines = pop_lines([event], max_chars)
        event_words = [word for line in event_lines for word in line]
        emphasized.update((len(words) + index, length) for index, length in keyword_positions(event_words, keywords).items())
        words.extend(event_words)
        lines.extend(event_lines)

    levels = word_levels(words, audio) if audio is not None and audio.size and words else []
    median = float(np.median(levels)) if len(levels) >= 3 else None
    result = []
    index = 0
    for line in lines:
        parts = []
        for _, _, word in line:
            alpha = "00"
            if median is not None:
                relative_level = levels[index] - median
                alpha = "60" if relative_level <= _QUIET_DB else "20" if relative_level < _LOUD_DB else "00"
            normal = "{\\c&H00FFFFFF&}"
            length = emphasized.get(index, 0)
            offset = word.lower().find(normalize_keyword_word(word)) if length else 0
            text = _ass_text(word)
            if length and offset >= 0:
                text = (normal + _ass_text(word[:offset]) + f"{{\\c{_POP_COLOR}}}"
                        + _ass_text(word[offset:offset + length]) + normal + _ass_text(word[offset + length:]))
            else:
                text = normal + text
            parts.append(f"{{\\alpha&H{alpha}&}}" + text)
            index += 1
        text = "{\\fad(150,100)}" + " ".join(parts)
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
        f"{back},{-1 if look.bold and look.font in _REGULAR_FONTS else 0},{border},{outline},{shadow},{layout.align},20,20,{layout.margin_v}",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    max_chars = max(4, layout.pop_chars * 28 // look.size)
    return "\n".join(lines + _pop_dialogues(events, max_chars, audio, look.highlight)) + "\n"


def _ass_time(ms: int) -> str:
    cs = ms // 10
    hours, cs = divmod(cs, 360_000)
    minutes, cs = divmod(cs, 6_000)
    seconds, cs = divmod(cs, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{cs:02d}"


def _ass_text(text: str) -> str:
    text = text.replace("\\", "＼").replace("{", "(").replace("}", ")")
    return " ".join(text.split())


def title_filters(
    template: ShortsTemplate, title_lines: tuple[str, ...], skip: frozenset[int] = frozenset(),
    background: str | None = None,
) -> list[str]:
    colors = _TEMPLATES[template]["title"]
    bg = background or _TEMPLATES[template]["bg"]
    return [
        f"drawtext=fontfile=title.ttf:textfile=title_{i}.txt:expansion=none:fontsize={_TITLE_SIZE}"
        f":fontcolor={colors[i]}:borderw=2:bordercolor={bg}:x=(w-text_w)/2:y={_TITLE_Y[i]}"
        for i in range(len(title_lines)) if i not in skip
    ]


def _ass_rgb(rgb: str) -> str:
    hex_rgb = rgb[-6:]
    return f"&H00{hex_rgb[4:6]}{hex_rgb[2:4]}{hex_rgb[:2]}&"


def build_title_ass(template: ShortsTemplate, lines: tuple[TitleRunLine, ...], background: str) -> str:
    colors = _TEMPLATES[template]["title"]
    border = _ass_rgb(background).rstrip("&")
    script = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {SHORTS.width}",
        f"PlayResY: {SHORTS.height}", "WrapStyle: 2", "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, Bold, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV",
        f"Style: Title,Black Han Sans,{_TITLE_SIZE},&H00FFFFFF,{border},&H00000000,0,1,2,0,8,0,0,0",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for index, line in enumerate(lines):
        if not any(run.color for run in line):
            continue
        position = rf"{{\an8\pos({SHORTS.width // 2},{_TITLE_Y[index]})}}"
        parts = [position]
        for run in line:
            color = _ass_rgb(run.color or colors[index])
            # Keep spaces at color boundaries and escape ASS control characters.
            text = run.text.replace(chr(92), "＼").replace("{", "(").replace("}", ")").replace(" ", r"\h")
            parts.append(rf"{{\c{color}}}" + text)
        script.append("Dialogue: 0,0:00:00.00,9:59:59.99,Title,,0,0,0,," + "".join(parts))
    return "\n".join(script) + "\n"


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

    def __init__(self, report_stage: Callable[[str, int], None] | None = None):
        self.report_stage = report_stage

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
        if template is not None and plan.template_color is not None:
            background = "0x" + plan.template_color[1:]
        look = SubtitleLook.of(plan)
        box_color = _TEMPLATES[template]["box"] if template is not None else "&H50000000"
        output_path = Path(output_path).resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="ai-video-assistant-render-") as tmp:
            folder = Path(tmp)
            (folder / "fonts").mkdir()
            shutil.copyfile(FONTS_DIR / look.font_file, folder / "fonts" / look.font_file)
            titles: list[str] = []
            if template is not None and plan.title_lines:
                shutil.copyfile(TITLE_FONT, folder / "title.ttf")
                for i, line in enumerate(plan.title_lines):
                    (folder / f"title_{i}.txt").write_text(line.strip(), encoding="utf-8")
                colored_lines = frozenset(
                    index for index, line in enumerate(plan.title_line_runs or ()) if any(run.color for run in line)
                )
                titles = title_filters(template, plan.title_lines, colored_lines, background)
                if colored_lines and plan.title_line_runs is not None:
                    shutil.copyfile(TITLE_FONT, folder / "fonts" / TITLE_FONT.name)
                    (folder / "title.ass").write_text(
                        build_title_ass(template, plan.title_line_runs, background), encoding="utf-8",
                    )
                    titles.append("ass=title.ass:fontsdir=fonts")
            pieces = []
            total_ms = sum(clip.end_ms - clip.start_ms for clip in plan.clips)
            encoded_ms = 0
            last_progress = 5

            def report_encoding(out_time_us: int) -> None:
                nonlocal last_progress
                clip_ms = min(clip.end_ms - clip.start_ms, max(0, out_time_us) / 1000)
                progress = 5 + int(85 * (encoded_ms + clip_ms) / total_ms)
                if self.report_stage is not None and progress > last_progress:
                    self.report_stage("rendering", progress)
                    last_progress = progress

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
                self._run(cmd, folder, report_encoding if self.report_stage is not None else None)
                if not piece.exists() or piece.stat().st_size == 0:
                    raise AppError(ErrorCode.OUTPUT_INVALID, "추출 클립 파일이 생성되지 않았습니다.")
                pieces.append(piece)
                report_encoding((clip.end_ms - clip.start_ms) * 1000)
                encoded_ms += clip.end_ms - clip.start_ms
            manifest = folder / "concat.txt"
            manifest.write_text("".join(f"file '{p.name}'\n" for p in pieces), encoding="utf-8")
            if self.report_stage is not None:
                self.report_stage("merging", 95)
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
    def _run(
        args: list[str], cwd: Path, on_progress: Callable[[int], None] | None = None,
    ) -> None:
        """Do not invoke a shell or execute LLM-generated commands."""
        try:
            if on_progress is None:
                subprocess.run(args, capture_output=True, text=True, check=True, timeout=300, cwd=cwd)
            else:
                FFmpegVideoEditor._run_with_progress(args, cwd, on_progress)
        except (OSError, subprocess.SubprocessError) as exc:
            detail = getattr(exc, "stderr", "") or str(exc)
            raise AppError(ErrorCode.RENDER_FAILED, f"FFmpeg 실행 실패: {detail[-500:]}") from exc

    @staticmethod
    def _run_with_progress(args: list[str], cwd: Path, on_progress: Callable[[int], None]) -> None:
        command = [args[0], "-nostdin", "-progress", "pipe:1", *args[1:]]
        progress_path = cwd / "ffmpeg-progress.txt"
        with progress_path.open("wb") as output, progress_path.open("rb") as reader, tempfile.TemporaryFile() as errors:
            with subprocess.Popen(command, stdout=output, stderr=errors, cwd=cwd) as process:
                deadline = monotonic() + 300
                pending = b""
                try:
                    while True:
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(command, 300)
                        try:
                            process.wait(timeout=min(0.5, remaining))
                        except subprocess.TimeoutExpired:
                            pass
                        *lines, pending = (pending + reader.read()).split(b"\n")
                        for line in lines:
                            key, _, value = line.partition(b"=")
                            if key == b"out_time_us" and value.lstrip(b"-").isdigit():
                                on_progress(int(value))
                        if process.returncode is not None:
                            break
                finally:
                    if process.poll() is None:
                        process.kill()
                if process.returncode:
                    errors.seek(0)
                    raise subprocess.CalledProcessError(
                        process.returncode, command, stderr=errors.read().decode(errors="replace"),
                    )
