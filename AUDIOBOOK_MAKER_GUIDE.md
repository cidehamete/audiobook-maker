# Audiobook Maker — Codebase Guide

The producer half of the audiobook system. Takes an EPUB / PDF / DOCX / TXT, narrates it with [Kokoro TTS](https://huggingface.co/hexgrad/Kokoro-82M), captures per-word timestamps, and ships everything to a Cloudflare R2 bucket where the **Readtestaudio** reader fetches it.

See `READTESTAUDIO_GUIDE.md` in the Readtestaudio repo for the consumer side.

---

## What it does, top to bottom

1. User drops a document into a local web UI at `http://localhost:8080`.
2. The doc is parsed into a list of `Chapter` objects (text + EPUB source metadata).
3. Each chapter is narrated with Kokoro, producing an MP3 and a word-level timestamp JSON.
4. A `manifest.json` ties all the chapter files together with the source-mapping metadata that lets the reader align EPUB sections to narrated chapters.
5. Everything is uploaded to Cloudflare R2 under `<bucket>/<slug>/`.
6. The reader app loads `https://<r2-public-url>/<slug>/manifest.json` and plays from there.

---

## Repository layout

```
audiobook-maker-main/
├── app.py                          FastAPI server + job orchestration (port 8080)
├── config.py                       Voice catalog + a few constants
├── extractors.py                   EPUB/PDF/DOCX/TXT → List[Chapter]
├── generator.py                    Chapter[] + voice → MP3s + timestamps + manifest.json
├── modal_generator.py              Same as generator.py but runs on Modal T4 GPU
├── uploader.py                     Local output dir → Cloudflare R2
├── static/                         Vanilla JS/CSS/HTML for the local UI
│   ├── index.html
│   ├── app.js
│   └── styles.css
├── audiobook-player/               (Legacy/standalone) — a self-contained HTML player
├── voices/samples/                 Pre-rendered voice samples (per-voice MP3)
├── output/                         Generated audiobooks land here (gitignored)
├── tests/
│   ├── test_extractors.py
│   └── test_text_preparation.py
├── requirements.txt                runtime deps
├── requirements-local-tts.txt      extra deps for local-only Kokoro (M-series Macs use MPS)
└── .env.example                    env vars: R2 + Modal toggle
```

---

## How a generation job flows

```
                                            ┌────────────────┐
       index.html ──drop file──► app.py ──► │ extract_chapters│ (extractors.py)
                                            └───────┬────────┘
                                                    │  List[Chapter]
                                                    ▼
                                      ┌──────────────────────────┐
                                      │ generate_audiobook(...)  │
                                      │ local:  generator.py     │
                                      │ remote: modal_generator  │
                                      └───────┬──────────────────┘
                                              │  output/<slug>/
                                              │   ├── audio/chapter_NN.mp3
                                              │   ├── timestamps/chapter_NN_timestamps.json
                                              │   ├── text/chapters.json
                                              │   └── manifest.json
                                              ▼
                                      ┌──────────────────────────┐
                                      │  upload_audiobook(...)   │  (uploader.py → R2)
                                      └───────┬──────────────────┘
                                              ▼
                            https://<r2-public-url>/<slug>/manifest.json
                                              │
                                              ▼
                                       Readtestaudio app
```

The `app.py` FastAPI endpoints:

- `GET /` — serves the upload UI
- `GET /voices` — lists voices in `config.py::VOICES`
- `GET /voices/sample/{voice_id}` — streams a pre-rendered voice sample MP3
- `POST /generate` — kicks off a job (extract → generate → upload), returns a `job_id`
- `GET /status/{job_id}` — polled by the UI for log lines and progress

Jobs run on a `ThreadPoolExecutor(max_workers=2)`. The UI polls `/status/{job_id}` for log lines.

---

## The `Chapter` dataclass (the schema spine)

Defined in `extractors.py`. Every other file passes lists of these around.

```python
@dataclass
class Chapter:
    index: int                                       # 1-based
    title: str
    text: str
    source_spine_index: Optional[int] = None         # primary EPUB spine entry
    source_href: Optional[str] = None                # primary EPUB section href
    source_item_id: Optional[str] = None             # EPUB manifest item id
    source_title: Optional[str] = None
    section_type: str = "body"                       # "body" | "front_matter" | "back_matter"
    chunk_index_in_source: int = 1                   # for split large chapters
    chunks_in_source: int = 1
    source_spine_indexes: Optional[List[int]] = None # ALL spine entries this chapter narrates
    source_hrefs: Optional[List[str]] = None         # ALL section hrefs this chapter narrates
```

Why the arrays? When `extractors._merge_title_only_sections()` collapses a `"Chapter 7"`-only section into the next body chapter, the resulting narrated chapter covers **two** EPUB spine entries. The arrays capture all of them. Readtestaudio's matcher checks the arrays so the reader finds audio even when it lands on one of the "extra" sections.

This is the contract: the producer writes both the single-value and array forms; the consumer reads both. Don't drop either side.

---

## The manifest contract (what gets uploaded to R2)

Written by `generator.py::generate_audiobook` at lines ~596–623:

```json
{
  "schema_version": 2,
  "title": "Book Title",
  "slug": "book-title-abc123",
  "asset_base_url": "https://<r2>/book-title-abc123",
  "voice_id": "af_bella",
  "voice_name": "Bella",
  "generated_at": "2026-05-14T20:31:00Z",
  "total_chapters": 12,
  "chapters_url": "https://<r2>/book-title-abc123/text/chapters.json",
  "source_lookup": {
    "by_spine_index": { "6": [1] },
    "by_href": { "OEBPS/xhtml/chapter1.xhtml": [1] },
    "by_item_id": { "id_xhtml_chapter1": [1] }
  },
  "source_candidates": {
    "by_spine_index": {
      "6": [
        {
          "chapter_index": 1,
          "manifest_position": 0,
          "chunk_index_in_source": 1,
          "chunks_in_source": 1,
          "section_type": "body",
          "is_primary_source": true
        }
      ]
    }
  },
  "playback_sequence": [1, 2, 3],
  "reader_integration": {
    "intent": "replace_text_to_speech",
    "audio_session": "exclusive",
    "advance_by": "playback_sequence",
    "section_match_fallback": "source_candidates"
  },
  "generation": {
    "tts_engine": "kokoro",
    "kokoro_repo_id": "hexgrad/Kokoro-82M",
    "speed": 0.92,
    "sample_rate": 24000,
    "paragraph_pause_ms": 400,
    "mp3_bitrate": "...",
    "target_dbfs": -16,
    "quote_normalization": "tts_only_preserve_display_text"
  },
  "chapters": [
    {
      "index": 1,
      "title": "Chapter One",
      "normalized_title": "chapter one",
      "audio_url": "https://<r2>/book-title-abc123/audio/chapter_01.mp3",
      "timestamps_url": "https://<r2>/book-title-abc123/timestamps/chapter_01_timestamps.json",
      "text_url": "https://<r2>/book-title-abc123/text/chapters.json",
      "word_count": 4321,
      "duration_seconds": 1820.4,
      "manifest_position": 0,
      "is_playable": true,
      "playback_position": 0,
      "previous_playable_chapter_index": null,
      "next_playable_chapter_index": 2,
      "section_type": "body",
      "source_spine_index": 6,
      "source_href": "OEBPS/xhtml/chapter1.xhtml",
      "source_item_id": "id_xhtml_chapter1",
      "source_title": "Chapter One",
      "source_spine_indexes": [6, 7],
      "source_hrefs": ["OEBPS/xhtml/chapter1.xhtml", "OEBPS/xhtml/chapter1_split_000.xhtml"],
      "chunk_index_in_source": 1,
      "chunks_in_source": 1,
      "first_words": "Earlier that morning Eason Wallace was",
      "last_words": "and the door closed behind him."
    }
    /* ...one entry per chapter */
  ]
}
```

The per-chapter `timestamps_url` JSON has the same source-mapping metadata plus a `words` array (each `{word, start, end}` in seconds) and `segments` array (sentence-level groupings).

`source_lookup` is an optional fast path for Readtestaudio. It pre-indexes the same source-mapping fields already present on each chapter, returning arrays because split chapters can legitimately map multiple narrated parts to the same EPUB source. Consumers should treat this as a shortcut and keep the existing per-chapter scan as a fallback for older manifests.

`source_candidates` is the deterministic version of that lookup. It carries `manifest_position`, `chunk_index_in_source`, and `chunks_in_source`, so if two generated chapters point to the same EPUB section the reader can preserve the current candidate or choose the next candidate instead of jumping back to the first match.

`playback_sequence` and each chapter's `previous_playable_chapter_index` / `next_playable_chapter_index` are the safest way to move across audiobook chapter boundaries. Once audiobook playback has started, Readtestaudio should advance through this sequence, not re-match the current EPUB section after every `ended` event. Re-matching is only for entering audiobook mode, manual ebook navigation, or recovery when the current chapter disappears.

`reader_integration.intent === "replace_text_to_speech"` means the audiobook should own an exclusive audio session in Readtestaudio. Stop or suspend the regular TTS engine before starting audiobook playback, and ignore section-observer callbacks caused by audiobook-driven page turns unless the user manually navigated.

**If you change this schema, you must also update `apps/readest-app/src/services/tts/AudiobookTTSClient.ts` in Readtestaudio** — see the `AudiobookChapter` and `AudiobookManifest` interfaces at the top of that file.

---

## Text-prep stages (most-edited code path)

In `generator.py`:

- `_normalize_quote_punctuation_for_tts(text)` — replaces curly quotes / em dashes / etc. with TTS-friendly ASCII so Kokoro doesn't mispronounce. Display text keeps the originals.
- `_prepare_display_text(text)` — what gets shown in the reader (`chapters.json`).
- `_prepare_tts_text(text)` — what gets fed to Kokoro.
- `_split_into_chunks(text, max_chars=300)` — Kokoro can't take huge inputs, so chapters are chunked.
- `_build_timing_data(grapheme_segs, audio_arrays, sample_rate)` — turns Kokoro's per-segment output into the `words[]` and `segments[]` arrays the reader needs.

In `extractors.py`:

- `_repair_split_words(text)` — fixes drop caps (`"M onday morning"` → `"Monday morning"`).
- `_clean_text(raw)` — whitespace normalization, control-char stripping.
- `_classify_epub_section(...)` — labels each EPUB section as `body` / `front_matter` / `back_matter` so the player can skip TOCs and copyright pages.
- `_merge_title_only_sections(chapters)` — collapses lone-title sections into the next chapter. **This is the source of multi-spine chapters.**
- `_split_large_chapters(chapters)` — splits anything beyond `chunk_words=5000` into multiple narrated chapters with `chunk_index_in_source > 1`.
- `_parse_epub_toc_titles(...)` — pulls human-readable titles from the EPUB TOC instead of using filenames.

The two test files in `tests/` cover the heuristics in this section, especially the title-only merging.

---

## Where Kokoro / Modal lives

**Local generation (`generator.py`):**

```python
from kokoro import KPipeline
pipeline = KPipeline(lang_code=voice.lang_code, device=device, repo_id=KOKORO_REPO_ID)
```

Where `device` is `"mps"` on Apple Silicon, `"cuda"` if available, `"cpu"` otherwise. M-series Macs get an `_apply_mps_optimizations(pipeline)` call and a `torch.mps.empty_cache()` between chapters to dodge unified-memory fragmentation.

**Remote generation (`modal_generator.py`):**

Set `USE_MODAL=true` in `.env` to route through a Modal-hosted T4 GPU instead. `app.py` checks this flag at startup and dispatches to `modal_generator.generate_remote.remote_gen(...)` if set. Setup is in the docstring at the top of `modal_generator.py` (install Modal, `modal token new`, create R2 secret, `modal deploy modal_generator.py`).

---

## Environment variables

`.env` (gitignored). See `.env.example` for the full list:

```
R2_ACCOUNT_ID=
R2_ACCESS_KEY_ID=
R2_SECRET_ACCESS_KEY=
R2_BUCKET_NAME=audiobooks
R2_PUBLIC_URL=https://pub-xxxx.r2.dev
CLOUDFLARE_PAGES_DOMAIN=your-player.pages.dev
USE_MODAL=false
```

The R2 credentials are required for uploads. `CLOUDFLARE_PAGES_DOMAIN` is for an alternate player (the legacy `audiobook-player/`); Readtestaudio doesn't use it. `USE_MODAL=true` requires Modal CLI setup separately.

---

## Setup on a fresh laptop

```
brew install ffmpeg                          # required for MP3 encoding
git clone <this-repo-url>
cd audiobook-maker-main
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
pip install -r requirements-local-tts.txt    # only if running TTS locally
cp .env.example .env
# Fill in R2 credentials in .env
python app.py                                # opens browser at http://localhost:8080
```

If you only ever use Modal for generation, skip `requirements-local-tts.txt` and set `USE_MODAL=true` after running `modal deploy modal_generator.py`.

---

## Tests

```
cd audiobook-maker-main
source venv/bin/activate
python -m unittest discover tests
```

Two files:
- `test_extractors.py` — title-only merging, multi-spine chapter behavior. The `source_spine_indexes` array path is exercised here.
- `test_text_preparation.py` — quote normalization, drop-cap repair, chunking.

There's no enforced "test-first" rule in this repo (unlike Readtestaudio), but most new heuristics are easier to keep working with a test in place.

---

## Common pitfalls

| Symptom | Likely cause | Where to look |
|---|---|---|
| MP3 generation fails immediately | `ffmpeg` not on PATH | `app.py::_check_ffmpeg` |
| Upload step succeeds but reader can't find audiobook | Wrong `R2_PUBLIC_URL` or bucket prefix | `uploader.py::upload_audiobook` |
| Reader plays audio but text is misaligned | `_build_timing_data` getting wrong sample rate, or quote-normalization changing word count | `generator.py::_build_timing_data` + `_normalize_quote_punctuation_for_tts` |
| Reader silent on certain pages | Source-mapping arrays missing for those sections | `extractors.py::_merge_title_only_sections` |
| Reader can't match a chapter that obviously exists | Schema mismatch — producer writes a new field, consumer doesn't know about it | `generator.py::generate_audiobook` manifest dict ↔ Readtestaudio `AudiobookChapter` interface |
| Kokoro voice sounds wrong / metallic | `speed`, `sample_rate`, or `target_dbfs` drifted | `generator.py` constants at top of file |
| Modal job hangs | Modal secret missing or wrong | Re-run `modal secret create audiobook-r2-credentials ...` |

---

## When you sit down on the other laptop

```
cd ~/audiobook-maker-main
git pull origin main
source venv/bin/activate                    # or recreate venv as above if fresh
python app.py
```

The UI opens at `http://localhost:8080`. Drop a file, watch logs in the right panel, click the resulting R2 manifest URL to open in Readtestaudio.

When working on a producer-side change that affects the manifest schema, **always pair-edit `Readtestaudio/apps/readest-app/src/services/tts/AudiobookTTSClient.ts`** at the same time — the two repos are independent in git but coupled in behavior.

---

## What I'd hand to Claude Code on the other laptop

Open the repo in Claude Code and say:

> "Read `AUDIOBOOK_MAKER_GUIDE.md`. Current task: [your task]."

If the task touches the manifest schema or the source-mapping fields, also paste in the `AudiobookChapter` / `AudiobookManifest` interface block from Readtestaudio so Claude knows the contract both ends are bound by.
