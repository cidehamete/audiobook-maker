"""FastAPI local server for the Audiobook Maker generator UI."""

import hashlib
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, Optional

import uvicorn
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

load_dotenv()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

# Set USE_MODAL=true in .env to route generation through Modal cloud GPU.
# Leave as false (default) to generate locally.
USE_MODAL = os.environ.get("USE_MODAL", "false").lower() == "true"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = FastAPI(title="Audiobook Maker")

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
VOICES_SAMPLES_DIR = BASE_DIR / "voices" / "samples"
OUTPUT_DIR = BASE_DIR / "output"

for d in [VOICES_SAMPLES_DIR, OUTPUT_DIR]:
    d.mkdir(parents=True, exist_ok=True)

# Mount static files (CSS, JS — NOT the root, we handle / manually)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# In-memory job store: job_id -> dict
jobs: Dict[str, Dict[str, Any]] = {}

executor = ThreadPoolExecutor(max_workers=2)

CLOUDFLARE_PAGES_DOMAIN = os.environ.get("CLOUDFLARE_PAGES_DOMAIN", "")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _check_ffmpeg() -> bool:
    """Return True if ffmpeg is available on PATH."""
    return shutil.which("ffmpeg") is not None


def _make_slug(title: str, timestamp: float) -> str:
    """Generate a URL-safe slug from title + short timestamp hash."""
    slug = title.lower()
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"\s+", "-", slug.strip())
    slug = re.sub(r"-+", "-", slug)
    ts_hash = hashlib.md5(str(timestamp).encode()).hexdigest()[:6]
    return f"{slug}-{ts_hash}"


def _title_from_filename(filename: str) -> str:
    """Derive a book title from a filename."""
    stem = Path(filename).stem
    # Replace underscores/hyphens with spaces
    title = re.sub(r"[_\-]+", " ", stem)
    return title.strip().title()


def _ensure_voice_samples() -> None:
    """Generate any missing voice samples on startup."""
    from config import VOICES
    from generator import generate_voice_sample

    for voice in VOICES:
        sample_path = VOICES_SAMPLES_DIR / f"{voice.id}.wav"
        if not sample_path.exists():
            logger.info(f"Generating voice sample for {voice.name}...")
            try:
                generate_voice_sample(voice, str(sample_path))
            except Exception as e:
                logger.warning(f"Could not generate sample for {voice.id}: {e!r}")


# ---------------------------------------------------------------------------
# Background job runners
# ---------------------------------------------------------------------------

def _run_generation_job_modal(
    job_id: str,
    chapters,
    voice,
    slug: str,
    title: str,
) -> None:
    """Run generation on a Modal cloud T4 GPU, streaming logs back live."""
    job = jobs[job_id]

    def log(msg: str) -> None:
        logger.info(msg)
        try:
            job["log_queue"].put_nowait(msg)
        except Exception:
            pass
        job["log_lines"].append(msg)

    try:
        import modal
        remote_fn = modal.Function.from_name("audiobook-maker", "generate_remote")
    except ImportError:
        job["status"] = "error"
        job["error"] = "modal package not installed. Run: pip install modal"
        log("ERROR: modal package not installed. Run: pip install modal")
        return
    except Exception as e:
        job["status"] = "error"
        job["error"] = f"Could not connect to deployed Modal function: {e}"
        log(f"ERROR: Could not connect to deployed Modal function: {e}")
        return

    try:
        chapters_data = [asdict(c) for c in chapters]

        log("Sending to Modal cloud GPU (T4)...")
        log(f"Book: {title!r}  |  Slug: {slug}  |  Voice: {voice.name}  |  Mode: cloud")

        for line in remote_fn.remote_gen(
            chapters_data=chapters_data,
            voice_kokoro=voice.kokoro_voice,
            voice_lang_code=voice.lang_code,
            voice_name=voice.name,
            slug=slug,
            title=title,
            cloudflare_pages_domain=CLOUDFLARE_PAGES_DOMAIN,
        ):
            if line.startswith("DONE:"):
                player_url = line[5:]
                job["status"] = "done"
                job["player_url"] = player_url
                log(f"Done! Player URL: {player_url}")
            elif line.startswith("ERROR:"):
                raise RuntimeError(line[6:])
            else:
                log(line)

    except Exception as e:
        logger.exception(f"Modal job {job_id} failed: {e}")
        job["status"] = "error"
        job["error"] = str(e)
        log(f"ERROR: {e}")


def _run_generation_job(job_id: str, file_bytes: bytes, filename: str, voice_id: str) -> None:
    """Run the full generation + upload pipeline in a background thread."""
    job = jobs[job_id]
    log_q: queue.Queue = job["log_queue"]

    def log(msg: str) -> None:
        logger.info(msg)
        try:
            log_q.put_nowait(msg)
        except Exception:
            pass
        job["log_lines"].append(msg)

    try:
        from config import VOICES
        from extractors import extract_chapters
        from generator import generate_audiobook
        from uploader import get_r2_public_url, upload_audiobook

        # Find voice config
        voice = next((v for v in VOICES if v.id == voice_id), None)
        if voice is None:
            raise ValueError(f"Unknown voice_id: {voice_id!r}")

        title = _title_from_filename(filename)
        slug = _make_slug(title, time.time())
        log(f"Book: {title!r}  |  Slug: {slug}  |  Voice: {voice.name}")
        log(f"Mode: {'cloud (Modal T4 GPU)' if USE_MODAL else 'local machine'}")

        # Write uploaded file to temp location
        suffix = Path(filename).suffix
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(file_bytes)
            tmp_path = tmp.name

        try:
            log(f"Extracting text from {filename}...")
            chapters = extract_chapters(tmp_path)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

        if not chapters:
            raise ValueError("No chapters could be extracted from the document.")

        log(f"Extracted {len(chapters)} chapter(s).")

        if USE_MODAL:
            # Hand off to Modal cloud GPU — runs generation + upload remotely.
            # _run_generation_job_modal updates job status itself.
            _run_generation_job_modal(job_id, chapters, voice, slug, title)
            return

        r2_public_url = get_r2_public_url()
        manifest_path = generate_audiobook(
            chapters=chapters,
            voice=voice,
            slug=slug,
            title=title,
            output_dir=str(OUTPUT_DIR),
            log_queue=log_q,
            r2_public_url=r2_public_url,
        )

        book_dir = str(Path(manifest_path).parent)
        log("Uploading to Cloudflare R2...")
        player_url = upload_audiobook(
            local_dir=book_dir,
            slug=slug,
            log_queue=log_q,
            cloudflare_pages_domain=CLOUDFLARE_PAGES_DOMAIN,
        )

        job["status"] = "done"
        job["player_url"] = player_url
        log(f"Done! Player URL: {player_url}")

    except Exception as e:
        logger.exception(f"Job {job_id} failed: {e}")
        job["status"] = "error"
        job["error"] = str(e)
        log(f"ERROR: {e}")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def root():
    index_path = STATIC_DIR / "index.html"
    return HTMLResponse(content=index_path.read_text(encoding="utf-8"))


@app.get("/voices")
async def get_voices():
    from config import VOICES

    result = []
    for v in VOICES:
        sample_path = VOICES_SAMPLES_DIR / f"{v.id}.wav"
        result.append(
            {
                "id": v.id,
                "name": v.name,
                "description": v.description,
                "has_sample": sample_path.exists(),
            }
        )
    return JSONResponse(result)


@app.get("/voices/sample/{voice_id}")
async def get_voice_sample(voice_id: str):
    # Sanitize voice_id to prevent path traversal
    voice_id = re.sub(r"[^a-zA-Z0-9_\-]", "", voice_id)
    sample_path = VOICES_SAMPLES_DIR / f"{voice_id}.wav"

    if not sample_path.exists():
        raise HTTPException(status_code=404, detail="Sample not found")

    return FileResponse(str(sample_path), media_type="audio/wav")


@app.post("/generate")
async def generate(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    voice_id: str = Form(...),
):
    if not _check_ffmpeg():
        raise HTTPException(
            status_code=500,
            detail="ffmpeg not found on PATH. Please install it: brew install ffmpeg",
        )

    file_bytes = await file.read()
    filename = file.filename or "upload.epub"

    job_id = str(uuid.uuid4())
    jobs[job_id] = {
        "status": "running",
        "log_lines": [],
        "log_queue": queue.Queue(),
        "player_url": None,
        "error": None,
    }

    executor.submit(_run_generation_job, job_id, file_bytes, filename, voice_id)

    return JSONResponse({"job_id": job_id})


@app.get("/status/{job_id}")
async def get_status(job_id: str):
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    # Drain the log queue into log_lines
    lq: queue.Queue = job["log_queue"]
    while True:
        try:
            line = lq.get_nowait()
            job["log_lines"].append(line)
        except queue.Empty:
            break

    return JSONResponse(
        {
            "status": job["status"],
            "logs": list(job["log_lines"]),
            "player_url": job.get("player_url"),
            "error": job.get("error"),
        }
    )


# ---------------------------------------------------------------------------
# Startup event
# ---------------------------------------------------------------------------

@app.on_event("startup")
async def on_startup():
    if not _check_ffmpeg():
        logger.warning(
            "ffmpeg not found on PATH! MP3 encoding will fail. "
            "Install with: brew install ffmpeg"
        )
    else:
        logger.info("ffmpeg found.")

    if USE_MODAL:
        logger.info("Generation mode: CLOUD (Modal T4 GPU)")
    else:
        logger.info("Generation mode: LOCAL")

    # Generate missing voice samples in background thread
    executor.submit(_ensure_voice_samples)

    # Open browser after a short delay
    import threading

    def _open_browser():
        time.sleep(1.5)
        webbrowser.open(f"http://localhost:{_PORT}")

    threading.Thread(target=_open_browser, daemon=True).start()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

_PORT = int(os.environ.get("LOCAL_PORT", 8080))

if __name__ == "__main__":
    uvicorn.run(
        "app:app",
        host="127.0.0.1",
        port=_PORT,
        reload=False,
        log_level="info",
    )
