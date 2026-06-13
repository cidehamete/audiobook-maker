"""Kokoro TTS pipeline for audiobook generation."""

import json
import logging
import math
import os
import queue
import re
import tempfile
import time
import unicodedata
import warnings
from pathlib import Path
from typing import List, Optional

import nltk
import numpy as np
import soundfile as sf
import torch

from config import Voice, VOICE_SAMPLE_TEXT
from extractors import Chapter

# Download punkt tokenizer data if not already present
try:
    nltk.data.find("tokenizers/punkt_tab")
except LookupError:
    nltk.download("punkt_tab", quiet=True)

logger = logging.getLogger(__name__)

EXPORT_TARGET_DBFS = -19.5
EXPORT_MAX_GAIN_DB = 4.0
EXPORT_MP3_BITRATE = "96k"
EXPORT_LOW_PASS_HZ = 10500
KOKORO_REPO_ID = "hexgrad/Kokoro-82M"

warnings.filterwarnings(
    "ignore",
    message=r".*dropout option adds dropout after all but last recurrent layer.*",
    category=UserWarning,
)
warnings.filterwarnings(
    "ignore",
    message=r".*torch\.nn\.utils\.weight_norm is deprecated.*",
    category=FutureWarning,
)

# ---------------------------------------------------------------------------
# Device selection
# ---------------------------------------------------------------------------

def _get_device() -> str:
    if torch.cuda.is_available():
        return "cuda"
    if torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def _apply_mps_optimizations(pipeline) -> object:
    """Log that MPS (Metal) is active. Kokoro already benefits from the MPS
    backend automatically — replacing pipeline.model with a torch.compile()
    wrapper causes KModel.__len__ to be called internally, which raises a
    TypeError and silently breaks every TTS chunk."""
    logger.info("MPS (Metal) backend active — Kokoro will use GPU acceleration automatically.")
    return pipeline


# ---------------------------------------------------------------------------
# Text chunking
# ---------------------------------------------------------------------------

def _split_into_chunks(text: str, max_chars: int = 300) -> List[str]:
    """Split text into chunks using sentence boundaries (nltk), grouping
    sentences together until the next sentence would exceed max_chars.
    Never breaks mid-sentence."""
    sentences = nltk.sent_tokenize(text)
    chunks: List[str] = []
    current = ""

    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue
        # If a single sentence exceeds max_chars, send it alone
        if not current:
            current = sentence
        elif len(current) + 1 + len(sentence) <= max_chars:
            current += " " + sentence
        else:
            chunks.append(current)
            current = sentence

    if current:
        chunks.append(current)

    return chunks


# ---------------------------------------------------------------------------
# Timestamp building
# ---------------------------------------------------------------------------

def _normalize_sync_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = text.lower()
    text = re.sub(r"[^a-z0-9\s]+", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


_DOUBLE_QUOTE_CHARS = '"“”„‟«»'
_SINGLE_QUOTE_CHARS = "'‘’‚‛‹›"


def _normalize_quote_punctuation_for_tts(text: str) -> str:
    """Remove quote marks that Kokoro can stumble over while keeping apostrophes.

    This is deliberately TTS-only: the display text stored for the player keeps
    the original quotation marks from the EPUB.
    """
    text = text.translate(str.maketrans({ch: "" for ch in _DOUBLE_QUOTE_CHARS}))
    text = text.translate(
        str.maketrans({ch: "'" for ch in _SINGLE_QUOTE_CHARS if ch != "'"})
    )

    # Keep apostrophes inside words ("don't", "Eason's"), but remove single
    # quote glyphs when they are acting as opening/closing quotation marks.
    text = re.sub(r"(?<![A-Za-z0-9])'+", "", text)
    text = re.sub(r"'+(?![A-Za-z0-9])", "", text)

    # Long dashes and ellipses are expressive on the page, but Kokoro tends to
    # handle them more smoothly as punctuation it already knows how to pace.
    text = re.sub(r"\s*[—–―]\s*", "; ", text)
    text = re.sub(r"\.{3,}|…", ". ", text)
    return text


def _prepare_display_text(text: str) -> str:
    """Normalize extracted text for display without removing book punctuation."""
    text = unicodedata.normalize("NFKC", text or "")
    text = text.replace("\x00", "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _prepare_tts_text(text: str) -> str:
    """Normalize text just before synthesis.

    This keeps the spoken output closer to human-readable prose and smooths out
    extraction artifacts that tend to make Kokoro sound scratchier.
    """
    text = _prepare_display_text(text)
    text = _normalize_quote_punctuation_for_tts(text)
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def _preview_words(text: str, count: int = 12, from_end: bool = False) -> str:
    words = (text or "").split()
    if not words:
        return ""
    snippet = words[-count:] if from_end else words[:count]
    return " ".join(snippet)


def _append_lookup_value(lookup: dict, key: object, chapter_index: int) -> None:
    if key is None or key == "":
        return
    lookup_key = str(key)
    indexes = lookup.setdefault(lookup_key, [])
    if chapter_index not in indexes:
        indexes.append(chapter_index)


def _href_lookup_keys(href: str) -> List[str]:
    href = (href or "").strip()
    if not href:
        return []

    keys = [href]
    without_fragment = re.split(r"[#?]", href, maxsplit=1)[0]
    if without_fragment and without_fragment not in keys:
        keys.append(without_fragment)
    without_leading_slash = without_fragment.lstrip("/")
    if without_leading_slash and without_leading_slash not in keys:
        keys.append(without_leading_slash)
    basename = Path(without_fragment).name
    if basename and basename not in keys:
        keys.append(basename)
    return keys


def _build_source_lookup(chapters: List[dict]) -> dict:
    """Build optional manifest indexes for fast reader-side source matching."""
    lookup = {
        "by_spine_index": {},
        "by_href": {},
        "by_item_id": {},
    }

    for chapter in chapters:
        chapter_index = chapter.get("index")
        if chapter_index is None:
            continue

        spine_indexes = list(chapter.get("source_spine_indexes") or [])
        primary_spine_index = chapter.get("source_spine_index")
        if primary_spine_index is not None and primary_spine_index not in spine_indexes:
            spine_indexes.append(primary_spine_index)
        for spine_index in spine_indexes:
            _append_lookup_value(lookup["by_spine_index"], spine_index, chapter_index)

        hrefs = list(chapter.get("source_hrefs") or [])
        primary_href = chapter.get("source_href")
        if primary_href and primary_href not in hrefs:
            hrefs.append(primary_href)
        for href in hrefs:
            for key in _href_lookup_keys(href):
                _append_lookup_value(lookup["by_href"], key, chapter_index)

        _append_lookup_value(lookup["by_item_id"], chapter.get("source_item_id"), chapter_index)

    return lookup


def _build_source_candidates(chapters: List[dict]) -> dict:
    """Build detailed source matches so readers can resolve ties deterministically."""
    candidates = {
        "by_spine_index": {},
        "by_href": {},
        "by_item_id": {},
    }

    def add_candidate(group: dict, key: object, chapter: dict, primary: bool) -> None:
        if key is None or key == "":
            return
        lookup_key = str(key)
        chapter_index = chapter.get("index")
        if chapter_index is None:
            return
        entries = group.setdefault(lookup_key, [])
        if any(entry["chapter_index"] == chapter_index for entry in entries):
            return
        entries.append(
            {
                "chapter_index": chapter_index,
                "manifest_position": chapter.get("manifest_position"),
                "chunk_index_in_source": chapter.get("chunk_index_in_source", 1),
                "chunks_in_source": chapter.get("chunks_in_source", 1),
                "section_type": chapter.get("section_type"),
                "is_primary_source": primary,
            }
        )

    for chapter in chapters:
        primary_spine_index = chapter.get("source_spine_index")
        for spine_index in list(chapter.get("source_spine_indexes") or []):
            add_candidate(candidates["by_spine_index"], spine_index, chapter, spine_index == primary_spine_index)
        add_candidate(candidates["by_spine_index"], primary_spine_index, chapter, True)

        primary_href = chapter.get("source_href")
        for href in list(chapter.get("source_hrefs") or []):
            for key in _href_lookup_keys(href):
                add_candidate(candidates["by_href"], key, chapter, href == primary_href)
        for key in _href_lookup_keys(primary_href or ""):
            add_candidate(candidates["by_href"], key, chapter, True)

        add_candidate(candidates["by_item_id"], chapter.get("source_item_id"), chapter, True)

    return candidates


def _apply_playback_sequence(chapters: List[dict]) -> List[int]:
    """Annotate manifest chapters with deterministic playback neighbors."""
    playable_indexes = [
        chapter["index"]
        for chapter in chapters
        if chapter.get("audio_url") and chapter.get("word_count", 0) > 0
    ]
    playable_positions = {chapter_index: pos for pos, chapter_index in enumerate(playable_indexes)}

    for manifest_position, chapter in enumerate(chapters):
        chapter["manifest_position"] = manifest_position
        chapter["is_playable"] = chapter.get("index") in playable_positions
        playback_position = playable_positions.get(chapter.get("index"))
        chapter["playback_position"] = playback_position
        if playback_position is None:
            chapter["previous_playable_chapter_index"] = None
            chapter["next_playable_chapter_index"] = None
            continue
        chapter["previous_playable_chapter_index"] = (
            playable_indexes[playback_position - 1] if playback_position > 0 else None
        )
        chapter["next_playable_chapter_index"] = (
            playable_indexes[playback_position + 1]
            if playback_position + 1 < len(playable_indexes)
            else None
        )

    return playable_indexes


def _build_timing_data(
    grapheme_segments: List[str], audio_arrays: List[np.ndarray], sample_rate: int
) -> tuple[List[dict], List[dict]]:
    """Build word- and segment-level timings from Kokoro grapheme segments and audio arrays.

    Each grapheme segment corresponds to one audio array. We distribute the
    words in each segment evenly across the audio duration for that segment,
    then accumulate time offsets across segments.
    """
    words_with_times: List[dict] = []
    segments: List[dict] = []
    current_time = 0.0
    word_index = 0

    for segment_index, (grapheme, audio) in enumerate(zip(grapheme_segments, audio_arrays), start=1):
        if audio is None or len(audio) == 0:
            continue

        duration = len(audio) / sample_rate
        segment_start = current_time

        # Split grapheme into words (preserve punctuation attached to words)
        raw_words = grapheme.split()
        if not raw_words:
            current_time += duration
            segments.append(
                {
                    "index": segment_index,
                    "type": "pause",
                    "text": "",
                    "normalized_text": "",
                    "start": round(segment_start, 3),
                    "end": round(current_time, 3),
                    "word_count": 0,
                    "word_start_index": word_index,
                    "word_end_index": word_index,
                }
            )
            continue

        segment_word_start = word_index
        time_per_word = duration / len(raw_words)

        for word in raw_words:
            word_start = current_time
            word_end = current_time + time_per_word
            words_with_times.append(
                {
                    "index": word_index,
                    "word": word,
                    "normalized_word": _normalize_sync_text(word),
                    "start": round(word_start, 3),
                    "end": round(word_end, 3),
                }
            )
            current_time += time_per_word
            word_index += 1

        segments.append(
            {
                "index": segment_index,
                "type": "speech",
                "text": grapheme,
                "normalized_text": _normalize_sync_text(grapheme),
                "start": round(segment_start, 3),
                "end": round(current_time, 3),
                "word_count": len(raw_words),
                "word_start_index": segment_word_start,
                "word_end_index": word_index - 1,
            }
        )

    return words_with_times, segments


# ---------------------------------------------------------------------------
# Core audio generation
# ---------------------------------------------------------------------------

def _generate_chapter_audio(
    pipeline,
    voice_id: str,
    text: str,
    sample_rate: int = 24000,
    paragraph_pause_ms: int = 400,
) -> tuple[np.ndarray, List[str], List[np.ndarray]]:
    """Run TTS pipeline on text, return (full_audio, grapheme_segments, audio_arrays).

    Text is split into paragraphs first so that a short silence can be inserted
    between them, giving the narration a more natural, breathing rhythm.  Each
    paragraph is then further split into sentence-boundary chunks of ≤450 chars
    — smaller chunks produce noticeably better prosody from Kokoro.
    """
    text = _prepare_tts_text(text)

    # Split into paragraphs; fall back to the whole text as one paragraph.
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if not paragraphs:
        paragraphs = [text.strip()]

    silence_samples = int(sample_rate * paragraph_pause_ms / 1000)
    paragraph_silence = np.zeros(silence_samples, dtype=np.float32)

    all_audio: List[np.ndarray] = []
    grapheme_segments: List[str] = []
    audio_arrays: List[np.ndarray] = []

    chunk_ok = 0
    chunk_fail = 0

    for para_idx, paragraph in enumerate(paragraphs):
        chunks = _split_into_chunks(paragraph, max_chars=450)

        for chunk in chunks:
            if not chunk.strip():
                continue

            try:
                # KPipeline yields (graphemes, phonemes, audio) tuples.
                # torch.inference_mode() is stronger than no_grad — disables
                # autograd version tracking entirely, best for pure inference.
                with torch.inference_mode():
                    for result in pipeline(chunk, voice=voice_id, speed=0.92):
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
                            chunk_ok += 1

            except Exception as e:
                chunk_fail += 1
                logger.warning(f"TTS chunk failed: {e!r} — chunk: {chunk[:60]!r}")
                continue

        # Insert a short pause between paragraphs (not after the last one).
        if para_idx < len(paragraphs) - 1:
            all_audio.append(paragraph_silence)
            grapheme_segments.append("")        # no words during silence
            audio_arrays.append(paragraph_silence)

    if chunk_fail > 0:
        logger.error(
            f"Voice '{voice_id}': {chunk_fail}/{chunk_ok + chunk_fail} chunks failed. "
            f"{'ALL chunks failed — voice ID is likely invalid.' if chunk_ok == 0 else 'Partial audio only.'}"
        )

    if not all_audio:
        # Return silence if nothing was generated
        silence = np.zeros(sample_rate, dtype=np.float32)
        return silence, [], []

    full_audio = np.concatenate(all_audio, axis=0)
    return full_audio, grapheme_segments, audio_arrays


def _save_mp3(audio: np.ndarray, sample_rate: int, mp3_path: str) -> None:
    """Save numpy audio array as MP3 via WAV intermediate.

    Applies gentle loudness shaping before export. We cap upward gain so quieter
    chapters don't have their breath/noise floor exaggerated, low-pass a little
    above the speech band to tame hiss, and export at a less artifact-prone MP3
    bitrate than the original 64k mono preset.
    """
    from pydub import AudioSegment

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp_path = tmp.name

    try:
        sf.write(tmp_path, audio, sample_rate)
        seg = AudioSegment.from_wav(tmp_path)
        seg = seg.set_channels(1)  # mono — voice doesn't need stereo

        # Avoid aggressive boosts on already-noisy chapters; attenuation is safe,
        # but upward gain is capped to keep the noise floor from coming forward.
        source_dbfs = seg.dBFS
        if not math.isfinite(source_dbfs):
            source_dbfs = EXPORT_TARGET_DBFS
        gain = EXPORT_TARGET_DBFS - source_dbfs
        gain = min(gain, EXPORT_MAX_GAIN_DB)
        seg = seg.apply_gain(gain)
        seg = seg.low_pass_filter(EXPORT_LOW_PASS_HZ)

        seg.export(mp3_path, format="mp3", bitrate=EXPORT_MP3_BITRATE)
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
    pipeline = KPipeline(lang_code=voice.lang_code, device=device, repo_id=KOKORO_REPO_ID)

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

    pipeline = KPipeline(lang_code=voice.lang_code, device=device, repo_id=KOKORO_REPO_ID)

    # Log MPS status (Kokoro uses Metal automatically — no model patching needed)
    if device == "mps":
        pipeline = _apply_mps_optimizations(pipeline)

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
        display_text = _prepare_display_text(chapter.text)
        chapter_text = _prepare_tts_text(chapter.text)
        log(f"Processing {chapter.title} ({len(chapter_text.split())} words)...")

        try:
            audio, grapheme_segs, audio_arrays = _generate_chapter_audio(
                pipeline, voice.kokoro_voice, chapter_text, sample_rate
            )

            duration_seconds = len(audio) / sample_rate

            # Build word- and segment-level timestamps
            words, segments = _build_timing_data(grapheme_segs, audio_arrays, sample_rate)

            # Save MP3
            mp3_path = str(audio_dir / f"{chapter_id}.mp3")
            _save_mp3(audio, sample_rate, mp3_path)

            # Save timestamps JSON
            ts_data = {
                "chapter": chapter_num,
                "title": chapter.title,
                "duration_seconds": round(duration_seconds, 2),
                "section_type": chapter.section_type,
                "source_spine_index": chapter.source_spine_index,
                "source_href": chapter.source_href,
                "source_item_id": chapter.source_item_id,
                "source_title": chapter.source_title,
                "source_spine_indexes": chapter.source_spine_indexes,
                "source_hrefs": chapter.source_hrefs,
                "chunk_index_in_source": chapter.chunk_index_in_source,
                "chunks_in_source": chapter.chunks_in_source,
                "first_words": _preview_words(chapter_text),
                "last_words": _preview_words(chapter_text, from_end=True),
                "words": words,
                "segments": segments,
            }
            ts_path = timestamps_dir / f"{chapter_id}_timestamps.json"
            with open(ts_path, "w", encoding="utf-8") as f:
                json.dump(ts_data, f, ensure_ascii=False, indent=2)

            # Accumulate for manifest
            word_count = len(chapter_text.split())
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
                    "normalized_title": _normalize_sync_text(chapter.title),
                    "audio_url": f"{r2_public_url}/{slug}/audio/{chapter_id}.mp3",
                    "timestamps_url": f"{r2_public_url}/{slug}/timestamps/{chapter_id}_timestamps.json",
                    "text_url": f"{r2_public_url}/{slug}/text/chapters.json",
                    "word_count": word_count,
                    "duration_seconds": round(duration_seconds, 2),
                    "section_type": chapter.section_type,
                    "source_spine_index": chapter.source_spine_index,
                    "source_href": chapter.source_href,
                    "source_item_id": chapter.source_item_id,
                    "source_title": chapter.source_title,
                    "source_spine_indexes": chapter.source_spine_indexes,
                    "source_hrefs": chapter.source_hrefs,
                    "chunk_index_in_source": chapter.chunk_index_in_source,
                    "chunks_in_source": chapter.chunks_in_source,
                    "first_words": _preview_words(chapter_text),
                    "last_words": _preview_words(chapter_text, from_end=True),
                }
            )

            all_chapters_text.append(
                {
                    "index": chapter_num,
                    "title": chapter.title,
                    "text": display_text,
                    "display_text": display_text,
                    "tts_text": chapter_text,
                    "section_type": chapter.section_type,
                    "source_spine_index": chapter.source_spine_index,
                    "source_href": chapter.source_href,
                    "source_item_id": chapter.source_item_id,
                    "source_title": chapter.source_title,
                    "source_spine_indexes": chapter.source_spine_indexes,
                    "source_hrefs": chapter.source_hrefs,
                    "chunk_index_in_source": chapter.chunk_index_in_source,
                    "chunks_in_source": chapter.chunks_in_source,
                }
            )

        except Exception as e:
            log(f"ERROR processing {chapter.title}: {e!r} — skipping chapter")
            logger.exception(f"Chapter generation failed: {chapter.title}")
            continue

        finally:
            # Free MPS memory between chapters — prevents fragmentation on
            # M-series unified memory during long books
            if device == "mps":
                torch.mps.empty_cache()

    # Save chapters.json
    chapters_json_path = text_dir / "chapters.json"
    with open(chapters_json_path, "w", encoding="utf-8") as f:
        json.dump(all_chapters_text, f, ensure_ascii=False, indent=2)

    # Save manifest.json
    from datetime import datetime, timezone

    playback_sequence = _apply_playback_sequence(manifest_chapters)

    manifest = {
        "schema_version": 2,
        "title": title,
        "slug": slug,
        "asset_base_url": f"{r2_public_url}/{slug}",
        "voice_id": voice.id,
        "voice_name": voice.name,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_chapters": len(manifest_chapters),
        "chapters_url": f"{r2_public_url}/{slug}/text/chapters.json",
        "source_lookup": _build_source_lookup(manifest_chapters),
        "source_candidates": _build_source_candidates(manifest_chapters),
        "playback_sequence": playback_sequence,
        "reader_integration": {
            "intent": "replace_text_to_speech",
            "audio_session": "exclusive",
            "advance_by": "playback_sequence",
            "section_match_fallback": "source_candidates",
        },
        "generation": {
            "tts_engine": "kokoro",
            "kokoro_repo_id": KOKORO_REPO_ID,
            "speed": 0.92,
            "sample_rate": sample_rate,
            "paragraph_pause_ms": 400,
            "mp3_bitrate": EXPORT_MP3_BITRATE,
            "target_dbfs": EXPORT_TARGET_DBFS,
            "quote_normalization": "tts_only_preserve_display_text",
        },
        "chapters": manifest_chapters,
    }

    manifest_path = book_dir / "manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    log(f"Generation complete. Output: {book_dir}")
    return str(manifest_path)
