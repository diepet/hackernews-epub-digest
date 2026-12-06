(() => {
  "use strict";

  const root = document.documentElement;
  const deck = document.getElementById("deck");
  const byId = (id) => document.getElementById(id);
  const preferenceKey = "hn-reader:preferences";
  const bookmarkKey = "hn-reader:bookmarks";
  const positionKey = "hn-reader:position:" + root.dataset.digest;

  function read(key) {
    try {
      return JSON.parse(localStorage.getItem(key));
    } catch {
      return null;
    }
  }

  function save(key, value) {
    try {
      localStorage.setItem(key, JSON.stringify(value));
    } catch {
      // The reader also works on local files where storage is blocked.
    }
  }

  const themes = ["adaptive", "classic", "editorial", "tech", "paper"];
  const sizes = ["small", "default", "large", "extra"];
  const saved = read(preferenceKey) ?? {};
  const prefs = {
    theme: themes.includes(saved.theme) ? saved.theme : "adaptive",
    size: sizes.includes(saved.size) ? saved.size : "default",
    dark: typeof saved.dark === "boolean" ? saved.dark : null,
    animations: typeof saved.animations === "boolean" ? saved.animations : true,
  };
  const storedBookmarks = read(bookmarkKey);
  const bookmarks = new Set(
    Array.isArray(storedBookmarks)
      ? storedBookmarks.filter((id) => typeof id === "string" && /^\d+$/.test(id))
      : [],
  );
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  const actions = (action) => document.querySelectorAll('[data-action="' + action + '"]');
  const slides = Array.from(deck.children, (node) => ({
    node,
    id: node.dataset.id,
    title: node.querySelector("h1"),
    tags: Array.from(node.querySelectorAll(".tags li"), (tag) => tag.textContent),
  }));
  const total = slides.filter((slide) => slide.id !== "other").length;
  let active = Math.max(0, slides.findIndex((slide) => slide.id === read(positionKey)));
  let target = null;
  let settleTimer;
  let touchInProgress = false;
  let animationFrame;
  let programmatic = false;
  let currentDialog = null;
  let opener = null;
  let fullscreenPending = false;

  function setPressed(action, value) {
    for (const button of actions(action)) button.setAttribute("aria-pressed", String(value));
  }

  function applyPreferences() {
    const dark = prefs.dark ?? (prefs.theme === "tech");
    Object.assign(root.dataset, { theme: prefs.theme, dark, size: prefs.size });
    for (const control of document.querySelectorAll("[data-pref]")) {
      const key = control.dataset.pref;
      if (key === "animations") control.checked = prefs.animations;
      else control.value = prefs[key];
    }
    setPressed("dark", dark);
  }

  function links(kind) {
    return slides[active].node.querySelector('.story-header [data-link="' + kind + '"]');
  }

  function updateBookmarks() {
    const slide = slides[active];
    const button = slide.node.querySelector('[data-action="bookmark"]');
    if (!button) return;
    const marked = bookmarks.has(slide.id);
    button.setAttribute("aria-pressed", String(marked));
    button.textContent = marked ? "Bookmarked" : "Bookmark";
  }

  function updateNavigation(announce = true) {
    const slide = slides[active];
    const other = slide.id === "other";
    const count = other ? "Other Articles" : "Article " + (active + 1) + " of " + total;
    root.dataset.topic = slide.node.dataset.topic;
    byId("header-counter").textContent = count;
    byId("footer-counter").textContent = count;
    const progress = byId("progress");
    progress.max = total || 1;
    progress.value = other ? total || 1 : active + 1;
    progress.setAttribute("aria-valuetext", other && total ? count + " · " + total + " readable articles" : count);
    for (const button of actions("previous")) button.disabled = active === 0;
    for (const button of actions("next")) button.disabled = active === slides.length - 1;
    const share = slide.node.querySelector('[data-action="share"]');
    if (share) share.hidden = !links("original");
    updateBookmarks();
    if (announce) byId("announcement").textContent = count + (other ? "" : " · " + slide.title.textContent);
  }

  function activate(index, moveFocus = false) {
    const previous = slides[active];
    const focusedInPrevious = previous.node.contains(document.activeElement);
    const changed = index !== active;
    active = index;
    const slide = slides[index];
    if (changed) slide.node.scrollTop = 0;
    for (const [i, entry] of slides.entries()) {
      entry.node.inert = i !== index;
      if (i !== index) entry.node.setAttribute("aria-hidden", "true");
      else entry.node.removeAttribute("aria-hidden");
    }
    updateNavigation(changed && !moveFocus && !focusedInPrevious);
    if (moveFocus || (changed && focusedInPrevious) || document.activeElement?.disabled) {
      slide.title.focus({ preventScroll: true });
    }
    if (changed) save(positionKey, slide.id);
  }

  function stopAnimation() {
    if (animationFrame !== undefined) cancelAnimationFrame(animationFrame);
    animationFrame = undefined;
    if (programmatic) deck.style.scrollSnapType = "";
    programmatic = false;
    target = null;
  }

  function settle() {
    if (programmatic || touchInProgress) return;
    clearTimeout(settleTimer);
    const index = Math.round(deck.scrollLeft / (deck.clientWidth || 1));
    activate(Math.min(slides.length - 1, Math.max(0, index)));
  }

  function go(index, moveFocus = false) {
    if (index < 0 || index >= slides.length) return false;
    if (index === active && target === null) {
      if (moveFocus) slides[active].title.focus({ preventScroll: true });
      return false;
    }
    stopAnimation();
    clearTimeout(settleTimer);
    const end = slides[index].node.offsetLeft - slides[0].node.offsetLeft;
    const start = deck.scrollLeft;
    if (!prefs.animations || reducedMotion.matches || Math.abs(start - end) < 1) {
      deck.scrollLeft = end;
      activate(index, moveFocus);
      return true;
    }
    // Native Scroll Snap handles swipes and momentum. Button and key navigation use
    // a short, predictable transition with snapping temporarily suspended.
    target = index;
    programmatic = true;
    deck.style.scrollSnapType = "none";
    const began = performance.now();

    function animate(now) {
      const fraction = Math.min(1, (now - began) / 190);
      deck.scrollLeft = start + (end - start) * (1 - (1 - fraction) ** 3);
      if (fraction < 1) {
        animationFrame = requestAnimationFrame(animate);
      } else {
        stopAnimation();
        deck.scrollLeft = end;
        activate(index, moveFocus);
      }
    }

    animationFrame = requestAnimationFrame(animate);
    return true;
  }

  function scheduleSettle() {
    if (programmatic) return;
    clearTimeout(settleTimer);
    settleTimer = setTimeout(settle, 140);
  }

  deck.addEventListener("scroll", scheduleSettle, { passive: true });
  deck.addEventListener("scrollend", settle);
  deck.addEventListener("touchstart", () => { touchInProgress = true; }, { passive: true });
  for (const event of ["touchend", "touchcancel"]) {
    deck.addEventListener(event, (touch) => {
      touchInProgress = touch.touches.length > 0;
      if (!touchInProgress) scheduleSettle();
    }, { passive: true });
  }
  for (const event of ["pointerdown", "wheel"]) {
    deck.addEventListener(event, () => {
      if (programmatic) stopAnimation();
    }, { passive: true });
  }

  let deckWidth = 0;
  new ResizeObserver(() => {
    if (deckWidth === deck.clientWidth) return;
    deckWidth = deck.clientWidth;
    stopAnimation();
    deck.scrollLeft = active * deckWidth;
  }).observe(deck);

  function renderIndex() {
    const query = byId("search").value.toLocaleLowerCase().trim().split(/\s+/).filter(Boolean);
    const onlyBookmarks = byId("bookmarked").checked;
    const entries = document.createDocumentFragment();
    for (const [index, slide] of slides.entries()) {
      const marked = bookmarks.has(slide.id);
      const searchable = [slide.title.textContent, ...slide.tags].join(" ").toLocaleLowerCase();
      if ((onlyBookmarks && !marked) || !query.every((word) => searchable.includes(word))) continue;

      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.index = index;
      if (index === active) button.setAttribute("aria-current", "true");
      const number = document.createElement("span");
      number.className = "index-number";
      number.textContent = slide.id === "other" ? "—" : String(index + 1);
      const title = document.createElement("span");
      title.textContent = slide.title.textContent;
      const meta = document.createElement("span");
      meta.className = "index-meta";
      meta.textContent = [
        index === active ? "Current article" : "", marked ? "Bookmarked" : "", ...slide.tags,
      ].filter(Boolean).join(" · ");
      button.append(number, title, meta);
      item.append(button);
      entries.append(item);
    }
    byId("no-results").hidden = entries.childElementCount > 0;
    byId("index-list").replaceChildren(entries);
  }

  function openDialog(id, trigger = document.activeElement) {
    const next = byId(id);
    if (currentDialog) currentDialog.close();
    else opener = trigger;
    currentDialog = next;
    if (id === "index") {
      renderIndex();
      byId("number").max = total;
      byId("number").disabled = total === 0;
      byId("number").value = "";
      byId("number").setCustomValidity("");
    }
    next.showModal();
  }

  for (const dialog of document.querySelectorAll("dialog")) {
    dialog.addEventListener("close", () => {
      if (dialog !== currentDialog || dialog.open) return;
      currentDialog = null;
      if (root.dataset.focus === "true" && dialog.id === "settings") {
        document.querySelector(".focus-exit").focus({ preventScroll: true });
      } else if (opener?.isConnected && opener.getClientRects().length && !opener.closest("[inert]")) {
        opener.focus({ preventScroll: true });
      } else {
        slides[active].title.focus({ preventScroll: true });
      }
      opener = null;
    });
  }

  function dismissDialog() {
    // Drop the dialog's focus return when the action has its own destination.
    currentDialog?.close();
    currentDialog = null;
    opener = null;
  }

  function jump(index) {
    dismissDialog();
    go(index, true);
  }

  function jumpByNumber() {
    const field = byId("number");
    const number = field.valueAsNumber;
    if (Number.isInteger(number) && number >= 1 && number <= total) jump(number - 1);
    else if (!field.disabled) {
      field.setCustomValidity("Enter an article number from 1 to " + total + ".");
      field.reportValidity();
    }
  }

  byId("number").addEventListener("input", (event) => event.target.setCustomValidity(""));
  byId("number").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      jumpByNumber();
    }
  });
  byId("search").addEventListener("input", renderIndex);
  byId("bookmarked").addEventListener("change", renderIndex);

  function setFocusMode(on) {
    root.dataset.focus = String(on);
    if (on) document.querySelector(".focus-exit").focus({ preventScroll: true });
    else actions("settings")[0].focus({ preventScroll: true });
    syncFullscreen();
  }

  function syncFullscreen() {
    const on = Boolean(document.fullscreenElement);
    root.dataset.fullscreen = String(on);
    setPressed("fullscreen", on || root.dataset.focus === "true");
  }

  async function toggleFullscreen() {
    if (fullscreenPending) return;
    fullscreenPending = true;
    try {
      if (document.fullscreenElement) await document.exitFullscreen();
      else if (root.dataset.focus === "true") setFocusMode(false);
      else if (document.fullscreenEnabled && root.requestFullscreen) await root.requestFullscreen();
      else setFocusMode(true);
    } catch {
      setFocusMode(!document.fullscreenElement);
    } finally {
      fullscreenPending = false;
      syncFullscreen();
    }
  }

  document.addEventListener("fullscreenchange", syncFullscreen);

  async function shareArticle(trigger) {
    const url = links("original")?.href;
    if (!url) return;
    const data = { title: slides[active].title.textContent, url };
    try {
      if (navigator.share && (!navigator.canShare || navigator.canShare(data))) {
        await navigator.share(data);
        return;
      }
    } catch (error) {
      if (error.name === "AbortError") return;
    }
    byId("share-url").value = url;
    byId("share-status").textContent = "";
    openDialog("share", trigger);
  }

  async function copyUrl() {
    const url = byId("share-url");
    try {
      await navigator.clipboard.writeText(url.value);
      byId("share-status").textContent = "Link copied.";
    } catch {
      url.focus();
      url.select();
      let copied = false;
      try { copied = document.execCommand("copy"); } catch { /* Manual copy remains available. */ }
      byId("share-status").textContent = copied ? "Link copied." : "Select and copy the URL above.";
    }
  }

  function changePreference(key, value) {
    prefs[key] = value;
    applyPreferences();
    save(preferenceKey, prefs);
  }

  document.addEventListener("change", (event) => {
    const control = event.target;
    if (!control.dataset.pref) return;
    const key = control.dataset.pref;
    changePreference(key, key === "animations" ? control.checked : control.value);
  });

  function navigate(delta) {
    return go((target ?? active) + delta);
  }

  function toggleDark() {
    changePreference("dark", root.dataset.dark !== "true");
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.index !== undefined) return jump(Number(button.dataset.index));
    switch (button.dataset.action) {
      case "previous": return navigate(-1);
      case "next": return navigate(1);
      case "settings":
      case "index":
      case "help": return openDialog(button.dataset.action, button);
      case "close": return currentDialog?.close();
      case "jump": return jumpByNumber();
      case "dark": return toggleDark();
      case "fullscreen":
        currentDialog?.close();
        return toggleFullscreen();
      case "focus":
        dismissDialog();
        return setFocusMode(root.dataset.focus !== "true");
      case "bookmark": {
        const id = slides[active].id;
        if (bookmarks.has(id)) bookmarks.delete(id);
        else bookmarks.add(id);
        save(bookmarkKey, [...bookmarks]);
        return updateBookmarks();
      }
      case "share": return shareArticle(button);
      case "copy": return copyUrl();
    }
  });

  function scrollArticle(delta) {
    const slide = slides[active].node;
    const top = slide.scrollTop;
    slide.scrollTop += delta;
    return top !== slide.scrollTop;
  }

  document.addEventListener("keydown", (event) => {
    if (currentDialog?.open || event.defaultPrevented || event.isComposing || event.ctrlKey ||
        event.altKey || event.metaKey || event.target.closest?.("input, textarea, select, [contenteditable]")) return;
    const selection = window.getSelection();
    if (selection && !selection.isCollapsed && event.key !== "Escape") return;
    const key = event.key.toLowerCase();
    let handled = true;
    switch (key) {
      case "arrowleft": handled = navigate(-1); break;
      case "arrowright": handled = navigate(1); break;
      case "arrowup": handled = scrollArticle(-64); break;
      case "arrowdown": handled = scrollArticle(64); break;
      case " ":
        if (event.target.closest?.("button, a, summary")) return;
        handled = navigate(event.shiftKey ? -1 : 1);
        break;
      case "home": handled = go(0); break;
      case "end": handled = go(slides.length - 1); break;
      case "f": if (!event.repeat) toggleFullscreen(); break;
      case "escape":
        if (document.fullscreenElement) return; // Let the browser exit native fullscreen.
        handled = root.dataset.focus === "true";
        if (handled) setFocusMode(false);
        break;
      case "t":
        if (!event.repeat) changePreference("theme", themes[(themes.indexOf(prefs.theme) + 1) % themes.length]);
        break;
      case "d": if (!event.repeat) toggleDark(); break;
      case "o":
      case "h": {
        const link = links(key === "o" ? "original" : "discussion");
        handled = Boolean(link) && !event.repeat;
        if (handled) link.click();
        break;
      }
      case "g": openDialog("index"); break;
      case "?": openDialog("help"); break;
      default: handled = false;
    }
    if (handled) event.preventDefault();
  });

  root.classList.add("interactive");
  applyPreferences();
  syncFullscreen();
  deck.scrollLeft = active * deck.clientWidth;
  activate(active);
})();
