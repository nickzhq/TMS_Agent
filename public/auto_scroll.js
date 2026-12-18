/* UI extras injected via .chainlit/config.toml custom_js (only one custom script is supported):
 *
 * 1) Keep the chat pinned to the bottom while messages arrive.
 *    Why: our replies are sent as ONE long Markdown block (tables of 15+ fee rows), and Chainlit's
 *    built-in assistant_message_autoscroll does not reliably follow that, so the user had to
 *    scroll down by hand after every answer.
 *    Rule: follow ONLY while the reader is already near the bottom. If they scrolled up to read
 *    something, never yank them back (that is the behaviour people hate).
 *
 * 2) Prominent "上传账单" button (2026-12-16): drag-drop and the composer paperclip both attach
 *    files, but the paperclip is easy to miss. The button reuses Chainlit's OWN hidden file input
 *    (#upload-button / #upload-button-input, rendered by its react-dropzone upload widget), so the
 *    file picker + upload + fileReference path is exactly the native one — we only trigger the click.
 *    It appears only while the native upload button exists (chat page with uploads enabled).
 *
 * 3) Current LLM badge (2026-12-17): top-right pill showing the active chat model (login only).
 *    Fetches same-origin /model-info (Chainlit proxy; validates Chainlit JWT cookie server-side and
 *    forwards to backend /models/current with that user's token). Polls every 15s + on window focus,
 *    so admin hot-upgrades show up without a page reload; failures keep the last value dimmed or
 *    stay hidden when not logged in (401) — never blocks the chat UI.
 *    Mount note: Chainlit 2.12 header is <div id="header"> (not <header>); we insert into its last
 *    child (the right-side icon group), and re-mount on DOM mutations if React replaces it.
 *
 * 4) Gate the composer until the welcome message arrives (2026-12-18).
 *    Chainlit 2.12 renders a composer inside #welcome-screen while the thread is empty and a
 *    second bottom composer once messages exist; our on_chat_start welcome message performs that
 *    switch and dropped anything typed into the welcome-screen composer. We no longer try to
 *    move drafts: while #welcome-screen is shown we hide its composer (and starters) via injected
 *    CSS and display a loading hint; the input becomes usable only after the welcome message has
 *    arrived (message view). There is NO timeout reveal: the welcome message can take ~10s on a
 *    slow start, and revealing the composer early let users type into a box wiped moments later.
 *    Only an already-resumed empty thread (/thread/<id>, which never gets a welcome message) is
 *    marked ready immediately.
 */
(function () {
  "use strict";

  var NEAR_BOTTOM_PX = 160;

  function scrollable(el) {
    var style = window.getComputedStyle(el);
    return /(auto|scroll)/.test(style.overflowY) && el.scrollHeight > el.clientHeight + 20;
  }

  function findScroller() {
    var main = document.querySelector("main");
    if (!main) return null;
    if (scrollable(main)) return main;
    var found = null;
    var nodes = main.querySelectorAll("*");
    for (var i = 0; i < nodes.length; i++) {
      if (scrollable(nodes[i])) found = nodes[i];   // deepest scrollable wins
    }
    return found;
  }

  var stick = true;        // follow the stream while the user stays at the bottom
  var bound = null;        // element currently carrying the scroll listener
  var scheduled = false;

  function bind(el) {
    if (!el || el === bound) return;
    bound = el;
    el.addEventListener("scroll", function () {
      stick = el.scrollHeight - el.scrollTop - el.clientHeight <= NEAR_BOTTOM_PX;
    }, { passive: true });
  }

  function tick() {
    scheduled = false;
    var el = findScroller();
    if (!el) return;
    bind(el);
    if (stick) el.scrollTop = el.scrollHeight;
  }

  function schedule() {
    if (scheduled) return;
    scheduled = true;
    window.requestAnimationFrame(tick);
  }

  function start() {
    schedule();
    new MutationObserver(schedule).observe(document.body, {
      childList: true,
      subtree: true,
      characterData: true
    });
    window.addEventListener("popstate", schedule);   // switching chats swaps the scroller
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();

(function () {
  "use strict";

  var BTN_ID = "bill-upload-button";

  function nativeUploadButton() {
    return document.getElementById("upload-button") ||
           document.getElementById("upload-button-loading");
  }

  function ensureButton() {
    if (document.getElementById(BTN_ID)) return;
    var native = nativeUploadButton();
    if (!native) return;
    var host = native.closest("span.inline-block") || native.parentElement;
    if (!host || !host.parentElement) return;

    var btn = document.createElement("button");
    btn.id = BTN_ID;
    btn.type = "button";
    btn.textContent = "上传账单";
    btn.title = "选择调整后的账单文件（.xlsx）";
    btn.setAttribute("aria-label", "上传账单");
    btn.style.cssText = [
      "display:inline-flex", "align-items:center", "height:32px", "padding:0 12px",
      "margin-right:6px", "border:1px solid currentColor", "border-radius:6px",
      "background:transparent", "color:inherit", "font-size:13px", "line-height:1",
      "cursor:pointer", "opacity:0.9", "white-space:nowrap"
    ].join(";");
    btn.addEventListener("mouseenter", function () { btn.style.opacity = "1"; });
    btn.addEventListener("mouseleave", function () { btn.style.opacity = "0.9"; });
    btn.addEventListener("click", function (ev) {
      ev.preventDefault();
      var input = document.getElementById("upload-button-input");
      var target = input || nativeUploadButton();
      if (target) target.click();
    });
    host.parentElement.insertBefore(btn, host);
  }

  function startUploadButton() {
    ensureButton();
    new MutationObserver(ensureButton).observe(document.body, {
      childList: true,
      subtree: true
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", startUploadButton);
  } else {
    startUploadButton();
  }
})();

(function () {
  "use strict";

  var BADGE_ID = "tms-model-badge";
  var POLL_MS = 15000;
  var lastData = null;

  function rootPath() {
    var meta = document.querySelector('meta[property="og:root_path"]');
    var root = (meta && meta.getAttribute("content")) || "";
    return root.replace(/\/$/, "");
  }

  function ensureBadge() {
    var el = document.getElementById(BADGE_ID);
    if (el) return el;
    if (!document.body) return null;
    el = document.createElement("span");
    el.id = BADGE_ID;
    el.style.cssText = [
      "display:inline-flex", "align-items:center", "align-self:center", "height:26px",
      "padding:0 10px", "margin-left:8px", "margin-right:6px", "border-radius:999px",
      "border:1px solid rgba(127,127,127,0.35)", "background:rgba(127,127,127,0.08)",
      "color:inherit", "font-size:12px", "line-height:1", "white-space:nowrap",
      "max-width:260px", "overflow:hidden", "text-overflow:ellipsis", "cursor:default",
      "user-select:none", "opacity:0.9"
    ].join(";");
    var header = document.getElementById("header") || document.querySelector("header");
    if (header) {
      var kids = header.children;
      var rightGroup = kids && kids.length ? kids[kids.length - 1] : null;
      if (rightGroup && rightGroup.classList &&
          (rightGroup.classList.contains("gap-1") || rightGroup.classList.contains("items-center"))) {
        // Chainlit 2.12 header = <div id="header"> ... <div class="flex items-center gap-1">icons</div></div>
        el.style.marginLeft = "0px";
        el.style.marginRight = "2px";
        rightGroup.insertBefore(el, rightGroup.firstChild);
      } else {
        el.style.marginLeft = "auto";
        header.appendChild(el);
      }
    } else {
      el.style.position = "fixed";
      el.style.top = "10px";
      el.style.right = "84px";
      el.style.zIndex = "40";
      document.body.appendChild(el);
    }
    return el;
  }

  function hideBadge() {
    var el = document.getElementById(BADGE_ID);
    if (el && el.parentNode) el.parentNode.removeChild(el);
  }

  function renderBadge(data) {
    var model = String((data && data.chat_model) || "").trim();
    if (!model) {
      hideBadge();
      return;
    }
    var el = ensureBadge();
    if (!el) return;
    el.textContent = "模型：" + model;
    el.style.opacity = "0.9";
    var lines = ["当前正在使用的 LLM：" + model];
    if (data.source) lines.push("来源：" + data.source);
    if (data.updated_at) lines.push("更新时间：" + data.updated_at);
    if (data.embedding_model) lines.push("Embedding：" + data.embedding_model);
    el.title = lines.join("\n");
  }

  function refreshModelBadge() {
    var url = rootPath() + "/model-info";
    fetch(url, {
      method: "GET",
      credentials: "same-origin",
      cache: "no-store",
      headers: { "Accept": "application/json" }
    }).then(function (resp) {
      if (resp.status === 401) {
        lastData = null;
        hideBadge();
        return null;
      }
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      return resp.json();
    }).then(function (data) {
      if (!data) return;
      lastData = data;
      renderBadge(data);
    }).catch(function () {
      var el = document.getElementById(BADGE_ID);
      if (el && lastData) {
        el.style.opacity = "0.45";
        el.title = "模型信息暂不可用（显示上次结果）";
      }
    });
  }

  function startModelBadge() {
    refreshModelBadge();
    window.setInterval(refreshModelBadge, POLL_MS);
    window.addEventListener("focus", refreshModelBadge);
    // React may re-render the header/right button group and drop a manually inserted node:
    // re-mount immediately with the last known value when that happens.
    if (document.body) {
      new MutationObserver(function () {
        if (lastData && !document.getElementById(BADGE_ID)) renderBadge(lastData);
      }).observe(document.body, { childList: true, subtree: true });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", startModelBadge);
  } else {
    startModelBadge();
  }
})();

(function () {
  "use strict";

  var STYLE_ID = "tms-composer-gate-style";
  var READY_CLASS = "tms-ready";
  var HINT_CLASS = "tms-composer-waiting";
  var scheduled = false;

  function ensureStyle() {
    if (document.getElementById(STYLE_ID)) return;
    var st = document.createElement("style");
    st.id = STYLE_ID;
    st.textContent =
      "#welcome-screen:not(." + READY_CLASS + ") #message-composer," +
      "#welcome-screen:not(." + READY_CLASS + ") #starters{display:none !important;}" +
      "." + HINT_CLASS + "{margin-top:4px;padding:10px 18px;border-radius:16px;" +
      "background:rgba(127,127,127,0.14);font-size:14px;line-height:1.4;opacity:0.9;}";
    (document.head || document.documentElement).appendChild(st);
  }

  function markReady(screen) {
    if (!screen) return;
    screen.classList.add(READY_CLASS);
    var hint = screen.querySelector("." + HINT_CLASS);
    if (hint && hint.parentNode) hint.parentNode.removeChild(hint);
  }

  function isResumedThread() {
    return /(^|\/)thread\//.test(window.location.pathname || "");
  }

  function check() {
    scheduled = false;
    var screen = document.getElementById("welcome-screen");
    if (!screen) return;
    // A resumed empty thread (/thread/<id>) never receives the on_chat_start welcome message:
    // reveal its composer immediately instead of waiting forever.
    if (isResumedThread()) {
      markReady(screen);
      return;
    }
    if (screen.classList.contains(READY_CLASS)) return;
    if (!screen.querySelector("." + HINT_CLASS)) {
      var hint = document.createElement("div");
      hint.className = HINT_CLASS;
      hint.textContent = "正在加载中，请稍候…";
      screen.appendChild(hint);
    }
  }

  function schedule() {
    if (scheduled) return;
    scheduled = true;
    window.requestAnimationFrame(check);
  }

  function startComposerGate() {
    ensureStyle();
    if (document.body) {
      new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true });
    }
    check();
    window.setInterval(check, 500);    // late welcome screen mounts / route changes
  }

  // Inject the hiding CSS immediately (we run in <head>, before the React module mounts) so the
  // empty-thread composer cannot flash before first paint.
  ensureStyle();
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", startComposerGate);
  } else {
    startComposerGate();
  }
})();
