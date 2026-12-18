function cutoutMask(image, queue) {
  const { data, width, height } = image;
  const size = width * height;
  let end = 0;
  function visit(i) {
    const p = i * 4;
    if (data[p] >= 245 && data[p + 1] >= 245 && data[p + 2] >= 245) {
      data[p] = 0;
      data[p + 3] = 0;
      queue[end++] = i;
    }
  }
  for (let x = 0; x < width; x++) {
    visit(x);
    visit(size - width + x);
  }
  for (let y = 1; y < height - 1; y++) {
    visit(y * width);
    visit((y + 1) * width - 1);
  }
  if (!end) return false;
  for (let head = 0; head < end; head++) {
    const i = queue[head],
      x = i % width;
    if (x) visit(i - 1);
    if (x + 1 < width) visit(i + 1);
    if (i >= width) visit(i - width);
    if (i + width < size) visit(i + width);
  }
  return true;
}

export function previewCutout(video, signal) {
  if (video.hasAttribute("data-round")) return;
  const canvas = document.createElement("canvas");
  canvas.className = "video-cutout";
  canvas.setAttribute("aria-hidden", "true");
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  let queue, frame;

  function reset() {
    canvas.remove();
    video.removeAttribute("data-cutout");
  }
  function render() {
    if (
      document.hidden ||
      video.readyState < 2 ||
      video.src.startsWith("blob:") ||
      !video.offsetWidth
    ) {
      reset();
      return;
    }
    const width = video.videoWidth,
      height = video.videoHeight;
    if (!width || !height) {
      reset();
      return;
    }
    const scale = Math.min(1, 512 / Math.max(width, height));
    const w = Math.max(1, Math.round(width * scale)),
      h = Math.max(1, Math.round(height * scale));
    if (!queue || w !== canvas.width || h !== canvas.height) {
      canvas.width = w;
      canvas.height = h;
      queue = new Uint32Array(w * h);
    }
    ctx.globalCompositeOperation = "copy";
    ctx.drawImage(video, 0, 0, w, h);
    const image = ctx.getImageData(0, 0, w, h);
    if (!cutoutMask(image, queue)) {
      reset();
      return;
    }
    ctx.putImageData(image, 0, 0);
    if (!canvas.isConnected) {
      video.before(canvas);
      video.setAttribute("data-cutout", "");
    }
    Object.assign(canvas.style, {
      left: `${video.offsetLeft}px`,
      top: `${video.offsetTop}px`,
      width: `${video.offsetWidth}px`,
      height: `${video.offsetHeight}px`,
    });
  }
  function tick() {
    if (signal.aborted) return;
    render();
    if (
      !document.hidden &&
      !video.paused &&
      !video.ended &&
      !video.src.startsWith("blob:")
    )
      frame = video.requestVideoFrameCallback(tick);
  }
  function update() {
    video.cancelVideoFrameCallback(frame);
    tick();
  }
  const resize = new ResizeObserver(update);
  resize.observe(video);
  for (const name of [
    "loadeddata",
    "emptied",
    "playing",
    "seeked",
    "pause",
    "ended",
  ])
    video.addEventListener(name, update, { signal });
  document.addEventListener("visibilitychange", update, { signal });
  signal.addEventListener(
    "abort",
    () => {
      resize.disconnect();
      video.cancelVideoFrameCallback(frame);
      reset();
    },
    { once: true },
  );
}
