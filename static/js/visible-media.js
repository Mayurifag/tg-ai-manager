(() => {
  const selector = "img[data-media-src]";
  const pending = new Set();
  const cache = new Map();
  const loading = new Map();
  const missing = new Map();
  const limit = 8 * 1024 * 1024;
  let bytes = 0;
  const lifecycle = new AbortController();
  const savedKey = "tg-visible-images-v1";
  const accountFor = (path) =>
    window.TG_CONFIG.imageAccounts[path.split("/media/")[0]];
  const fromBase64 = (data, type) =>
    new Blob([Uint8Array.fromBase64(data)], { type });
  try {
    const saved = sessionStorage.getItem(savedKey);
    sessionStorage.removeItem(savedKey);
    for (const [source, account, until, mime, data] of JSON.parse(
      saved || "[]",
    )) {
      if (!account || account !== accountFor(source) || until <= Date.now())
        continue;
      const blob = fromBase64(data, mime);
      cache.set(source, { blob, until, data });
      bytes += blob.size;
    }
  } catch {}
  function start() {
    if (document.hidden) return;
    const groups = new Map();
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
      pending.delete(image);
      visibility.unobserve(image);
      delete image.dataset.mediaSrc;
      image.loading = "eager";
      if (!accountFor(source)) continue;
      if (active) {
        active.add(image);
        continue;
      }
      loading.set(source, new Set([image]));
      let group = groups.get(path);
      if (!group) groups.set(path, (group = new Map()));
      group.set(match[3], source);
      if (group.size === 4) {
        void load(path, group);
        groups.delete(path);
      }
    }
    for (const [endpoint, group] of groups) void load(endpoint, group);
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

  function paint(source, blob, data) {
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
      cache.set(source, {
        blob,
        until: Date.now() + ttl,
        data,
      });
      bytes += blob.size;
    }
    for (const image of loading.get(source) || []) show(image, blob);
  }

  async function load(endpoint, group) {
    const account = accountFor(endpoint);
    const opts = {
      mode: "same-origin",
      redirect: "error",
      headers: {
        Accept: "application/x-ndjson",
        "X-Image-Scope": account,
      },
      signal: AbortSignal.any([lifecycle.signal, AbortSignal.timeout(20_000)]),
    };
    const outstanding = new Set(group.values());
    const singles = [];
    function finish(source, blob, data, transient = false) {
      if (lifecycle.signal.aborted || !outstanding.delete(source)) return;
      if (blob) paint(source, blob, data);
      else fail(source, transient);
      loading.delete(source);
    }
    async function single(source, id) {
      try {
        const response = await fetch(`${endpoint}?ids=${id}`, {
          ...opts,
          headers: { ...opts.headers, Accept: "image/*" },
        });
        const blob = response.ok && (await response.blob());
        finish(
          source,
          blob && blob.type.startsWith("image/") ? blob : null,
          null,
          response.status >= 500,
        );
      } catch {
        finish(source, null, null, true);
      }
    }
    try {
      const ids = [...group.keys()].sort();
      const response = await fetch(`${endpoint}?ids=${ids.join(",")}`, opts);
      if (!response.ok) {
        for (const source of outstanding)
          finish(source, null, null, response.status >= 500);
        return;
      }
      let partial = "";
      for await (const chunk of response.body.pipeThrough(
        new TextDecoderStream(),
      )) {
        if (lifecycle.signal.aborted) return;
        const lines = (partial + chunk).split("\n");
        partial = lines.pop();
        for (const line of lines) {
          const [id, type, data] = JSON.parse(line);
          const source = group.get(id);
          if (!source) continue;
          if (type === "single") singles.push(single(source, id));
          else if (data && type.startsWith("image/"))
            finish(source, fromBase64(data, type), data);
          else {
            if (type === "missing") {
              if (missing.size >= 256)
                missing.delete(missing.keys().next().value);
              missing.set(source, Date.now() + 60_000);
            }
            finish(source, null, null, type === "retry");
          }
        }
      }
    } catch {
    } finally {
      await Promise.all(singles);
      for (const source of outstanding) finish(source, null, null, true);
    }
  }

  function fail(source, transient) {
    for (const image of loading.get(source) || [])
      if (image.isConnected) {
        if (transient) {
          image.dataset.mediaRetry = source;
          retryVisibility.observe(image);
        } else image.dispatchEvent(new Event("error"));
      }
  }

  function retry(image) {
    retryVisibility.unobserve(image);
    image.dataset.mediaSrc = image.dataset.mediaRetry;
    delete image.dataset.mediaRetry;
    visibility.observe(image);
  }
  const retryVisibility = new IntersectionObserver((entries) => {
    for (const { target, isIntersecting } of entries)
      if (!isIntersecting && target.dataset.mediaRetry) retry(target);
  });
  window.addEventListener("online", () =>
    document.querySelectorAll("img[data-media-retry]").forEach(retry),
  );

  window.addEventListener("pagehide", () => {
    if (lifecycle.signal.aborted) return;
    lifecycle.abort();
    try {
      const saved = [];
      let size = 0;
      for (const [source, { blob, until, data }] of [...cache].reverse()) {
        const account = accountFor(source);
        if (
          !account ||
          !data ||
          until <= Date.now() ||
          size + data.length > 1_000_000
        )
          continue;
        saved.push([source, account, until, blob.type, data]);
        size += data.length;
      }
      sessionStorage.setItem(savedKey, JSON.stringify(saved.reverse()));
    } catch {}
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
      if (missing.get(source) > Date.now()) {
        visibility.unobserve(target);
        delete target.dataset.mediaSrc;
        target.dispatchEvent(new Event("error"));
        continue;
      }
      const active = loading.get(source);
      if ((entry && entry.until > Date.now()) || active) {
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
    start();
  });

  function track(node, added) {
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    function update(image) {
      if (image.dataset.mediaRetry) {
        if (added) retry(image);
        else retryVisibility.unobserve(image);
        return;
      }
      if (added) visibility.observe(image);
      else {
        visibility.unobserve(image);
        pending.delete(image);
      }
    }
    const tracked = `${selector}, img[data-media-retry]`;
    if (node.matches(tracked)) update(node);
    node.querySelectorAll(tracked).forEach(update);
  }

  new MutationObserver((records) => {
    for (const record of records) {
      record.removedNodes.forEach((node) => track(node, false));
      record.addedNodes.forEach((node) => track(node, true));
    }
  }).observe(document.body, { childList: true, subtree: true });
  track(document.body, true);
  document.addEventListener("visibilitychange", start);
})();
