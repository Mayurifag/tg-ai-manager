const combinedFeed = document.getElementById("combined-feed");
const combinedStatus = document.getElementById("combined-feed-status");

if (combinedFeed && combinedStatus) {
  const REQUEST_TIMEOUT = 12_000;
  let loadingMore = false;
  let refreshing = false;
  let loadedBeyondFirst = false;
  let pageActive = true;
  let lastFragment;

  function getFeedEnd() {
    return combinedFeed.querySelector("#combined-feed-end");
  }

  function getChatList() {
    return combinedFeed.querySelector(".chat-list");
  }

  function cardKey(card) {
    return `${card.dataset.accountId}:${card.dataset.chatId}`;
  }

  function redirectToRemainingAccount(response) {
    if (response.status !== 204) return false;
    const destination = response.headers.get("X-Account-Redirect");
    if (destination) location.replace(destination);
    return true;
  }

  async function loadMoreChats() {
    const end = getFeedEnd();
    if (
      loadingMore ||
      refreshing ||
      !pageActive ||
      document.hidden ||
      !end ||
      end.hidden ||
      end.getBoundingClientRect().top > window.innerHeight + 300
    )
      return;

    const nextPage = Number(end.dataset.nextPage);
    if (!Number.isSafeInteger(nextPage) || nextPage < 2) {
      end.hidden = true;
      return;
    }

    loadingMore = true;
    combinedStatus.textContent = "Loading chats…";
    let continueLoading = false;
    try {
      const params = new URLSearchParams({
        page: String(nextPage),
        fragment: "1",
      });
      const response = await fetch(`/accounts/all?${params}`, {
        redirect: "error",
        signal: AbortSignal.timeout(REQUEST_TIMEOUT),
      });
      if (redirectToRemainingAccount(response)) return;
      if (!response.ok) throw new Error(`HTTP ${response.status}`);

      const fragment = document.createElement("div");
      fragment.innerHTML = await response.text();
      const incomingList = fragment.querySelector(".chat-list");
      const incomingEnd = fragment.querySelector("#combined-feed-end");
      const chatList = getChatList();
      if (!incomingList || !incomingEnd || !chatList)
        throw new Error("Invalid chat page");

      window.parseAppleEmojis(incomingList);
      const existing = new Set(
        Array.from(chatList.children, (card) => cardKey(card)),
      );
      for (const card of Array.from(incomingList.children)) {
        const key = cardKey(card);
        if (existing.has(key)) continue;
        existing.add(key);
        chatList.appendChild(card);
      }

      end.dataset.nextPage = incomingEnd.dataset.nextPage;
      end.hidden = incomingEnd.hidden;
      loadedBeyondFirst = true;
      combinedStatus.textContent = "";
      continueLoading = !end.hidden;
    } catch (error) {
      console.error("Could not load more chats:", error);
      combinedStatus.textContent =
        "Could not load more chats. Scroll to retry.";
    } finally {
      loadingMore = false;
      if (continueLoading) void loadMoreChats();
    }
  }

  async function refreshCombinedFeed() {
    if (
      refreshing ||
      loadingMore ||
      loadedBeyondFirst ||
      document.hidden ||
      combinedFeed.contains(document.activeElement)
    )
      return;
    refreshing = true;
    try {
      const response = await fetch("/accounts/all?fragment=1", {
        redirect: "error",
        signal: AbortSignal.timeout(REQUEST_TIMEOUT),
      });
      if (redirectToRemainingAccount(response)) return;
      if (!response.ok) return;
      const html = await response.text();
      if (
        html !== lastFragment &&
        !combinedFeed.contains(document.activeElement)
      ) {
        combinedFeed.innerHTML = html;
        lastFragment = html;
        window.parseAppleEmojis(combinedFeed);
        combinedStatus.textContent = "";
      }
    } catch {
      return;
    } finally {
      refreshing = false;
      void loadMoreChats();
    }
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

  void loadMoreChats();
  if (combinedFeed.hasAttribute("data-live"))
    setInterval(refreshCombinedFeed, 30_000);
}
