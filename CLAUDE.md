# Audiobook Maker — Project Spec for Claude Code

## Project Overview

A two-part personal audiobook system:

1. **Local Generator App** — A FastAPI web app that runs on a MacBook Air (M1 Apple Silicon) at `localhost:8080`. The user drags and drops a document file, selects a voice, and the app generates a high-quality audiobook using Kokoro TTS, then uploads it to Cloudflare R2.

2. **Cloudflare Player** — A static web app deployed to Cloudflare Pages that streams the audiobook audio from R2, displays the text in sync with word-level highlighting, and lets the user save and review highlighted passages.

This is a personal-use tool. Keep dependencies minimal, code readable, and avoid over-engineering. The user is comfortable with Python and terminal but prefers a GUI workflow for day-to-day use.

---

## Repository Structure

```
audiobook-maker/           ← this repo
  ├── CLAUDE.md            ← this file
  ├── README.md
  ├── requirements.txt
  ├── .env.example         ← R2 credentials template
  ├── app.py               ← FastAPI local server (entry point)
  ├── generator.py         ← Kokoro TTS pipeline
  ├── extractors.py        ← Document text extraction
  ├── uploader.py          ← Cloudflare R2 upload logic
  ├── config.py            ← Voice definitions, constants
  ├── static/
  │   ├── index.html       ← Local generator UI (single page)
  │   ├── app.js           ← Frontend logic for generator UI
  │   └── styles.css       ← Generator UI styles
  └── voices/
      └── samples/         ← Short WAV samples for each voice (for preview playback)

audiobook-player/          ← separate directory, deploys to Cloudflare Pages
  ├── index.html           ← Player UI
  ├── player.js            ← Audio sync, highlight logic
  └── styles.css           ← Player styles
```

---

## Part 1: Local Generator App

### Entry Point

```bash
pip install -r requirements.txt
python app.py
# Opens http://localhost:8080 in the default browser automatically
```

### `app.py` — FastAPI Server

- Serve `static/index.html` at `/`
- Endpoints:
  - `GET /voices` — return list of available voices with name, description, sample path
  - `POST /generate` — accept multipart form: `file` + `voice_id`, start generation job, return `job_id`
  - `GET /status/{job_id}` — return job status and log lines (poll every 2 seconds from frontend)
  - `GET /voices/sample/{voice_id}` — serve the sample WAV file for preview
- Generation runs in a background thread (use `asyncio` + `ThreadPoolExecutor`) so the UI stays responsive
- On completion, return the public Cloudflare Pages URL for the generated audiobook

### `config.py` — Voice Definitions

These four voices have been chosen and verified against the Kokoro VOICES.md on Hugging Face:

```python
VOICES = [
    {
        "id": "af_bella",
        "name": "Bella",
        "description": "American female · warm, expressive",
        "kokoro_voice": "af_bella",
        "lang_code": "a",
    },
    {
        "id": "af_sky",
        "name": "Sky",
        "description": "American female · light, clear",
        "kokoro_voice": "af_sky",
        "lang_code": "a",
    },
    {
        "id": "am_puck",
        "name": "Puck",
        "description": "American male · natural, steady",
        "kokoro_voice": "am_puck",
        "lang_code": "a",
    },
    {
        "id": "am_michael",
        "name": "Michael",
        "description": "American male · warm, measured",
        "kokoro_voice": "am_michael",
        "lang_code": "a",
    },
]
```

All four voices use `lang_code='a'` (American English). No British language code handling needed.

### `extractors.py` — Text Extraction

Support these input formats. Each extractor returns a list of `Chapter` objects:

```python
@dataclass
class Chapter:
    index: int          # 1-based
    title: str          # "Chapter 1", "Part One", spine item title, etc.
    text: str           # full plain text, cleaned
```

**EPUB:**
- Use `ebooklib` to parse spine order
- Extract chapter titles from the TOC or spine item titles
- Strip HTML tags from each chapter's content
- Filter out very short items (< 200 chars) — these are usually cover pages, TOC pages, etc.

**PDF:**
- Use `pymupdf` (fitz) for text extraction
- Split into chunks of approximately 5,000 words
- Title each chunk "Part 1", "Part 2", etc.
- No chapter detection — just even chunking

**DOCX:**
- Use `python-docx`
- Split into chunks of approximately 5,000 words
- Title each chunk "Part 1", "Part 2", etc.
- No chapter detection

**TXT:**
- Read raw text, split into ~5,000 word chunks
- Title each chunk "Part 1", "Part 2", etc.

Text cleaning for all formats:
- Normalize whitespace and line breaks
- Remove null bytes, control characters
- Preserve paragraph breaks as double newlines
- Do not remove punctuation — Kokoro needs it for prosody

### `generator.py` — Kokoro TTS Pipeline

**Dependencies:**
- `kokoro` (pip install kokoro)
- `soundfile`
- `torch` with MPS support

**Device selection:**
```python
import torch
device = "mps" if torch.backends.mps.is_available() else "cpu"
```

**Pipeline per chapter:**

1. Initialize `KPipeline` with `lang_code='a'` (American English) or `'b'` (British English) depending on selected voice prefix
2. Feed chapter text through the pipeline in the generator pattern
3. Concatenate all audio segments for the chapter into a single numpy array
4. Save as WAV first, then convert to MP3 using `pydub` (requires `ffmpeg`)
5. Collect word timestamps from the pipeline output (the `gs` grapheme segments and `ps` phoneme segments per chunk — see Kokoro docs for timestamp extraction)
6. Build a JSON timestamp file per chapter (see format below)

**Timestamp JSON format** (`chapter_01_timestamps.json`):
```json
{
  "chapter": 1,
  "title": "Chapter One",
  "duration_seconds": 847.3,
  "words": [
    { "word": "It", "start": 0.0, "end": 0.41 },
    { "word": "was", "start": 0.41, "end": 0.67 },
    ...
  ]
}
```

**Note on timestamps:** Kokoro's Python pipeline yields `(grapheme_string, phoneme_string, audio_array)` tuples per text chunk. Use these grapheme strings and audio durations to build approximate word-level timestamps. If Kokoro adds native per-word timestamps in a newer release, use those instead. As a fallback, post-process with WhisperX forced alignment (`pip install whisperx`) — but try native Kokoro timestamps first.

**Progress reporting:**
- Log each chapter as it starts and completes
- Report estimated time remaining based on words-per-second throughput
- Write log lines to a shared queue that the `/status/{job_id}` endpoint reads from

**Output structure** (written to a temp directory, then uploaded):
```
{book_slug}/
  ├── manifest.json
  ├── text/
  │   └── chapters.json        ← all chapter text, structured
  ├── audio/
  │   ├── chapter_01.mp3
  │   └── chapter_02.mp3
  └── timestamps/
      ├── chapter_01_timestamps.json
      └── chapter_02_timestamps.json
```

**`manifest.json` format:**
```json
{
  "title": "The Name of the Rose",
  "slug": "the-name-of-the-rose",
  "voice_id": "bm_george",
  "voice_name": "George",
  "generated_at": "2025-04-12T14:30:00Z",
  "total_chapters": 12,
  "chapters": [
    {
      "index": 1,
      "title": "Chapter One",
      "audio_url": "https://<r2-public-url>/the-name-of-the-rose/audio/chapter_01.mp3",
      "timestamps_url": "https://<r2-public-url>/the-name-of-the-rose/timestamps/chapter_01_timestamps.json",
      "word_count": 4823,
      "duration_seconds": 847.3
    }
  ]
}
```

### `uploader.py` — Cloudflare R2 Upload

- Use `boto3` with the R2 S3-compatible endpoint
- R2 credentials loaded from `.env`:
  ```
  R2_ACCOUNT_ID=
  R2_ACCESS_KEY_ID=
  R2_SECRET_ACCESS_KEY=
  R2_BUCKET_NAME=
  R2_PUBLIC_URL=  # the public bucket URL, e.g. https://pub-xxxx.r2.dev
  ```
- Upload all files in the output directory, preserving the folder structure
- Set correct `Content-Type` headers:
  - `.mp3` → `audio/mpeg`
  - `.json` → `application/json`
- After upload, construct and return the player URL:
  `https://<cloudflare-pages-domain>/player?manifest=<r2-public-url>/<slug>/manifest.json`
- Show upload progress in the status log

---

## Part 2: Cloudflare Player

A self-contained static web app. No build step, no framework — plain HTML, CSS, and vanilla JS. Deployed to Cloudflare Pages.

### Loading

The player is loaded with a query parameter:
```
https://your-player.pages.dev/?manifest=https://pub-xxx.r2.dev/book-slug/manifest.json
```

On load:
1. Fetch the manifest JSON
2. Build the chapter list in the sidebar
3. Load chapter 1 automatically

### Layout (mobile-first, optimized for iPhone Safari)

```
┌─────────────────────────┐
│  [Book Title]     [≡]   │  ← header, hamburger opens chapter list
├─────────────────────────┤
│                         │
│   Chapter text here,    │  ← scrollable text area
│   with the current      │
│   word highlighted      │
│   as it's spoken.       │
│                         │
│   Tap any word to       │
│   highlight a passage.  │
│                         │
├─────────────────────────┤
│  ◀◀  ▶  ▶▶   0.75x 1x 1.25x 1.5x  │  ← audio controls
│  ━━━━━━━━●━━━━━━  12:34 / 45:20   │  ← scrubber + time
└─────────────────────────┘
```

### Audio Sync

- Use the Web Audio API `AudioContext` and `HTMLAudioElement`
- On `timeupdate` events, binary search the timestamps array to find the current word
- Apply a `.current-word` CSS class to the active word span
- Auto-scroll so the current word stays visible (smooth scroll, vertically centered)
- When a chapter ends, automatically load the next chapter

### Text Rendering

- Pre-render each chapter's text as a series of `<span data-word-index="N">word</span>` elements
- Preserve paragraph structure with `<p>` tags
- Word spans are inline within paragraphs
- Punctuation attached to words stays with the word span

### Speed Control

- Buttons: 0.75×, 1×, 1.25×, 1.5×, 2×
- Set `audioElement.playbackRate`
- Persist selected speed in `localStorage`

### Highlighting

- User taps/clicks a word to start a highlight selection
- Taps a second word to complete the selection
- A floating "Save Highlight" button appears
- On save, store in `localStorage`:
  ```json
  {
    "id": "uuid",
    "book_slug": "the-name-of-the-rose",
    "chapter_index": 3,
    "chapter_title": "Chapter Three",
    "word_start": 412,
    "word_end": 431,
    "text": "the exact text of the highlighted passage",
    "saved_at": "2025-04-12T15:22:00Z"
  }
  ```
- Highlights persist across sessions via `localStorage`
- Highlight color: a subtle warm amber, not distracting during reading

### Highlights Panel

- Accessible via the hamburger menu or a "Highlights" tab
- Lists all saved highlights for the current book
- Each entry shows: chapter title, passage text, timestamp saved
- Tap a highlight to jump to that position in the audio + text
- Swipe to delete (or a delete button on mobile)

### Chapter Navigation

- Sidebar/drawer with chapter list
- Current chapter indicated
- Tap to jump to any chapter

---

## Environment Setup Instructions

Include a `README.md` with these setup steps:

### Prerequisites
```bash
# Install Homebrew if not present
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"

# Install ffmpeg (required for MP3 encoding)
brew install ffmpeg

# Install Python 3.11 (recommended)
brew install python@3.11

# Create virtualenv
python3.11 -m venv venv
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt
```

### `requirements.txt`
```
fastapi
uvicorn[standard]
kokoro>=0.9.4
soundfile
torch
pydub
ebooklib
pymupdf
python-docx
boto3
python-dotenv
python-multipart
```

### R2 Setup
1. Create a Cloudflare account
2. Go to R2 → Create bucket → name it `audiobooks`
3. Enable public access on the bucket
4. Create an API token with R2 read/write permissions
5. Copy `.env.example` to `.env` and fill in credentials

### Cloudflare Pages Setup
1. Create a new Pages project
2. Connect to the `audiobook-player/` directory
3. No build command needed — it's static HTML
4. Deploy

---

## Key Implementation Notes for Claude Code

- **MPS device:** Always check `torch.backends.mps.is_available()` before setting device. Fall back to CPU gracefully.
- **Long texts:** Process chapter text in chunks if needed — Kokoro has input length limits per call. Safe chunk size is ~500 characters. Concatenate audio arrays before saving.
- **ffmpeg dependency:** `pydub` requires ffmpeg on PATH. The README should make this clear. Use `subprocess` to verify ffmpeg is available on startup and warn the user if not.
- **EPUB variety:** `ebooklib` output quality varies by EPUB. Always strip HTML with `BeautifulSoup` (`lxml` parser), not just regex.
- **Error handling:** If a chapter fails TTS generation, log the error clearly, skip the chapter, and continue. Don't abort the whole book.
- **Book slug:** Generate from title — lowercase, spaces to hyphens, strip special characters. Append a short timestamp hash to avoid R2 collisions between books with the same title.
- **Voice samples:** Generate short 5-second WAV samples for each voice during first run if they don't exist, using the text "The evening light fell across the page, and she began to read." Save to `voices/samples/`.
- **No authentication:** This is personal use. No login, no API keys in the frontend. The R2 bucket is public-read.
- **CORS:** R2 bucket needs CORS configured to allow the Cloudflare Pages domain to fetch JSON and audio files. Include instructions in README.
- **localStorage limits:** Highlights are stored in localStorage. This is fine for personal use — a user is unlikely to exceed the 5MB limit with text highlights.

---

## Build Order

Build and test in this sequence:

1. `extractors.py` — test with a sample EPUB, PDF, DOCX, and TXT file
2. `generator.py` — test with a single short chapter, verify audio + timestamps output
3. `uploader.py` — test R2 upload, verify public URLs work
4. `app.py` + `static/` — wire together the local UI
5. `audiobook-player/` — build the player, test with a real generated audiobook

---

## What Success Looks Like

- Drop an EPUB into the local UI, pick a voice, click Generate
- Watch the progress log as chapters are processed
- When done, click the link — the player opens on the iPhone
- Audio plays, text scrolls and highlights word by word
- Tap a passage to save a highlight
- Come back later, highlights are still there
