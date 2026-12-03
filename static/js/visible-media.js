(() => {
  const selector = "img[data-media-src]";
  const pending = new Set();
  const cache = new Map();
  const loading = new Map();
  const limit = 8 * 1024 * 1024;
  let bytes = 0;
  let generation = 0;
  const burst = 12;
  const refillMs = 650;
  const maxActive = 6;
  let credits = burst;
  let updated = performance.now();
  let timer;
  const budgetKey = "tg-visible-media-budget";
  try {
    const saved = JSON.parse(sessionStorage.getItem(budgetKey));
    if (Number.isFinite(saved?.credits) && Number.isFinite(saved.at))
      credits = Math.min(
        burst,
        Math.max(0, saved.credits) +
          Math.max(0, Date.now() - saved.at) / refillMs,
      );
  } catch {}

  function refill() {
    const now = performance.now();
    credits = Math.min(burst, credits + (now - updated) / refillMs);
    updated = now;
  }

  function schedule() {
    if (
      timer !== undefined ||
      !pending.size ||
      document.hidden ||
      loading.size >= maxActive
    )
      return;
    refill();
    timer = setTimeout(start, Math.ceil(Math.max(0, 1 - credits) * refillMs));
  }

  function start() {
    timer = undefined;
    if (document.hidden) return;
    refill();
    for (const image of pending) {
      if (!image.isConnected || !image.dataset.mediaSrc) {
        pending.delete(image);
        continue;
      }
      const source = image.dataset.mediaSrc;
      let entry = cache.get(source);
      if (entry && entry.until <= performance.now()) {
        bytes -= entry.blob.size;
        cache.delete(source);
        entry = undefined;
      }
      const active = loading.get(source);
      if (!entry && !active && (credits < 1 || loading.size >= maxActive))
        continue;
      pending.delete(image);
      visibility.unobserve(image);
      image.loading = "eager";
      delete image.dataset.mediaSrc;
      if (entry) {
        cache.delete(source);
        cache.set(source, entry);
        show(image, entry.blob);
      } else if (active) {
        active.add(image);
      } else {
        credits -= 1;
        const images = new Set([image]);
        loading.set(source, images);
        void load(source, images, generation);
      }
    }
    schedule();
  }

  function show(image, blob) {
    if (!image.isConnected) return;
    const url = URL.createObjectURL(blob);
    function release() {
      image.removeEventListener("load", release);
      image.removeEventListener("error", release);
      URL.revokeObjectURL(url);
    }
    image.addEventListener("load", release);
    image.addEventListener("error", release);
    image.src = url;
  }

  async function load(source, images, version) {
    try {
      const response = await fetch(source, {
        mode: "same-origin",
        redirect: "error",
        signal: AbortSignal.timeout(20_000),
      });
      if (
        !response.ok ||
        !response.headers.get("Content-Type")?.startsWith("image/")
      )
        throw new Error("Image unavailable");
      const blob = await response.blob();
      if (generation !== version) return;
      if (blob.size <= limit) {
        while (cache.size && (bytes + blob.size > limit || cache.size >= 256)) {
          const oldest = cache.keys().next().value;
          bytes -= cache.get(oldest).blob.size;
          cache.delete(oldest);
        }
        const ttl = source.includes("/media/avatar/") ? 60_000 : 300_000;
        cache.set(source, { blob, until: performance.now() + ttl });
        bytes += blob.size;
      }
      for (const image of images) show(image, blob);
    } catch {
      for (const image of images)
        if (image.isConnected) image.dispatchEvent(new Event("error"));
    } finally {
      if (loading.get(source) === images) loading.delete(source);
      schedule();
    }
  }

  window.addEventListener("pagehide", () => {
    refill();
    try {
      sessionStorage.setItem(
        budgetKey,
        JSON.stringify({ credits, at: Date.now() }),
      );
    } catch {}
    generation++;
    bytes = 0;
    cache.clear();
    loading.clear();
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) location.reload();
  });

  const visibility = new IntersectionObserver((entries) => {
    for (const { target, isIntersecting } of entries) {
      const source = target.dataset.mediaSrc;
      if (!isIntersecting || !target.isConnected || !source) {
        pending.delete(target);
        continue;
      }
      const entry = cache.get(source);
      const active = loading.get(source);
      if ((entry && entry.until > performance.now()) || active) {
        pending.delete(target);
        visibility.unobserve(target);
        delete target.dataset.mediaSrc;
        target.loading = "eager";
        if (active) active.add(target);
        else {
          cache.delete(source);
          cache.set(source, entry);
          show(target, entry.blob);
        }
      } else pending.add(target);
    }
    schedule();
  });

  function track(node, added) {
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    function update(image) {
      if (added) visibility.observe(image);
      else {
        visibility.unobserve(image);
        pending.delete(image);
      }
    }
    if (node.matches(selector)) update(node);
    node.querySelectorAll(selector).forEach(update);
  }

  new MutationObserver((records) => {
    for (const record of records) {
      record.removedNodes.forEach((node) => track(node, false));
      record.addedNodes.forEach((node) => track(node, true));
    }
  }).observe(document.body, { childList: true, subtree: true });
  track(document.body, true);
  document.addEventListener("visibilitychange", schedule);
})();
