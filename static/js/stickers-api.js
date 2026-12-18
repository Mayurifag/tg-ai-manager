class RequestError extends Error {
  constructor(status, message, retryAfter) {
    super(message || `Request failed (${status}).`);
    this.status = status;
    this.retryAfter = Number(retryAfter) || 0;
  }
}

async function request(path, body, signal) {
  const headers = { "X-Account-Token": window.TG_CONFIG.account };
  const options = { headers, signal };
  if (body !== undefined) {
    Object.assign(headers, {
      "Content-Type": "application/json",
      ...window.TG.mutationHeaders,
    });
    Object.assign(options, { method: "POST", body: JSON.stringify(body) });
  }
  const response = await window.TG.fetch(`/api/stickers/${path}`, options);
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new RequestError(
      response.status,
      error?.error,
      response.headers.get("Retry-After"),
    );
  }
  return response;
}

export async function json(path, body, signal) {
  return (await request(path, body, signal)).json();
}

function pause(ms, signal) {
  return new Promise((resolve, reject) => {
    signal?.throwIfAborted();
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", abort);
      resolve();
    }, ms);
    function abort() {
      clearTimeout(timer);
      reject(signal.reason);
    }
    signal?.addEventListener("abort", abort, { once: true });
  });
}

async function retryArtwork(read, signal) {
  for (let attempt = 0; ; attempt++) {
    if (!navigator.onLine) {
      await new Promise((resolve, reject) => {
        signal?.throwIfAborted();
        function online() {
          signal?.removeEventListener("abort", abort);
          resolve();
        }
        function abort() {
          window.removeEventListener("online", online);
          reject(signal.reason);
        }
        window.addEventListener("online", online, { once: true });
        signal?.addEventListener("abort", abort, { once: true });
      });
    }
    try {
      return await read();
    } catch (error) {
      signal?.throwIfAborted();
      if (
        attempt === 2 ||
        !(
          error instanceof TypeError ||
          error.name === "TimeoutError" ||
          error.status === 408 ||
          error.status === 429 ||
          error.status >= 500
        )
      )
        throw error;
      await pause(
        Math.max(1500 * 2 ** attempt, (error.retryAfter || 0) * 1000),
        signal,
      );
    }
  }
}

export async function artwork(ref, mode, signal) {
  return retryArtwork(async () => {
    const deadline = AbortSignal.timeout(45_000);
    const response = await request(
      `art/${ref}/${mode}`,
      undefined,
      signal ? AbortSignal.any([signal, deadline]) : deadline,
    );
    return response.blob();
  }, signal);
}

export async function videoPreview(path, clip, signal) {
  const response = await request(`${path}/preview`, clip, signal);
  return {
    blob: await response.blob(),
    seconds: Number(response.headers.get("X-Source-Duration")),
  };
}

export async function gridArtwork(refs, signal, onImage) {
  const pending = new Set(refs);
  if (!pending.size) return;
  await retryArtwork(async () => {
    let wait = 0;
    try {
      await readGrid([...pending], signal, (ref, data, retryAfter) => {
        if (!pending.has(ref)) return;
        if (retryAfter != null) {
          wait = Math.max(wait, retryAfter);
        } else {
          pending.delete(ref);
          onImage(ref, data);
        }
      });
    } catch (error) {
      if (wait && (error instanceof TypeError || error.name === "TimeoutError"))
        throw new RequestError(
          503,
          "Sticker preview download interrupted.",
          wait,
        );
      throw error;
    }
    if (pending.size)
      throw new RequestError(
        503,
        "Some sticker previews could not load.",
        wait,
      );
  }, signal);
}

async function readGrid(refs, signal, onImage) {
  const idle = new AbortController();
  let timer;
  const renew = () => {
    clearTimeout(timer);
    timer = setTimeout(
      () =>
        idle.abort(
          new DOMException("Sticker previews timed out", "TimeoutError"),
        ),
      45_000,
    );
  };
  renew();
  try {
    const response = await request(
      "art/grid",
      refs.map((ref) => ref.split("/")),
      signal ? AbortSignal.any([signal, idle.signal]) : idle.signal,
    );
    const reader = response.body
      .pipeThrough(new TextDecoderStream())
      .getReader();
    let partial = "";
    try {
      for (;;) {
        const { value, done } = await reader.read();
        if (done) return;
        renew();
        const lines = (partial + value).split("\n");
        partial = lines.pop();
        for (const line of lines) {
          const [ref, data, retryAfter] = JSON.parse(line);
          const bytes = data && Uint8Array.fromBase64(data);
          onImage(
            ref,
            bytes && new Blob([bytes], { type: "image/webp" }),
            retryAfter,
          );
        }
      }
    } finally {
      await reader.cancel().catch(() => {});
      reader.releaseLock();
    }
  } finally {
    clearTimeout(timer);
  }
}

export async function poll(id, onUpdate) {
  let last;
  let backoff = 500;
  let idleDelay = 350;
  for (;;) {
    let state;
    try {
      const deadline = AbortSignal.timeout(15_000);
      state = await json(`operations/${id}`, undefined, deadline);
    } catch (e) {
      if (!(
        e instanceof TypeError ||
        e.name === "TimeoutError" ||
        e.status === 408 ||
        e.status === 429 ||
        e.status >= 500
      ))
        throw e;
      if (last !== null) {
        onUpdate({
          state: "reconnecting",
          message: "Waiting to check this operation. It may still be running.",
        });
        last = null;
      }
      await pause(Math.max(backoff, (e.retryAfter || 0) * 1000));
      backoff = Math.min(backoff * 2, 30_000);
      continue;
    }
    backoff = 500;
    const snapshot = JSON.stringify(state);
    if (snapshot !== last) {
      onUpdate(state);
      idleDelay = 350;
    } else idleDelay = Math.min(idleDelay * 2, 2000);
    last = snapshot;
    if (state.state !== "running") return state;
    await pause(idleDelay);
  }
}
