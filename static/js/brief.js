(() => {
  const panel = document.getElementById("private-brief");
  const toggle = document.getElementById("brief-toggle");
  const close = document.getElementById("brief-close");
  const heading = document.getElementById("brief-heading");
  const form = document.getElementById("brief-profile-form");
  const profileStatus = document.getElementById("brief-profile-status");
  const profileDifferences = document.getElementById(
    "brief-profile-differences",
  );
  const replyStatus = document.getElementById("brief-reply-status");
  const suggest = document.getElementById("brief-suggest");
  const intent = document.getElementById("brief-intent");
  const drafts = document.getElementById("brief-drafts");
  const transcript = document.getElementById("messages-container");
  const narrow = matchMedia("(max-width: 1050px)");
  const endpoint = `/api/chat/${window.TG_CHAT.chatId}/brief`;
  const revisionHeader = "X-Brief-Deletion-Revision";
  const deletionChannel = new BroadcastChannel(
    `brief-deletions:${window.TG_CONFIG.prefix}:${window.TG_CHAT.chatId}`,
  );
  const scan = document.getElementById("brief-scan");
  const pause = document.getElementById("brief-pause");
  const scanStatus = document.getElementById("brief-scan-status");
  const reconnectStatus = "Live updates disconnected. Waiting to reconnect.";
  const lastSuccess = document.getElementById("brief-last-success");
  const factArea = document.getElementById("brief-facts");
  const factStatus = document.getElementById("brief-fact-status");
  const clear = document.getElementById("brief-clear");
  const archive = document.getElementById("brief-archive");
  const archiveItems = document.getElementById("brief-archive-items");
  const archiveStatus = document.getElementById("brief-archive-status");
  const archiveMore = document.getElementById("brief-archive-more");
  const sourceDialog = document.getElementById("brief-source");
  const sourceStatus = document.getElementById("brief-source-status");
  const sourceSaved = document.getElementById("brief-source-saved");
  const sourceCurrent = document.getElementById("brief-source-current");
  const sourceJump = document.getElementById("brief-source-jump");
  const sourceQuote = document.getElementById("brief-source-quote");
  const sourceDate = document.getElementById("brief-source-date");
  const sourceMeta = document.getElementById("brief-source-meta");
  const sourceText = document.getElementById("brief-source-text");
  let profileRequested = false;
  let memoryLoaded = false;
  let memoryRequest = 0;
  let pollTimer;
  let scanAction = false;
  let memoryRunning = false;
  let settledScanCursor;
  let eventStreamState = "connecting";
  let cooldownNeedsCheck = true;
  let memoryRetryUntil = 0;
  let memoryReadRetryUntil = 0;
  let scanRetryUntil = 0;
  let lastFacts;
  let lastDifferences;
  let archiveCursor;
  let archiveRequest = 0;
  let sourceRequest = 0;
  let sourceFactId;

  function textNode(tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  }

  function button(text, action) {
    const node = textNode("button", text);
    node.type = "button";
    node.className = "brief-button";
    node.addEventListener("click", action);
    return node;
  }

  function dateLabel(iso) {
    return new Date(iso).toLocaleString([], {
      dateStyle: "medium",
      timeStyle: "short",
    });
  }

  function briefRequest(path, body) {
    return requestOk(endpoint + path, {
      method: body === undefined ? "GET" : "POST",
      headers: {
        "X-Account-Token": window.TG.mutationHeaders["X-Account-Token"],
        "Content-Type": "application/json",
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  }

  async function api(path = "", body) {
    const response = await briefRequest(path, body);
    return await response.json();
  }

  function briefHead(path) {
    return window.TG.fetch(endpoint + path, {
      method: "HEAD",
      cache: "no-store",
      redirect: "error",
      headers: {
        "X-Account-Token": window.TG.mutationHeaders["X-Account-Token"],
      },
    });
  }

  async function readSnapshot(path, isCurrent, discard, retryPath = path) {
    for (const url of [path, retryPath]) {
      const response = await briefRequest(url);
      const receivedAt = performance.now();
      const data = await response.json();
      if (!isCurrent()) return;
      if (!data.facts.length && !data.profile_differences?.length)
        return { data, receivedAt };
      const verification = await briefHead("/memory");
      if (!isCurrent()) return;
      const revision = verification.headers.get(revisionHeader);
      if (verification.status !== 204 || revision === null)
        throw new Error("Could not verify saved facts. Try again.");
      if (revision === response.headers.get(revisionHeader))
        return { data, receivedAt };
      discard();
    }
    throw new Error("Saved facts changed during loading. Try again.");
  }

  function openPanel() {
    if (narrow.matches && !panel.open) {
      panel.showModal();
      toggle.setAttribute("aria-expanded", "true");
    }
    heading.focus();
    if (!memoryLoaded) void refreshMemory();
  }

  toggle.addEventListener("click", openPanel);
  close.addEventListener("click", () => panel.close());
  panel.addEventListener("close", () => {
    toggle.setAttribute("aria-expanded", "false");
    if (
      narrow.matches &&
      (document.activeElement === document.body ||
        panel.contains(document.activeElement))
    )
      toggle.focus();
  });

  function renderProfile(data) {
    for (const input of form.querySelectorAll("input")) {
      input.value = data.profile[input.name] ?? "";
    }
    document.getElementById("brief-age-entered").textContent = data.age_entered
      ? `Age entered ${data.age_entered}.`
      : "";
  }

  function renderProfileDifferences(differences) {
    const serialized = JSON.stringify(differences);
    if (serialized === lastDifferences) return;
    lastDifferences = serialized;
    const items = differences.map(({ label, value, date, link }) => {
      const item = document.createElement("li");
      const source = textNode("a", `${value} · ${dateLabel(date)}`);
      source.href = window.TG.accountPath(link);
      item.append(`${label}: `, source);
      return item;
    });
    profileDifferences.querySelector("ul").replaceChildren(...items);
    profileDifferences.hidden = !items.length;
  }

  const profile = document.getElementById("brief-profile");
  profile.addEventListener("toggle", async () => {
    if (!profile.open || profileRequested) return;
    profileRequested = true;
    profileStatus.textContent = "Loading profile…";
    try {
      renderProfile(await api());
      form.querySelector("fieldset").disabled = false;
      profileStatus.textContent = "";
    } catch (error) {
      profileRequested = false;
      profileStatus.textContent = error.message;
    }
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const fields = Object.fromEntries(new FormData(form));
    for (const field of Object.keys(fields))
      fields[field] = fields[field].trim();
    if (fields.age !== "") fields.age = Number(fields.age);
    const fieldset = form.querySelector("fieldset");
    fieldset.disabled = true;
    try {
      renderProfile(await api("/profile", fields));
      profileStatus.textContent = "Profile saved.";
      void refreshMemory();
    } catch (error) {
      profileStatus.textContent = error.message;
    } finally {
      fieldset.disabled = false;
    }
  });

  function renderDrafts(options) {
    drafts.replaceChildren();
    options.forEach((draft, index) => {
      const item = document.createElement("li");
      const input = document.createElement("textarea");
      input.rows = 2;
      input.value = draft;
      input.setAttribute("aria-label", `Draft ${index + 1}`);
      const copy = button("Copy", async () => {
        try {
          await navigator.clipboard.writeText(input.value);
          replyStatus.textContent = `Draft ${index + 1} copied.`;
        } catch {
          input.focus();
          input.select();
          replyStatus.textContent =
            "Clipboard unavailable. Copy the selected text.";
        }
      });
      item.append(input, copy);
      drafts.append(item);
    });
  }

  async function generate() {
    if (suggest.disabled) return;
    suggest.disabled = true;
    replyStatus.textContent = "Getting reply drafts…";
    drafts.replaceChildren();
    try {
      const result = await api("/drafts", {
        intent: intent.value.trim(),
      });
      renderDrafts(result.drafts);
      replyStatus.textContent = "Latest exchange · Best match first";
    } catch (error) {
      replyStatus.textContent = error.message;
    } finally {
      suggest.disabled = false;
    }
  }

  suggest.addEventListener("click", () => generate());

  const sections = [
    ["owed", "What do I owe them?"],
    ["context", "Current context"],
    ["follow_up", "Open plans and follow-ups"],
    ["person", "About them"],
    ["history", "Shared history"],
  ];
  const kindLabel = {
    asserted: "Chat claim",
    uncertain: "Uncertain",
    plan: "Plan",
    wish: "Wish",
    joke: "Joke",
    forwarded: "Forwarded claim",
    event: "Event",
    resolved: "Resolved",
  };
  const actor = {
    me: "you",
    peer: "them",
    both: "both of you",
    other: "someone else",
  };

  function openDetails(root) {
    return new Set(
      Array.from(
        root.querySelectorAll("details[open][data-key]"),
        (node) => node.dataset.key,
      ),
    );
  }

  function factCard(fact, expanded) {
    const item = document.createElement("article");
    item.className = "brief-fact";
    item.dataset.factId = fact.id;
    let factText;
    if (fact.owed && fact.sources.length) {
      factText = textNode("a", fact.text);
      factText.href = window.TG.accountPath(fact.sources[0].link);
    } else {
      factText = textNode("div", fact.text);
    }
    factText.className = "brief-fact-text";
    item.append(factText);
    const labels = [
      fact.pinned && "Pinned",
      fact.correction && "Edited",
      fact.superseded_by && "Superseded",
      fact.expired && "Past date",
      fact.disputed && !fact.superseded_by && "Unresolved disagreement",
      kindLabel[fact.kind],
      `About ${actor[fact.subject]}`,
      `From ${actor[fact.speaker]}`,
      fact.owner && `Next: ${actor[fact.owner]}`,
    ].filter(Boolean);
    item.append(textNode("p", labels.join(" · ")));

    const details = document.createElement("details");
    details.className = "brief-fact-details";
    details.dataset.key = `fact-${fact.id}`;
    details.open = expanded.has(details.dataset.key);
    details.append(textNode("summary", "Sources"));
    for (const evidence of fact.sources) {
      const link = textNode("a", `Open message · ${dateLabel(evidence.date)}`);
      link.href = window.TG.accountPath(evidence.link);
      details.append(link, textNode("blockquote", evidence.quote));
    }
    const actions = document.createElement("div");
    actions.className = "brief-fact-actions";
    const edit = button("Edit", () => startFactEdit(item, fact));
    edit.dataset.factAction = "edit";
    const remove = button("Delete", () => {
      if (
        window.confirm(
          "Delete this fact and its saved quotes? The app keeps a fingerprint to prevent duplicates. Clear AI memory removes it.",
        )
      )
        void editFact(fact.id, { action: "remove" });
    });
    remove.dataset.factAction = "remove";
    const pin = button(fact.pinned ? "Unpin" : "Pin", () => {
      void editFact(fact.id, { action: "pin", value: !fact.pinned });
    });
    pin.dataset.factAction = "pin";
    actions.append(edit, remove, pin);
    item.append(actions, details);
    return item;
  }

  function attachEditor(item, form) {
    const text = item.querySelector(".brief-fact-text");
    text.hidden = item.querySelector(".brief-fact-actions").hidden = true;
    text.after(form);
    item.closest("details[data-key]")?.setAttribute("open", "");
  }

  function renderCards(root, cards, reset = true) {
    const editors = root.querySelectorAll(
      reset ? ".brief-fact-editor" : ":scope > .brief-fact-editor",
    );
    const focused = document.activeElement;
    if (reset) root.replaceChildren(...cards);
    else root.append(...cards);
    for (const form of editors) {
      const item = root.querySelector(
        `[data-fact-id="${form.dataset.editId}"]`,
      );
      const input = form.querySelector("textarea");
      if (item) attachEditor(item, form);
      else if (reset && input.value !== input.defaultValue) root.append(form);
      if (form.contains(focused)) focused.focus({ preventScroll: true });
    }
  }

  function closeEditor(form) {
    const card = form.closest(".brief-fact");
    form.remove();
    if (!card) return;
    card.querySelector(".brief-fact-text").hidden = false;
    card.querySelector(".brief-fact-actions").hidden = false;
    return card;
  }

  function startFactEdit(item, fact) {
    if (item.querySelector(".brief-fact-editor")) return;
    const form = document.createElement("form");
    form.className = "brief-fact-editor";
    form.dataset.editId = fact.id;
    const label = textNode("label", "Fact text");
    const input = document.createElement("textarea");
    input.rows = 3;
    input.maxLength = 360;
    input.required = true;
    input.defaultValue = fact.text;
    label.append(input);
    const controls = document.createElement("div");
    controls.className = "brief-fact-editor-actions";
    const save = textNode("button", "Save");
    save.type = "submit";
    save.className = "brief-button brief-primary";
    const cancel = button("Cancel", () => {
      const card = closeEditor(form);
      (card?.querySelector('[data-fact-action="edit"]') || heading).focus();
    });
    controls.append(save, cancel);
    form.append(label, controls);
    attachEditor(item, form);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const value = input.value.trim();
      if (!value) {
        factStatus.textContent = "Enter fact text.";
        input.focus();
        return;
      }
      if (value === fact.text) {
        cancel.click();
        return;
      }
      input.disabled = save.disabled = cancel.disabled = true;
      if (!(await editFact(fact.id, { action: "edit", value }, form))) {
        input.disabled = save.disabled = cancel.disabled = false;
        input.focus();
      }
    });
    input.focus();
    input.select();
  }

  function renderFacts(facts) {
    const serialized = JSON.stringify(facts);
    if (serialized === lastFacts) return;
    lastFacts = serialized;
    const expanded = openDetails(factArea);
    const cards = [];
    const groups = new Map();
    for (const fact of facts) {
      const key =
        fact.superseded_by || fact.expired || fact.kind === "resolved"
          ? "kept"
          : fact.owed
            ? "owed"
            : fact.section;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(fact);
    }
    for (const [key, title] of [...sections, ["kept", "Kept from history"]]) {
      const entries = groups.get(key);
      if (!entries) continue;
      const section = document.createElement("section");
      section.append(textNode("h3", title));
      const limit = key === "owed" ? 3 : 5;
      for (const fact of entries.slice(0, limit))
        section.append(factCard(fact, expanded));
      if (entries.length > limit) {
        const more = document.createElement("details");
        more.dataset.key = `more-${key}`;
        more.open = expanded.has(more.dataset.key);
        more.append(textNode("summary", `Show ${entries.length - limit} more`));
        for (const fact of entries.slice(limit))
          more.append(factCard(fact, expanded));
        section.append(more);
      }
      cards.push(section);
    }
    renderCards(factArea, cards);
  }

  function updateScanControls({ pollDelay = 1800, unavailable = false } = {}) {
    const now = performance.now();
    const retryIn = Math.max(scanRetryUntil, memoryRetryUntil) - now;
    const readWait = memoryReadRetryUntil - now;
    if (readWait > 0) cooldownNeedsCheck = true;
    const coolingDown = retryIn > 0;
    scan.disabled =
      unavailable ||
      scanAction ||
      memoryRunning ||
      eventStreamState !== "connected" ||
      coolingDown ||
      cooldownNeedsCheck;
    pause.disabled = unavailable || scanAction;
    clearTimeout(pollTimer);
    if (!unavailable && (memoryRunning || coolingDown || cooldownNeedsCheck)) {
      const delay =
        memoryRunning || !coolingDown ? pollDelay : Math.ceil(retryIn);
      pollTimer = setTimeout(
        refreshMemory,
        Math.min(Math.max(delay, Math.ceil(readWait)), 2147483647),
      );
    }
    return coolingDown;
  }

  function retryDelay(seconds) {
    const delay = Number(seconds) * 1000;
    return Number.isSafeInteger(delay) && delay > 0 ? delay : 0;
  }

  function rememberScanCooldown(seconds) {
    const delay = retryDelay(seconds);
    if (delay) {
      cooldownNeedsCheck = true;
      scanRetryUntil = Math.max(scanRetryUntil, performance.now() + delay);
    }
  }

  document.addEventListener("tg:event", ({ detail }) => {
    if (detail.type === "brief_deletion") {
      void applyDeletion(detail.fact_id);
      return;
    }
    if (
      detail.type === "event_stream_disconnected" ||
      detail.type === "resync_required"
    ) {
      eventStreamState = "disconnected";
      scan.disabled = true;
      if (detail.type === "resync_required") {
        memoryRequest++;
        clearTimeout(pollTimer);
      } else if (!memoryRunning) scanStatus.textContent = reconnectStatus;
      return;
    }
    if (detail.type === "event_stream_connected") {
      if (eventStreamState === "disconnected") {
        if (sourceDialog.open) void recheckSource();
        archiveRequest++;
        renderCards(archiveItems, []);
        archiveCursor = null;
        archiveMore.hidden = true;
        if (archive.open) void loadArchive(true);
      }
      eventStreamState = "connected";
    } else if (
      detail.type !== "brief_cooldown" &&
      detail.type !== "brief_scan_changed"
    )
      return;
    if (!memoryLoaded && !panel.open) return;
    cooldownNeedsCheck = true;
    scan.disabled = true;
    void refreshMemory();
  });

  async function refreshMemory() {
    if (memoryReadRetryUntil > performance.now()) {
      updateScanControls();
      return;
    }
    const version = ++memoryRequest;
    clearTimeout(pollTimer);
    try {
      const snapshot = await readSnapshot(
        "/memory",
        () => version === memoryRequest,
        () => {
          renderFacts([]);
          renderProfileDifferences([]);
        },
      );
      if (!snapshot || version !== memoryRequest) return;
      memoryLoaded = true;
      const { data, receivedAt } = snapshot;
      const { scan: state, running, facts, retry_after: retryAfter } = data;
      const completed = Boolean(state.last_success);
      if (!running && state.cursor !== settledScanCursor) {
        settledScanCursor = state.cursor;
        if (archive.open) void loadArchive(true);
      }
      memoryRunning = running;
      memoryRetryUntil = receivedAt + retryAfter * 1000;
      cooldownNeedsCheck = retryAfter > 0;
      const coolingDown = updateScanControls();
      const resume = state.through_id !== null || state.failure;
      let status = state.processed
        ? `${state.processed} messages checked.`
        : "";
      if (running) status = `Scanning… ${status}`.trim();
      else if (eventStreamState === "connecting")
        status = "Waiting for live updates.";
      else if (eventStreamState === "disconnected") status = reconnectStatus;
      else if (state.failure) status = `${status} ${state.failure}`.trim();
      else if (coolingDown)
        status = "The service requested a pause. Try again later.";
      else if (resume)
        status = `${status} Paused at the last saved chunk.`.trim();
      else if (!completed)
        status = "Build on click. Nothing scans automatically.";
      else if (!status) status = "No messages to scan.";
      if (scanStatus.textContent !== status) scanStatus.textContent = status;
      scan.textContent = running
        ? "Scanning…"
        : resume
          ? "Resume brief"
          : completed
            ? "Update brief"
            : "Build brief";
      pause.hidden = !running;
      lastSuccess.hidden = !completed;
      lastSuccess.textContent = completed
        ? `Last successful update: ${dateLabel(state.last_success)}`
        : "";
      clear.hidden = !running && !completed && !resume;
      renderFacts(facts);
      renderProfileDifferences(data.profile_differences);
    } catch (error) {
      const delay = error.status === 429 ? retryDelay(error.retryAfter) : 0;
      if (delay) {
        memoryReadRetryUntil = Math.max(
          memoryReadRetryUntil,
          performance.now() + delay,
        );
      }
      if (version !== memoryRequest) {
        if (delay) updateScanControls();
        return;
      }
      const unavailable = [400, 404, 409].includes(error.status);
      scanStatus.textContent =
        cooldownNeedsCheck && !unavailable
          ? `${error.message} Retrying scan status…`
          : error.message;
      updateScanControls({ pollDelay: 3000, unavailable });
    }
  }

  async function scanCommand(path) {
    scanAction = true;
    scan.disabled = pause.disabled = true;
    if (path === "/scan") scanStatus.textContent = "Starting scan…";
    try {
      const result = await api(path, {});
      if (path === "/scan") memoryRunning = result.running;
      scanAction = false;
      await refreshMemory();
    } catch (error) {
      scanAction = false;
      scanStatus.textContent = error.message;
      if (path === "/scan" && error.status === 429)
        rememberScanCooldown(error.retryAfter);
      updateScanControls({ unavailable: error.status === 409 });
    }
  }

  scan.addEventListener("click", () => scanCommand("/scan"));
  pause.addEventListener("click", () => scanCommand("/scan/pause"));
  clear.addEventListener("click", async () => {
    if (
      !window.confirm(
        "Clear this chat’s AI facts, quotes and scan history? Your private profile stays.",
      )
    )
      return;
    clear.disabled = true;
    try {
      await api("/clear", {});
      deletionChannel.postMessage(null);
      factStatus.textContent = "AI memory cleared. Private profile kept.";
      await applyDeletion(null);
    } catch (error) {
      factStatus.textContent = error.message;
    } finally {
      clear.disabled = false;
    }
  });

  deletionChannel.addEventListener("message", ({ data }) => {
    if (data === null || (Number.isSafeInteger(data) && data > 0)) {
      void applyDeletion(data);
    }
  });

  async function applyDeletion(id) {
    memoryRequest++;
    archiveRequest++;
    const focused = document.activeElement;
    const wasEditing = focused?.closest(".brief-fact, .brief-fact-editor");
    for (const form of panel.querySelectorAll(".brief-fact-editor")) {
      if (id === null || form.dataset.editId === String(id)) form.remove();
    }
    if (id === null) {
      invalidateSource();
      renderFacts([]);
      renderProfileDifferences([]);
      memoryRunning = false;
      settledScanCursor = undefined;
      archiveItems.replaceChildren();
      archiveCursor = null;
      archiveMore.hidden = true;
      archiveStatus.textContent = "No saved facts yet.";
    } else {
      removeRenderedFact(id);
    }
    if (wasEditing && !focused.isConnected)
      heading.focus({ preventScroll: true });
    if (memoryLoaded || panel.open) await refreshMemory();
    if (id !== null && archive.open) await loadArchive(true);
  }

  function removeRenderedFact(id) {
    invalidateSource(id);
    renderFacts(JSON.parse(lastFacts ?? "[]").filter((fact) => fact.id !== id));
    renderProfileDifferences(
      JSON.parse(lastDifferences ?? "[]").filter(
        ({ link }) => !link.includes(`#brief-source-${id}-`),
      ),
    );
    for (const details of archiveItems.querySelectorAll(
      `details[data-key="fact-${id}"]`,
    )) {
      details.closest(".brief-fact").remove();
    }
  }

  async function editFact(id, change, editor) {
    const focusedCard = document.activeElement?.closest(".brief-fact");
    const restoreFocus = focusedCard?.dataset.factId === String(id);
    const focusAction =
      document.activeElement?.dataset.factAction || change.action;
    try {
      await api(`/fact/${id}`, change);
      if (editor) closeEditor(editor);
      if (change.action === "remove") {
        deletionChannel.postMessage(id);
        factStatus.textContent = "Fact removed.";
        await applyDeletion(id);
        return true;
      }
      factStatus.textContent =
        change.action === "edit" ? "Fact updated." : "Fact saved.";
      await refreshMemory();
      if (archive.open) await loadArchive(true);
      if (restoreFocus) {
        (
          factArea.querySelector(
            `.brief-fact[data-fact-id="${id}"] [data-fact-action="${focusAction}"]`,
          ) ||
          archiveItems.querySelector(
            `.brief-fact[data-fact-id="${id}"] [data-fact-action="${focusAction}"]`,
          )
        )?.focus({ preventScroll: true });
      }
      return true;
    } catch (error) {
      factStatus.textContent = error.message;
      return false;
    }
  }

  async function loadArchive(reset) {
    const version = ++archiveRequest;
    const before = reset ? null : archiveCursor;
    archiveMore.disabled = true;
    archiveStatus.textContent = "Loading saved facts…";
    try {
      const snapshot = await readSnapshot(
        `/archive${before ? `?before=${before}` : ""}`,
        () => version === archiveRequest,
        () => {
          reset = true;
          renderCards(archiveItems, []);
          archiveCursor = null;
          archiveMore.hidden = true;
        },
        "/archive",
      );
      if (!snapshot || version !== archiveRequest) return;
      const { data } = snapshot;
      const expanded = openDetails(archiveItems);
      const cards = data.facts.map((fact) => factCard(fact, expanded));
      renderCards(archiveItems, cards, reset);
      archiveCursor = data.next;
      archiveMore.hidden = !archiveCursor;
      archiveStatus.textContent = archiveItems.childElementCount
        ? ""
        : "No saved facts yet.";
    } catch (error) {
      if (version === archiveRequest) archiveStatus.textContent = error.message;
    } finally {
      if (version === archiveRequest) archiveMore.disabled = false;
    }
  }

  archive.addEventListener("toggle", () => {
    if (archive.open) void loadArchive(true);
  });
  archiveMore.addEventListener("click", () => loadArchive(false));

  const sourceHash = /^#brief-source-(\d+)-(\d+)$/;
  function resetSource(status) {
    sourceStatus.textContent = status;
    sourceSaved.hidden = sourceCurrent.hidden = sourceJump.hidden = true;
    sourceQuote.textContent =
      sourceDate.textContent =
      sourceMeta.textContent =
      sourceText.textContent =
        "";
    sourceDate.removeAttribute("datetime");
    sourceJump.onclick = null;
  }

  function invalidateSource(id) {
    if (id !== undefined && String(id) !== sourceFactId) return;
    sourceRequest++;
    resetSource("Saved source is unavailable in this chat.");
    if (sourceDialog.open) sourceDialog.querySelector("button").focus();
  }

  function transcriptSource(id) {
    const element = document.getElementById(`msg-${id}`);
    if (!transcript.contains(element)) return null;
    const target = element.dataset.groupedId
      ? element.querySelector(`[data-message-id="${id}"]`)
      : element;
    return target && target.dataset.deleted !== "true" ? target : null;
  }

  async function recheckSource() {
    const match = sourceHash.exec(location.hash);
    if (!match) return;
    if (sourceSaved.hidden) return openSource();
    const version = ++sourceRequest;
    const [, factId, messageId] = match;
    const previousStatus = sourceStatus.textContent;
    const hadCurrent = !sourceCurrent.hidden;
    sourceSaved.hidden = sourceCurrent.hidden = sourceJump.hidden = true;
    sourceStatus.textContent = "Checking the saved quote…";
    try {
      const response = await briefHead(`/source/${factId}/${messageId}`);
      if (version !== sourceRequest || !sourceDialog.open) return;
      if (response.status === 404) return invalidateSource();
      if (response.status !== 204) throw new Error();
      sourceSaved.hidden = false;
      sourceCurrent.hidden = !hadCurrent;
      sourceJump.hidden = !hadCurrent || !transcriptSource(messageId);
      sourceStatus.textContent = previousStatus;
    } catch {
      if (version === sourceRequest)
        resetSource("Could not verify the saved source. Try again.");
    }
  }

  async function openSource() {
    const match = sourceHash.exec(location.hash);
    if (!match) return;
    const [, factId, messageId] = match;
    sourceFactId = factId;
    const version = ++sourceRequest;
    resetSource("Looking for the exact message…");
    if (!sourceDialog.open) sourceDialog.showModal();
    try {
      const path = `/source/${factId}/${messageId}`;
      const result = await api(path);
      if (version !== sourceRequest || !sourceDialog.open) return;
      const verification = await briefHead(path);
      if (version !== sourceRequest || !sourceDialog.open) return;
      if (verification.status === 404) {
        invalidateSource();
        return;
      }
      if (verification.status !== 204)
        throw new Error("Could not verify the saved source. Try again.");
      const { saved, current, status } = result;
      sourceQuote.textContent = saved.quote;
      sourceDate.dateTime = saved.date;
      sourceDate.textContent = dateLabel(saved.date);
      sourceSaved.hidden = false;
      if (!current) {
        sourceStatus.textContent =
          status === "unreachable"
            ? "Telegram could not check this source. The saved quote is below."
            : "The original message is unavailable. The saved quote is below.";
        return;
      }
      sourceStatus.textContent = "";
      sourceMeta.textContent = `${current.speaker === "me" ? "You" : "Them"} · ${dateLabel(saved.date)} · Message #${messageId}`;
      const offset = current.text.indexOf(saved.quote);
      if (offset >= 0) {
        sourceText.replaceChildren(
          current.text.slice(0, offset),
          textNode("mark", saved.quote),
          current.text.slice(offset + saved.quote.length),
        );
      } else {
        sourceText.textContent =
          current.text || "No text in the current message.";
      }
      sourceCurrent.hidden = false;
      sourceJump.hidden = !transcriptSource(messageId);
      sourceJump.onclick = () => {
        const row = transcriptSource(messageId);
        if (!row) {
          sourceJump.hidden = true;
          return;
        }
        sourceDialog.close();
        if (panel.matches(":modal")) panel.close();
        transcript
          .querySelector(".brief-source-highlight")
          ?.classList.remove("brief-source-highlight");
        row.classList.add("brief-source-highlight");
        row.tabIndex = -1;
        row.focus({ preventScroll: true });
        row.scrollIntoView({ block: "center" });
      };
    } catch (error) {
      if (version === sourceRequest) sourceStatus.textContent = error.message;
    }
  }

  sourceDialog.addEventListener("close", () => {
    if (sourceDialog.open) return;
    sourceRequest++;
    sourceFactId = undefined;
    resetSource("");
    if (sourceHash.test(location.hash))
      history.replaceState(null, "", location.pathname + location.search);
  });
  window.addEventListener("hashchange", () => {
    if (!sourceHash.test(location.hash) && sourceDialog.open)
      sourceDialog.close();
    else void openSource();
  });
  function syncPanel() {
    if (narrow.matches) {
      panel.close();
    } else {
      if (panel.matches(":modal")) panel.close();
      panel.setAttribute("open", "");
      if (!memoryLoaded) void refreshMemory();
    }
  }
  narrow.addEventListener("change", syncPanel);
  syncPanel();
  void openSource();
})();
