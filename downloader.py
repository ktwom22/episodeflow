import os
from pathlib import Path
import re
import shutil
from typing import Dict, List, Optional, Tuple
import uuid
from youtube_transcript_api import YouTubeTranscriptApi
import yt_dlp

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)


def extract_youtube_id(url: str) -> Optional[str]:
    patterns = [
        r"(?:v=|\/)([0-9A-Za-z_-]{11}).*",
        r"youtu\.be\/([0-9A-Za-z_-]{11})",
        r"shorts\/([0-9A-Za-z_-]{11})",
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None


def format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def find_binary(name: str) -> Optional[str]:
    found = shutil.which(name)
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    candidates = [
        Path(local_app) / "Microsoft" / "WinGet" / "Links" / f"{name}.exe",
        Path(program_files) / "FFmpeg" / "bin" / f"{name}.exe",
        Path(r"C:\ffmpeg\bin") / f"{name}.exe",
    ]
    for path in candidates:
        if path.exists():
            return str(path)
    winget_pkgs = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
    if winget_pkgs.exists():
        for match in winget_pkgs.rglob(f"{name}.exe"):
            return str(match)
    return None


def fetch_youtube_transcript(
    url: str,
) -> Optional[Tuple[str, Dict[str, Tuple[float, float]], List[dict]]]:
    """Fetches existing YouTube captions and returns (transcript, segment_map, raw_segments)."""
    video_id = extract_youtube_id(url)
    if not video_id:
        return None
    try:
        ytt_api = YouTubeTranscriptApi()
        transcript_list = ytt_api.fetch(video_id)
        lines: List[str] = []
        segment_map: Dict[str, Tuple[float, float]] = {}
        raw_segments: List[dict] = []
        for idx, entry in enumerate(transcript_list, start=1):
            start_sec = float(getattr(entry, "start", 0.0))
            duration = float(getattr(entry, "duration", 3.0))
            end_sec = start_sec + max(duration, 0.5)
            text = getattr(entry, "text", "").replace("\n", " ").strip()
            if text:
                seg_id = f"S{idx:04d}"
                segment_map[seg_id] = (start_sec, end_sec)
                raw_segments.append(
                    {
                        "start": round(start_sec, 3),
                        "end": round(end_sec, 3),
                        "text": text,
                    }
                )
                lines.append(
                    f"[{seg_id} | {format_timestamp(start_sec)} -> {format_timestamp(end_sec)}] {text}"
                )
        return ("\n".join(lines), segment_map, raw_segments) if lines else None
    except Exception:
        return None


def _base_ydl_opts(output_template: str) -> dict:
    opts = {
        "outtmpl": output_template,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "extractor_args": {
            "youtube": {
                "player_client": ["android", "web"],
            }
        },
    }
    ffmpeg_path = find_binary("ffmpeg")
    if ffmpeg_path:
        opts["ffmpeg_location"] = str(Path(ffmpeg_path).parent)
    return opts


def download_audio_from_url(url: str) -> str:
    file_id = uuid.uuid4().hex[:8]
    output_template = str(UPLOAD_DIR / f"yt_audio_{file_id}.%(ext)s")
    ydl_opts = _base_ydl_opts(output_template)
    ydl_opts["format"] = "bestaudio/best"
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        downloaded_path = ydl.prepare_filename(info)
    if not os.path.exists(downloaded_path):
        raise FileNotFoundError("Could not download audio from the provided URL.")
    return downloaded_path


def download_video_from_url(url: str) -> str:
    file_id = uuid.uuid4().hex[:8]
    output_template = str(UPLOAD_DIR / f"yt_video_{file_id}.%(ext)s")
    ydl_opts = _base_ydl_opts(output_template)
    ydl_opts["format"] = (
        "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
        "best[height<=720][ext=mp4]/best[ext=mp4]/best"
    )
    ydl_opts["merge_output_format"] = "mp4"
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        downloaded_path = ydl.prepare_filename(info)
    mp4_candidate = str(Path(downloaded_path).with_suffix(".mp4"))
    if os.path.exists(mp4_candidate):
        return mp4_candidate
    if os.path.exists(downloaded_path):
        return downloaded_path
    raise FileNotFoundError("Could not download video stream from the provided URL.")