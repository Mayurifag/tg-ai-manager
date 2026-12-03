(() => {
  const selector = "img[data-media-src]";
  const pending = new Set();
  const cache = new Map();
  const loading = new Map();
  const limit = 8 * 1024 * 1024;
  let bytes = 0;
  let generation = 0;
  let batches = 0;
  let scheduled = false;

  function schedule() {
    if (scheduled || !pending.size || document.hidden || batches >= 2) return;
    scheduled = true;
    queueMicrotask(start);
  }

  function start() {
    scheduled = false;
    if (document.hidden || batches >= 2) return;
    const group = new Map();
    let endpoint;
    for (const image of pending) {
      const source = image.dataset.mediaSrc;
      if (!image.isConnected || !source) {
        pending.delete(image);
        continue;
      }
      const match =
        /^(\/accounts\/\d+)?\/media\/(avatar|custom_emoji)\/(-?\d+)$/.exec(
          source,
        );
      if (!match) {
        pending.delete(image);
        visibility.unobserve(image);
        continue;
      }
      const path = `${match[1] || ""}/media/images/${match[2]}`;
      const active = loading.get(source);
      if (!active && ((endpoint && endpoint !== path) || group.size === 4))
        continue;
      pending.delete(image);
      visibility.unobserve(image);
      delete image.dataset.mediaSrc;
      image.loading = "eager";
      if (active) {
        active.add(image);
        continue;
      }
      endpoint = path;
      loading.set(source, new Set([image]));
      group.set(match[3], source);
    }
    if (group.size) {
      batches++;
      void load(endpoint, group, generation);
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

  function paint(source, blob) {
    if (cache.has(source)) {
      bytes -= cache.get(source).blob.size;
      cache.delete(source);
    }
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
    for (const image of loading.get(source) || []) show(image, blob);
  }

  async function load(endpoint, group, version) {
    const opts = {
      mode: "same-origin",
      redirect: "error",
      signal: AbortSignal.timeout(20_000),
    };
    try {
      const ids = [...group.keys()].sort();
      const response = await fetch(`${endpoint}?ids=${ids.join(",")}`, opts);
      if (!response.ok) throw new Error("Media unavailable");
      const form = await response.formData();
      for (const [id, source] of group) {
        if (generation !== version) return;
        let blob = form.get(id);
        if (blob === "single") {
          if (ids.length > 1) {
            const single = await fetch(`${endpoint}?ids=${id}`, opts);
            blob = single.ok ? (await single.formData()).get(id) : null;
          }
          if (blob === "single") {
            const single = await fetch(source, opts);
            blob = single.ok ? await single.blob() : null;
          }
        }
        if (generation !== version) return;
        if (blob instanceof Blob && blob.type.startsWith("image/"))
          paint(source, blob);
        else fail(source);
        loading.delete(source);
        group.delete(id);
      }
    } catch {
      if (generation === version)
        for (const source of group.values()) fail(source);
    } finally {
      if (generation === version)
        for (const source of group.values()) loading.delete(source);
      batches--;
      schedule();
    }
  }

  function fail(source) {
    for (const image of loading.get(source) || [])
      if (image.isConnected) image.dispatchEvent(new Event("error"));
  }

  window.addEventListener("pagehide", () => {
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
