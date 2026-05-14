"""Modal cloud GPU runner for Kokoro TTS generation.

Usage
-----
1. Install Modal:
       pip install modal

2. Authenticate:
       modal token new

3. Create the R2 secret (one-time):
       modal secret create audiobook-r2-credentials \
         R2_ACCOUNT_ID=xxx \
         R2_ACCESS_KEY_ID=xxx \
         R2_SECRET_ACCESS_KEY=xxx \
         R2_BUCKET_NAME=audiobooks \
         R2_PUBLIC_URL=https://pub-xxx.r2.dev

4. Deploy:
       modal deploy modal_generator.py

5. Set USE_MODAL=true in your .env and restart app.py.

The local app calls generate_remote.remote_gen(...) which streams log lines
back in real-time, exactly like the local pipeline.
"""

import modal

app = modal.App("audiobook-maker")

# ---------------------------------------------------------------------------
# Container image — built once, cached by Modal
# ---------------------------------------------------------------------------

image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("ffmpeg")
    .pip_install(
        "kokoro>=0.9.4",
        "soundfile",
        "torch",
        "pydub",
        "boto3",
        "python-dotenv",
        "nltk",
        "numpy",
        "ebooklib",
        "pymupdf",
        "python-docx",
        "beautifulsoup4",
        "lxml",
    )
    .run_commands('python -c "import nltk; nltk.download(\'punkt_tab\')"')
    .add_local_python_source("generator", "uploader", "config", "extractors")
)


# ---------------------------------------------------------------------------
# Remote generation function — runs on a T4 GPU in the cloud
# ---------------------------------------------------------------------------

@app.function(
    image=image,
    gpu="T4",
    timeout=10800,  # 3 hours — long books can still take a while even on T4
    secrets=[modal.Secret.from_name("macbookpro")],
)
def generate_remote(
    chapters_data: list,       # list of {"index", "title", "text"} dicts
    voice_kokoro: str,         # e.g. "af_bella"
    voice_lang_code: str,      # e.g. "a"
    voice_name: str,           # e.g. "Bella"
    slug: str,
    title: str,
    cloudflare_pages_domain: str,
):
    """Generate audiobook on cloud GPU and upload to R2.

    This is a generator function — it yields log strings in real time so the
    local UI progress log stays live. The final yielded line is either
    ``DONE:<player_url>`` or ``ERROR:<message>``.
    """
    import queue as q_module
    import tempfile
    import threading
    from dataclasses import dataclass
    from pathlib import Path

    # Reconstruct dataclass instances from the serialised dicts
    @dataclass
    class Chapter:
        index: int
        title: str
        text: str
        source_spine_index: int | None = None
        source_href: str | None = None
        source_item_id: str | None = None
        source_title: str | None = None
        section_type: str = "body"
        chunk_index_in_source: int = 1
        chunks_in_source: int = 1
        source_spine_indexes: list[int] | None = None
        source_hrefs: list[str] | None = None

    @dataclass
    class Voice:
        id: str
        name: str
        description: str
        kokoro_voice: str
        lang_code: str

    chapters = [Chapter(**c) for c in chapters_data]
    voice = Voice(
        id=voice_kokoro,
        name=voice_name,
        description="",
        kokoro_voice=voice_kokoro,
        lang_code=voice_lang_code,
    )

    from uploader import get_r2_public_url, upload_audiobook
    from generator import generate_audiobook

    log_q: q_module.Queue = q_module.Queue()
    result: dict = {"player_url": None, "error": None}

    def _run(tmpdir: str) -> None:
        try:
            r2_public_url = get_r2_public_url()
            manifest_path = generate_audiobook(
                chapters=chapters,
                voice=voice,
                slug=slug,
                title=title,
                output_dir=tmpdir,
                log_queue=log_q,
                r2_public_url=r2_public_url,
            )
            book_dir = str(Path(manifest_path).parent)
            player_url = upload_audiobook(
                local_dir=book_dir,
                slug=slug,
                log_queue=log_q,
                cloudflare_pages_domain=cloudflare_pages_domain,
            )
            result["player_url"] = player_url
        except Exception as exc:
            result["error"] = str(exc)
        finally:
            log_q.put(None)  # sentinel — signals the main loop to stop

    with tempfile.TemporaryDirectory() as tmpdir:
        t = threading.Thread(target=_run, args=(tmpdir,), daemon=True)
        t.start()

        # Stream log lines back to the caller as they arrive
        while True:
            line = log_q.get()
            if line is None:
                break
            yield line

        t.join()

    if result["error"]:
        yield f"ERROR:{result['error']}"
    else:
        yield f"DONE:{result['player_url']}"
