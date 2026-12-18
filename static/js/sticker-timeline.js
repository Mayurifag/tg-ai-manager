import { videoPreview } from "./stickers-api.js";
import { previewCutout } from "./video-cutout.js";

function stamp(seconds) {
  const tenths = Math.round(seconds * 10);
  return `${Math.floor(tenths / 600)}:${((tenths % 600) / 10).toFixed(1).padStart(4, "0")}`;
}

export function openTimeline(form, path, source, position, length = 3) {
  const { start, duration } = form.elements;
  const panel = form.querySelector(".clip-timeline");
  const player = panel.querySelector("video");
  const output = panel.querySelector("output");
  const toggle = panel.querySelector(".clip-play");
  const status = panel.querySelector('[role="status"]');
  const controller = new AbortController();
  const { signal } = controller;
  previewCutout(player, signal);
  let seconds = 0;
  let encoded = false;
  let loading = false;
  let revision = 0;
  let encodedRevision = -1;
  let timer, frame, blobUrl;
  let playing = !matchMedia("(prefers-reduced-motion: reduce)").matches;
  let ready = false;
  let adjusted = false;
  let retryPreview = false;

  const selection = () => ({
    document_id: source.documentId,
    start: start.valueAsNumber,
    duration: duration.valueAsNumber,
  });

  function bounds(at, span) {
    const tenths = Math.floor(seconds * 10);
    duration.max = Math.min(3, Math.max(0.1, tenths / 10));
    duration.value = Math.min(span, Number(duration.max));
    start.max = Math.min(
      86400,
      Math.max(0, tenths - Math.round(duration.valueAsNumber * 10)) / 10,
    );
    start.value = Math.min(at, Number(start.max));
    start.disabled = Number(start.max) === 0;
    duration.disabled = Number(duration.max) === 0.1;
    const clip = selection();
    const end = Math.min(seconds, clip.start + clip.duration);
    output.textContent = `${stamp(clip.start)} – ${stamp(end)} of ${stamp(seconds)}`;
    start.setAttribute("aria-valuetext", stamp(clip.start));
    duration.setAttribute("aria-valuetext", `${clip.duration} seconds`);
  }

  function play() {
    toggle.textContent = playing ? "Pause" : "Play";
    if (!playing) player.pause();
    else if (ready)
      player.play().catch((error) => {
        if (!signal.aborted && error.name === "NotAllowedError") {
          playing = false;
          toggle.textContent = "Play";
        }
      });
  }

  function loop() {
    if (signal.aborted || encoded || !playing || player.paused) return;
    const clip = selection();
    if (!player.seeking && player.currentTime >= clip.start + clip.duration)
      player.currentTime = clip.start;
    frame = player.requestVideoFrameCallback(loop);
  }

  function updateNative() {
    player.currentTime = start.valueAsNumber;
    play();
  }

  async function renderEncoded() {
    if (loading || signal.aborted) return;
    const current = revision;
    loading = true;
    retryPreview = false;
    toggle.disabled = true;
    try {
      const clip = selection();
      const result = await videoPreview(path, clip, signal);
      if (signal.aborted || current !== revision) return;
      if (!seconds) {
        seconds = result.seconds;
        if (!(seconds > 0) || !Number.isFinite(seconds))
          throw Error("Video duration unavailable.");
        bounds(position, length);
        if (
          start.valueAsNumber !== clip.start ||
          duration.valueAsNumber !== clip.duration
        ) {
          revision++;
          return;
        }
      }
      if (blobUrl) URL.revokeObjectURL(blobUrl);
      encodedRevision = current;
      player.src = blobUrl = URL.createObjectURL(result.blob);
      player.loop = true;
    } catch (error) {
      if (!signal.aborted && current === revision) {
        previewFailed(
          error.retryAfter > 0
            ? `${error.message} Retry after ${error.retryAfter}s.`
            : error.message,
          !error.status ||
            error.status === 408 ||
            error.status === 429 ||
            error.status >= 500,
        );
      }
    } finally {
      loading = false;
      if (!signal.aborted && current !== revision) scheduleEncoded();
    }
  }

  function scheduleEncoded() {
    clearTimeout(timer);
    timer = setTimeout(renderEncoded, 250);
  }

  function applyTrim(at, span) {
    bounds(at, span);
    position = start.valueAsNumber;
    length = duration.valueAsNumber;
    if (!encoded) return updateNative();
    revision++;
    ready = false;
    player.pause();
    status.textContent = "Updating clip…";
    scheduleEncoded();
  }

  start.max = start.value = 0;
  duration.max = duration.value = 3;
  start.disabled = duration.disabled = toggle.disabled = true;
  output.textContent = "";
  status.textContent = "Loading video…";
  player.loop = false;
  toggle.textContent = playing ? "Pause" : "Play";
  player.addEventListener(
    "loadedmetadata",
    () => {
      if (encoded && encodedRevision !== revision) return;
      if (!encoded) {
        seconds = player.duration;
        if (!Number.isFinite(seconds) || seconds <= 0) {
          seconds = 0;
          fallback();
          return;
        }
        bounds(position, length);
        player.currentTime = start.valueAsNumber;
      }
      ready = true;
      toggle.disabled = false;
      status.textContent = "";
      play();
    },
    { signal },
  );
  function previewFailed(message, canRetry) {
    ready = false;
    retryPreview = canRetry;
    toggle.disabled = !canRetry;
    toggle.textContent = canRetry ? "Retry preview" : "Play";
    status.textContent = message;
  }
  function fallback() {
    ready = false;
    if (!encoded && player.error?.code === MediaError.MEDIA_ERR_NETWORK) {
      previewFailed(
        "The video download was interrupted. Your clip selection is saved here.",
        true,
      );
      return;
    }
    if (encoded) {
      previewFailed("Could not play this clip.", false);
      return;
    }
    encoded = true;
    player.pause();
    status.textContent = "Preparing sticker preview…";
    void renderEncoded();
  }
  player.addEventListener("error", fallback, { signal });
  player.addEventListener(
    "playing",
    () => {
      player.cancelVideoFrameCallback(frame);
      loop();
    },
    { signal },
  );
  player.addEventListener(
    "ended",
    () => {
      if (!encoded && playing) updateNative();
    },
    { signal },
  );
  toggle.addEventListener(
    "click",
    () => {
      if (retryPreview) {
        retryPreview = false;
        toggle.disabled = true;
        status.textContent = "Loading preview…";
        if (encoded) void renderEncoded();
        else player.load();
        return;
      }
      playing = !playing;
      play();
    },
    { signal },
  );
  for (const slider of [start, duration])
    slider.addEventListener(
      "input",
      () => {
        adjusted = true;
        applyTrim(start.valueAsNumber, duration.valueAsNumber);
      },
      { signal },
    );
  player.src = window.TG.accountPath(
    `/media/sticker-source/${window.TG_CHAT.chatId}/${source.msgId}/${source.documentId}`,
  );

  return {
    selection,
    restoreTrim(at, span) {
      if (adjusted) return;
      position = at;
      length = span;
      if (seconds > 0) applyTrim(at, span);
    },
    get ready() {
      return ready;
    },
    close() {
      controller.abort();
      clearTimeout(timer);
      player.cancelVideoFrameCallback(frame);
      player.pause();
      player.removeAttribute("src");
      player.load();
      if (blobUrl) URL.revokeObjectURL(blobUrl);
    },
  };
}
