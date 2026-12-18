function clock(seconds) {
  const minutes = Math.floor(seconds / 60);
  return `${minutes}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;
}

function drawWave(svg) {
  const levels = JSON.parse(svg.dataset.levels);
  let shape = "M2 16H190";
  if (levels.length) {
    shape = "";
    const step = levels.length / 48;
    for (let i = 0; i < 48; i++) {
      const start = Math.floor(i * step);
      const end = Math.max(start + 1, Math.floor((i + 1) * step));
      const height = Math.round(Math.max(...levels.slice(start, end)) * 0.45);
      shape += `M${4 * i + 2} ${16 - height}v${2 * height || 0.1}`;
    }
  }
  for (const path of svg.children) path.setAttribute("d", shape);
}

function connectPlayer(note, audio) {
  const play = note.querySelector(".voice-play");
  const slider = note.querySelector("input");
  const time = note.querySelector("summary span");
  const wave = note.querySelector(".voice-wave svg");
  drawWave(wave);

  function update() {
    const duration = Number(slider.max);
    const current = audio.ended ? 0 : audio.currentTime;
    slider.value = current;
    const total = clock(Math.round(duration));
    slider.ariaValueText = `${clock(current)} of ${total}`;
    time.textContent = current ? clock(current) : total;
    const played = duration ? Math.min(current / duration, 1) : 0;
    wave.lastElementChild.style.clipPath = `inset(0 ${100 - played * 100}% 0 0)`;
    play.toggleAttribute("data-playing", !audio.paused);
    play.ariaLabel = audio.paused
      ? "Play voice message"
      : "Pause voice message";
  }

  play.onclick = async () => {
    if (!audio.paused) return audio.pause();
    try {
      if (audio.error) audio.load();
      await audio.play();
    } catch (error) {
      if (error.name !== "AbortError")
        note.querySelector("details").open = true;
    }
  };
  slider.oninput = () => {
    audio.currentTime = slider.valueAsNumber;
    update();
  };
  audio.ondurationchange = () => {
    if (Number.isFinite(audio.duration)) slider.max = audio.duration;
    update();
  };
  audio.onplay = audio.onpause = audio.ontimeupdate = audio.onended = update;
  update();
}

let active;

class VoiceNote extends HTMLElement {
  connectedCallback() {
    this.audio = this.querySelector("audio");
    connectPlayer(this, this.audio);
    this.toggle = this.querySelector(".voice-toggle");
    this.output = this.querySelector(".voice-text");
    this.tools = this.querySelector(".voice-tools");
    this.polish = this.tools.querySelector("button");
    this.status = this.tools.querySelector("span");
    this.toggle.onclick = () => this.toggleText();
    this.polish.onclick = () => this.polishText();
  }

  disconnectedCallback() {
    this.audio.pause();
    this.cancel();
    this.polishRequest?.abort();
  }

  setAction(label, expanded) {
    this.toggle.ariaLabel = this.toggle.title = label;
    this.toggle.ariaExpanded = String(expanded);
    this.toggle.toggleAttribute(
      "data-collapse",
      expanded && !!this.output.dataset.ready,
    );
  }

  stop() {
    this.request?.abort();
    this.worker?.terminate();
    this.worker = this.request = null;
    this.toggle.removeAttribute("aria-busy");
    active = null;
  }

  cancel() {
    if (active !== this) return;
    this.stop();
    this.output.textContent = "";
    this.setAction("Show voice message as text", false);
  }

  fail(message) {
    this.stop();
    this.output.textContent = message;
    this.setAction("Retry voice recognition", true);
  }

  async polishText() {
    if (this.polishRequest) return;
    if (!this.polished) {
      this.polishRequest = new AbortController();
      const { signal } = this.polishRequest;
      this.polish.ariaBusy = "true";
      this.status.textContent = "Polishing…";
      try {
        const response = await window.TG.fetch("/api/voice/polish", {
          method: "POST",
          headers: {
            ...window.TG.mutationHeaders,
            "Content-Type": "application/json",
          },
          body: JSON.stringify({ text: this.original }),
          signal,
        });
        const result = await response.json();
        if (signal.aborted) {
          this.status.textContent = "";
          return;
        }
        if (!response.ok) {
          this.status.textContent =
            result.error || "Could not polish the text.";
          return;
        }
        if (!result.text?.trim()) {
          this.status.textContent = "Gemini returned no text. Try again.";
          return;
        }
        this.polished = result.text;
        this.polish.removeAttribute("title");
      } catch {
        this.status.textContent = signal.aborted
          ? ""
          : "Could not reach Gemini. Try again.";
        return;
      } finally {
        this.polish.removeAttribute("aria-busy");
        this.polishRequest = null;
      }
    }
    this.showPolished = !this.showPolished;
    this.output.textContent = this.showPolished ? this.polished : this.original;
    this.polish.textContent = this.showPolished
      ? "Show original"
      : "Show polished";
    this.status.textContent = this.showPolished ? "Polished by Gemini" : "";
  }

  async toggleText() {
    const output = this.output;
    if (output.dataset.ready) {
      output.hidden = !output.hidden;
      this.tools.hidden =
        output.hidden || !this.original || !window.TG_CHAT.voicePolish;
      this.setAction(output.hidden ? "Show text" : "Hide text", !output.hidden);
      return;
    }
    if (active === this) return this.cancel();
    active?.cancel();
    if (!window.isSecureContext) {
      return this.fail("Open the chat over HTTPS for voice recognition.");
    }
    active = this;
    this.request = new AbortController();
    const { signal } = this.request;
    this.setAction("Cancel voice recognition", true);
    this.toggle.ariaBusy = "true";
    output.textContent = "Reading voice message…";
    let failure = "Could not read the voice message. Try again.";
    try {
      const response = await fetch(this.audio.src, {
        signal,
        mode: "same-origin",
      });
      if (!response.ok) return this.fail(failure);
      if (Number(response.headers.get("Content-Length")) > 32_000_000) {
        return this.fail("Voice recognition supports messages up to 32 MB.");
      }
      const decoder = new OfflineAudioContext(1, 1, 16000);
      const audio = await decoder.decodeAudioData(await response.arrayBuffer());
      if (signal.aborted) return;
      const samples = audio.getChannelData(0).slice();
      failure = "Could not start voice recognition. Try again.";
      output.textContent = "Loading GigaAM…";
      this.worker = new Worker(window.TG_CHAT.voiceWorker, { type: "module" });
      this.worker.onerror = () => {
        if (!signal.aborted) this.fail(failure);
      };
      this.worker.onmessage = ({ data }) => {
        if (signal.aborted) return;
        if (data.status) output.textContent = data.status;
        else if (data.error) this.fail(data.error);
        else {
          this.stop();
          this.original = data.text.trim();
          output.textContent = this.original || "No speech detected.";
          this.tools.hidden = !this.original || !window.TG_CHAT.voicePolish;
          output.dataset.ready = "true";
          this.setAction("Hide text", true);
        }
      };
      this.worker.postMessage(samples, [samples.buffer]);
    } catch {
      if (!signal.aborted) this.fail(failure);
    }
  }
}

customElements.define("voice-note", VoiceNote);
