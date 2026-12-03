(() => {
  const selector = "img[data-media-src]";
  const pending = new Set();
  let nextStart = 0;
  let timer;

  function schedule() {
    if (timer !== undefined || !pending.size || document.hidden) return;
    timer = setTimeout(start, Math.max(0, nextStart - performance.now()));
  }

  function start() {
    timer = undefined;
    if (document.hidden) return;
    let source;
    for (const image of pending) {
      if (!image.isConnected || !image.dataset.mediaSrc) {
        pending.delete(image);
        continue;
      }
      source ??= image.dataset.mediaSrc;
      if (image.dataset.mediaSrc !== source) continue;
      pending.delete(image);
      visibility.unobserve(image);
      image.loading = "eager";
      image.src = source;
      delete image.dataset.mediaSrc;
    }
    if (source) nextStart = performance.now() + 650;
    schedule();
  }

  const visibility = new IntersectionObserver((entries) => {
    for (const { target, isIntersecting } of entries) {
      if (isIntersecting && target.isConnected && target.dataset.mediaSrc)
        pending.add(target);
      else pending.delete(target);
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
