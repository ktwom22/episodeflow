from pathlib import Path
import subprocess
from typing import Dict, List, Optional, Tuple
import uuid

from downloader import find_binary, format_timestamp


def is_video_file(file_path: str) -> bool:
    return Path(file_path).suffix.lower() in {".mp4", ".mov", ".mkv", ".webm", ".avi"}


def _to_seconds(ts: str) -> float:
    parts = [float(p) for p in ts.strip().split(":")]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return parts[0]


def _format_srt_time(seconds: float) -> str:
    sec = max(0.0, seconds)
    hours = int(sec // 3600)
    minutes = int((sec % 3600) // 60)
    secs = int(sec % 60)
    millis = int(round((sec - int(sec)) * 1000))
    if millis == 1000:
        secs += 1
        millis = 0
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _build_clip_srt(
    segments: List[dict],
    clip_start: float,
    clip_end: float,
    srt_path: Path,
) -> bool:
    """Builds a time-shifted .srt file for all spoken segments overlapping [clip_start, clip_end]."""
    entries = []
    idx = 1
    for seg in segments:
        s_start = float(seg.get("start", 0.0))
        s_end = float(seg.get("end", 0.0))
        text = (seg.get("text") or "").strip()
        if not text or s_end <= clip_start or s_start >= clip_end:
            continue
        rel_start = max(0.0, s_start - clip_start)
        rel_end = min(clip_end - clip_start, s_end - clip_start)
        if rel_end - rel_start < 0.15:
            continue
        entries.append(
            f"{idx}\n{_format_srt_time(rel_start)} --> {_format_srt_time(rel_end)}\n{text}\n"
        )
        idx += 1

    if not entries:
        return False

    srt_path.write_text("\n".join(entries), encoding="utf-8")
    return True


def slice_single_clip(
    video_path: str,
    start_sec: float,
    end_sec: float,
    title: str,
    hook: str,
    output_dir: Path,
    prefix: str = "clip",
    burn_captions: bool = False,
    segments: Optional[List[dict]] = None,
) -> Optional[dict]:
    """Slices one frame-accurate MP4 clip with optional burned-in social captions."""
    output_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_bin = find_binary("ffmpeg") or "ffmpeg"

    clean_start = max(0.0, start_sec)
    duration = end_sec - clean_start
    if duration <= 1.5:
        return None

    uid = uuid.uuid4().hex[:8]
    filename = f"{prefix}_{uid}.mp4"
    out_path = output_dir / filename
    srt_path = output_dir / f"sub_{uid}.srt"

    has_subs = False
    if burn_captions and segments:
        has_subs = _build_clip_srt(segments, clean_start, end_sec, srt_path)

    coarse_seek = max(0.0, clean_start - 5.0)
    fine_seek = clean_start - coarse_seek

    cmd = [
        ffmpeg_bin,
        "-y",
        "-ss",
        f"{coarse_seek:.3f}",
        "-i",
        video_path,
        "-ss",
        f"{fine_seek:.3f}",
        "-t",
        f"{duration:.3f}",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
    ]

    if has_subs:
        escaped_srt = str(srt_path.resolve()).replace("\\", "/").replace(":", "\\:")
        style = (
            "FontName=Arial,FontSize=20,Bold=1,PrimaryColour=&H00FFFFFF,"
            "OutlineColour=&H00000000,BackColour=&H80000000,BorderStyle=1,"
            "Outline=2,Shadow=1,Alignment=2,MarginV=28"
        )
        cmd.extend(["-vf", f"subtitles='{escaped_srt}':force_style='{style}'"])

    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
    )

    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if out_path.exists():
            return {
                "title": title,
                "hook": hook,
                "start_time": format_timestamp(clean_start),
                "end_time": format_timestamp(end_sec),
                "url": f"/static/clips/{filename}",
                "filename": filename,
                "is_custom": prefix == "custom",
                "has_captions": has_subs,
            }
    except Exception:
        return None
    finally:
        if srt_path.exists():
            srt_path.unlink()
    return None


def extract_video_clips(
    video_path: str,
    clips: list,
    output_dir: Path,
    segment_map: Optional[Dict[str, Tuple[float, float]]] = None,
    max_clips: int = 5,
    burn_captions: bool = False,
    segments: Optional[List[dict]] = None,
) -> List[dict]:
    """Slices up to `max_clips` highlight clips aligned to sentence boundaries."""
    generated_clips = []
    segment_map = segment_map or {}

    for clip in clips[:max_clips]:
        start_id = getattr(clip, "start_segment_id", "").strip("[] ")
        end_id = getattr(clip, "end_segment_id", "").strip("[] ")

        if start_id in segment_map and end_id in segment_map:
            raw_start = segment_map[start_id][0]
            raw_end = segment_map[end_id][1]
        else:
            raw_start = _to_seconds(clip.start_time)
            raw_end = _to_seconds(clip.end_time)

        sliced = slice_single_clip(
            video_path=video_path,
            start_sec=max(0.0, raw_start - 0.30),
            end_sec=raw_end + 0.50,
            title=clip.title,
            hook=clip.hook,
            output_dir=output_dir,
            prefix="clip",
            burn_captions=burn_captions,
            segments=segments,
        )
        if sliced:
            generated_clips.append(sliced)

    return generated_clips