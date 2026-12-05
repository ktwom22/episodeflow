from pathlib import Path
from typing import Dict, List, Tuple
from faster_whisper import WhisperModel

from downloader import format_timestamp

_MODEL_CACHE: Dict[str, WhisperModel] = {}


def get_whisper_model(model_size: str = "base") -> WhisperModel:
    if model_size not in _MODEL_CACHE:
        _MODEL_CACHE[model_size] = WhisperModel(
            model_size, device="cpu", compute_type="int8"
        )
    return _MODEL_CACHE[model_size]


def transcribe_audio(
    file_path: str, model_size: str = "base"
) -> Tuple[str, Dict[str, Tuple[float, float]], List[dict]]:
    """
    Transcribes audio/video with word-level timestamps and groups words
    at natural sentence boundaries so video clips never cut mid-sentence.
    Returns (formatted_transcript, segment_map, raw_segments).
    """
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Audio file not found: {file_path}")

    model = get_whisper_model(model_size)
    segments, _ = model.transcribe(
        str(path),
        beam_size=5,
        vad_filter=True,
        word_timestamps=True,
    )

    lines: List[str] = []
    segment_map: Dict[str, Tuple[float, float]] = {}
    raw_segments: List[dict] = []
    seg_idx = 1

    current_words: List[str] = []
    block_start: float | None = None
    block_end: float = 0.0

    def flush_block() -> None:
        nonlocal seg_idx, current_words, block_start, block_end
        if not current_words or block_start is None:
            return
        text = " ".join(current_words).strip()
        if text:
            seg_id = f"S{seg_idx:04d}"
            segment_map[seg_id] = (block_start, block_end)
            raw_segments.append(
                {
                    "start": round(float(block_start), 3),
                    "end": round(float(block_end), 3),
                    "text": text,
                }
            )
            lines.append(
                f"[{seg_id} | {format_timestamp(block_start)} -> {format_timestamp(block_end)}] {text}"
            )
            seg_idx += 1
        current_words = []
        block_start = None

    for seg in segments:
        words = getattr(seg, "words", None) or []
        if not words:
            clean_text = seg.text.strip()
            if clean_text:
                seg_id = f"S{seg_idx:04d}"
                segment_map[seg_id] = (seg.start, seg.end)
                raw_segments.append(
                    {
                        "start": round(float(seg.start), 3),
                        "end": round(float(seg.end), 3),
                        "text": clean_text,
                    }
                )
                lines.append(
                    f"[{seg_id} | {format_timestamp(seg.start)} -> {format_timestamp(seg.end)}] {clean_text}"
                )
                seg_idx += 1
            continue

        for w in words:
            token = w.word.strip()
            if not token:
                continue
            if block_start is None:
                block_start = w.start
            current_words.append(token)
            block_end = w.end

            ends_sentence = token[-1] in ".!?"
            duration = block_end - block_start
            if (ends_sentence and duration >= 3.0) or duration >= 12.0:
                flush_block()

    flush_block()

    if not lines:
        raise ValueError("No spoken dialogue could be detected in this file.")

    return "\n".join(lines), segment_map, raw_segments