/**
 * Audiobook Player — player.js
 * Plain vanilla JS. No dependencies.
 */

(function () {
  "use strict";

  // ---------------------------------------------------------------------------
  // State
  // ---------------------------------------------------------------------------

  let manifest = null;
  let currentChapterIndex = 0;   // 0-based into manifest.chapters
  let timestampData = null;      // current chapter's timestamp JSON
  let wordSpans = [];            // flat array of all word <span> elements
  let currentWordIndex = -1;
  let isScrubbing = false;

  // Highlight selection state
  let highlightStart = null;     // word index
  let highlightEnd = null;
  let pendingHighlight = null;   // { start, end }

  // Saved highlights: array of objects
  let savedHighlights = [];

  let currentPara = null;         // the <p> element currently being read

  // Progress auto-save
  let lastSavedPosition = null;

  // Monotonic load token. Incremented on every loadChapter() call so that a
  // slow async load that resolves *after* a newer one can detect it has been
  // superseded and refuse to touch audio.src / currentTime / play(). This is
  // what prevents two chapters decoding at once ("overlapping voices").
  let loadToken = 0;

  // ---------------------------------------------------------------------------
  // DOM refs
  // ---------------------------------------------------------------------------

  const loadingOverlay  = document.getElementById("loading-overlay");
  const loadingText     = document.getElementById("loading-text");
  const errorOverlay    = document.getElementById("error-overlay");
  const errorMessage    = document.getElementById("error-message");

  const drawerOverlay   = document.getElementById("drawer-overlay");
  const chapterDrawer   = document.getElementById("chapter-drawer");
  const closeDrawerBtn  = document.getElementById("close-drawer-btn");
  const openDrawerBtn   = document.getElementById("open-drawer-btn");
  const chapterList     = document.getElementById("chapter-list");

  const highlightsPanel    = document.getElementById("highlights-panel");
  const openHighlightsBtn  = document.getElementById("open-highlights-btn");
  const closeHighlightsBtn = document.getElementById("close-highlights-btn");
  const highlightsList     = document.getElementById("highlights-list");

  const playerLayout    = document.getElementById("player-layout");
  const bookTitle       = document.getElementById("book-title");
  const chapterTitleBar = document.getElementById("chapter-title-bar");
  const chapterTitleText= document.getElementById("chapter-title-text");
  const textArea        = document.getElementById("text-area");

  const saveHighlightBar    = document.getElementById("save-highlight-bar");
  const saveHighlightBtn    = document.getElementById("save-highlight-btn");
  const copyHighlightBtn    = document.getElementById("copy-highlight-btn");
  const cancelHighlightBtn  = document.getElementById("cancel-highlight-btn");
  const exportHighlightsBtn = document.getElementById("export-highlights-btn");

  const audio         = document.getElementById("audio-player");
  const playPauseBtn  = document.getElementById("play-pause-btn");
  const prevChapterBtn= document.getElementById("prev-chapter-btn");
  const nextChapterBtn= document.getElementById("next-chapter-btn");
  const scrubber      = document.getElementById("scrubber");
  const timeCurrent   = document.getElementById("time-current");
  const timeTotal     = document.getElementById("time-total");
  const speedBtns     = document.querySelectorAll(".speed-btn");

  // ---------------------------------------------------------------------------
  // Initialization
  // ---------------------------------------------------------------------------

  async function init() {
    const params = new URLSearchParams(window.location.search);
    const manifestUrl = params.get("manifest");

    if (!manifestUrl) {
      showError("No manifest URL provided. Add ?manifest=URL to the address.");
      return;
    }

    try {
      loadingText.textContent = "Fetching manifest…";
      const resp = await fetch(manifestUrl, { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status} fetching manifest`);
      manifest = await resp.json();
    } catch (err) {
      showError(`Failed to load manifest: ${err.message} (URL: ${manifestUrl.slice(0, 80)}…)`);
      return;
    }

    bookTitle.textContent = manifest.title || "Audiobook";
    document.title = manifest.title || "Audiobook Player";

    buildChapterList();
    loadSavedHighlights();
    setupControls();
    hideLoading();

    // Auto-save position every 10 seconds; clear the interval when the page unloads
    const saveIntervalId = setInterval(saveProgress, 10_000);

    // Save immediately when the page is hidden or closed
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") saveProgress();
    });
    window.addEventListener("pagehide", () => {
      clearInterval(saveIntervalId);
      saveProgress();
    });

    // When iOS restores the page from the back/forward cache (e.g. after the
    // screen was locked), the audio element keeps its real state but in-flight
    // async work and the UI may be stale. Invalidate any pending load so a
    // late-resolving loadChapter can't start a second, overlapping playback,
    // and resync the visible controls to the element's actual state.
    window.addEventListener("pageshow", (e) => {
      if (!e.persisted) return;
      loadToken++;                       // cancel any superseded in-flight load
      const playing = !audio.paused && !audio.ended;
      playPauseBtn.textContent = playing ? "⏸" : "▶";
      playPauseBtn.setAttribute("aria-label", playing ? "Pause" : "Play");
      if (manifest) updateMediaSession(manifest.chapters[currentChapterIndex]);
    });

    resumeProgress();
  }

  // ---------------------------------------------------------------------------
  // Loading / Error UI
  // ---------------------------------------------------------------------------

  function hideLoading() {
    loadingOverlay.hidden = true;
    playerLayout.style.display = "";
  }

  function showError(msg) {
    loadingOverlay.hidden = true;
    errorOverlay.hidden = false;
    errorMessage.textContent = msg;
  }

  // ---------------------------------------------------------------------------
  // Chapter management
  // ---------------------------------------------------------------------------

  function buildChapterList() {
    chapterList.innerHTML = "";
    manifest.chapters.forEach((ch, idx) => {
      const li = document.createElement("li");
      li.className = "chapter-item";
      li.dataset.idx = idx;
      li.textContent = ch.title;
      li.setAttribute("role", "button");
      li.setAttribute("tabindex", "0");
      li.addEventListener("click", () => {
        loadChapter(idx);
        closeDrawer();
      });
      li.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          loadChapter(idx);
          closeDrawer();
        }
      });
      chapterList.appendChild(li);
    });
  }

  function updateChapterListUI() {
    document.querySelectorAll(".chapter-item").forEach((item) => {
      const isActive = parseInt(item.dataset.idx) === currentChapterIndex;
      item.classList.toggle("chapter-item--active", isActive);
    });
  }

  async function loadChapter(idx) {
    if (!manifest || idx < 0 || idx >= manifest.chapters.length) return false;

    const myToken = ++loadToken;
    currentChapterIndex = idx;
    const chapter = manifest.chapters[idx];

    // Save progress before leaving current chapter
    saveProgress();

    // Stop current audio
    audio.pause();
    audio.src = "";
    currentWordIndex = -1;
    if (currentPara) { currentPara.classList.remove("current-para"); currentPara = null; }
    wordSpans = [];
    clearHighlightSelection();

    updateChapterListUI();
    chapterTitleText.textContent = chapter.title;

    // Load timestamp data
    try {
      loadingText.textContent = `Loading ${chapter.title}…`;
      loadingOverlay.hidden = false;
      playerLayout.style.opacity = "0.5";

      const resp = await fetch(chapter.timestamps_url);
      if (myToken !== loadToken) return false;   // superseded by a newer load
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      timestampData = await resp.json();
    } catch (err) {
      console.error("Failed to load timestamps:", err);
      timestampData = { words: [] };
    }
    if (myToken !== loadToken) return false;     // superseded while parsing

    // Fetch chapter text from chapters.json (manifest chapters don't include text)
    let chapterText = "";
    try {
      const textUrl = chapter.audio_url.replace(/\/audio\/chapter_\d+\.mp3$/, "/text/chapters.json");
      const resp = await fetch(textUrl);
      if (myToken !== loadToken) return false;   // superseded by a newer load
      if (resp.ok) {
        const allChapters = await resp.json();
        const found = allChapters.find((c) => c.index === chapter.index);
        if (found) chapterText = found.text;
      }
    } catch (err) {
      console.warn("Could not load chapter text:", err);
    }
    if (myToken !== loadToken) return false;     // superseded while parsing

    // Render text
    renderChapterText(chapterText, timestampData.words);

    // Apply saved highlights for this chapter
    applySavedHighlightsToDOM();

    // Build word position cache and loupe content after layout settles.
    // Double-rAF: the first frame schedules layout work, the second fires after
    // the browser has actually committed the paint — critical on iOS where a
    // single rAF can fire before WebKit has finished reflowing the new text.
    requestAnimationFrame(() => requestAnimationFrame(() => {
      buildWordPositionCache();
      buildLoupeContent();
    }));

    // Load audio
    audio.src = chapter.audio_url;
    audio.load();
    scrubber.value = 0;
    timeCurrent.textContent = "0:00";
    timeTotal.textContent = formatTime(chapter.duration_seconds || 0);

    loadingOverlay.hidden = true;
    playerLayout.style.opacity = "";

    // Update lock-screen / AirPods controls
    updateMediaSession(chapter);
    return true;
  }

  // Set audio.currentTime safely. On iOS the element is not seekable until its
  // metadata has loaded, so a currentTime assignment made right after
  // audio.load() is silently dropped and playback starts at 0 — the classic
  // "jumped back to the beginning of the chapter" bug. This waits for readiness
  // and is guarded by the load token so a stale seek can't fire on a new chapter.
  function seekWhenReady(time, token) {
    const target = Math.max(0, time || 0);
    if (target <= 0) return;
    const doSeek = () => {
      if (token != null && token !== loadToken) return;  // chapter changed
      try { audio.currentTime = target; } catch (e) { /* not seekable yet */ }
    };
    if (audio.readyState >= 1) {        // HAVE_METADATA or better
      doSeek();
    } else {
      audio.addEventListener("loadedmetadata", doSeek, { once: true });
    }
  }

  // ---------------------------------------------------------------------------
  // Text rendering (markdown-aware)
  // ---------------------------------------------------------------------------

  function renderChapterText(text, words) {
    textArea.innerHTML = "";
    wordSpans = [];

    if (!text) {
      if (words && words.length > 0) {
        text = words.map((w) => w.word).join(" ");
      } else {
        textArea.innerHTML = '<p class="no-text">No text available for this chapter.</p>';
        return;
      }
    }

    // Parse markdown → HTML using marked.js (CDN), fall back to plain paragraphs
    let html;
    if (typeof marked !== "undefined") {
      html = marked.parse(text, { mangle: false, headerIds: false });
    } else {
      html = text
        .split(/\n\n+/)
        .map((p) => `<p>${p.trim()}</p>`)
        .join("\n");
    }

    const temp = document.createElement("div");
    temp.innerHTML = html;

    let globalWordIdx = 0;
    const HEADING_TAGS = new Set(["h1", "h2", "h3", "h4", "h5", "h6"]);

    // Recursively walk parsed DOM. Wrap every text-node word in a <span>.
    // isHeading = true means we're inside a heading (no current-word highlight).
    function processNode(node, isHeading, outputParent) {
      // Text node: tokenize and wrap each word
      if (node.nodeType === Node.TEXT_NODE) {
        const raw = node.textContent;
        if (!raw) return;
        const tokens = raw.split(/(\s+)/);
        for (const token of tokens) {
          if (/^\s*$/.test(token)) {
            outputParent.appendChild(document.createTextNode(token));
          } else {
            const span = document.createElement("span");
            span.className = "word";
            span.dataset.wordIndex = globalWordIdx;
            if (isHeading) span.dataset.heading = "true";
            span.textContent = token;
            wordSpans.push(span);
            outputParent.appendChild(span);
            globalWordIdx++;
          }
        }
        return;
      }

      if (node.nodeType !== Node.ELEMENT_NODE) return;

      const tag = node.tagName.toLowerCase();

      // Horizontal rule: just insert, no word spans
      if (tag === "hr") {
        const hr = document.createElement("hr");
        hr.className = "text-hr";
        outputParent.appendChild(hr);
        return;
      }

      // Map marked's output tags to our styled elements
      let el;
      let childIsHeading = isHeading;
      switch (tag) {
        case "h1":
          el = document.createElement("h2");
          el.className = "text-heading-1";
          childIsHeading = true;
          break;
        case "h2":
          el = document.createElement("h3");
          el.className = "text-heading-2";
          childIsHeading = true;
          break;
        case "h3": case "h4": case "h5": case "h6":
          el = document.createElement("h4");
          el.className = "text-heading-2";
          childIsHeading = true;
          break;
        case "p":
          el = document.createElement("p");
          el.className = "text-para";
          break;
        case "em": case "i":
          el = document.createElement("em");
          break;
        case "strong": case "b":
          el = document.createElement("strong");
          break;
        case "blockquote":
          el = document.createElement("blockquote");
          el.className = "text-blockquote";
          break;
        default:
          el = document.createElement("span");
          break;
      }

      for (const child of node.childNodes) {
        processNode(child, childIsHeading, el);
      }
      outputParent.appendChild(el);
    }

    for (const child of temp.childNodes) {
      processNode(child, false, textArea);
    }
  }

  // ---------------------------------------------------------------------------
  // Audio sync
  // ---------------------------------------------------------------------------

  let lastUIUpdate = 0;  // timestamp of last scrubber/time-display update

  audio.addEventListener("timeupdate", () => {
    if (isScrubbing) return;
    const t = audio.currentTime;

    // Word sync runs every tick — O(1) during normal playback via the fast path
    if (timestampData && timestampData.words.length > 0) {
      const idx = binarySearchWord(timestampData.words, t);
      if (idx !== currentWordIndex) setCurrentWord(idx);
    }

    // Scrubber, time display, and mediaSession only need ~4 updates/sec max.
    // Throttle to once per 250ms to avoid layout work on every browser tick.
    const now = performance.now();
    if (now - lastUIUpdate < 250) return;
    lastUIUpdate = now;

    if (audio.duration && isFinite(audio.duration)) {
      scrubber.value = (t / audio.duration) * 100;
    }
    timeCurrent.textContent = formatTime(t);

    if ("mediaSession" in navigator && audio.duration && isFinite(audio.duration)) {
      try {
        navigator.mediaSession.setPositionState({
          duration: audio.duration,
          playbackRate: audio.playbackRate,
          position: t,
        });
      } catch (e) { /* ignore if not supported */ }
    }
  }, { passive: true });

  audio.addEventListener("loadedmetadata", () => {
    if (isFinite(audio.duration)) {
      timeTotal.textContent = formatTime(audio.duration);
    }
  });

  audio.addEventListener("ended", () => {
    playPauseBtn.textContent = "▶";
    playPauseBtn.setAttribute("aria-label", "Play");
    // Auto-load next chapter
    if (currentChapterIndex < manifest.chapters.length - 1) {
      const advancingFrom = currentChapterIndex;
      loadChapter(advancingFrom + 1).then((ok) => {
        // Only auto-play if this load is still the active one. Guards against a
        // late-resolving advance (e.g. fired while the screen was locked) playing
        // on top of a chapter the user has since navigated to.
        if (!ok) return;
        audio.play().catch(() => {});
        playPauseBtn.textContent = "⏸";
        playPauseBtn.setAttribute("aria-label", "Pause");
      });
    }
  });

  audio.addEventListener("play", () => {
    playPauseBtn.textContent = "⏸";
    playPauseBtn.setAttribute("aria-label", "Pause");
  });

  audio.addEventListener("pause", () => {
    playPauseBtn.textContent = "▶";
    playPauseBtn.setAttribute("aria-label", "Play");
    saveProgress();
  });

  function binarySearchWord(words, time) {
    // Fast path: during normal sequential playback the current word is almost
    // always the same or the very next one.  Check currentWordIndex first,
    // then scan forward a few words — O(1) in the common case.
    // Falls back to O(log N) binary search only when scrubbing or jumping.
    if (currentWordIndex >= 0 && currentWordIndex < words.length) {
      const cur = words[currentWordIndex];
      if (time >= cur.start && time < cur.end) return currentWordIndex;    // same word

      if (time >= cur.end) {
        // Scan forward up to 8 words (covers speed changes, timestamp gaps, etc.)
        const limit = Math.min(words.length, currentWordIndex + 8);
        for (let i = currentWordIndex + 1; i < limit; i++) {
          const w = words[i];
          if (time >= w.start && time < w.end) return i;
          if (time < w.start) break;  // overshot — fall through to binary search
        }
      }
    }

    // Full binary search — used on seek, scrub, or after a gap in timestamps
    let lo = 0;
    let hi = words.length - 1;
    let result = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      const w = words[mid];
      if (time >= w.start && time < w.end) return mid;
      else if (time < w.start) hi = mid - 1;
      else { result = mid; lo = mid + 1; }
    }
    return result;
  }

  function setCurrentWord(idx) {
    currentWordIndex = idx;

    if (idx >= 0 && idx < wordSpans.length) {
      const span = wordSpans[idx];

      // Frame the current paragraph — move the border if we've crossed into a new <p>
      const para = span.closest("p");
      if (para !== currentPara) {
        if (currentPara) currentPara.classList.remove("current-para");
        currentPara = para;
        if (currentPara) currentPara.classList.add("current-para");
      }

      // Scroll to keep the current word visible
      scrollWordIntoView(span);
    } else if (idx < 0) {
      if (currentPara) { currentPara.classList.remove("current-para"); currentPara = null; }
    }
  }

  // Cache the text area height — it only changes on window resize, not per word.
  let textAreaH = 0;

  // ---- Word position cache ---------------------------------------------------
  // Rebuilt once per chapter (and on resize). Stores scroll-adjusted center
  // coords relative to the textArea top-left corner, so they stay valid as the
  // user scrolls. Using Float32Arrays for fast iteration during handle drag.
  let wordCX = null;          // Float32Array  — cx per word
  let wordCY = null;          // Float32Array  — cy per word (scroll-adjusted)
  let wordLeft  = null;       // Float32Array  — left edge (for positionHandles)
  let wordRight = null;       // Float32Array  — right edge
  let wordBottom = null;      // Float32Array  — bottom edge
  let cacheTALeft = 0;        // textArea viewport left (stable between scrolls)
  let cacheTATop  = 0;        // textArea viewport top

  function buildWordPositionCache() {
    const n = wordSpans.length;
    wordCX = new Float32Array(n);
    wordCY = new Float32Array(n);
    wordLeft   = new Float32Array(n);
    wordRight  = new Float32Array(n);
    wordBottom = new Float32Array(n);
    const ta = textArea.getBoundingClientRect();
    cacheTALeft = ta.left;
    cacheTATop  = ta.top;
    const st = textArea.scrollTop;
    for (let i = 0; i < n; i++) {
      const r = wordSpans[i].getBoundingClientRect();
      wordCX[i]     = (r.left + r.right)  / 2 - ta.left;
      wordCY[i]     = (r.top  + r.bottom) / 2 - ta.top + st;
      wordLeft[i]   = r.left   - ta.left;
      wordRight[i]  = r.right  - ta.left;
      wordBottom[i] = r.bottom - ta.top  + st;
    }
  }

  new ResizeObserver(() => {
    textAreaH = textArea.clientHeight;
    if (wordSpans.length > 0) {
      // Double-rAF: let the browser reflow word positions after the resize
      // before we snapshot them into the cache.
      requestAnimationFrame(() => requestAnimationFrame(() => {
        buildWordPositionCache();
        buildLoupeContent();
      }));
    }
  }).observe(textArea);

  // Reposition handles when the user scrolls while a selection is active.
  // Without this, fixed-position handles drift off the selected words on scroll.
  // Gate through rAF so we don't reposition on every scrolled pixel.
  let scrollHandleRafId = null;
  textArea.addEventListener("scroll", () => {
    if (!isSelecting) return;
    if (!scrollHandleRafId) {
      scrollHandleRafId = requestAnimationFrame(() => {
        scrollHandleRafId = null;
        positionHandles();
      });
    }
  }, { passive: true });

  function scrollWordIntoView(el) {
    // Don't auto-scroll while the user is touching the screen — on iOS, a
    // programmatic scrollTo() during an active touch gesture fights the native
    // scroll momentum and causes visible jank. Selection mode and handle drag
    // both set isSelecting / draggingHandle; either is enough to suppress.
    if (isSelecting || draggingHandle !== null) return;

    const h = textAreaH || textArea.clientHeight;
    const st = textArea.scrollTop;
    const margin = h * 0.3;

    // Use the pre-built word position cache (zero DOM reads) when available.
    // wordCY stores the absolute Y centre of each word within the scrollable
    // content (scroll-invariant — scroll offset was baked in at cache build
    // time, so we compare directly against scrollTop bounds).
    const wordIdx = parseInt(el.dataset.wordIndex);
    if (!isNaN(wordIdx) && wordCY && wordIdx < wordCY.length) {
      const cy = wordCY[wordIdx];
      const viewTop    = st + margin;
      const viewBottom = st + h - margin;
      if (cy >= viewTop && cy <= viewBottom) return;       // already in view
      textArea.scrollTo({ top: Math.max(0, cy - h / 2), behavior: "smooth" });
      return;
    }

    // Cache not ready yet — fall back to a single offsetTop read (no layout
    // forced unless we actually need to scroll).
    const elTop = el.offsetTop;
    const viewTop    = st + margin;
    const viewBottom = st + h - margin;
    if (elTop >= viewTop && elTop <= viewBottom) return;

    const rect     = el.getBoundingClientRect();
    const textRect = textArea.getBoundingClientRect();
    const relTop   = rect.top - textRect.top + st;
    textArea.scrollTo({ top: Math.max(0, relTop - h / 2 + rect.height / 2), behavior: "smooth" });
  }


  // ---------------------------------------------------------------------------
  // Media Session API (lock screen / AirPods controls)
  // ---------------------------------------------------------------------------

  function updateMediaSession(chapter) {
    if (!("mediaSession" in navigator)) return;

    navigator.mediaSession.metadata = new MediaMetadata({
      title: chapter.title,
      artist: manifest.voice_name || "",
      album: manifest.title || "",
    });

    navigator.mediaSession.setActionHandler("previoustrack", () => {
      if (currentChapterIndex > 0) loadChapter(currentChapterIndex - 1);
    });
    navigator.mediaSession.setActionHandler("nexttrack", () => {
      if (currentChapterIndex < manifest.chapters.length - 1)
        loadChapter(currentChapterIndex + 1);
    });
    navigator.mediaSession.setActionHandler("seekbackward", ({ seekOffset }) => {
      audio.currentTime = Math.max(0, audio.currentTime - (seekOffset ?? 30));
    });
    navigator.mediaSession.setActionHandler("seekforward", ({ seekOffset }) => {
      audio.currentTime = Math.min(audio.duration || Infinity, audio.currentTime + (seekOffset ?? 30));
    });
    navigator.mediaSession.setActionHandler("seekto", ({ seekTime }) => {
      if (seekTime != null) audio.currentTime = seekTime;
    });
  }

  // ---------------------------------------------------------------------------
  // Progress auto-save / resume
  // ---------------------------------------------------------------------------

  function saveProgress() {
    if (!manifest) return;
    const progress = {
      book_slug: manifest.slug,
      chapter_index: currentChapterIndex,
      audio_time: audio.currentTime,
      word_index: currentWordIndex,
      saved_at: Date.now(),
    };
    if (JSON.stringify(progress) !== JSON.stringify(lastSavedPosition)) {
      localStorage.setItem(`progress:${manifest.slug}`, JSON.stringify(progress));
      lastSavedPosition = progress;
    }
  }

  function resumeProgress() {
    const raw = localStorage.getItem(`progress:${manifest.slug}`);
    const saved = raw ? JSON.parse(raw) : null;
    if (saved && saved.chapter_index != null && saved.audio_time > 5) {
      loadChapter(saved.chapter_index).then((ok) => {
        if (!ok) return;                       // superseded by a later load
        seekWhenReady(saved.audio_time || 0, loadToken);
        showResumeToast(saved);
      });
    } else {
      loadChapter(0);
    }
  }

  function showResumeToast(saved) {
    const toast = document.getElementById("resume-toast");
    if (!toast) return;
    const chapter = manifest.chapters[saved.chapter_index];
    const t = saved.audio_time || 0;
    const mins = Math.floor(t / 60);
    const secs = String(Math.floor(t % 60)).padStart(2, "0");
    toast.textContent = `↩ ${chapter?.title || "Chapter " + (saved.chapter_index + 1)} · ${mins}:${secs}`;
    toast.hidden = false;
    toast.classList.remove("fade-out");
    setTimeout(() => {
      toast.classList.add("fade-out");
      setTimeout(() => { toast.hidden = true; }, 400);
    }, 3000);
  }

  // ---------------------------------------------------------------------------
  // Controls
  // ---------------------------------------------------------------------------

  function setupControls() {
    playPauseBtn.addEventListener("click", () => {
      if (audio.paused) {
        audio.play().catch(console.error);
      } else {
        audio.pause();
      }
    });

    prevChapterBtn.addEventListener("click", () => {
      if (currentChapterIndex > 0) {
        loadChapter(currentChapterIndex - 1);
      }
    });

    nextChapterBtn.addEventListener("click", () => {
      if (currentChapterIndex < manifest.chapters.length - 1) {
        loadChapter(currentChapterIndex + 1);
      }
    });

    // Scrubber
    scrubber.addEventListener("mousedown", () => { isScrubbing = true; });
    scrubber.addEventListener("touchstart", () => { isScrubbing = true; }, { passive: true });

    scrubber.addEventListener("input", () => {
      if (audio.duration && isFinite(audio.duration)) {
        const t = (parseFloat(scrubber.value) / 100) * audio.duration;
        timeCurrent.textContent = formatTime(t);
      }
    });

    scrubber.addEventListener("change", () => {
      if (audio.duration && isFinite(audio.duration)) {
        const t = (parseFloat(scrubber.value) / 100) * audio.duration;
        audio.currentTime = t;
      }
      isScrubbing = false;
    });

    scrubber.addEventListener("mouseup", () => { isScrubbing = false; });
    scrubber.addEventListener("touchend", () => { isScrubbing = false; });

    // Speed buttons
    const savedSpeed = parseFloat(localStorage.getItem("playback-speed") || "1");
    setSpeed(savedSpeed, false);

    speedBtns.forEach((btn) => {
      btn.addEventListener("click", () => {
        setSpeed(parseFloat(btn.dataset.speed), true);
      });
    });

    // Drawer
    openDrawerBtn.addEventListener("click", openDrawer);
    closeDrawerBtn.addEventListener("click", closeDrawer);

    // Highlights panel
    openHighlightsBtn.addEventListener("click", openHighlightsPanel);
    closeHighlightsBtn.addEventListener("click", closeHighlightsPanel);

    // Shared overlay closes whichever panel is open
    drawerOverlay.addEventListener("click", () => {
      closeDrawer();
      closeHighlightsPanel();
    });

    // Save / copy / cancel highlight actions
    saveHighlightBtn.addEventListener("click", saveCurrentHighlight);
    copyHighlightBtn.addEventListener("click", copyCurrentHighlight);
    cancelHighlightBtn.addEventListener("click", clearHighlightSelection);

    // Export highlights
    exportHighlightsBtn.addEventListener("click", exportHighlightsAsDocx);
  }

  function setSpeed(speed, save) {
    audio.playbackRate = speed;

    speedBtns.forEach((btn) => {
      btn.classList.toggle("speed-btn--active", parseFloat(btn.dataset.speed) === speed);
    });

    if (save) {
      localStorage.setItem("playback-speed", speed);
    }
  }

  // ---------------------------------------------------------------------------
  // Chapter drawer
  // ---------------------------------------------------------------------------

  function openDrawer() {
    chapterDrawer.hidden = false;
    drawerOverlay.hidden = false;
    document.body.classList.add("drawer-open");
    // Close highlights if open
    highlightsPanel.hidden = true;
    document.body.classList.remove("highlights-open");
  }

  function closeDrawer() {
    chapterDrawer.hidden = true;
    if (highlightsPanel.hidden) drawerOverlay.hidden = true;
    document.body.classList.remove("drawer-open");
  }

  // ---------------------------------------------------------------------------
  // Highlights panel
  // ---------------------------------------------------------------------------

  function openHighlightsPanel() {
    highlightsPanel.hidden = false;
    drawerOverlay.hidden = false;
    document.body.classList.add("highlights-open");
    // Close chapter drawer if open
    chapterDrawer.hidden = true;
    document.body.classList.remove("drawer-open");
    renderHighlightsList();
  }

  function closeHighlightsPanel() {
    highlightsPanel.hidden = true;
    if (chapterDrawer.hidden) drawerOverlay.hidden = true;
    document.body.classList.remove("highlights-open");
  }

  // ---------------------------------------------------------------------------
  // Word-level highlight selection
  // ---------------------------------------------------------------------------

  // Seek audio to a word's timestamp (single tap / single click)
  function onWordSeek(wordIdx) {
    if (timestampData && timestampData.words && timestampData.words[wordIdx]) {
      audio.currentTime = timestampData.words[wordIdx].start;
    }
  }

  /**
   * Find the word span index at a viewport point, with a nearest-neighbour
   * fallback so tapping between words still works on dense mobile text.
   */
  // fastOnly=true skips the nearest-neighbour fallback (which calls
  // getBoundingClientRect on every span — O(N) forced layout).
  // Use fastOnly during continuous drags; leave it false for tap hit-testing.
  function getWordIdxFromPoint(x, y, fastOnly = false) {
    // Direct hit — cheapest path, used for taps
    const el = document.elementFromPoint(x, y);
    if (el) {
      const word = el.classList.contains("word") ? el : el.closest(".word");
      if (word) {
        const idx = parseInt(word.dataset.wordIndex);
        if (!isNaN(idx)) return idx;
      }
    }

    if (fastOnly) return null;

    // Nearest-neighbour fallback for taps that land in whitespace.
    // Scans all spans — only called on tap, never on continuous drag.
    const SEARCH_RADIUS = 28;
    let best = null;
    let bestDist = SEARCH_RADIUS * SEARCH_RADIUS;

    for (const span of wordSpans) {
      const r = span.getBoundingClientRect();
      const cx = (r.left + r.right) / 2;
      const cy = (r.top + r.bottom) / 2;
      const d = (cx - x) ** 2 + (cy - y) ** 2;
      if (d < bestDist) { bestDist = d; best = span; }
    }

    if (best) {
      const idx = parseInt(best.dataset.wordIndex);
      if (!isNaN(idx)) return idx;
    }
    return null;
  }

  /**
   * Cache-based word lookup used exclusively during handle drag.
   * Zero DOM calls — pure arithmetic on Float32Arrays.
   * Scans ±WINDOW words around nearHint to stay O(1).
   */
  function getWordIdxForDrag(clientX, clientY, nearHint) {
    if (!wordCX) return null;
    const WINDOW = 50;
    // Convert viewport coords to scroll-adjusted container space
    const x = clientX - cacheTALeft;
    const y = clientY - cacheTATop + textArea.scrollTop;

    const lo = nearHint >= 0 ? Math.max(0, nearHint - WINDOW) : 0;
    const hi = nearHint >= 0 ? Math.min(wordCX.length - 1, nearHint + WINDOW) : wordCX.length - 1;

    let best = -1;
    let bestDist = Infinity;
    for (let i = lo; i <= hi; i++) {
      const dx = wordCX[i] - x;
      const dy = wordCY[i] - y;
      const d = dx * dx + dy * dy;
      if (d < bestDist) { bestDist = d; best = i; }
    }
    return best >= 0 ? best : null;
  }

  // ---------------------------------------------------------------------------
  // Selection handles — iOS-style draggable nubs at each end of the selection
  // ---------------------------------------------------------------------------

  const handleLayer  = document.createElement("div");
  handleLayer.id     = "handle-layer";
  handleLayer.setAttribute("aria-hidden", "true");
  document.body.appendChild(handleLayer);

  const startHandle = createHandle("start");
  const endHandle   = createHandle("end");
  handleLayer.appendChild(startHandle.el);
  handleLayer.appendChild(endHandle.el);

  // Word preview tooltip — shown above finger while dragging
  // wordPreview pill is superseded by the loupe; keep the element for compat but hide it
  const wordPreview = document.createElement("div");
  wordPreview.id = "word-preview";
  wordPreview.hidden = true;
  document.body.appendChild(wordPreview);

  // ---- Magnifier loupe -------------------------------------------------------
  const LOUPE_SIZE  = 130;
  const LOUPE_R     = LOUPE_SIZE / 2;
  const LOUPE_SCALE = 1.5;

  const loupeEl   = document.createElement("div");
  loupeEl.id      = "loupe";
  document.body.appendChild(loupeEl);

  const loupeStem = document.createElement("div");
  loupeStem.id    = "loupe-stem";
  document.body.appendChild(loupeStem);

  const loupeInner = document.createElement("div");
  loupeInner.id    = "loupe-inner";
  loupeEl.appendChild(loupeInner);

  let loupeWordSpans = [];   // indexed clone of word spans inside the loupe

  // Build loupe content once per chapter (not per drag start — cloning 650 spans
  // on every touchstart caused the freeze).
  function buildLoupeContent() {
    loupeInner.innerHTML   = textArea.innerHTML;
    loupeInner.style.width = textArea.clientWidth + "px";
    loupeWordSpans = Array.from(loupeInner.querySelectorAll(".word"));
  }

  function openLoupe(clientX, clientY, wordIdx) {
    loupeEl.classList.add("loupe--visible");
    loupeStem.classList.add("loupe--visible");
    // Position immediately so the loupe appears in the right place,
    // not at (0,0) waiting for the first touchmove.
    updateLoupe(clientX, clientY, wordIdx);
  }

  function updateLoupe(clientX, clientY, wordIdx) {
    if (!loupeEl.classList.contains("loupe--visible")) return;
    if (!wordCX || wordIdx < 0 || wordIdx >= wordCX.length) return;

    // --- Position loupe above the finger, clamped to viewport ---
    const lx = Math.max(LOUPE_R + 6,
                        Math.min(window.innerWidth - LOUPE_R - 6, clientX)) - LOUPE_R;
    const ly = Math.max(6, clientY - LOUPE_SIZE - 36);

    // Use CSS individual `translate` property (not the `transform` shorthand) so
    // positional updates don't clobber the scale animation that .loupe--visible
    // manages via `scale`. On iOS WebKit, individual transforms are composited
    // independently — translate changes don't retrigger the scale transition.
    loupeEl.style.translate = `${lx}px ${ly}px`;

    // Stem sits directly below the loupe circle, centred on finger X
    const stemX = Math.max(14, Math.min(window.innerWidth - 14, clientX)) - 8;
    const stemY = ly + LOUPE_SIZE + 1;
    loupeStem.style.translate = `${stemX}px ${stemY}px`;

    // --- Pan/zoom inner content to centre on the current word ---
    // wordCX / wordCY are absolute positions within the scrollable content
    // (scroll-invariant — built into the cache at build time). The clone has
    // the same layout so word i is at the same absolute (cx, cy) in the clone.
    // translate(tx,ty) scale(S) maps clone point (cx,cy) to loupe centre:
    //   tx = LOUPE_R - cx * S,  ty = LOUPE_R - cy * S
    const tx = LOUPE_R - wordCX[wordIdx] * LOUPE_SCALE;
    const ty = LOUPE_R - wordCY[wordIdx] * LOUPE_SCALE;
    loupeInner.style.transform = `translate(${tx}px,${ty}px) scale(${LOUPE_SCALE})`;

    // --- Sync selecting highlight for visible words only (cheap) ---
    const WIN = 50;
    const lo  = Math.max(0, wordIdx - WIN);
    const hi  = Math.min(loupeWordSpans.length - 1, wordIdx + WIN);
    for (let i = lo; i <= hi; i++) {
      const inSel = highlightStart !== null && highlightEnd !== null
                    && i >= highlightStart && i <= highlightEnd;
      loupeWordSpans[i].classList.toggle("selecting", inSel);
    }
  }

  function closeLoupe() {
    loupeEl.classList.remove("loupe--visible");
    loupeStem.classList.remove("loupe--visible");
  }
  // ---------------------------------------------------------------------------

  function createHandle(type) {
    const SIZE   = 36;   // circle diameter px
    const STEM   = 18;   // stem height px
    const TOTAL  = SIZE + STEM;
    const R      = SIZE / 2;
    const AMBER  = "#f5a623";

    const el = document.createElement("div");
    el.className = "sel-handle sel-handle--" + type;
    el.hidden = true;

    // SVG: circle with a short stem, mirrored for start vs end
    const svg = `<svg width="${SIZE}" height="${TOTAL}"
        viewBox="0 0 ${SIZE} ${TOTAL}"
        xmlns="http://www.w3.org/2000/svg"
        style="display:block;">
      <line x1="${R}" y1="0" x2="${R}" y2="${STEM}"
            stroke="${AMBER}" stroke-width="3" stroke-linecap="round"/>
      <circle cx="${R}" cy="${STEM + R}" r="${R - 1}" fill="${AMBER}"/>
    </svg>`;
    el.innerHTML = svg;

    // Use touch events with document-level tracking — this is the reliable iOS Safari
    // pattern. Pointer events + pointer-events:none parent have a known dispatch bug on iOS.
    el.addEventListener("touchstart", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const touch = e.touches[0];
      const touchId = touch.identifier;
      onHandleDragStart(type, touch.clientX, touch.clientY);

      let pendingDragX = 0, pendingDragY = 0, dragRafId = null;
      function onMove(ev) {
        const t = Array.from(ev.changedTouches).find(t => t.identifier === touchId);
        if (!t) return;
        ev.preventDefault();
        // Store latest coords; process at most once per animation frame
        pendingDragX = t.clientX;
        pendingDragY = t.clientY;
        if (!dragRafId) {
          dragRafId = requestAnimationFrame(() => {
            dragRafId = null;
            onHandleDrag(type, pendingDragX, pendingDragY);
          });
        }
      }
      function onEnd() {
        document.removeEventListener("touchmove", onMove);
        document.removeEventListener("touchend", onEnd);
        document.removeEventListener("touchcancel", onEnd);
        if (dragRafId) { cancelAnimationFrame(dragRafId); dragRafId = null; }
        onHandleDragEnd();
      }
      document.addEventListener("touchmove", onMove, { passive: false });
      document.addEventListener("touchend", onEnd);
      document.addEventListener("touchcancel", onEnd);
    }, { passive: false });

    // Keep pointer events as fallback for mouse / stylus on desktop
    el.addEventListener("pointerdown", (e) => {
      if (e.pointerType === "touch") return; // handled above
      e.preventDefault();
      e.stopPropagation();
      el.setPointerCapture(e.pointerId);
      onHandleDragStart(type, e.clientX, e.clientY);
    });
    el.addEventListener("pointermove", (e) => {
      if (e.pointerType === "touch") return;
      if (!el.hasPointerCapture(e.pointerId)) return;
      e.preventDefault();
      onHandleDrag(type, e.clientX, e.clientY);
    });
    el.addEventListener("pointerup", (e) => {
      if (e.pointerType === "touch") return;
      el.releasePointerCapture(e.pointerId);
      onHandleDragEnd();
    });
    el.addEventListener("pointercancel", (e) => {
      if (e.pointerType === "touch") return;
      el.releasePointerCapture(e.pointerId);
      onHandleDragEnd();
    });

    return { el };
  }

  // Which handle is being dragged: "start" | "end" | null
  let draggingHandle = null;

  function onHandleDragStart(type, clientX, clientY) {
    draggingHandle = type;
    const wordIdx = type === "start" ? highlightStart : highlightEnd;
    if (wordIdx !== null) {
      openLoupe(clientX, clientY, wordIdx);
    }
  }

  function onHandleDrag(type, clientX, clientY) {
    // Offset upward so the finger doesn't cover the text being targeted.
    // getWordIdxForDrag uses pre-cached positions — zero DOM calls.
    const probeY = clientY - 44;
    const hint = type === "start" ? (highlightStart ?? -1) : (highlightEnd ?? -1);
    const idx = getWordIdxForDrag(clientX, probeY, hint);
    if (idx === null) return;

    // DOM updates run synchronously here — the touch path already calls
    // onHandleDrag from inside a requestAnimationFrame, so scheduling another
    // rAF would add a full frame of unnecessary lag. The pointer-events path
    // (desktop mouse/stylus) fires at display rate anyway.
    let changed = false;
    if (type === "start") {
      const newStart = Math.min(idx, highlightEnd !== null ? highlightEnd : idx);
      if (newStart !== highlightStart) {
        highlightStart = newStart;
        selectionAnchor = highlightEnd; // pivot becomes the end
        changed = true;
      }
    } else {
      const newEnd = Math.max(idx, highlightStart !== null ? highlightStart : idx);
      if (newEnd !== highlightEnd) {
        highlightEnd = newEnd;
        changed = true;
      }
    }

    if (changed) {
      updateHighlightSelectionDOM();
      positionHandles();
    }

    // Update loupe — replaces the old word-preview pill
    updateLoupe(clientX, clientY, idx);
  }

  function onHandleDragEnd() {
    draggingHandle = null;
    closeLoupe();
    if (highlightStart !== null && highlightEnd !== null) {
      pendingHighlight = { start: highlightStart, end: highlightEnd };
      saveHighlightBar.hidden = false;
    }
  }

  /**
   * Position the two handles at the bottom-left of the first selected word
   * and the bottom-right of the last selected word.
   *
   * Uses transform:translate3d() instead of left/top so WebKit can move the
   * handles on the GPU compositor thread without triggering a layout pass.
   * On iOS, changing left/top on position:fixed elements forces layout even
   * when the element is already promoted to its own layer.
   */
  function positionHandles() {
    if (highlightStart === null || highlightEnd === null) {
      startHandle.el.hidden = true;
      endHandle.el.hidden   = true;
      return;
    }

    const STEM = 18;
    const SIZE = 36;

    if (wordLeft && wordRight && wordBottom) {
      // Cache stores coords as (viewport - taOrigin + scrollAtBuildTime).
      // viewportLeft   = cached_left   + cacheTALeft  (X is scroll-invariant)
      // viewportBottom = cached_bottom + cacheTATop - textArea.scrollTop
      const fLeft   = wordLeft[highlightStart]   + cacheTALeft;
      const fBottom = wordBottom[highlightStart]  + cacheTATop  - textArea.scrollTop;
      const lRight  = wordRight[highlightEnd]     + cacheTALeft;
      const lBottom = wordBottom[highlightEnd]    + cacheTATop  - textArea.scrollTop;

      startHandle.el.style.transform = `translate3d(${fLeft}px,${fBottom - STEM}px,0)`;
      startHandle.el.hidden = false;

      endHandle.el.style.transform = `translate3d(${lRight - SIZE}px,${lBottom - STEM}px,0)`;
      endHandle.el.hidden = false;
    } else {
      // Fallback to live rects if cache not yet built
      const firstSpan = wordSpans[highlightStart];
      const lastSpan  = wordSpans[highlightEnd];
      if (!firstSpan || !lastSpan) return;
      const fr = firstSpan.getBoundingClientRect();
      const lr = lastSpan.getBoundingClientRect();
      startHandle.el.style.transform = `translate3d(${fr.left}px,${fr.bottom - STEM}px,0)`;
      startHandle.el.hidden = false;
      endHandle.el.style.transform = `translate3d(${lr.right - SIZE}px,${lr.bottom - STEM}px,0)`;
      endHandle.el.hidden = false;
    }
  }

  // ---- Core selection state ----
  let isSelecting    = false;
  let selectionAnchor = null;
  let selectionDragged = false;  // true if finger moved during current selection touch
  let longPressTimer = null;
  let longPressStart = null;      // { x, y } to detect actual movement vs finger jitter
  let longPressStartTime = null;  // Date.now() at touchstart — lets touchcancel recover
  let longPressWordIdx = null;
  const LONG_PRESS_MS = 250;      // shorter = fires before iOS touchcancel (~300-400ms)
  // Double-tap detection
  let lastTapTime = 0;
  let lastTapIdx  = null;
  const DOUBLE_TAP_MS = 350;

  // rAF batching
  let rafScheduled = false;
  let rafPendingStart = null;
  let rafPendingEnd   = null;

  function scheduleSelectionRender(start, end) {
    rafPendingStart = start;
    rafPendingEnd   = end;
    if (!rafScheduled) {
      rafScheduled = true;
      requestAnimationFrame(() => {
        rafScheduled = false;
        highlightStart = rafPendingStart;
        highlightEnd   = rafPendingEnd;
        updateHighlightSelectionDOM();
        positionHandles();
      });
    }
  }

  /**
   * Find the first and last word on the same visual line as wordIdx.
   * Uses the pre-built wordCY cache so there are no DOM reads.
   * Words whose Y-centres are within LINE_Y_TOLERANCE px of each other
   * are considered to be on the same line.
   */
  function getLineExtent(wordIdx) {
    if (!wordCY || wordIdx < 0 || wordIdx >= wordCY.length) {
      return { start: wordIdx, end: wordIdx };
    }
    const cy = wordCY[wordIdx];
    const LINE_Y_TOLERANCE = 14; // px — roughly half a line-height

    let lineStart = wordIdx;
    for (let i = wordIdx - 1; i >= Math.max(0, wordIdx - 80); i--) {
      if (Math.abs(wordCY[i] - cy) <= LINE_Y_TOLERANCE) lineStart = i;
      else break;
    }

    let lineEnd = wordIdx;
    for (let i = wordIdx + 1; i <= Math.min(wordCY.length - 1, wordIdx + 80); i++) {
      if (Math.abs(wordCY[i] - cy) <= LINE_Y_TOLERANCE) lineEnd = i;
      else break;
    }

    return { start: lineStart, end: lineEnd };
  }

  function enterSelectionMode(anchorIdx) {
    // Clear press indicator on the anchor word
    wordSpans[anchorIdx]?.classList.remove("word--pressing");
    isSelecting = true;
    selectionAnchor = anchorIdx;
    selectionDragged = false;
    lastTapTime = 0;   // prevent a third tap being mistaken for another double-tap
    lastTapIdx  = null;

    // Start with the whole line selected so handles land at opposite ends of the
    // screen — far enough apart that each one is easy to grab independently.
    // The user then drags inward/outward to refine the selection.
    const line = getLineExtent(anchorIdx);
    highlightStart = line.start;
    highlightEnd   = line.end;

    updateHighlightSelectionDOM();
    positionHandles();
    saveHighlightBar.hidden = false;
    pendingHighlight = { start: line.start, end: line.end };
    if (navigator.vibrate) navigator.vibrate(40);
  }

  function abortTouchSelection() {
    if (longPressTimer) { clearTimeout(longPressTimer); longPressTimer = null; }
    if (longPressWordIdx !== null) wordSpans[longPressWordIdx]?.classList.remove("word--pressing");
    isSelecting      = false;
    selectionAnchor  = null;
    selectionDragged = false;
    longPressWordIdx = null;
    longPressStart   = null;
    rafScheduled     = false;
    clearHighlightSelection();
  }

  // Prevent iOS from showing its native text selection / "Look Up" popup
  textArea.addEventListener("contextmenu", (e) => e.preventDefault());

  textArea.addEventListener("touchstart", (e) => {
    const touch = e.touches[0];
    const idx = getWordIdxFromPoint(touch.clientX, touch.clientY);

    // Tapped empty space while selecting — cancel
    if (idx === null) {
      if (isSelecting) abortTouchSelection();
      return;
    }

    if (isSelecting) {
      // While handles are visible the user can tap a different word to move
      // the nearer endpoint — but primarily they'll drag handles.
      // Just record the position; we handle it in touchend.
      longPressWordIdx = idx;
      return;
    }

    // Show immediate visual feedback so the user knows the press registered.
    // enterSelectionMode / touchend will remove this class.
    wordSpans[idx]?.classList.add("word--pressing");

    // Start 250ms long-press timer — fires before iOS touchcancel (~300-400ms).
    longPressWordIdx   = idx;
    longPressStart     = { x: touch.clientX, y: touch.clientY };
    longPressStartTime = Date.now();
    longPressTimer     = setTimeout(() => {
      longPressTimer = null;
      enterSelectionMode(longPressWordIdx);
    }, LONG_PRESS_MS);
  // passive:false is critical on iOS Safari — lets us call preventDefault and
  // stops the browser from hijacking the touch for its own text-selection UI.
  }, { passive: false });

  textArea.addEventListener("touchmove", (e) => {
    // Give the user 15 px of slack so a finger wobble doesn't cancel the
    // long-press. 15px matches the jitter budget used in many reading apps.
    if (longPressTimer && longPressStart) {
      const touch = e.touches[0];
      const dx = Math.abs(touch.clientX - longPressStart.x);
      const dy = Math.abs(touch.clientY - longPressStart.y);
      if (dx > 20 || dy > 20) {
        clearTimeout(longPressTimer);
        longPressTimer   = null;
        longPressWordIdx = null;
        longPressStart   = null;
      }
    }

    if (!isSelecting) return;

    // Drag within the text area extends the selection from the anchor
    e.preventDefault();
    const touch = e.touches[0];
    // Prefer the zero-DOM-cost cache lookup; fall back to hit-testing only when
    // the cache hasn't been built yet (first render, before rAF settles).
    const hint = highlightEnd !== null ? highlightEnd : (selectionAnchor ?? -1);
    const idx = wordCX
      ? getWordIdxForDrag(touch.clientX, touch.clientY, hint)
      : getWordIdxFromPoint(touch.clientX, touch.clientY, true /* fastOnly */);
    if (idx === null) return;

    selectionDragged = true;
    scheduleSelectionRender(
      Math.min(selectionAnchor, idx),
      Math.max(selectionAnchor, idx)
    );
  }, { passive: false });

  textArea.addEventListener("touchend", (e) => {
    if (longPressTimer) {
      // Tap completed before long-press fired — remove press indicator
      clearTimeout(longPressTimer);
      longPressTimer     = null;
      const idx = longPressWordIdx;
      longPressWordIdx   = null;
      longPressStart     = null;
      longPressStartTime = null;
      if (idx !== null) wordSpans[idx]?.classList.remove("word--pressing");

      if (!isSelecting && idx !== null) {
        const now = Date.now();
        if ((now - lastTapTime) < DOUBLE_TAP_MS && lastTapIdx !== null) {
          // Double-tap → enter selection mode immediately, no hold required
          lastTapTime = 0;
          lastTapIdx  = null;
          enterSelectionMode(idx);
        } else {
          // Single tap → seek audio
          lastTapTime = now;
          lastTapIdx  = idx;
          onWordSeek(idx);
        }
      }
      return;
    }

    if (!isSelecting) return;

    const tappedIdx = longPressWordIdx;
    longPressWordIdx = null;

    // If the user tapped a word without dragging, snap the nearer endpoint.
    // This implements the "Tap a word to extend" behaviour shown in the banner.
    if (tappedIdx !== null && !selectionDragged &&
        highlightStart !== null && highlightEnd !== null) {
      const distToStart = Math.abs(tappedIdx - highlightStart);
      const distToEnd   = Math.abs(tappedIdx - highlightEnd);
      if (distToStart <= distToEnd) {
        highlightStart = Math.min(tappedIdx, highlightEnd);
      } else {
        highlightEnd = Math.max(tappedIdx, highlightStart);
      }
      updateHighlightSelectionDOM();
      positionHandles();
    }

    selectionDragged = false;  // reset for next touch

    // Finalise selection — show save bar
    if (highlightStart !== null && highlightEnd !== null) {
      pendingHighlight = { start: highlightStart, end: highlightEnd };
      saveHighlightBar.hidden = false;
      positionHandles();
    }
  });

  textArea.addEventListener("touchcancel", () => {
    // iOS fires touchcancel in scrollable containers when it considers taking
    // over a gesture. If the user has already held long enough for a long-press,
    // honour it instead of silently aborting — this is the main cause of
    // "long press doesn't work" on iPhone.
    const held = longPressStartTime ? Date.now() - longPressStartTime : 0;
    if (held >= LONG_PRESS_MS && longPressWordIdx !== null) {
      if (longPressTimer) { clearTimeout(longPressTimer); longPressTimer = null; }
      const savedIdx = longPressWordIdx;
      longPressStart     = null;
      longPressWordIdx   = null;
      longPressStartTime = null;
      enterSelectionMode(savedIdx);
      return;
    }
    if (longPressTimer) { clearTimeout(longPressTimer); longPressTimer = null; }
    if (longPressWordIdx !== null) wordSpans[longPressWordIdx]?.classList.remove("word--pressing");
    longPressStart     = null;
    longPressWordIdx   = null;
    longPressStartTime = null;
  });

  // ---- Mouse events (desktop) ----
  let mouseDown = false;
  let mouseDragAnchor = null;
  let isMouseDragging = false;
  // rAF handle for mousemove batching — prevents layout work faster than display rate
  let mouseRafId = null;
  let mousePendingX = 0;
  let mousePendingY = 0;

  textArea.addEventListener("mousedown", (e) => {
    const idx = getWordIdxFromPoint(e.clientX, e.clientY);
    if (idx === null) return;
    mouseDown = true;
    mouseDragAnchor = idx;
    isMouseDragging = false;
    highlightStart = idx;
    highlightEnd   = idx;
    selectionAnchor = idx;
    isSelecting = true;
    updateHighlightSelectionDOM();
    positionHandles();
    e.preventDefault();
  });

  document.addEventListener("mousemove", (e) => {
    if (!mouseDown || mouseDragAnchor === null) return;
    // Capture latest coords; process at most once per animation frame
    mousePendingX = e.clientX;
    mousePendingY = e.clientY;
    if (!mouseRafId) {
      mouseRafId = requestAnimationFrame(() => {
        mouseRafId = null;
        const idx = getWordIdxFromPoint(mousePendingX, mousePendingY);
        if (idx === null || idx === highlightEnd) return;
        if (idx !== mouseDragAnchor) isMouseDragging = true;
        highlightStart = Math.min(mouseDragAnchor, idx);
        highlightEnd   = Math.max(mouseDragAnchor, idx);
        updateHighlightSelectionDOM();
        positionHandles();
      });
    }
  });

  document.addEventListener("mouseup", () => {
    if (!mouseDown) return;
    mouseDown = false;
    // Cancel any pending rAF so it doesn't fire after mouseup
    if (mouseRafId) { cancelAnimationFrame(mouseRafId); mouseRafId = null; }
    if (isMouseDragging && highlightStart !== highlightEnd) {
      pendingHighlight = { start: highlightStart, end: highlightEnd };
      saveHighlightBar.hidden = false;
    } else {
      onWordSeek(mouseDragAnchor);
      clearHighlightSelection();
    }
    mouseDragAnchor = null;
    isMouseDragging = false;
  });

  // Click on non-word area cancels pending selection
  document.addEventListener("click", (e) => {
    if (
      e.target.closest(".word") ||
      e.target.closest(".save-highlight-bar") ||
      e.target.closest(".controls-bar") ||
      e.target.closest("#handle-layer") ||
      e.target.closest("#word-preview")
    ) return;
    clearHighlightSelection();
  });

  // Track what the DOM currently reflects so we only touch changed spans.
  let domSelectStart = null;
  let domSelectEnd   = null;

  function updateHighlightSelectionDOM() {
    const newStart = (highlightStart !== null) ? highlightStart : null;
    const newEnd   = (highlightEnd   !== null) ? highlightEnd   : newStart;

    if (newStart === null) {
      // Clear any existing selection
      if (domSelectStart !== null) {
        for (let i = domSelectStart; i <= domSelectEnd; i++) {
          wordSpans[i]?.classList.remove("selecting");
        }
        domSelectStart = null;
        domSelectEnd   = null;
      }
      return;
    }

    const prevStart = domSelectStart ?? newStart;
    const prevEnd   = domSelectEnd   ?? (newStart - 1); // empty range if first call

    // Remove "selecting" from words that left the range
    for (let i = prevStart; i < newStart; i++)  wordSpans[i]?.classList.remove("selecting");
    for (let i = newEnd + 1; i <= prevEnd; i++) wordSpans[i]?.classList.remove("selecting");

    // Add "selecting" to words that entered the range
    const addFrom = (domSelectStart === null) ? newStart : Math.max(newStart, prevEnd + 1);
    const addTo   = (domSelectStart === null) ? newEnd   : Math.max(newEnd,   prevStart - 1);
    // Simpler: just iterate the union and toggle only what changed
    const lo = Math.min(prevStart, newStart);
    const hi = Math.max(prevEnd,   newEnd);
    for (let i = lo; i <= hi; i++) {
      const wasIn = i >= prevStart && i <= prevEnd;
      const isIn  = i >= newStart  && i <= newEnd;
      if (isIn && !wasIn) wordSpans[i]?.classList.add("selecting");
      if (!isIn && wasIn) wordSpans[i]?.classList.remove("selecting");
    }

    domSelectStart = newStart;
    domSelectEnd   = newEnd;
  }

  function clearHighlightSelection() {
    highlightStart  = null;
    highlightEnd    = null;
    pendingHighlight = null;
    isSelecting     = false;
    selectionAnchor = null;
    saveHighlightBar.hidden    = true;
    startHandle.el.hidden = true;
    endHandle.el.hidden   = true;
    wordPreview.hidden    = true;
    closeLoupe();
    // Only clear the spans we know are marked — avoids scanning the whole chapter
    if (domSelectStart !== null) {
      for (let i = domSelectStart; i <= domSelectEnd; i++) {
        wordSpans[i]?.classList.remove("selecting");
      }
      domSelectStart = null;
      domSelectEnd   = null;
    }
  }

  // ---------------------------------------------------------------------------
  // Saving highlights
  // ---------------------------------------------------------------------------

  function saveCurrentHighlight() {
    if (!pendingHighlight || !manifest) return;

    const { start, end } = pendingHighlight;
    const selectedWords = wordSpans.slice(start, end + 1).map((s) => s.textContent.trim());
    const text = selectedWords.join(" ").replace(/\s+([.,;:!?])/g, "$1");

    const chapter = manifest.chapters[currentChapterIndex];
    const now = new Date().toISOString();
    const highlight = {
      id: crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36),
      book_slug: manifest.slug,
      chapter_index: chapter.index,
      chapter_title: chapter.title,
      word_start: start,
      word_end: end,
      audio_time: audio.currentTime,
      text: text,
      saved_at: now,
      updated_at: now,
      deleted_at: null,
    };

    savedHighlights.push(highlight);
    persistHighlights();

    // Apply amber class only to the selected range — O(selection size), not O(total words)
    for (let i = start; i <= end; i++) {
      wordSpans[i].classList.remove("selecting");
      wordSpans[i].classList.add("saved-highlight");
      wordSpans[i].dataset.highlightId = highlight.id;
    }

    clearHighlightSelection();
  }

  async function copyCurrentHighlight() {
    if (!pendingHighlight) return;
    const { start, end } = pendingHighlight;
    const text = wordSpans.slice(start, end + 1).map((s) => s.textContent.trim()).join(" ").replace(/\s+([.,;:!?])/g, "$1");
    await copyTextToClipboard(text, copyHighlightBtn);
  }

  async function copyTextToClipboard(text, btn) {
    try {
      await navigator.clipboard.writeText(text);
      if (btn) {
        const original = btn.textContent;
        btn.textContent = "Copied!";
        btn.classList.add("copied");
        setTimeout(() => {
          btn.textContent = original;
          btn.classList.remove("copied");
        }, 1500);
      }
    } catch (e) {
      console.warn("Clipboard write failed:", e);
    }
  }

  function deleteHighlight(id) {
    const h = savedHighlights.find((h) => h.id === id);
    if (h) {
      h.deleted_at = Date.now();
      h.updated_at = new Date().toISOString();
    }
    persistHighlights();

    // Remove amber spans from the current chapter's rendered text
    document.querySelectorAll(`[data-highlight-id="${id}"]`).forEach((span) => {
      span.classList.remove("saved-highlight");
      delete span.dataset.highlightId;
    });

    renderHighlightsList();
  }

  function jumpToHighlight(highlight) {
    closeHighlightsPanel();

    const chapterIdx = manifest.chapters.findIndex((c) => c.index === highlight.chapter_index);
    if (chapterIdx === -1) return;

    const doJump = () => {
      // Seek audio to the word's timestamp
      if (timestampData && timestampData.words.length > highlight.word_start) {
        const wordTime = timestampData.words[highlight.word_start].start;
        seekWhenReady(wordTime, loadToken);
      }
      // Scroll word into view
      if (wordSpans[highlight.word_start]) {
        scrollWordIntoView(wordSpans[highlight.word_start]);
      }
    };

    if (chapterIdx === currentChapterIndex) {
      doJump();
    } else {
      loadChapter(chapterIdx).then((ok) => { if (ok) doJump(); });
    }
  }

  function applySavedHighlightsToDOM() {
    if (!manifest) return;
    const chapter = manifest.chapters[currentChapterIndex];
    const relevant = savedHighlights.filter(
      (h) => h.book_slug === manifest.slug && h.chapter_index === chapter.index && !h.deleted_at
    );
    relevant.forEach((h) => {
      for (let i = h.word_start; i <= h.word_end && i < wordSpans.length; i++) {
        wordSpans[i].classList.add("saved-highlight");
        wordSpans[i].dataset.highlightId = h.id;
      }
    });
  }

  function renderHighlightsList() {
    highlightsList.innerHTML = "";

    const bookHighlights = savedHighlights.filter(
      (h) => h.book_slug === manifest?.slug && !h.deleted_at
    );

    if (bookHighlights.length === 0) {
      highlightsList.innerHTML =
        '<p class="no-highlights">No highlights yet. Long-press any word while reading to start a selection.</p>';
      return;
    }

    bookHighlights.forEach((h) => {
      const item = document.createElement("div");
      item.className = "highlight-item";

      const chapterEl = document.createElement("div");
      chapterEl.className = "highlight-item__chapter";
      chapterEl.textContent = h.chapter_title;

      const textEl = document.createElement("blockquote");
      textEl.className = "highlight-item__text";
      textEl.textContent = h.text;
      textEl.addEventListener("click", () => jumpToHighlight(h));

      const footer = document.createElement("div");
      footer.className = "highlight-item__footer";

      const dateEl = document.createElement("span");
      dateEl.className = "highlight-item__date";
      dateEl.textContent = formatDate(h.saved_at);

      // Copy button
      const copyBtn = document.createElement("button");
      copyBtn.className = "btn btn--copy-sm";
      copyBtn.setAttribute("aria-label", "Copy highlight text");
      copyBtn.textContent = "Copy";
      copyBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        copyTextToClipboard(h.text, copyBtn);
      });

      // Delete button with two-tap confirmation
      const deleteBtn = document.createElement("button");
      deleteBtn.className = "btn btn--ghost-sm";
      deleteBtn.setAttribute("aria-label", "Delete highlight");
      deleteBtn.textContent = "✕";

      let confirmTimer = null;
      deleteBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        if (confirmTimer) {
          clearTimeout(confirmTimer);
          confirmTimer = null;
          deleteHighlight(h.id);
        } else {
          deleteBtn.textContent = "Delete?";
          deleteBtn.classList.add("btn--delete-confirm");
          confirmTimer = setTimeout(() => {
            confirmTimer = null;
            if (deleteBtn.isConnected) {
              deleteBtn.textContent = "✕";
              deleteBtn.classList.remove("btn--delete-confirm");
            }
          }, 2000);
        }
      });

      footer.appendChild(dateEl);
      footer.appendChild(copyBtn);
      footer.appendChild(deleteBtn);
      item.appendChild(chapterEl);
      item.appendChild(textEl);
      item.appendChild(footer);
      highlightsList.appendChild(item);
    });
  }

  // ---------------------------------------------------------------------------
  // Export highlights as .docx
  // ---------------------------------------------------------------------------

  async function exportHighlightsAsDocx() {
    if (!manifest) return;

    const bookHighlights = savedHighlights.filter((h) => h.book_slug === manifest.slug && !h.deleted_at);
    if (bookHighlights.length === 0) {
      alert("No highlights to export yet.");
      return;
    }

    if (!window.docx) {
      alert("docx library not loaded. Please check your internet connection.");
      return;
    }

    const { Document, Paragraph, TextRun, HeadingLevel, Packer, BorderStyle } = window.docx;

    // Group highlights by chapter, preserving chapter order
    const chapterOrder = manifest.chapters.map((c) => c.title);
    const byChapter = {};
    bookHighlights.forEach((h) => {
      if (!byChapter[h.chapter_title]) byChapter[h.chapter_title] = [];
      byChapter[h.chapter_title].push(h);
    });
    const sortedChapters = [
      ...chapterOrder.filter((t) => byChapter[t]),
      ...Object.keys(byChapter).filter((t) => !chapterOrder.includes(t)),
    ];

    const children = [];

    // Document title
    children.push(
      new Paragraph({
        children: [new TextRun({ text: manifest.title, bold: true, size: 36 })],
        spacing: { after: 120 },
      })
    );
    children.push(
      new Paragraph({
        children: [new TextRun({ text: "Highlights", color: "888888", size: 24 })],
        spacing: { after: 400 },
      })
    );

    // One section per chapter
    sortedChapters.forEach((chapterTitle) => {
      const highlights = byChapter[chapterTitle];

      // Chapter heading
      children.push(
        new Paragraph({
          children: [new TextRun({ text: chapterTitle, bold: true, size: 26 })],
          spacing: { before: 320, after: 160 },
          border: { bottom: { style: BorderStyle.SINGLE, size: 4, color: "CCCCCC", space: 8 } },
        })
      );

      highlights.forEach((h) => {
        // Quote paragraph with left border
        children.push(
          new Paragraph({
            children: [new TextRun({ text: `\u201C${h.text}\u201D`, italics: true, size: 22 })],
            spacing: { before: 120, after: 120 },
            indent: { left: 360 },
            border: { left: { style: BorderStyle.SINGLE, size: 12, color: "F5A623", space: 12 } },
          })
        );
      });
    });

    const doc = new Document({ sections: [{ children }] });

    try {
      const blob = await Packer.toBlob(doc);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${manifest.title} Highlights.docx`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    } catch (err) {
      console.error("Export failed:", err);
      alert("Export failed: " + err.message);
    }
  }

  // ---------------------------------------------------------------------------
  // localStorage persistence
  // ---------------------------------------------------------------------------

  function loadSavedHighlights() {
    try {
      const raw = localStorage.getItem("audiobook-highlights");
      savedHighlights = raw ? JSON.parse(raw) : [];
    } catch (e) {
      console.warn("[Highlights] Could not load highlights:", e);
      savedHighlights = [];
    }
  }

  function persistHighlights() {
    try {
      localStorage.setItem("audiobook-highlights", JSON.stringify(savedHighlights));
    } catch (e) {
      console.warn("[Highlights] Could not persist highlights:", e);
    }
  }

  // ---------------------------------------------------------------------------
  // Utilities
  // ---------------------------------------------------------------------------

  function formatTime(seconds) {
    if (!isFinite(seconds) || seconds < 0) return "0:00";
    const m = Math.floor(seconds / 60);
    const s = Math.floor(seconds % 60);
    return `${m}:${s.toString().padStart(2, "0")}`;
  }

  function formatDate(iso) {
    try {
      return new Date(iso).toLocaleDateString(undefined, {
        month: "short",
        day: "numeric",
        year: "numeric",
      });
    } catch (e) {
      return iso;
    }
  }

  function escHtml(str) {
    if (typeof str !== "string") return "";
    return str
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // ---------------------------------------------------------------------------
  // Boot
  // ---------------------------------------------------------------------------

  // Hide player layout until loaded
  playerLayout.style.display = "none";

  init();
})();
