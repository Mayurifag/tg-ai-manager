const combinedFeed = document.querySelector("#combined-feed[data-live]");
if (combinedFeed) {
  let updating = false;
  let lastFragment;
  async function refreshCombinedFeed() {
    if (
      updating ||
      document.hidden ||
      combinedFeed.contains(document.activeElement)
    )
      return;
    updating = true;
    try {
      const response = await fetch("/accounts/all?fragment=1", {
        redirect: "error",
        signal: AbortSignal.timeout(12_000),
      });
      if (response.status === 204) {
        const destination = response.headers.get("X-Account-Redirect");
        if (destination) location.replace(destination);
        return;
      }
      if (!response.ok) return;
      const html = await response.text();
      if (
        html !== lastFragment &&
        !combinedFeed.contains(document.activeElement)
      ) {
        combinedFeed.innerHTML = html;
        lastFragment = html;
        window.parseAppleEmojis(combinedFeed);
      }
    } catch {
      return;
    } finally {
      updating = false;
    }
  }
  setInterval(refreshCombinedFeed, 30_000);
}
