/**
 * Audiobook Maker — Generator UI
 */

(function () {
  "use strict";

  // ---------------------------------------------------------------------------
  // State
  // ---------------------------------------------------------------------------

  let selectedFile = null;
  let selectedVoiceId = null;
  let pollingInterval = null;
  let currentJobId = null;

  // ---------------------------------------------------------------------------
  // DOM refs
  // ---------------------------------------------------------------------------

  const dropZone = document.getElementById("drop-zone");
  const fileInput = document.getElementById("file-input");
  const browseBtn = document.getElementById("browse-btn");
  const selectedFileEl = document.getElementById("selected-file");
  const selectedFileNameEl = document.getElementById("selected-file-name");
  const clearFileBtn = document.getElementById("clear-file-btn");

  const voiceGrid = document.getElementById("voice-grid");

  const generateBtn = document.getElementById("generate-btn");

  const statusPanel = document.getElementById("status-panel");
  const statusBadge = document.getElementById("status-badge");
  const logBox = document.getElementById("log-box");
  const playerLinkWrap = document.getElementById("player-link-wrap");
  const playerLink = document.getElementById("player-link");

  // ---------------------------------------------------------------------------
  // File handling
  // ---------------------------------------------------------------------------

  browseBtn.addEventListener("click", () => fileInput.click());

  dropZone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      fileInput.click();
    }
  });

  fileInput.addEventListener("change", () => {
    if (fileInput.files.length > 0) {
      setFile(fileInput.files[0]);
    }
  });

  dropZone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropZone.classList.add("drop-zone--active");
  });

  dropZone.addEventListener("dragleave", () => {
    dropZone.classList.remove("drop-zone--active");
  });

  dropZone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropZone.classList.remove("drop-zone--active");
    const file = e.dataTransfer.files[0];
    if (file) setFile(file);
  });

  clearFileBtn.addEventListener("click", () => {
    clearFile();
  });

  function setFile(file) {
    const allowed = [".epub", ".pdf", ".docx", ".txt"];
    const ext = "." + file.name.split(".").pop().toLowerCase();
    if (!allowed.includes(ext)) {
      alert(`Unsupported file type: ${ext}\nPlease upload an EPUB, PDF, DOCX, or TXT file.`);
      return;
    }
    selectedFile = file;
    selectedFileNameEl.textContent = file.name;
    selectedFileEl.hidden = false;
    dropZone.classList.add("drop-zone--has-file");
    updateGenerateBtn();
  }

  function clearFile() {
    selectedFile = null;
    fileInput.value = "";
    selectedFileEl.hidden = true;
    dropZone.classList.remove("drop-zone--has-file");
    updateGenerateBtn();
  }

  // ---------------------------------------------------------------------------
  // Voice loading & selection
  // ---------------------------------------------------------------------------

  async function loadVoices() {
    try {
      const resp = await fetch("/voices");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const voices = await resp.json();
      renderVoices(voices);
    } catch (err) {
      voiceGrid.innerHTML = `<p class="error-text">Failed to load voices: ${err.message}</p>`;
    }
  }

  function renderVoices(voices) {
    voiceGrid.innerHTML = "";

    voices.forEach((voice, idx) => {
      const card = document.createElement("div");
      card.className = "voice-card";
      card.dataset.voiceId = voice.id;
      card.setAttribute("role", "radio");
      card.setAttribute("aria-checked", "false");
      card.setAttribute("tabindex", idx === 0 ? "0" : "-1");

      card.innerHTML = `
        <div class="voice-card__check" aria-hidden="true"></div>
        <div class="voice-card__info">
          <span class="voice-card__name">${escHtml(voice.name)}</span>
          <span class="voice-card__desc">${escHtml(voice.description)}</span>
        </div>
        <button
          class="btn btn--ghost btn--sm voice-card__preview"
          type="button"
          data-voice-id="${escHtml(voice.id)}"
          aria-label="Preview ${escHtml(voice.name)}"
          ${!voice.has_sample ? "disabled" : ""}
        >▶ Preview</button>
      `;

      card.addEventListener("click", (e) => {
        if (e.target.closest(".voice-card__preview")) return;
        selectVoice(voice.id);
      });

      card.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          selectVoice(voice.id);
        }
      });

      voiceGrid.appendChild(card);
    });

    // Preview button handlers
    voiceGrid.addEventListener("click", (e) => {
      const btn = e.target.closest(".voice-card__preview");
      if (!btn) return;
      previewVoice(btn.dataset.voiceId);
    });

    // Auto-select first voice
    if (voices.length > 0) {
      selectVoice(voices[0].id);
    }
  }

  function selectVoice(voiceId) {
    selectedVoiceId = voiceId;

    document.querySelectorAll(".voice-card").forEach((card) => {
      const isSelected = card.dataset.voiceId === voiceId;
      card.classList.toggle("voice-card--selected", isSelected);
      card.setAttribute("aria-checked", isSelected ? "true" : "false");
      card.setAttribute("tabindex", isSelected ? "0" : "-1");
    });

    updateGenerateBtn();
  }

  // Active audio element for previews
  let previewAudio = null;

  function previewVoice(voiceId) {
    if (previewAudio) {
      previewAudio.pause();
      previewAudio = null;
    }

    const audio = new Audio(`/voices/sample/${voiceId}`);
    previewAudio = audio;

    // Update preview button state
    const btn = voiceGrid.querySelector(`.voice-card__preview[data-voice-id="${voiceId}"]`);
    if (btn) {
      btn.textContent = "⏹ Stop";
      audio.addEventListener("ended", () => {
        btn.textContent = "▶ Preview";
        previewAudio = null;
      });
      audio.addEventListener("pause", () => {
        btn.textContent = "▶ Preview";
      });
    }

    audio.play().catch((err) => {
      console.warn("Audio preview failed:", err);
    });
  }

  // ---------------------------------------------------------------------------
  // Generate button state
  // ---------------------------------------------------------------------------

  function updateGenerateBtn() {
    generateBtn.disabled = !(selectedFile && selectedVoiceId);
  }

  // ---------------------------------------------------------------------------
  // Generation
  // ---------------------------------------------------------------------------

  generateBtn.addEventListener("click", startGeneration);

  async function startGeneration() {
    if (!selectedFile || !selectedVoiceId) return;

    // Reset UI
    logBox.innerHTML = "";
    playerLinkWrap.hidden = true;
    statusBadge.textContent = "Running…";
    statusBadge.className = "status-badge status-badge--running";
    statusPanel.hidden = false;
    generateBtn.disabled = true;

    // Scroll to status panel
    statusPanel.scrollIntoView({ behavior: "smooth", block: "start" });

    const formData = new FormData();
    formData.append("file", selectedFile);
    formData.append("voice_id", selectedVoiceId);

    try {
      const resp = await fetch("/generate", {
        method: "POST",
        body: formData,
      });

      if (!resp.ok) {
        const err = await resp.json().catch(() => ({ detail: resp.statusText }));
        throw new Error(err.detail || resp.statusText);
      }

      const data = await resp.json();
      currentJobId = data.job_id;

      appendLog(`Job started (${currentJobId})`);
      startPolling(currentJobId);
    } catch (err) {
      appendLog(`ERROR: ${err.message}`);
      setStatusError(err.message);
      generateBtn.disabled = false;
    }
  }

  // ---------------------------------------------------------------------------
  // Polling
  // ---------------------------------------------------------------------------

  function startPolling(jobId) {
    if (pollingInterval) clearInterval(pollingInterval);

    let lastLogCount = 0;

    pollingInterval = setInterval(async () => {
      try {
        const resp = await fetch(`/status/${jobId}`);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();

        // Append new log lines
        const newLines = data.logs.slice(lastLogCount);
        newLines.forEach((line) => appendLog(line));
        lastLogCount = data.logs.length;

        if (data.status === "done") {
          clearInterval(pollingInterval);
          pollingInterval = null;
          setStatusDone(data.player_url);
        } else if (data.status === "error") {
          clearInterval(pollingInterval);
          pollingInterval = null;
          setStatusError(data.error || "Unknown error");
          generateBtn.disabled = false;
        }
      } catch (err) {
        console.error("Polling error:", err);
      }
    }, 2000);
  }

  // ---------------------------------------------------------------------------
  // Status display helpers
  // ---------------------------------------------------------------------------

  function appendLog(line) {
    const p = document.createElement("p");
    p.className = "log-line";
    p.textContent = line;
    logBox.appendChild(p);
    // Auto-scroll to bottom
    logBox.scrollTop = logBox.scrollHeight;
  }

  function setStatusDone(playerUrl) {
    statusBadge.textContent = "Complete";
    statusBadge.className = "status-badge status-badge--done";

    if (playerUrl) {
      playerLink.href = playerUrl;
      playerLink.textContent = "Open Player ↗";
      playerLinkWrap.hidden = false;
    }

    generateBtn.disabled = false;
  }

  function setStatusError(message) {
    statusBadge.textContent = "Error";
    statusBadge.className = "status-badge status-badge--error";
    appendLog(`Failed: ${message}`);
  }

  // ---------------------------------------------------------------------------
  // Utilities
  // ---------------------------------------------------------------------------

  function escHtml(str) {
    return str
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // ---------------------------------------------------------------------------
  // Init
  // ---------------------------------------------------------------------------

  loadVoices();
})();
