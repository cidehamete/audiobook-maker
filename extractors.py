import re
import unicodedata
import warnings
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional
from xml.etree import ElementTree as ET
import posixpath

from bs4 import XMLParsedAsHTMLWarning


@dataclass
class Chapter:
    index: int   # 1-based
    title: str
    text: str
    source_spine_index: Optional[int] = None
    source_href: Optional[str] = None
    source_item_id: Optional[str] = None
    source_title: Optional[str] = None
    section_type: str = "body"
    chunk_index_in_source: int = 1
    chunks_in_source: int = 1
    source_spine_indexes: Optional[List[int]] = None
    source_hrefs: Optional[List[str]] = None


# ---------------------------------------------------------------------------
# Text cleaning helpers
# ---------------------------------------------------------------------------

_DROP_CAP_SPLIT_RE = re.compile(
    r"(^|[\n\r]+|[.!?][\"'”’)\]]*\s+)([A-Z])\s+([A-Z]{2,})(?=\b)",
    re.MULTILINE,
)
_ACCENT_SPLIT_RE = re.compile(r"\b([A-Za-z]{2,})\s+([^\x00-\x7F])\s+([A-Za-z])\b")


def _repair_split_words(text: str) -> str:
    """Fix common EPUB extraction artifacts before TTS.

    Some books use styled drop caps or decorative glyph spans that come through
    as split words like "S EVERINO" or accent-separated forms like "Bart ó k".
    Left untouched, those artifacts degrade TTS quality and make the voice sound
    hissier or less stable.
    """

    def _merge_drop_cap(match: re.Match[str]) -> str:
        prefix, first, rest = match.groups()
        return f"{prefix}{first}{rest.lower()}"

    repaired = _DROP_CAP_SPLIT_RE.sub(_merge_drop_cap, text)

    prev = None
    while repaired != prev:
        prev = repaired
        repaired = _ACCENT_SPLIT_RE.sub(r"\1\2\3", repaired)

    return repaired


def _clean_text(raw: str) -> str:
    """Normalize whitespace, remove control chars, preserve paragraph breaks."""
    # Remove null bytes and most control characters (keep \n and \t)
    raw = raw.replace("\x00", "")
    raw = re.sub(r"[\x01-\x08\x0b\x0c\x0e-\x1f\x7f]", "", raw)

    # Normalize unicode whitespace (non-breaking spaces, etc.)
    raw = unicodedata.normalize("NFKC", raw)

    # Collapse runs of spaces/tabs within a line
    raw = re.sub(r"[ \t]+", " ", raw)

    # Remove spaces before closing punctuation that can make TTS hesitate.
    raw = re.sub(r"\s+([,.;:!?])", r"\1", raw)

    # Normalize line endings
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")

    # Collapse 3+ consecutive newlines into exactly 2 (paragraph break)
    raw = re.sub(r"\n{3,}", "\n\n", raw)

    raw = _repair_split_words(raw)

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


def _normalize_label(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = text.lower()
    text = re.sub(r"[^a-z0-9\s]+", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _has_token(text: str, *tokens: str) -> bool:
    """Return True if any token appears as a whole word/phrase in text."""
    for token in tokens:
        pattern = r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])"
        if re.search(pattern, text):
            return True
    return False


def _classify_epub_section(title: str, text: str, href: str, spine_index: int) -> str:
    label = _normalize_label(title)
    href_label = _normalize_label(Path(href).stem)
    sample = _normalize_label(" ".join((text or "").split()[:40]))
    combined = " ".join(part for part in [label, href_label, sample] if part).strip()

    if not combined:
        return "blank"
    if _has_token(combined, "cover", "jacket", "title page", "half title", "halftitle"):
        return "cover" if spine_index <= 1 else "frontmatter"
    if spine_index <= 2 and _has_token(href_label, "title", "halftitle"):
        return "frontmatter"
    if _has_token(combined, "contents", "table of contents", "toc", "nav"):
        return "toc"
    if _has_token(combined, "copyright", "all rights reserved", "publisher s cataloging"):
        return "copyright"
    if _has_token(combined, "dedication", "epigraph", "acknowledgment", "acknowledgement"):
        return "frontmatter" if spine_index < 5 else "backmatter"
    if _has_token(combined, "about the author", "about author", "abouttheauthor", "also by", "author bio"):
        return "backmatter"
    return "body"


def _word_count(text: str) -> int:
    return len((text or "").split())


def _is_title_only_section(chapter: Chapter) -> bool:
    """Return true for tiny body sections that are really part/chapter cards."""
    if chapter.section_type != "body":
        return False

    text = (chapter.text or "").strip()
    if not text:
        return False
    if _word_count(text) > 8:
        return False

    normalized_text = _normalize_label(text)
    normalized_title = _normalize_label(chapter.title)
    if normalized_title and normalized_text and normalized_text != normalized_title:
        return False

    # Avoid merging tiny narrative sentences such as "He left." Title cards
    # generally have no sentence-final punctuation.
    if re.search(r"[.!?]$", text):
        return False

    return True


def _chapter_source_spine_indexes(chapter: Chapter) -> List[int]:
    indexes = list(chapter.source_spine_indexes or [])
    if chapter.source_spine_index is not None and chapter.source_spine_index not in indexes:
        indexes.append(chapter.source_spine_index)
    return indexes


def _chapter_source_hrefs(chapter: Chapter) -> List[str]:
    hrefs = list(chapter.source_hrefs or [])
    if chapter.source_href and chapter.source_href not in hrefs:
        hrefs.append(chapter.source_href)
    return hrefs


def _merge_title_only_sections(chapters: List[Chapter]) -> List[Chapter]:
    """Fold title-card spine items into the following body chapter.

    Some EPUBs split part/chapter labels into separate XHTML spine items. If we
    synthesize those as independent audiobook chapters the listener gets tiny
    one-word tracks. Merging keeps the narration continuous while retaining all
    original source hrefs for Player/Readest navigation.
    """
    merged: List[Chapter] = []
    pending_titles: List[Chapter] = []

    for chapter in chapters:
        if _is_title_only_section(chapter):
            pending_titles.append(chapter)
            continue

        if pending_titles and chapter.section_type == "body":
            title_text = "\n\n".join(c.text.strip() for c in pending_titles if c.text.strip())
            if title_text:
                chapter.text = f"{title_text}\n\n{chapter.text.strip()}".strip()
                chapter.title = pending_titles[-1].title or chapter.title
                chapter.source_title = chapter.title

            source_spine_indexes: List[int] = []
            source_hrefs: List[str] = []
            for source_chapter in [*pending_titles, chapter]:
                for spine_index in _chapter_source_spine_indexes(source_chapter):
                    if spine_index not in source_spine_indexes:
                        source_spine_indexes.append(spine_index)
                for href in _chapter_source_hrefs(source_chapter):
                    if href not in source_hrefs:
                        source_hrefs.append(href)

            chapter.source_spine_indexes = source_spine_indexes
            chapter.source_hrefs = source_hrefs
            if source_spine_indexes:
                chapter.source_spine_index = source_spine_indexes[-1]
            if source_hrefs:
                chapter.source_href = source_hrefs[-1]

            pending_titles = []

        if pending_titles:
            merged.extend(pending_titles)
            pending_titles = []
        merged.append(chapter)

    merged.extend(pending_titles)
    for index, chapter in enumerate(merged, start=1):
        chapter.index = index
    return merged


def _extract_block_text(soup) -> str:
    """Extract text from leaf-ish reading blocks in document order.

    Handles both standard EPUBs (text in <p> tags) and EPUBs produced by
    tools like Calibre that wrap every paragraph in a <div> instead of <p>.
    Uses a seen-set to prevent double-counting when block elements are nested
    (e.g. <p> inside <blockquote>).
    """
    block_tags = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "blockquote", "pre"}
    container_tags = block_tags | {"div"}
    parts = []
    seen_ids: set = set()

    for element in soup.find_all(list(container_tags)):
        # For <div> elements only include leaves — divs whose direct children
        # contain no other block-level or div elements.  This avoids treating
        # wrapper divs as paragraphs while still capturing EPUBs that use
        # <div> as a paragraph substitute.
        if element.name == "div":
            has_block_child = any(
                hasattr(c, "name") and c.name in container_tags
                for c in element.children
            )
            if has_block_child:
                continue

        elem_id = id(element)
        if elem_id in seen_ids:
            continue

        text = element.get_text(separator=" ", strip=True)
        if text:
            parts.append(text)
            seen_ids.add(elem_id)
            # Mark all descendant block/div elements as consumed so they are
            # not emitted again as separate paragraphs.
            for desc in element.find_all(list(container_tags)):
                seen_ids.add(id(desc))

    return _clean_text("\n\n".join(parts))


def _epub_join(base_dir: str, href: str) -> str:
    if not href:
        return href
    return posixpath.normpath(posixpath.join(base_dir, href)) if base_dir else posixpath.normpath(href)


# Chapters longer than this will be split into ~SPLIT_TARGET_WORDS-word parts.
# Set high enough to leave normal book chapters (typically < 15 000 words) intact
# while catching spine items that contain multiple chapters worth of prose with
# no internal structure (common in Calibre-converted EPUBs).
_MAX_CHAPTER_WORDS = 15_000
_SPLIT_TARGET_WORDS = 5_000


def _split_at_paragraphs(text: str, target_words: int) -> List[str]:
    """Split text at paragraph boundaries, targeting ~target_words per chunk."""
    paragraphs = [p for p in re.split(r"\n\n+", text.strip()) if p.strip()]
    chunks: List[str] = []
    current_parts: List[str] = []
    current_words = 0

    for para in paragraphs:
        para_words = _word_count(para)
        if current_words + para_words > target_words and current_parts:
            chunks.append("\n\n".join(current_parts))
            current_parts = [para]
            current_words = para_words
        else:
            current_parts.append(para)
            current_words += para_words

    if current_parts:
        chunks.append("\n\n".join(current_parts))

    return chunks if chunks else [text]


def _split_large_chapters(chapters: List[Chapter]) -> List[Chapter]:
    """Break any chapter that exceeds _MAX_CHAPTER_WORDS into paragraph-aligned parts.

    Chapters that already have sensible lengths are left untouched.  The
    chunk_index_in_source / chunks_in_source fields on Chapter are used so
    downstream code (player navigation, manifest building) knows that multiple
    Chapter objects came from the same spine item.
    """
    result: List[Chapter] = []

    for chapter in chapters:
        if _word_count(chapter.text) <= _MAX_CHAPTER_WORDS:
            result.append(chapter)
            continue

        parts = _split_at_paragraphs(chapter.text, _SPLIT_TARGET_WORDS)
        if len(parts) <= 1:
            result.append(chapter)
            continue

        for i, part_text in enumerate(parts, start=1):
            part_title = f"{chapter.title}, Part {i}"
            result.append(Chapter(
                index=chapter.index,  # renumbered below
                title=part_title,
                text=part_text,
                source_spine_index=chapter.source_spine_index,
                source_href=chapter.source_href,
                source_item_id=chapter.source_item_id,
                source_title=chapter.source_title,
                section_type=chapter.section_type,
                chunk_index_in_source=i,
                chunks_in_source=len(parts),
                source_spine_indexes=chapter.source_spine_indexes,
                source_hrefs=chapter.source_hrefs,
            ))

    for index, chapter in enumerate(result, start=1):
        chapter.index = index

    return result


def _parse_epub_toc_titles(book_zip: zipfile.ZipFile, manifest: dict, opf_dir: str) -> dict:
    from bs4 import BeautifulSoup

    toc_titles: dict = {}

    for item in manifest.values():
        href = item.get("href", "")
        media_type = item.get("media-type", "")
        properties = item.get("properties", "")
        full_path = _epub_join(opf_dir, href)

        if "nav" in properties:
            try:
                soup = BeautifulSoup(book_zip.read(full_path), "lxml")
            except KeyError:
                continue
            nav = (
                soup.find("nav", attrs={"epub:type": "toc"})
                or soup.find("nav", attrs={"role": "doc-toc"})
                or soup.find("nav")
            )
            if not nav:
                continue
            for link in nav.find_all("a", href=True):
                target = link["href"].split("#")[0].strip()
                if not target:
                    continue
                title = link.get_text(" ", strip=True)
                if not title:
                    continue
                normalized_target = _epub_join(posixpath.dirname(full_path), target)
                toc_titles[normalized_target] = title
                toc_titles[posixpath.basename(normalized_target)] = title

        elif media_type == "application/x-dtbncx+xml" or href.lower().endswith(".ncx"):
            try:
                root = ET.fromstring(book_zip.read(full_path))
            except Exception:
                continue
            for nav_point in root.findall(".//{http://www.daisy.org/z3986/2005/ncx/}navPoint"):
                label = nav_point.findtext(".//{http://www.daisy.org/z3986/2005/ncx/}text", default="")
                content = nav_point.find(".//{http://www.daisy.org/z3986/2005/ncx/}content")
                src = (content.attrib.get("src", "") if content is not None else "").split("#")[0].strip()
                if not label or not src:
                    continue
                normalized_target = _epub_join(posixpath.dirname(full_path), src)
                toc_titles[normalized_target] = label.strip()
                toc_titles[posixpath.basename(normalized_target)] = label.strip()

    return toc_titles


# ---------------------------------------------------------------------------
# Format-specific extractors
# ---------------------------------------------------------------------------

def _extract_epub(path: str) -> List[Chapter]:
    from bs4 import BeautifulSoup

    with zipfile.ZipFile(path) as book_zip:
        container = ET.fromstring(book_zip.read("META-INF/container.xml"))
        rootfile = container.find(".//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile")
        if rootfile is None or "full-path" not in rootfile.attrib:
            raise ValueError("EPUB container.xml missing package rootfile")

        opf_path = rootfile.attrib["full-path"]
        opf_dir = posixpath.dirname(opf_path)
        package = ET.fromstring(book_zip.read(opf_path))
        ns = {"opf": "http://www.idpf.org/2007/opf"}

        manifest = {}
        for item in package.findall(".//opf:manifest/opf:item", ns):
            item_id = item.attrib.get("id")
            if item_id:
                manifest[item_id] = dict(item.attrib)

        spine_items = [
            itemref.attrib.get("idref")
            for itemref in package.findall(".//opf:spine/opf:itemref", ns)
            if itemref.attrib.get("idref")
        ]
        toc_titles = _parse_epub_toc_titles(book_zip, manifest, opf_dir)

        chapters: List[Chapter] = []
        chapter_index = 1

        for spine_index, item_id in enumerate(spine_items):
            item = manifest.get(item_id or "")
            if not item:
                continue
            media_type = item.get("media-type", "")
            if "html" not in media_type and "xhtml" not in media_type:
                continue

            item_href = item.get("href", "")
            full_path = _epub_join(opf_dir, item_href)
            try:
                content = book_zip.read(full_path)
            except KeyError:
                continue
            try:
                html = content.decode("utf-8")
            except UnicodeDecodeError:
                html = content.decode("latin-1", errors="replace")

            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
                try:
                    soup = BeautifulSoup(html, "xml")
                except Exception:
                    soup = BeautifulSoup(html, "lxml")

            # Remove script/style tags
            for tag in soup(["script", "style", "head"]):
                tag.decompose()

            text = _extract_block_text(soup)

            item_name = posixpath.basename(full_path)
            title = toc_titles.get(full_path) or toc_titles.get(item_name)

            if not title:
                heading = soup.find(["h1", "h2", "h3"])
                if heading:
                    title = heading.get_text(strip=True)

            if not title:
                title = f"Chapter {chapter_index}"

            section_type = _classify_epub_section(title, text, item_href, spine_index)
            if section_type in {"cover", "toc", "blank"}:
                continue
            if len(text) < 120 and section_type != "body":
                continue

            chapters.append(
                Chapter(
                    index=chapter_index,
                    title=title,
                    text=text,
                    source_spine_index=spine_index,
                    source_href=full_path,
                    source_item_id=item_id,
                    source_title=title,
                    section_type=section_type,
                    source_spine_indexes=[spine_index],
                    source_hrefs=[full_path],
                )
            )
            chapter_index += 1

        merged = _merge_title_only_sections(chapters)
        return _split_large_chapters(merged)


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
