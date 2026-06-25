# Readest Learnings for Audiobook Player

Analysis of [readest/readest](https://github.com/readest/readest) source code, specifically:
- `useAnnotationEditor.ts` — drag-to-select highlight editor
- `useSearchNav.ts` — search result navigation
- `hooks/` directory listing (TTS, progress, sync, text selection)
- `reader/components/` (TTSBar, TTSControl, TTSPanel, TTSIcon)
- VoiceDream app screenshot (reference for word-sync UX)

---

## 1. Media Session API — Must-Have for iPhone

**Source:** `useTTSMediaSession.ts` in Readest's hooks

Readest integrates the Web Media Session API so that iPhone lock screen controls, AirPods double-tap, and headphone buttons work natively. This is the single biggest win to port directly.

Add this to `player.js` when a chapter starts playing:

```js
function updateMediaSession(chapter) {
  if (!('mediaSession' in navigator)) return;

  navigator.mediaSession.metadata = new MediaMetadata({
    title: chapter.title,
    artist: manifest.voice_name,
    album: manifest.title,
  });

  navigator.mediaSession.setActionHandler('previoustrack', () => prevChapter());
  navigator.mediaSession.setActionHandler('nexttrack', () => nextChapter());
  navigator.mediaSession.setActionHandler('seekbackward', ({ seekOffset }) => {
    audioEl.currentTime = Math.max(0, audioEl.currentTime - (seekOffset ?? 30));
  });
  navigator.mediaSession.setActionHandler('seekforward', ({ seekOffset }) => {
    audioEl.currentTime = Math.min(audioEl.duration, audioEl.currentTime + (seekOffset ?? 30));
  });
  navigator.mediaSession.setActionHandler('seekto', ({ seekTime }) => {
    if (seekTime != null) audioEl.currentTime = seekTime;
  });
}

// Update position state so the lock screen scrubber is accurate
audioEl.addEventListener('timeupdate', () => {
  if (!('mediaSession' in navigator)) return;
  navigator.mediaSession.setPositionState({
    duration: audioEl.duration,
    playbackRate: audioEl.playbackRate,
    position: audioEl.currentTime,
  });
});
```

---

## 2. Soft Deletes for Highlights

**Source:** `BookNote.deletedAt` field used throughout `useAnnotationEditor.ts`

Readest never hard-deletes an annotation. Instead it stamps `deletedAt: Date.now()` and filters those out in the UI. This is a small change with big payoff: no accidental data loss, and trivial future sync support.

Update the highlight data model in `player.js`:

```js
// Current spec
{ id, book_slug, chapter_index, word_start, word_end, text, saved_at }

// Readest-inspired — add these fields
{
  id,
  book_slug,
  chapter_index,
  chapter_title,
  word_start,
  word_end,
  audio_time,        // NEW: exact audio timestamp when highlight was saved (seconds)
  text,
  note,             // NEW: optional user annotation/comment on the highlight
  color,            // NEW: "amber" | "green" | "blue" | "pink" (default: "amber")
  saved_at,
  updated_at,       // NEW
  deleted_at,       // NEW: null = active, timestamp = soft-deleted
}
```

Then filter highlights:
```js
function getActiveHighlights() {
  return allHighlights.filter(h => h.book_slug === manifest.slug && !h.deleted_at);
}

function deleteHighlight(id) {
  const h = allHighlights.find(h => h.id === id);
  if (h) {
    h.deleted_at = Date.now();
    saveHighlights();
  }
}
```

The `audio_time` field is unique to your player — no ebook reader has this. It lets users jump back to the exact moment they were listening when they made the highlight.

---

## 3. Word-Snap for Touch Selection

**Source:** `snapRangeToWords(newRange)` in `useAnnotationEditor.ts`

Readest snaps any drag-selection to the nearest word boundary after the user lifts their finger. The `useAnnotationEditor` hook also tracks two `HandlePositions` (start/end) — the blue dot cursors visible in the VoiceDream screenshot.

For the audiobook player, a simpler tap-to-select pattern already exists in the spec. Enhance it with snapping and visual handles:

```js
// When user taps word N to start selection, show a START handle marker
// When user taps word M to end selection, show an END handle marker
// Clamp word indices so start < end

function startHighlight(wordIndex) {
  selectionStart = wordIndex;
  selectionEnd = null;
  showHandle('start', wordIndex);
  showToast('Tap a second word to complete highlight');
}

function endHighlight(wordIndex) {
  if (wordIndex <= selectionStart) {
    // Swap if user tapped earlier word
    selectionEnd = selectionStart;
    selectionStart = wordIndex;
  } else {
    selectionEnd = wordIndex;
  }
  renderHighlightPreview(selectionStart, selectionEnd);
  showSaveButton();
}
```

The VoiceDream screenshot shows this well: two blue dot handles at the selection boundaries, with the entire selection range filled in amber.

---

## 4. Full-Text Search with Web Worker + Audio Seek

**Source:** `useSearchNav.ts` + `find-in-file-worker` build artifacts

Readest's search uses:
1. A **Web Worker** to index/search without blocking the UI
2. **CFI-based results** with `sectionLabel` (chapter title) for grouping
3. **Page-aware prev/next navigation** (jumps to the next page that has a result, not just the next individual match)
4. **`searchProgress`** — results stream in incrementally as sections are indexed

For your player, adapt this into a word-index–based search. The key unique advantage: **clicking a result seeks the audio to that word's timestamp**.

```js
// Build index on chapter load (can be lazy/incremental across chapters)
function buildSearchIndex(chapters) {
  return chapters.map((ch, chapterIndex) => ({
    chapterIndex,
    chapterTitle: ch.title,
    words: ch.words, // the same words array used for TTS sync
  }));
}

// Search returns { chapterIndex, chapterTitle, wordIndex, context }
function searchBook(query, index) {
  const q = query.toLowerCase().trim();
  const results = [];
  for (const ch of index) {
    for (let i = 0; i < ch.words.length; i++) {
      if (ch.words[i].word.toLowerCase().includes(q)) {
        // Build a context snippet of ±8 words
        const start = Math.max(0, i - 8);
        const end = Math.min(ch.words.length - 1, i + 8);
        const context = ch.words.slice(start, end + 1).map(w => w.word).join(' ');
        results.push({
          chapterIndex: ch.chapterIndex,
          chapterTitle: ch.chapterTitle,
          wordIndex: i,
          audioTime: ch.words[i].start, // ← from the timestamps JSON
          context,
          matchStart: i - start, // offset of match within context snippet
        });
      }
    }
  }
  return results;
}

// Navigate to a result: load chapter, seek audio, scroll to word
function jumpToResult(result) {
  loadChapter(result.chapterIndex).then(() => {
    audioEl.currentTime = result.audioTime;
    scrollToWord(result.wordIndex);
    flashWord(result.wordIndex); // briefly highlight the matched word in yellow
  });
}
```

The search results UI should mirror Readest's `SearchResultsNav` pattern: grouped by chapter, with prev/next arrows and a count like "3 / 17 results".

---

## 5. Sentence-Level Highlighting (VoiceDream Pattern)

The VoiceDream screenshot shows the current playback position highlighted at the **sentence level** (entire sentence has amber background), not word-by-word. This is much less visually noisy during long reading sessions.

Implement this by grouping words into sentences using punctuation as boundaries:

```js
// Pre-process words into sentences on chapter load
function buildSentences(words) {
  const sentences = [];
  let current = { startIndex: 0, words: [] };
  for (let i = 0; i < words.length; i++) {
    current.words.push(i);
    if (/[.!?]$/.test(words[i].word) || i === words.length - 1) {
      sentences.push({ ...current, endIndex: i });
      current = { startIndex: i + 1, words: [] };
    }
  }
  return sentences;
}

// On timeupdate, find the current sentence (not just word)
function getCurrentSentence(currentTime, sentences, words) {
  return sentences.find(s =>
    words[s.startIndex].start <= currentTime &&
    (s.endIndex === words.length - 1 || words[s.endIndex + 1].start > currentTime)
  );
}
```

Then apply the `.current-sentence` class to all spans in that sentence, not just the current word:

```css
.current-sentence { background: rgba(196, 154, 58, 0.35); border-radius: 3px; }
.current-word { background: rgba(196, 154, 58, 0.65); border-radius: 2px; }
```

This gives the VoiceDream effect: a softer amber wash over the sentence with a slightly darker highlight on the exact word.

---

## 6. Progress Auto-Save (from `useProgressAutoSave.ts`)

Readest has a dedicated hook for auto-saving reading position every N seconds and on pause. Add this to `player.js`:

```js
let lastSavedPosition = null;

function saveProgress() {
  const progress = {
    book_slug: manifest.slug,
    chapter_index: currentChapterIndex,
    audio_time: audioEl.currentTime,
    word_index: currentWordIndex,
    saved_at: Date.now(),
  };
  if (JSON.stringify(progress) !== JSON.stringify(lastSavedPosition)) {
    localStorage.setItem(`progress:${manifest.slug}`, JSON.stringify(progress));
    lastSavedPosition = progress;
  }
}

// Auto-save every 30 seconds + on pause + on chapter change
setInterval(saveProgress, 30_000);
audioEl.addEventListener('pause', saveProgress);

function resumeProgress() {
  const saved = JSON.parse(localStorage.getItem(`progress:${manifest.slug}`) || 'null');
  if (saved && saved.chapter_index != null) {
    loadChapter(saved.chapter_index).then(() => {
      audioEl.currentTime = saved.audio_time || 0;
    });
  }
}
```

---

## 7. Chapter Navigation UX (VoiceDream Pattern)

The bottom bar in VoiceDream shows `← — →` arrows for chapter navigation alongside a percentage progress indicator. Add both to the player controls bar:

```html
<!-- Bottom controls bar -->
<div class="controls">
  <button id="prev-chapter" aria-label="Previous chapter">‹‹</button>
  <button id="seek-back">−30s</button>
  <button id="play-pause">▶</button>
  <button id="seek-forward">+30s</button>
  <button id="next-chapter" aria-label="Next chapter">››</button>
</div>
<div class="progress-bar-row">
  <input type="range" id="scrubber">
  <span id="time-display">0:00 / 0:00</span>
</div>
<div class="book-progress">
  <span id="book-percent">0%</span>   <!-- whole-book progress, not just chapter -->
  <span id="chapter-label">Chapter 1: Title</span>
</div>
```

Calculate whole-book percentage from total word count across all chapters:
```js
function getBookProgressPercent() {
  const wordsBeforeCurrentChapter = manifest.chapters
    .slice(0, currentChapterIndex)
    .reduce((sum, ch) => sum + ch.word_count, 0);
  const currentChapterWords = manifest.chapters[currentChapterIndex].word_count;
  const wordsFraction = currentWordIndex / currentChapterWords;
  const totalWords = manifest.chapters.reduce((sum, ch) => sum + ch.word_count, 0);
  return Math.round(((wordsBeforeCurrentChapter + currentWordIndex) / totalWords) * 100);
}
```

---

## Summary: Priority Order

| Feature | Effort | Impact | Source |
|---|---|---|---|
| Media Session API (lock screen controls) | Low | Very High | `useTTSMediaSession.ts` |
| Progress auto-save + resume | Low | High | `useProgressAutoSave.ts` |
| Sentence-level highlighting | Low | High | VoiceDream screenshot |
| Soft deletes + `audio_time` on highlights | Low | Medium | `useAnnotationEditor.ts` |
| Chapter nav + whole-book % progress | Medium | High | VoiceDream screenshot |
| Word-snap + visual selection handles | Medium | Medium | `useAnnotationEditor.ts` |
| Full-text search with audio seek | High | High | `useSearchNav.ts` |
| Multi-color highlights + notes | Medium | Medium | `BookNote` data model |
