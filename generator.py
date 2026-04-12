"""Kokoro TTS pipeline for audiobook generation."""

import json
import logging
import os
import queue
import re
import tempfile
import time
from pathlib import Path
from typing import List, Optional

import numpy as np
import soundfile as sf
import torch

from config import Voice, VOICE_SAMPLE_TEXT
from extractors import Chapter

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Device selection
# ---------------------------------------------------------------------------

def _get_device() -> str:
    if torch.backends.mps.is_available():
        return "mps"
    return "cpu"


# ---------------------------------------------------------------------------
# Text chunking
# ---------------------------------------------------------------------------

def _split_into_chunks(text: str, max_chars: int = 500) -> List[str]:
    """Split text into chunks of at most max_chars characters, breaking at
    sentence boundaries where possible."""
    if len(text) <= max_chars:
        return [text]

    # Try to split on sentence boundaries: ., !, ?
    # Then on commas, then on spaces.
    chunks: List[str] = []
    remaining = text

    while len(remaining) > max_chars:
        # Look for a sentence boundary within the window
        window = remaining[:max_chars]

        # Try sentence-ending punctuation (searching backward from end of window)
        split_pos = -1
        for punct in [".", "!", "?"]:
            pos = window.rfind(punct)
            if pos > max_chars // 2:  # Don't split too early
                split_pos = max(split_pos, pos)

        if split_pos == -1:
            # Fall back to comma
            pos = window.rfind(",")
            if pos > max_chars // 3:
                split_pos = pos

        if split_pos == -1:
            # Fall back to space
            pos = window.rfind(" ")
            if pos > 0:
                split_pos = pos

        if split_pos == -1:
            # Hard break
            split_pos = max_chars - 1

        chunk = remaining[: split_pos + 1].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_pos + 1 :].strip()

    if remaining:
        chunks.append(remaining)

    return chunks


# ---------------------------------------------------------------------------
# Timestamp building
# ---------------------------------------------------------------------------

def _build_word_timestamps(
    grapheme_segments: List[str], audio_arrays: List[np.ndarray], sample_rate: int
) -> List[dict]:
    """Build word-level timestamps from Kokoro grapheme segments and audio arrays.

    Each grapheme segment corresponds to one audio array. We distribute the
    words in each segment evenly across the audio duration for that segment,
    then accumulate time offsets across segments.
    """
    words_with_times: List[dict] = []
    current_time = 0.0

    for grapheme, audio in zip(grapheme_segments, audio_arrays):
        if audio is None or len(audio) == 0:
            continue

        duration = len(audio) / sample_rate

        # Split grapheme into words (preserve punctuation attached to words)
        raw_words = grapheme.split()
        if not raw_words:
            current_time += duration
            continue

        time_per_word = duration / len(raw_words)

        for word in raw_words:
            word_start = current_time
            word_end = current_time + time_per_word
            words_with_times.append(
                {"word": word, "start": round(word_start, 3), "end": round(word_end, 3)}
            )
            current_time += time_per_word

    return words_with_times


# ---------------------------------------------------------------------------
# Core audio generation
# ---------------------------------------------------------------------------

def _generate_chapter_audio(
    pipeline,
    voice_id: str,
    text: str,
    sample_rate: int = 24000,
) -> tuple[np.ndarray, List[str], List[np.ndarray]]:
    """Run TTS pipeline on text, return (full_audio, grapheme_segments, audio_arrays)."""
    chunks = _split_into_chunks(text, max_chars=500)

    all_audio: List[np.ndarray] = []
    grapheme_segments: List[str] = []
    audio_arrays: List[np.ndarray] = []

    for chunk in chunks:
        if not chunk.strip():
            continue

        try:
            # KPipeline yields (graphemes, phonemes, audio) tuples
            for result in pipeline(chunk, voice=voice_id):
                if isinstance(result, tuple) and len(result) == 3:
                    gs, ps, audio = result
                elif hasattr(result, "graphemes") and hasattr(result, "audio"):
                    gs = result.graphemes
                    audio = result.audio
                else:
                    # Try to unpack as best we can
                    try:
                        gs, _, audio = result
                    except Exception:
                        gs = chunk
                        audio = result if isinstance(result, np.ndarray) else np.array([])

                if audio is not None and len(audio) > 0:
                    audio_arr = np.array(audio, dtype=np.float32)
                    all_audio.append(audio_arr)
                    grapheme_segments.append(gs if gs else chunk)
                    audio_arrays.append(audio_arr)

        except Exception as e:
            logger.warning(f"TTS chunk failed: {e!r} — chunk: {chunk[:60]!r}")
            continue

    if not all_audio:
        # Return silence if nothing was generated
        silence = np.zeros(sample_rate, dtype=np.float32)
        return silence, [], []

    full_audio = np.concatenate(all_audio, axis=0)
    return full_audio, grapheme_segments, audio_arrays


def _save_mp3(audio: np.ndarray, sample_rate: int, mp3_path: str) -> None:
    """Save numpy audio array as MP3 via WAV intermediate."""
    from pydub import AudioSegment

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp_path = tmp.name

    try:
        sf.write(tmp_path, audio, sample_rate)
        seg = AudioSegment.from_wav(tmp_path)
        seg.export(mp3_path, format="mp3", bitrate="128k")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Voice sample generation
# ---------------------------------------------------------------------------

def generate_voice_sample(voice: Voice, output_path: str) -> None:
    """Generate a short WAV voice sample and save it to output_path."""
    from kokoro import KPipeline

    device = _get_device()
    pipeline = KPipeline(lang_code=voice.lang_code, device=device)

    audio_parts: List[np.ndarray] = []
    for result in pipeline(VOICE_SAMPLE_TEXT, voice=voice.kokoro_voice):
        try:
            if isinstance(result, tuple) and len(result) >= 3:
                _, _, audio = result
            elif hasattr(result, "audio"):
                audio = result.audio
            else:
                audio = result
            if audio is not None and len(audio) > 0:
                audio_parts.append(np.array(audio, dtype=np.float32))
        except Exception as e:
            logger.warning(f"Voice sample chunk failed: {e!r}")

    if not audio_parts:
        logger.error(f"No audio generated for voice sample {voice.id}")
        return

    full_audio = np.concatenate(audio_parts, axis=0)
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    sf.write(output_path, full_audio, 24000)
    logger.info(f"Voice sample saved: {output_path}")


# ---------------------------------------------------------------------------
# Slug helpers
# ---------------------------------------------------------------------------

def _make_slug(title: str) -> str:
    """Convert a book title to a URL-safe slug."""
    slug = title.lower()
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"\s+", "-", slug.strip())
    slug = re.sub(r"-+", "-", slug)
    return slug


# ---------------------------------------------------------------------------
# Main generation pipeline
# ---------------------------------------------------------------------------

def generate_audiobook(
    chapters: List[Chapter],
    voice: Voice,
    slug: str,
    title: str,
    output_dir: str,
    log_queue: queue.Queue,
    r2_public_url: str,
) -> str:
    """Generate audio for all chapters and write output structure.

    Returns the path to manifest.json.
    """
    from kokoro import KPipeline

    def log(msg: str) -> None:
        logger.info(msg)
        try:
            log_queue.put_nowait(msg)
        except Exception:
            pass

    book_dir = Path(output_dir) / slug
    audio_dir = book_dir / "audio"
    timestamps_dir = book_dir / "timestamps"
    text_dir = book_dir / "text"

    for d in [audio_dir, timestamps_dir, text_dir]:
        d.mkdir(parents=True, exist_ok=True)

    device = _get_device()
    log(f"Initializing Kokoro TTS (device={device}, voice={voice.kokoro_voice})")

    pipeline = KPipeline(lang_code=voice.lang_code, device=device)
    sample_rate = 24000

    # Track throughput for ETA estimation
    total_words = sum(len(ch.text.split()) for ch in chapters)
    processed_words = 0
    start_time = time.time()

    manifest_chapters = []
    all_chapters_text = []

    for chapter in chapters:
        chapter_num = chapter.index
        chapter_id = f"chapter_{chapter_num:02d}"
        log(f"Processing {chapter.title} ({len(chapter.text.split())} words)...")

        try:
            audio, grapheme_segs, audio_arrays = _generate_chapter_audio(
                pipeline, voice.kokoro_voice, chapter.text, sample_rate
            )

            duration_seconds = len(audio) / sample_rate

            # Build word-level timestamps
            words = _build_word_timestamps(grapheme_segs, audio_arrays, sample_rate)

            # Save MP3
            mp3_path = str(audio_dir / f"{chapter_id}.mp3")
            _save_mp3(audio, sample_rate, mp3_path)

            # Save timestamps JSON
            ts_data = {
                "chapter": chapter_num,
                "title": chapter.title,
                "duration_seconds": round(duration_seconds, 2),
                "words": words,
            }
            ts_path = timestamps_dir / f"{chapter_id}_timestamps.json"
            with open(ts_path, "w", encoding="utf-8") as f:
                json.dump(ts_data, f, ensure_ascii=False, indent=2)

            # Accumulate for manifest
            word_count = len(chapter.text.split())
            processed_words += word_count

            # ETA calculation
            elapsed = time.time() - start_time
            wps = processed_words / elapsed if elapsed > 0 else 1
            remaining_words = total_words - processed_words
            eta_seconds = remaining_words / wps if wps > 0 else 0
            eta_str = f"{int(eta_seconds // 60)}m {int(eta_seconds % 60)}s"

            log(
                f"Completed {chapter.title}: {duration_seconds:.1f}s audio, "
                f"{word_count} words. ETA: {eta_str}"
            )

            manifest_chapters.append(
                {
                    "index": chapter_num,
                    "title": chapter.title,
                    "audio_url": f"{r2_public_url}/{slug}/audio/{chapter_id}.mp3",
                    "timestamps_url": f"{r2_public_url}/{slug}/timestamps/{chapter_id}_timestamps.json",
                    "word_count": word_count,
                    "duration_seconds": round(duration_seconds, 2),
                }
            )

            all_chapters_text.append(
                {"index": chapter_num, "title": chapter.title, "text": chapter.text}
            )

        except Exception as e:
            log(f"ERROR processing {chapter.title}: {e!r} — skipping chapter")
            logger.exception(f"Chapter generation failed: {chapter.title}")
            continue

    # Save chapters.json
    chapters_json_path = text_dir / "chapters.json"
    with open(chapters_json_path, "w", encoding="utf-8") as f:
        json.dump(all_chapters_text, f, ensure_ascii=False, indent=2)

    # Save manifest.json
    from datetime import datetime, timezone

    manifest = {
        "title": title,
        "slug": slug,
        "voice_id": voice.id,
        "voice_name": voice.name,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_chapters": len(manifest_chapters),
        "chapters": manifest_chapters,
    }

    manifest_path = book_dir / "manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    log(f"Generation complete. Output: {book_dir}")
    return str(manifest_path)
