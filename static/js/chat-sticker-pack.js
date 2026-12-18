import { gridArtwork, json } from "./stickers-api.js";

const container = document.getElementById("messages-container");
const dialog = document.getElementById("sticker-pack-dialog");
const close = document.getElementById("sticker-pack-close");
const title = document.getElementById("sticker-pack-title");
const status = document.getElementById("sticker-pack-status");
const grid = document.getElementById("sticker-pack-grid");
const manage = document.getElementById("sticker-pack-manage");
let controller = null;
let returnFocus = null;
let generation = 0;

function validPack(data) {
  const pack = data?.pack;
  const items = data?.items;
  return (
    pack &&
    typeof pack.name === "string" &&
    typeof pack.slug === "string" &&
    /^[1-9]\d{0,18}$/.test(pack.id) &&
    /^[A-Za-z][A-Za-z0-9_]{0,63}$/.test(pack.slug) &&
    Array.isArray(items) &&
    items.every(
      (item) =>
        item &&
        item.source === pack.id &&
        /^[1-9]\d{0,18}$/.test(item.id) &&
        typeof item.emoji === "string",
    )
  );
}

function packLink(pack) {
  const query = new URLSearchParams({ pack: pack.id, slug: pack.slug });
  if (pack.owned) query.set("view", "owned");
  return window.TG.accountPath(`/stickers?${query}`);
}

let ownershipRequest;
container.addEventListener("sticker-pack-saved", () => {
  ownershipRequest = null;
});
async function revealEdit(event) {
  const badge = event.target.closest(".chat-pack");
  if (!badge?.dataset.packKey || badge.contains(event.relatedTarget)) return;
  try {
    ownershipRequest ??= json("packs").then((packs) => {
      const links = new Map();
      for (const pack of packs.filter((item) => item.owned)) {
        const href = packLink(pack);
        links.set(pack.id, href);
        links.set(pack.slug.toLowerCase(), href);
      }
      return links;
    });
    const href = (await ownershipRequest).get(badge.dataset.packKey);
    if (href && badge.isConnected) {
      const edit = badge.querySelector(".chat-pack-edit");
      edit.href = href;
      edit.hidden = false;
    }
  } catch {
    ownershipRequest = null;
  }
}
container.addEventListener("pointerover", revealEdit);
container.addEventListener("focusin", revealEdit);

function renderTiles(items) {
  const tiles = new Map();
  for (const item of items) {
    const tile = document.createElement("div");
    tile.className = "sticker-pack-tile";
    tile.setAttribute("role", "listitem");
    tile.setAttribute(
      "aria-label",
      item.emoji ? `${item.emoji} sticker` : "Sticker",
    );
    const placeholder = document.createElement("span");
    placeholder.setAttribute("aria-hidden", "true");
    placeholder.textContent = item.emoji || "·";
    tile.append(placeholder);
    tiles.set(`${item.source}/${item.id}`, { item, tile });
  }
  grid.replaceChildren(...Array.from(tiles.values(), ({ tile }) => tile));
  return tiles;
}

async function showArtwork(tiles, signal, currentGeneration) {
  await gridArtwork([...tiles.keys()], signal, (ref, blob) => {
    const entry = tiles.get(ref);
    if (
      !blob ||
      !entry ||
      signal.aborted ||
      generation !== currentGeneration ||
      !dialog.open
    )
      return;
    const url = URL.createObjectURL(blob);
    const image = document.createElement("img");
    image.alt = entry.item.emoji || "Sticker";
    image.decoding = "async";
    image.src = url;
    image
      .decode()
      .then(() => {
        if (!signal.aborted && generation === currentGeneration && dialog.open)
          entry.tile.replaceChildren(image);
      })
      .catch(() => {})
      .finally(() => URL.revokeObjectURL(url));
  });
}

async function openPack(trigger) {
  controller?.abort();
  controller = new AbortController();
  const { signal } = controller;
  const currentGeneration = ++generation;
  returnFocus = trigger;
  title.textContent = "Sticker pack";
  status.textContent = "Loading sticker pack…";
  grid.replaceChildren();
  grid.hidden = true;
  manage.hidden = true;
  if (!dialog.open) dialog.showModal();
  dialog.classList.add("show");
  close.focus();

  try {
    const data = await json(
      `message/${window.TG_CHAT.chatId}/${trigger.dataset.msgId}`,
      undefined,
      signal,
    );
    if (signal.aborted || generation !== currentGeneration) return;
    if (!validPack(data))
      throw new Error("Telegram returned an invalid sticker pack.");
    title.textContent = data.pack.name || "Sticker pack";
    status.textContent = `${data.items.length} ${data.items.length === 1 ? "sticker" : "stickers"}`;
    manage.href = packLink(data.pack);
    manage.textContent = data.pack.owned ? "Edit pack" : "Manage sticker pack";
    manage.hidden = false;
    const tiles = renderTiles(data.items);
    grid.hidden = false;
    await showArtwork(tiles, signal, currentGeneration);
  } catch (error) {
    if (!signal.aborted && generation === currentGeneration) {
      status.textContent =
        error?.message || "Could not load this sticker pack.";
    }
  }
}

container.addEventListener("click", (event) => {
  const trigger = event.target.closest(".sticker-pack-trigger");
  if (trigger) void openPack(trigger);
});

close.addEventListener("click", () => dialog.close());
dialog.addEventListener("click", (event) => {
  if (event.target === dialog) dialog.close();
});
dialog.addEventListener("close", () => {
  generation++;
  controller?.abort();
  controller = null;
  dialog.classList.remove("show");
  grid.replaceChildren();
  if (returnFocus?.isConnected) returnFocus.focus();
  returnFocus = null;
});
