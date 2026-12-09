const combinedFeed = document.getElementById("combined-feed");
const combinedStatus = document.getElementById("combined-feed-status");

if (combinedFeed && combinedStatus) {
  const REQUEST_TIMEOUT = 12_000;
  let loadingMore = false;
  let refreshing = false;
  let loadedPage = 1;
  let pageActive = true;
  const retry = document.getElementById("combined-feed-retry");
  let retryPage = false;
  retry.onclick = () =>
    retryPage ? loadMoreChats(true) : refreshCombinedFeed();

  function getFeedEnd() {
    return combinedFeed.querySelector("#combined-feed-end");
  }

  function getChatList() {
    return combinedFeed.querySelector(".chat-list");
  }

  function cardKey(card) {
    return `${card.dataset.accountId}:${card.dataset.chatId}`;
  }

  const markup = new WeakMap();
  function remember(card) {
    markup.set(card, card.outerHTML);
  }
  Array.from(getChatList().children).forEach(remember);

  function updateFragment(fragment) {
    const incoming = fragment.querySelector(".chat-list");
    const list = getChatList();
    const existing = new Map(
      Array.from(list.children, (card) => [cardKey(card), card]),
    );
    let cursor = list.firstElementChild;
    for (const card of Array.from(incoming.children)) {
      const key = cardKey(card);
      const old = existing.get(key);
      let next = old;
      if (!old || markup.get(old) !== card.outerHTML) {
        remember(card);
        window.parseAppleEmojis(card);
        next = card;
      }
      if (next !== cursor) list.insertBefore(next, cursor);
      if (old && old !== next) old.remove();
      cursor = next.nextElementSibling;
      existing.delete(key);
    }
    for (const obsolete of existing.values()) obsolete.remove();
    for (const node of Array.from(combinedFeed.children))
      if (node !== list) node.remove();
    while (fragment.firstElementChild !== incoming)
      list.before(fragment.firstElementChild);
    while (incoming.nextElementSibling)
      combinedFeed.append(incoming.nextElementSibling);
  }

  function parseFragment(html) {
    const template = document.createElement("template");
    template.innerHTML = html;
    const list = template.content.querySelector(".chat-list");
    if (!list) throw new Error("Invalid chat page");
    if (list.dataset.imageAccounts !== getChatList().dataset.imageAccounts) {
      pageActive = false;
      location.reload();
      return null;
    }
    return template.content;
  }

  function redirectToRemainingAccount(response) {
    if (response.status !== 204) return false;
    const destination = response.headers.get("X-Account-Redirect");
    if (destination) location.replace(destination);
    return true;
  }

  async function loadMoreChats(force = false) {
    const end = getFeedEnd();
    if (
      loadingMore ||
      refreshing ||
      !pageActive ||
      document.hidden ||
      !end ||
      end.hidden ||
      (force !== true &&
        end.getBoundingClientRect().top > window.innerHeight + 300)
    )
      return;

    const nextPage = Number(end.dataset.nextPage);
    const snapshot = end.dataset.snapshot;
    if (!Number.isSafeInteger(nextPage) || nextPage < 2 || !snapshot) {
      end.hidden = true;
      return;
    }

    loadingMore = true;
    combinedStatus.textContent = "Loading chats…";
    let continueLoading = false;
    let refresh = false;
    try {
      const params = new URLSearchParams({
        page: String(nextPage),
        fragment: "1",
        snapshot,
      });
      const response = await fetch(`/accounts/all?${params}`, {
        redirect: "error",
        signal: AbortSignal.timeout(REQUEST_TIMEOUT),
      });
      if (redirectToRemainingAccount(response)) return;
      if (response.status === 409 || response.status === 410) {
        combinedStatus.textContent =
          "The chat list changed. Refresh to load more chats.";
        retryPage = false;
        retry.hidden = false;
        refresh = true;
        return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);

      const fragment = parseFragment(await response.text());
      if (!fragment) return;
      const incomingList = fragment.querySelector(".chat-list");
      const incomingEnd = fragment.querySelector("#combined-feed-end");
      const chatList = getChatList();
      if (
        !incomingList ||
        incomingEnd?.dataset.snapshot !== snapshot ||
        !chatList
      )
        throw new Error("Invalid chat page");

      for (const card of Array.from(incomingList.children)) {
        remember(card);
        window.parseAppleEmojis(card);
        chatList.appendChild(card);
      }

      end.dataset.nextPage = incomingEnd.dataset.nextPage;
      end.hidden = incomingEnd.hidden;
      loadedPage = nextPage;
      retry.hidden = true;
      combinedStatus.textContent = "";
      continueLoading = !end.hidden;
    } catch (error) {
      console.error("Could not load more chats:", error);
      combinedStatus.textContent = "Could not load more chats.";
      retryPage = true;
      retry.hidden = false;
    } finally {
      loadingMore = false;
      if (refresh) void refreshCombinedFeed();
      else if (continueLoading) void loadMoreChats();
    }
  }

  async function refreshCombinedFeed() {
    if (
      refreshing ||
      loadingMore ||
      !pageActive ||
      document.hidden ||
      combinedFeed.contains(document.activeElement)
    )
      return;
    refreshing = true;
    try {
      const response = await fetch(
        `/accounts/all?fragment=1&page=${loadedPage}&through=1`,
        {
          redirect: "error",
          signal: AbortSignal.timeout(REQUEST_TIMEOUT),
        },
      );
      if (redirectToRemainingAccount(response)) return;
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const html = await response.text();
      if (!combinedFeed.contains(document.activeElement)) {
        const fragment = parseFragment(html);
        if (!fragment) return;
        const cards = getChatList()?.children || [];
        const anchor = Array.from(cards).find(
          (card) => card.getBoundingClientRect().bottom > 0,
        );
        const top = anchor?.getBoundingClientRect().top;
        updateFragment(fragment);
        if (anchor && window.scrollY > 0) {
          const replacement = Array.from(getChatList().children).find(
            (card) => cardKey(card) === cardKey(anchor),
          );
          if (replacement)
            window.scrollBy(0, replacement.getBoundingClientRect().top - top);
        }
        combinedStatus.textContent = "";
      }
      if (!retryPage || retry.hidden) {
        combinedStatus.textContent = "";
        retry.hidden = true;
      }
    } catch {
      combinedStatus.textContent =
        "Could not refresh. Showing the last update.";
      retryPage = false;
      retry.hidden = false;
      return;
    } finally {
      refreshing = false;
    }
    void loadMoreChats();
  }

  window.addEventListener("scroll", loadMoreChats, { passive: true });
  window.addEventListener("resize", loadMoreChats);
  window.addEventListener("pagehide", () => {
    pageActive = false;
  });
  window.addEventListener("pageshow", () => {
    pageActive = true;
    void loadMoreChats();
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) void loadMoreChats();
  });

  if (combinedFeed.hasAttribute("data-stale")) void refreshCombinedFeed();
  else void loadMoreChats();
  setInterval(refreshCombinedFeed, 30_000);
}
