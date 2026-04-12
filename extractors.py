import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import List


@dataclass
class Chapter:
    index: int   # 1-based
    title: str
    text: str


# ---------------------------------------------------------------------------
# Text cleaning helpers
# ---------------------------------------------------------------------------

def _clean_text(raw: str) -> str:
    """Normalize whitespace, remove control chars, preserve paragraph breaks."""
    # Remove null bytes and most control characters (keep \n and \t)
    raw = raw.replace("\x00", "")
    raw = re.sub(r"[\x01-\x08\x0b\x0c\x0e-\x1f\x7f]", "", raw)

    # Normalize unicode whitespace (non-breaking spaces, etc.)
    raw = unicodedata.normalize("NFKC", raw)

    # Collapse runs of spaces/tabs within a line
    raw = re.sub(r"[ \t]+", " ", raw)

    # Normalize line endings
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")

    # Collapse 3+ consecutive newlines into exactly 2 (paragraph break)
    raw = re.sub(r"\n{3,}", "\n\n", raw)

    return raw.strip()


def _chunk_text(text: str, chunk_words: int = 5000) -> List[str]:
    """Split text into roughly equal chunks of ~chunk_words words."""
    words = text.split()
    if not words:
        return []

    chunks: List[str] = []
    start = 0
    while start < len(words):
        end = min(start + chunk_words, len(words))
        # Try to break on a paragraph boundary near the chunk end
        chunk = " ".join(words[start:end])
        chunks.append(chunk)
        start = end

    return chunks


# ---------------------------------------------------------------------------
# Format-specific extractors
# ---------------------------------------------------------------------------

def _extract_epub(path: str) -> List[Chapter]:
    import ebooklib
    from ebooklib import epub
    from bs4 import BeautifulSoup

    book = epub.read_epub(path, options={"ignore_ncx": False})

    # Build a title map from TOC
    toc_titles: dict = {}
    def _walk_toc(items):
        for item in items:
            if isinstance(item, epub.Link):
                # href may include a fragment (#anchor) — strip it
                href = item.href.split("#")[0]
                toc_titles[href] = item.title
            elif isinstance(item, tuple):
                # (Section, [children])
                section, children = item
                href = section.href.split("#")[0]
                toc_titles[href] = section.title
                _walk_toc(children)
            elif isinstance(item, list):
                _walk_toc(item)

    _walk_toc(book.toc)

    chapters: List[Chapter] = []
    chapter_index = 1

    for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
        # Decode HTML content
        content = item.get_content()
        try:
            html = content.decode("utf-8")
        except UnicodeDecodeError:
            html = content.decode("latin-1", errors="replace")

        soup = BeautifulSoup(html, "lxml")

        # Remove script/style tags
        for tag in soup(["script", "style", "head"]):
            tag.decompose()

        # Extract plain text preserving paragraph breaks
        parts = []
        for element in soup.find_all(["p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "br"]):
            text = element.get_text(separator=" ")
            text = text.strip()
            if text:
                parts.append(text)

        text = "\n\n".join(parts)
        text = _clean_text(text)

        if len(text) < 200:
            continue  # Skip cover pages, TOC pages, etc.

        # Determine title
        item_name = item.get_name().split("/")[-1]  # e.g., "chapter01.xhtml"
        title = toc_titles.get(item_name) or toc_titles.get(item.get_name())

        if not title:
            # Try to find a heading in the HTML
            heading = soup.find(["h1", "h2", "h3"])
            if heading:
                title = heading.get_text(strip=True)

        if not title:
            title = f"Chapter {chapter_index}"

        chapters.append(Chapter(index=chapter_index, title=title, text=text))
        chapter_index += 1

    return chapters


def _extract_pdf(path: str) -> List[Chapter]:
    import fitz  # pymupdf

    doc = fitz.open(path)
    full_text_parts = []

    for page in doc:
        text = page.get_text("text")
        if text.strip():
            full_text_parts.append(text)

    doc.close()

    full_text = "\n\n".join(full_text_parts)
    full_text = _clean_text(full_text)

    chunks = _chunk_text(full_text, chunk_words=5000)

    chapters: List[Chapter] = []
    for i, chunk in enumerate(chunks, start=1):
        chapters.append(Chapter(index=i, title=f"Part {i}", text=chunk))

    return chapters


def _extract_docx(path: str) -> List[Chapter]:
    from docx import Document

    doc = Document(path)
    paragraphs = []

    for para in doc.paragraphs:
        text = para.text.strip()
        if text:
            paragraphs.append(text)

    full_text = "\n\n".join(paragraphs)
    full_text = _clean_text(full_text)

    chunks = _chunk_text(full_text, chunk_words=5000)

    chapters: List[Chapter] = []
    for i, chunk in enumerate(chunks, start=1):
        chapters.append(Chapter(index=i, title=f"Part {i}", text=chunk))

    return chapters


def _extract_txt(path: str) -> List[Chapter]:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        raw = f.read()

    full_text = _clean_text(raw)
    chunks = _chunk_text(full_text, chunk_words=5000)

    chapters: List[Chapter] = []
    for i, chunk in enumerate(chunks, start=1):
        chapters.append(Chapter(index=i, title=f"Part {i}", text=chunk))

    return chapters


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def extract_chapters(path: str) -> List[Chapter]:
    """Extract chapters from a document file.

    Supported formats: .epub, .pdf, .docx, .txt
    Returns a list of Chapter objects.
    Raises ValueError for unsupported formats.
    """
    suffix = Path(path).suffix.lower()

    if suffix == ".epub":
        return _extract_epub(path)
    elif suffix == ".pdf":
        return _extract_pdf(path)
    elif suffix == ".docx":
        return _extract_docx(path)
    elif suffix == ".txt":
        return _extract_txt(path)
    else:
        raise ValueError(
            f"Unsupported file format: {suffix!r}. "
            "Supported formats are: .epub, .pdf, .docx, .txt"
        )
