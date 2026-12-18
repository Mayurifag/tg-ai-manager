import { artwork, json, poll } from "./stickers-api.js";
import { openTimeline } from "./sticker-timeline.js";

const dialog = document.getElementById("video-sticker-dialog");
const form = dialog.querySelector("form");
const fields = form.querySelector("fieldset");
const close = form.querySelector(".video-sticker-close");
const save = form.querySelector("[type=submit]");
const newPack = document.getElementById("video-sticker-new-pack");
const packStatus = document.getElementById("video-sticker-packs");
const status = document.getElementById("video-sticker-status");
const intro = document.getElementById("video-sticker-intro");
const openPack = document.getElementById("video-sticker-open");
const { destination, title, slug, emoji } = form.elements;
const target = document.getElementById("video-sticker-target");
const sticker = form.elements.sticker;
const currentSticker = document.getElementById("video-sticker-original");
const targetStatus = document.getElementById("video-sticker-target-status");
let returnFocus;
let source;
let timeline;
let loadingPacks;
let pending;
let editing;
let targetRequest;
let originalUrl;
let savedTarget;

function clearTarget() {
  targetRequest?.abort();
  targetStatus.textContent = "";
  if (!originalUrl) return;
  currentSticker.hidden = true;
  currentSticker.pause();
  currentSticker.removeAttribute("src");
  currentSticker.load();
  URL.revokeObjectURL(originalUrl);
  originalUrl = null;
}

async function loadTarget() {
  clearTarget();
  sticker.length = 1;
  if (!editing || !destination.value) return;
  const { signal } = (targetRequest = new AbortController());
  targetStatus.textContent = "Loading video stickers…";
  try {
    const items = await json(`items/${destination.value}`, undefined, signal);
    if (signal.aborted) return;
    items.forEach((item, index) => {
      if (item.format === "webm")
        sticker.add(
          new Option(
            `${index + 1} · ${item.emoji || "Video sticker"}`,
            item.id,
          ),
        );
    });
    targetStatus.textContent =
      sticker.length === 1 ? "This pack has no video stickers." : "";
    if (savedTarget?.pack_id === destination.value) {
      if (
        Array.from(sticker.options).some(
          (option) => option.value === savedTarget.sticker_id,
        )
      ) {
        sticker.value = savedTarget.sticker_id;
        if (savedTarget.start != null && savedTarget.duration != null)
          timeline?.restoreTrim(savedTarget.start, savedTarget.duration);
        await previewTarget();
      } else {
        targetStatus.textContent =
          "The saved sticker is no longer in this pack. Choose a replacement target.";
      }
    }
  } catch (error) {
    if (!signal.aborted) targetStatus.textContent = error.message;
  }
}

async function previewTarget() {
  clearTarget();
  if (!sticker.value) return;
  const { signal } = (targetRequest = new AbortController());
  targetStatus.textContent = "Loading current sticker…";
  try {
    const blob = await artwork(
      `${destination.value}/${sticker.value}`,
      "full",
      signal,
    );
    if (signal.aborted) return;
    currentSticker.src = originalUrl = URL.createObjectURL(blob);
    currentSticker.hidden = false;
    targetStatus.textContent = "";
    await currentSticker.play();
  } catch (error) {
    if (!signal.aborted) targetStatus.textContent = error.message;
  }
}
sticker.addEventListener("change", previewTarget);

function videoPath() {
  return `message/${window.TG_CHAT.chatId}/${source.msgId}/video`;
}

function showStatus(message) {
  status.hidden = !message;
  status.textContent = message;
}

function updateDestination() {
  newPack.hidden = newPack.disabled = editing || Boolean(destination.value);
  void loadTarget();
}

async function loadPacks(signal) {
  try {
    const query = editing
      ? `?${new URLSearchParams({ message_id: source.msgId, document_id: source.documentId })}`
      : "";
    const { packs, preferred, target } = await json(
      `dialog/${window.TG_CHAT.chatId}/destinations${query}`,
      undefined,
      signal,
    );
    if (signal.aborted) return;
    for (const pack of packs.filter((item) => item.owned)) {
      destination.add(new Option(pack.name, pack.id));
    }
    savedTarget = target;
    const choices = Array.from(destination.options, (option) => option.value);
    const packId =
      target && choices.includes(target.pack_id) ? target.pack_id : preferred;
    if (!title.value && !slug.value && packId && choices.includes(packId)) {
      destination.value = packId;
      updateDestination();
    }
    packStatus.hidden = !editing || destination.length > 1;
    if (!packStatus.hidden)
      packStatus.textContent = "You have no editable sticker packs.";
  } catch {
    if (!signal.aborted) {
      packStatus.textContent = editing
        ? "Could not load your packs. Reopen the editor to retry."
        : "Could not load your packs. You can still create a new pack.";
    }
  }
}

const messages = document.getElementById("messages-container");
messages.addEventListener("click", (event) => {
  const trigger = event.target.closest(".video-sticker-trigger");
  if (!trigger || dialog.open) return;
  const next = trigger.dataset;
  const sameOperation =
    pending &&
    pending.msgId === next.msgId &&
    pending.documentId === next.documentId &&
    pending.editing === (next.edit === "true");
  if (pending && !pending.finished && !sameOperation) {
    showToast(
      "A sticker change is still running. Reopen that video to check it.",
    );
    return;
  }
  const menu = trigger.closest(".attachment-actions");
  form
    .querySelector("#video-sticker-player")
    .toggleAttribute("data-round", menu.hasAttribute("data-round"));
  returnFocus = trigger;
  source = next;
  editing = source.edit === "true";
  const video = menu.previousElementSibling?.querySelector("video");
  video?.pause();
  if (!sameOperation) {
    pending = null;
    savedTarget = null;
    form.reset();
    destination.length = 1;
    destination.options[0].text = editing
      ? "Choose a pack"
      : "New sticker pack";
    destination.required = editing;
    target.disabled = target.hidden = !editing;
    emoji.disabled = emoji.closest("label").hidden = editing;
    save.textContent = editing ? "Replace sticker" : "Save sticker";
    document.getElementById("video-sticker-title").textContent = editing
      ? "Edit video sticker"
      : "Make video sticker";
    updateDestination();
    fields.disabled = save.disabled = false;
    intro.hidden = fields.hidden = save.hidden = false;
    openPack.hidden = true;
    showStatus("");
    packStatus.textContent = "Loading your packs…";
    packStatus.hidden = false;
    loadingPacks = new AbortController();
    void loadPacks(loadingPacks.signal);
  }
  dialog.showModal();
  if (fields.hidden) return;
  if (editing && sticker.value) void previewTarget();
  timeline = openTimeline(
    form,
    videoPath(),
    source,
    pending?.clip.start ?? (video && !video.ended ? video.currentTime : 0),
    pending?.clip.duration ?? 3,
  );
});

destination.addEventListener("change", updateDestination);
close.addEventListener("click", () => dialog.close());
dialog.addEventListener("close", () => {
  timeline?.close();
  timeline = null;
  clearTarget();
  loadingPacks?.abort();
  if (pending?.finished) pending = null;
  if (returnFocus?.isConnected) returnFocus.focus();
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (save.disabled) return;
  if (!timeline?.ready) {
    showStatus("Wait for the selected clip to load before saving.");
    return;
  }
  const clip = timeline.selection();
  const { msgId, documentId } = source;
  pending = { msgId, documentId, editing, clip };
  fields.disabled = save.disabled = true;
  if (dialog.open) close.focus();
  showStatus("Starting…");
  try {
    const { id } = await json(videoPath() + (editing ? "/replace" : ""), {
      ...clip,
      emoji: emoji.value,
      destination: destination.value || null,
      sticker_id: editing ? sticker.value : undefined,
      title: title.value,
      slug: slug.value,
    });
    const result = await poll(id, (state) => showStatus(state.message));
    if (result.state === "done") {
      messages.dispatchEvent(new Event("sticker-pack-saved"));
      timeline?.close();
      timeline = null;
      openPack.href = `https://t.me/addstickers/${encodeURIComponent(result.slug)}`;
      intro.hidden = fields.hidden = save.hidden = true;
      openPack.hidden = false;
      if (dialog.open) openPack.focus();
    } else if (result.state === "failed") {
      fields.disabled = save.disabled = false;
    }
  } catch (error) {
    if (error.status === 400) {
      showStatus(error.message);
      fields.disabled = save.disabled = false;
    } else {
      showStatus(`${error.message} Check the pack before trying again.`);
    }
  } finally {
    if (dialog.open) pending = null;
    else pending.finished = true;
  }
});
