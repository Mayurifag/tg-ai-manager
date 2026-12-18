const transcript = document.getElementById("messages-container");
const selector = "video[data-preview], img[data-preview]";
const tracked = new Map();
const visible = new Set();
const motion = matchMedia("(prefers-reduced-motion: reduce)");
const retained = new Map();
let retainedBytes = 0;
let active = 0;
let wake;
let limitedUntil = 0;

function release(part) {
  if (!part.url) return;
  URL.revokeObjectURL(part.url);
  retainedBytes -= part.size;
  retained.delete(part);
  part.url = null;
}

function trim() {
  for (const [part, element] of retained) {
    if (retainedBytes <= 16 * 1024 * 1024 && retained.size <= 128) break;
    if (visible.has(element) || element instanceof HTMLImageElement) continue;
    element.removeAttribute(part.property);
    if (part.property === "src") element.load();
    part.done = false;
    release(part);
  }
}

function retryButton(element, state, label, retry) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "chat-media-retry";
  button.textContent = label;
  button.onclick = () => {
    button.remove();
    state.buttons.delete(button);
    retry();
  };
  (
    element.closest(".chat-pack, .attachment-with-actions") ||
    element.closest(".media-preview-frame") ||
    element
  ).after(button);
  state.buttons.add(button);
}

async function load(element, state, part) {
  part.loading = true;
  active++;
  try {
    const response = await fetch(part.src, {
      mode: "same-origin",
      redirect: "error",
      signal: AbortSignal.any([
        state.controller.signal,
        AbortSignal.timeout(45_000),
      ]),
    });
    if (!response.ok) {
      if (![408, 429].includes(response.status) && response.status < 500) {
        part.done = true;
        return;
      }
      part.after =
        Date.now() + (Number(response.headers.get("Retry-After")) || 0) * 1000;
      if (response.status === 429)
        limitedUntil = Math.max(limitedUntil, part.after);
      throw new Error("Media temporarily unavailable");
    }
    const blob = await response.blob();
    if (state.controller.signal.aborted || !element.isConnected) return;
    if (
      !blob.type.startsWith(
        part.property === "src" && element.dataset.animation
          ? "video/"
          : "image/",
      )
    ) {
      part.done = true;
      return;
    }
    part.url = URL.createObjectURL(blob);
    part.size = blob.size;
    retained.set(part, element);
    retainedBytes += blob.size;
    if (element instanceof HTMLImageElement) {
      element.addEventListener("load", () => release(part), { once: true });
      element.addEventListener("error", () => release(part), { once: true });
    }
    element[part.property] = part.url;
    part.done = true;
    trim();
    if (
      part.property === "src" &&
      element.dataset.animation &&
      visible.has(element) &&
      !document.hidden &&
      !motion.matches
    )
      void element.play().catch(() => {});
  } catch {
    if (state.controller.signal.aborted) return;
    const attempt = ++part.failures;
    part.after = Math.max(part.after, Date.now() + 1500 * 2 ** (attempt - 1));
    if (attempt >= 3) {
      part.done = true;
      retryButton(
        element,
        state,
        part.property === "poster" ? "Retry preview" : "Retry sticker",
        () => {
          part.done = false;
          part.failures = 0;
          pump();
        },
      );
    }
  } finally {
    part.loading = false;
    active--;
    pump();
  }
}

function pump() {
  clearTimeout(wake);
  if (document.hidden || !navigator.onLine) return;
  let next = Infinity;
  for (const element of visible) {
    const state = tracked.get(element);
    for (const part of state.parts) {
      if (
        part.loading ||
        part.done ||
        (part.property === "src" && element.dataset.animation && motion.matches)
      )
        continue;
      const after = Math.max(part.after, limitedUntil);
      if (after > Date.now()) next = Math.min(next, after);
      else if (active < 4) void load(element, state, part);
    }
  }
  if (Number.isFinite(next))
    wake = setTimeout(
      pump,
      Math.min(2_000_000_000, Math.max(0, next - Date.now())),
    );
}

function playback(element) {
  if (!element.dataset.animation || !element.src) return;
  if (document.hidden || !visible.has(element) || motion.matches)
    element.pause();
  else void element.play().catch(() => {});
}

const observer = new IntersectionObserver((entries) => {
  for (const { target, isIntersecting } of entries) {
    if (!tracked.has(target)) continue;
    if (isIntersecting) visible.add(target);
    else visible.delete(target);
    playback(target);
  }
  trim();
  pump();
});

function track(element) {
  if (tracked.has(element)) return;
  const video = element instanceof HTMLVideoElement;
  const part = (property, src) => ({ property, src, after: 0, failures: 0 });
  const parts = [part(video ? "poster" : "src", element.dataset.preview)];
  if (element.dataset.animation) {
    parts.push(part("src", element.dataset.animation));
    element.onloadeddata = () => {
      element.dataset.frame = "";
    };
    element.onemptied = () => {
      delete element.dataset.frame;
    };
  }
  tracked.set(element, {
    parts,
    buttons: new Set(),
    controller: new AbortController(),
  });
  observer.observe(element);
}

function untrack(element) {
  const state = tracked.get(element);
  if (!state || transcript.contains(element)) return;
  visible.delete(element);
  tracked.delete(element);
  observer.unobserve(element);
  state.controller.abort();
  state.parts.forEach(release);
  for (const button of state.buttons) button.remove();
}

function visit(node, fn) {
  if (node.nodeType !== Node.ELEMENT_NODE) return;
  if (node.matches(selector)) fn(node);
  node.querySelectorAll(selector).forEach(fn);
}

new MutationObserver((records) => {
  for (const { removedNodes, addedNodes } of records) {
    removedNodes.forEach((node) => visit(node, untrack));
    addedNodes.forEach((node) => {
      if (transcript.contains(node)) visit(node, track);
    });
  }
}).observe(transcript, { childList: true, subtree: true });
visit(transcript, track);

transcript.addEventListener(
  "error",
  ({ target }) => {
    const state = tracked.get(target);
    if (!state || !target.matches("video.message-video") || state.retryVideo)
      return;
    const position = target.currentTime;
    state.retryVideo = true;
    retryButton(target, state, "Retry video", () => {
      state.retryVideo = false;
      target.load();
      if (position > 0) target.currentTime = position;
      void target.play().catch(() => {});
    });
  },
  true,
);
function refresh() {
  visible.forEach(playback);
  pump();
}
motion.addEventListener("change", refresh);
document.addEventListener("visibilitychange", refresh);
window.addEventListener("online", pump);
