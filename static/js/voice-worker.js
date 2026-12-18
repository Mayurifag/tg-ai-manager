import createEngine from "/static/voice/engine.mjs";

const modelURL =
  "https://huggingface.co/handy-computer/gigaam-v4-e2e-rnnt-gguf/resolve/442d9ac7b0e71f6db48ad8021600a51bf48509c8/gigaam-v4-e2e-rnnt-Q8_0.gguf";
const modelHash =
  "debd6179b9948beba5c60c0944285e577f732610dd50dee1233884e4b46e3e29";

async function downloadModel() {
  const bytes = new Uint8Array(255076352);
  const progress = (percent) =>
    postMessage({ status: `Downloading GigaAM · ${percent}% of 255 MB` });
  progress(0);
  const response = await fetch(modelURL, {
    credentials: "omit",
    referrerPolicy: "no-referrer",
  });
  if (!response.ok) throw new Error("Model unavailable");
  let offset = 0;
  let percent = 0;
  for await (const chunk of response.body) {
    bytes.set(chunk, offset);
    offset += chunk.length;
    const next = Math.floor((100 * offset) / bytes.length);
    if (next !== percent) progress(next);
    percent = next;
  }
  if (offset !== bytes.length) throw new Error("Incomplete model");
  return bytes;
}

async function loadModel() {
  const cache = await self.caches?.open("voice-model").catch(() => null);
  const cached = await cache?.match(modelURL);
  const bytes = cached
    ? new Uint8Array(await cached.arrayBuffer())
    : await downloadModel();
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  if (hash.toHex() !== modelHash) {
    await cache?.delete(modelURL);
    throw new Error("Invalid model");
  }
  if (!cached && cache) {
    await cache.put(modelURL, new Response(bytes)).catch(() => {});
  }
  return bytes;
}

self.onmessage = async ({ data: samples }) => {
  let error = "Could not load GigaAM. Try again.";
  try {
    const engine = await createEngine();
    engine.FS.writeFile("model.gguf", await loadModel(), { canOwn: true });
    postMessage({ status: "Recognizing speech on this device…" });
    error = "Could not recognize speech.";
    const ptr = engine._malloc(samples.byteLength);
    if (!ptr) throw new Error("Insufficient memory");
    engine.HEAPF32.set(samples, ptr / Float32Array.BYTES_PER_ELEMENT);
    if (engine._recognize(ptr, samples.length)) postMessage({ error });
  } catch {
    postMessage({ error });
  }
};
