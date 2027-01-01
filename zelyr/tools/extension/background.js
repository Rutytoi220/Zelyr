/**
 * Zelyr Browser Bridge — Background Worker / Service Script.
 * Maintains a persistent WebSocket link to the local Zelyr daemon on ws://127.0.0.1:41144.
 * Enables zero-friction, deterministic browser automation for Zen Browser & Chrome.
 */

const WS_URL = "ws://127.0.0.1:41144";
const NATIVE_HOST_NAME = "ai.zelyr.browser_host";
const MAX_EVENT_LOG = 30;
let socket = null;
let nativePort = null;
let reconnectTimer = null;
let nativeReconnectTimer = null;
let pingTimer = null;
const INITIAL_RECONNECT_DELAY = 1000;
const MAX_RECONNECT_DELAY = 4000;     // Cap WS backoff at 4s so popup/reconnect stays snappy
const MAX_NATIVE_RECONNECT_DELAY = 4000;
const MAX_NATIVE_FAILURES = 2;
const RECONNECT_MULTIPLIER = 1.5;
const PING_INTERVAL_MS = 10000; // 10 seconds
let reconnectDelay = INITIAL_RECONNECT_DELAY;
let nativeReconnectDelay = INITIAL_RECONNECT_DELAY;
let nativeFailures = 0;
let nativeDisabledUntilManual = false;
let activeWsUrl = WS_URL;
let autoReconnectEnabled = true;
let connectionState = "DISCONNECTED";
let lastAttemptAt = "";
const eventLog = [];
const _replyTransports = new Map();

function _nowStamp() {
  const d = new Date();
  return d.toTimeString().slice(0, 8);
}

function log(msg, ...args) {
  const suffix = args.length
    ? " " + args.map((a) => {
        if (a instanceof Error) return a.message;
        if (typeof a === "object" && a !== null) {
          try { return JSON.stringify(a); } catch (_) { return String(a); }
        }
        return String(a);
      }).join(" ")
    : "";
  const full = `${msg}${suffix}`;
  const lower = full.toLowerCase();
  const level = (lower.includes("error") || lower.includes("failed") || lower.includes("invalid")) ? "error" : "info";
  eventLog.push({ ts: _nowStamp(), level, msg: full });
  if (eventLog.length > MAX_EVENT_LOG) {
    eventLog.splice(0, eventLog.length - MAX_EVENT_LOG);
  }
  console.log(`[Zelyr Extension] ${msg}`, ...args);
}

function _getStorageApi() {
  if (typeof browser !== "undefined" && browser.storage && browser.storage.local) return browser.storage.local;
  if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) return chrome.storage.local;
  return null;
}

async function loadBridgeSettings() {
  const store = _getStorageApi();
  if (!store || typeof store.get !== "function") {
    return { wsUrl: WS_URL, wsToken: "", autoReconnect: true };
  }
  try {
    const stored = await new Promise((resolve) => {
      try {
        const res = store.get(["zelyr_ws_url", "zelyr_ws_token", "zelyr_auto_reconnect"], (items) => resolve(items || {}));
        if (res && typeof res.then === "function") {
          res.then((items) => resolve(items || {})).catch(() => resolve({}));
        }
      } catch (_) {
        resolve({});
      }
    });
    const wsUrl = (stored.zelyr_ws_url && String(stored.zelyr_ws_url).trim()) || WS_URL;
    const wsToken = stored.zelyr_ws_token ? String(stored.zelyr_ws_token).trim() : "";
    const autoReconnect = stored.zelyr_auto_reconnect !== false;
    activeWsUrl = wsUrl;
    autoReconnectEnabled = autoReconnect;
    return { wsUrl, wsToken, autoReconnect };
  } catch (_) {
    return { wsUrl: WS_URL, wsToken: "", autoReconnect: true };
  }
}

function getStatusSnapshot() {
  return {
    state: connectionState,
    wsUrl: activeWsUrl,
    autoReconnect: autoReconnectEnabled,
    lastAttemptAt: lastAttemptAt || "never",
    maxLogs: MAX_EVENT_LOG,
    logs: eventLog.slice(-MAX_EVENT_LOG),
  };
}

function startKeepAlivePing() {
  stopKeepAlivePing();
  pingTimer = setInterval(() => {
    if (socket && socket.readyState === WebSocket.OPEN) {
      log("Sending keep-alive ping to daemon...");
      try {
        socket.send(JSON.stringify({ type: "ping", action: "ping" }));
      } catch (err) {
        log("Failed to send ping:", err);
      }
    }
  }, PING_INTERVAL_MS);
}

function stopKeepAlivePing() {
  if (pingTimer) {
    clearInterval(pingTimer);
    pingTimer = null;
  }
}

async function connect(forceReconnect = false) {
  if (typeof WebSocket === "undefined") {
    return;
  }
  if (forceReconnect && socket) {
    try { socket.close(); } catch (_) {}
    socket = null;
  }
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
    return;
  }

  const settings = await loadBridgeSettings();
  const targetUrl = settings.wsUrl || WS_URL;
  connectionState = "CONNECTING";
  lastAttemptAt = _nowStamp();
  log(`Connecting to daemon at ${targetUrl}...`);
  try {
    socket = new WebSocket(targetUrl);
  } catch (err) {
    connectionState = "DISCONNECTED";
    log(`WebSocket creation failed: ${err.message}`);
    scheduleReconnect();
    return;
  }

  socket.onopen = async () => {
    log(`WebSocket opened (${targetUrl}); starting auth handshake...`);
    reconnectDelay = INITIAL_RECONNECT_DELAY;
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    try {
      const wsToken = settings.wsToken || "";
      if (wsToken && socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "auth", token: wsToken }));
        log("Sent auth token to daemon; awaiting auth_ok...");
      } else {
        log("No Auth Token configured — run `zelyr browser token` and paste it into the popup Auth Token field.");
      }
    } catch (authErr) {
      log("Auth send error:", authErr);
    }
    startKeepAlivePing();
  };

  socket.onmessage = async (event) => {
    try {
      const msg = JSON.parse(event.data);
      if (!msg) return;

      // Handle auth handshake confirmation from daemon
      if (msg.type === "auth_ok" || msg.action === "auth_ok") {
        connectionState = "CONNECTED";
        log("Authenticated with Zelyr daemon.");
        return;
      }

      // Handle pong frames from daemon
      if (msg.type === "pong" || msg.action === "pong") {
        log("Received keep-alive pong from daemon.");
        return;
      }

      if (!msg.id || !msg.action) {
        log("Invalid command payload:", event.data);
        return;
      }
      _replyTransports.set(msg.id, "ws");
      await handleCommand(msg);
    } catch (err) {
      log("Error processing message:", err);
    }
  };

  socket.onclose = (ev) => {
    const code = ev && typeof ev.code !== "undefined" ? ev.code : "?";
    const reason = ev && ev.reason ? ` (${ev.reason})` : "";
    connectionState = "DISCONNECTED";
    log(`Disconnected from daemon [code=${code}${reason}].`);
    stopKeepAlivePing();
    socket = null;
    scheduleReconnect();
  };

  socket.onerror = (err) => {
    log("WebSocket error:", err && err.message ? err.message : "connection failed");
    stopKeepAlivePing();
    if (socket) {
      try { socket.close(); } catch (_) {}
    }
  };
}

function scheduleReconnect() {
  if (!autoReconnectEnabled) {
    log("Auto-reconnect disabled; waiting for manual reconnect.");
    return;
  }
  if (reconnectTimer) return;
  log(`Scheduling reconnect in ${reconnectDelay}ms...`);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    reconnectDelay = Math.min(Math.round(reconnectDelay * RECONNECT_MULTIPLIER), MAX_RECONNECT_DELAY);
    connect();
  }, reconnectDelay);
}

function connectNativeHost() {
  if (nativeDisabledUntilManual) {
    return;
  }
  if (typeof chrome === "undefined" || !chrome.runtime || typeof chrome.runtime.connectNative !== "function") {
    return;
  }
  if (nativePort) {
    return;
  }
  try {
    log(`Connecting to Native Messaging host '${NATIVE_HOST_NAME}'...`);
    nativePort = chrome.runtime.connectNative(NATIVE_HOST_NAME);
  } catch (err) {
    log("Native messaging connection failed:", err);
    nativeFailures += 1;
    if (nativeFailures >= MAX_NATIVE_FAILURES) {
      nativeDisabledUntilManual = true;
      log("Native Messaging unavailable; falling back to WebSocket only.");
      connect();
      return;
    }
    scheduleNativeReconnect();
    return;
  }

  let receivedNativeMessage = false;
  if (nativeReconnectTimer) {
    clearTimeout(nativeReconnectTimer);
    nativeReconnectTimer = null;
  }

  nativePort.onMessage.addListener(async (msg) => {
    receivedNativeMessage = true;
    nativeFailures = 0;
    nativeReconnectDelay = INITIAL_RECONNECT_DELAY;
    try {
      if (!msg) return;
      if (msg.type === "pong" || msg.action === "pong") {
        return;
      }
      if (!msg.id || !msg.action) {
        log("Invalid native command payload:", msg);
        return;
      }
      _replyTransports.set(msg.id, "native");
      await handleCommand(msg);
    } catch (err) {
      log("Error processing native message:", err);
    }
  });

  nativePort.onDisconnect.addListener(() => {
    const err = chrome.runtime && chrome.runtime.lastError ? chrome.runtime.lastError.message : "disconnected";
    nativePort = null;
    if (!receivedNativeMessage) {
      nativeFailures += 1;
    }
    log(`Native messaging host disconnected: ${err}`);
    if (nativeFailures >= MAX_NATIVE_FAILURES) {
      nativeDisabledUntilManual = true;
      log(`Native Messaging unavailable after ${nativeFailures} attempts; falling back to WebSocket (${activeWsUrl}).`);
      connect();
      return;
    }
    scheduleNativeReconnect();
    connect();
  });
}

function scheduleNativeReconnect() {
  if (nativeDisabledUntilManual || !autoReconnectEnabled) return;
  if (nativeReconnectTimer) return;
  log(`Scheduling native reconnect in ${nativeReconnectDelay}ms...`);
  nativeReconnectTimer = setTimeout(() => {
    nativeReconnectTimer = null;
    nativeReconnectDelay = Math.min(Math.round(nativeReconnectDelay * RECONNECT_MULTIPLIER), MAX_NATIVE_RECONNECT_DELAY);
    connectNativeHost();
  }, nativeReconnectDelay);
}

function sendReply(data) {
  if (typeof global !== "undefined" && typeof global.__zelyrSendReplyHook === "function") {
    try {
      global.__zelyrSendReplyHook(data);
      return;
    } catch (_) {}
  }
  const msgId = data && data.id ? data.id : null;
  const transport = msgId ? _replyTransports.get(msgId) : null;
  if (msgId) {
    _replyTransports.delete(msgId);
  }
  if (transport === "native" && nativePort) {
    try {
      nativePort.postMessage(data);
      return;
    } catch (err) {
      log("Failed to post reply over native port:", err);
    }
  }
  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify(data));
  } else if (nativePort) {
    try {
      nativePort.postMessage(data);
    } catch (err) {
      log("Cannot send reply over native port:", err);
    }
  } else {
    log("Cannot send reply: no active transport open", data);
  }
}

async function getTargetTab(msg) {
  if (msg.tab_id !== undefined && msg.tab_id !== null && String(msg.tab_id).trim() !== "") {
    const requestedId = Number(msg.tab_id);
    if (!Number.isInteger(requestedId) || requestedId < 1) {
      return null;
    }
    try {
      const tab = await chrome.tabs.get(requestedId);
      return tab || null;
    } catch (_) {
      // Fail closed when an explicit tab_id is closed or invalid instead of silently hijacking another tab.
      return null;
    }
  }

  // Fallback to active tab in current or last focused window
  const activeTabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (activeTabs && activeTabs.length > 0) {
    return activeTabs[0];
  }

  const anyActive = await chrome.tabs.query({ active: true });
  if (anyActive && anyActive.length > 0) {
    return anyActive[0];
  }

  const allTabs = await chrome.tabs.query({});
  return allTabs.length > 0 ? allTabs[0] : null;
}

async function getStrictTargetTab(msg) {
  if (msg.tab_id !== undefined && msg.tab_id !== null && String(msg.tab_id).trim() !== "") {
    const requestedId = Number(msg.tab_id);
    if (!Number.isInteger(requestedId) || requestedId < 1) {
      return { tab: null, error: `Invalid tab_id '${msg.tab_id}'.`, errorCode: "INVALID_TAB_ID" };
    }
    try {
      const tab = await chrome.tabs.get(requestedId);
      if (!tab || !tab.id) {
        return { tab: null, error: `Target tab ${requestedId} not found.`, errorCode: "TAB_NOT_FOUND" };
      }
      return { tab, error: null, errorCode: null };
    } catch (_) {
      return { tab: null, error: `Target tab ${requestedId} is closed or unavailable.`, errorCode: "TAB_NOT_FOUND" };
    }
  }

  const activeFocused = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (activeFocused && activeFocused.length === 1) {
    return { tab: activeFocused[0], error: null, errorCode: null };
  }
  if (activeFocused && activeFocused.length > 1) {
    return {
      tab: null,
      error: "Multiple active tabs detected in focused window; supply explicit tab_id.",
      errorCode: "AMBIGUOUS_ACTIVE_TABS",
    };
  }

  const anyActive = await chrome.tabs.query({ active: true });
  if (anyActive && anyActive.length === 1) {
    return { tab: anyActive[0], error: null, errorCode: null };
  }
  if (anyActive && anyActive.length > 1) {
    return {
      tab: null,
      error: "Ambiguous active browser tabs across multiple windows; focus target window or pass explicit tab_id.",
      errorCode: "AMBIGUOUS_ACTIVE_TABS",
    };
  }
  return { tab: null, error: "No active browser tab available.", errorCode: "NO_ACTIVE_TAB" };
}

function waitForSettled(options = {}) {
  const quietWindow = options.quietWindow || 75; // ms without mutations
  const maxTimeout = options.maxTimeout || 800;   // ms hard cap
  return new Promise((resolve) => {
    let timer = null;
    let maxTimer = null;
    let observer = null;

    const cleanup = () => {
      if (timer) clearTimeout(timer);
      if (maxTimer) clearTimeout(maxTimer);
      if (observer) {
        try { observer.disconnect(); } catch (e) {}
        observer = null;
      }
    };

    const done = () => {
      cleanup();
      // Double rAF tick to allow browser layout & paint flushing
      const raf = (typeof requestAnimationFrame === "function") ? requestAnimationFrame : (cb) => setTimeout(cb, 16);
      raf(() => {
        raf(() => resolve());
      });
    };

    try {
      const target = (typeof document !== "undefined") ? (document.body || document.documentElement) : null;
      if (!target || typeof MutationObserver === "undefined") {
        done();
        return;
      }
      observer = new MutationObserver(() => {
        clearTimeout(timer);
        timer = setTimeout(done, quietWindow);
      });
      observer.observe(target, {
        childList: true,
        subtree: true,
        attributes: true,
        characterData: true,
      });
    } catch (e) {
      done();
      return;
    }

    timer = setTimeout(done, quietWindow);
    maxTimer = setTimeout(done, maxTimeout);
  });
}

function isElementVisible(el) {
  if (!el) return false;
  if (typeof el.getBoundingClientRect === "function" && typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
    try {
      const style = window.getComputedStyle(el);
      if (style) {
        if (
          style.display === "none" ||
          style.visibility === "hidden" ||
          parseFloat(style.opacity || "1") === 0
        ) {
          return false;
        }
      }
      const rect = el.getBoundingClientRect();
      if (rect && rect.width === 0 && rect.height === 0 && el.offsetParent === null) {
        const root = typeof el.getRootNode === "function" ? el.getRootNode() : null;
        if (!root || root === document) {
          return false;
        }
      }
    } catch (_) {}
  }
  return true;
}

function clearOldLabels(root, maxDepth = 10, currentDepth = 0, seenRoots = new Set()) {
  if (!root || currentDepth > maxDepth || seenRoots.has(root)) return;
  seenRoots.add(root);
  try {
    const old = Array.from(root.querySelectorAll("[data-zelyr-id]"));
    for (const el of old) el.removeAttribute("data-zelyr-id");
  } catch (_) {}
  try {
    const all = Array.from(root.querySelectorAll("*"));
    for (const el of all) {
      if (el.shadowRoot && el.shadowRoot.mode === "open") {
        clearOldLabels(el.shadowRoot, maxDepth, currentDepth + 1, seenRoots);
      } else if (el.tagName === "IFRAME" || el.tagName === "FRAME") {
        try {
          const doc = el.contentDocument || (el.contentWindow && el.contentWindow.document);
          if (doc) clearOldLabels(doc, maxDepth, currentDepth + 1, seenRoots);
        } catch (_) {}
      }
    }
  } catch (_) {}
}

function collectInteractiveElements(root, maxDepth = 10, currentDepth = 0, seenRoots = new Set(), extraSelector = "") {
  const interactive = [];
  if (!root || currentDepth > maxDepth || seenRoots.has(root)) return interactive;
  seenRoots.add(root);

  const baseSelector = [
    "a[href]",
    "button",
    "input",
    "textarea",
    "select",
    '[role="button"]',
    '[role="link"]',
    '[role="checkbox"]',
    '[role="tab"]',
    '[role="menuitem"]',
    "[onclick]",
    '[tabindex]:not([tabindex="-1"])',
  ].join(", ");

  const selector = extraSelector ? `${baseSelector}, ${extraSelector}` : baseSelector;

  try {
    const nodes = Array.from(root.querySelectorAll(selector));
    for (const el of nodes) {
      if (isElementVisible(el)) {
        interactive.push(el);
      }
    }
  } catch (_) {}

  try {
    const allElements = Array.from(root.querySelectorAll("*"));
    for (const el of allElements) {
      if (el.shadowRoot && el.shadowRoot.mode === "open") {
        const shadowChildren = collectInteractiveElements(el.shadowRoot, maxDepth, currentDepth + 1, seenRoots, extraSelector);
        for (const child of shadowChildren) {
          interactive.push(child);
        }
      } else if (el.tagName === "IFRAME" || el.tagName === "FRAME") {
        try {
          const frameDoc = el.contentDocument || (el.contentWindow && el.contentWindow.document);
          if (frameDoc && (frameDoc.body || frameDoc.documentElement)) {
            const frameChildren = collectInteractiveElements(frameDoc, maxDepth, currentDepth + 1, seenRoots, extraSelector);
            for (const child of frameChildren) {
              interactive.push(child);
            }
          }
        } catch (e) {
          // Cross-origin SecurityError - ignore safely
        }
      }
    }
  } catch (_) {}

  return interactive;
}

function findDeepElement(root, selector, maxDepth = 10, currentDepth = 0, seenRoots = new Set()) {
  if (!root || currentDepth > maxDepth || seenRoots.has(root)) return null;
  seenRoots.add(root);

  try {
    const el = root.querySelector(selector);
    if (el) return el;
  } catch (_) {}

  try {
    const all = Array.from(root.querySelectorAll("*"));
    for (const node of all) {
      if (node.shadowRoot && node.shadowRoot.mode === "open") {
        const found = findDeepElement(node.shadowRoot, selector, maxDepth, currentDepth + 1, seenRoots);
        if (found) return found;
      } else if (node.tagName === "IFRAME" || node.tagName === "FRAME") {
        try {
          const frameDoc = node.contentDocument || (node.contentWindow && node.contentWindow.document);
          if (frameDoc) {
            const found = findDeepElement(frameDoc, selector, maxDepth, currentDepth + 1, seenRoots);
            if (found) return found;
          }
        } catch (_) {}
      }
    }
  } catch (_) {}

  return null;
}

function resolveElement(sel, elemId) {
  if (elemId == null) {
    let el = null;
    try {
      el = document.querySelector(sel);
    } catch (_) {}
    if (!el) {
      el = findDeepElement(document, sel);
    }
    if (!el) {
      return {
        element: null,
        errorResult: {
          success: false,
          error: `Element not found for selector: '${sel}'`,
          remedy_hint: "Call get_page_snapshot to refresh element IDs, or scroll_page down if the element is below the viewport.",
          allowed_actions: ["get_page_snapshot", "scroll_page"],
        },
      };
    }
    return { element: el, errorResult: null };
  }

  // Fast-Path: Query [data-zelyr-id="${elemId}"]
  const fastSelector = `[data-zelyr-id="${elemId}"]`;
  let fastNode = null;
  try {
    fastNode = document.querySelector(fastSelector);
  } catch (_) {}
  if (!fastNode) {
    fastNode = findDeepElement(document, fastSelector);
  }
  if (fastNode && fastNode.isConnected) {
    return { element: fastNode, errorResult: null };
  }

  // Stale / Detached Fallback:
  const fingerprints = (typeof window !== "undefined" && window.__zelyrFingerprints) ? window.__zelyrFingerprints : {};
  const fp = fingerprints[elemId];
  if (!fp) {
    return {
      element: null,
      errorResult: {
        success: false,
        error: `Element ID ${elemId} not found on page.`,
        remedy_hint: "Call get_page_snapshot to refresh element IDs, or scroll_page down if the element is below the viewport.",
        allowed_actions: ["get_page_snapshot", "scroll_page"],
      },
    };
  }

  const matchCandidate = (c) => {
    if (!c || !c.isConnected) return false;

    // Visibility check
    if (!isElementVisible(c)) {
      return false;
    }

    // 1. Tag
    if (fp.tag && c.tagName && c.tagName.toLowerCase() !== fp.tag.toLowerCase()) return false;
    // 2. Role
    const cRole = (typeof c.getAttribute === "function" ? c.getAttribute("role") : c.role) || "";
    if (fp.role && cRole !== fp.role) return false;
    // 3. Type
    const cType = (typeof c.getAttribute === "function" ? c.getAttribute("type") : null) || c.type || "";
    if (fp.type && cType !== fp.type) return false;
    // 4. Name
    const cName = (typeof c.getAttribute === "function" ? c.getAttribute("name") : null) || c.name || "";
    if (fp.name && cName !== fp.name) return false;

    // 5. Matching textSnippet or ariaLabel
    const cAria = (
      (typeof c.getAttribute === "function" ? (c.getAttribute("aria-label") || c.getAttribute("aria-labelledby")) : null) || ""
    ).trim().slice(0, 40);
    const cText = (c.innerText || c.textContent || "").trim().slice(0, 40);

    if (fp.ariaLabel && fp.textSnippet) {
      if (cAria !== fp.ariaLabel && cText !== fp.textSnippet) return false;
    } else if (fp.ariaLabel) {
      if (cAria !== fp.ariaLabel) return false;
    } else if (fp.textSnippet) {
      if (cText !== fp.textSnippet) return false;
    }

    return true;
  };

  const findMatches = () => {
    const extra = (fp && fp.tag) ? fp.tag : "";
    const nodes = collectInteractiveElements(document, 10, 0, new Set(), extra);
    return nodes.filter(matchCandidate);
  };

  let matches = findMatches();

  if (matches.length === 1) {
    const matchedEl = matches[0];
    matchedEl.setAttribute("data-zelyr-id", String(elemId));
    return { element: matchedEl, errorResult: null };
  }

  if (matches.length > 1) {
    return {
      element: null,
      errorResult: {
        success: false,
        error: `Ambiguous element resolution: ${matches.length} elements match fingerprint for ID ${elemId}.`,
        remedy_hint: "Call get_page_snapshot to re-index unique element IDs.",
        allowed_actions: ["get_page_snapshot"],
      },
    };
  }

  // 0 matches found: Trigger exactly one internal bounded retry: take an inline snapshot refresh, re-attempt fingerprint match once.
  try {
    const freshCandidates = collectInteractiveElements(document);
    let freshIdx = 1;
    for (const fel of freshCandidates) {
      if (freshIdx > 50) break;
      fel.setAttribute("data-zelyr-id", String(freshIdx));
      const fTag = (fel.tagName || "").toLowerCase();
      const fRole = (typeof fel.getAttribute === "function" ? fel.getAttribute("role") : fel.role) || "";
      const fType = (typeof fel.getAttribute === "function" ? fel.getAttribute("type") : null) || fel.type || "";
      const fName = (typeof fel.getAttribute === "function" ? fel.getAttribute("name") : null) || fel.name || "";
      const fAria = (typeof fel.getAttribute === "function" ? (fel.getAttribute("aria-label") || fel.getAttribute("aria-labelledby")) : null) || "";
      const fText = (fel.innerText || fel.textContent || "").trim().slice(0, 40);
      if (typeof window !== "undefined") {
        window.__zelyrFingerprints = window.__zelyrFingerprints || {};
        window.__zelyrFingerprints[freshIdx] = {
          tag: fTag,
          role: fRole,
          type: fType,
          name: fName,
          ariaLabel: fAria,
          textSnippet: fText,
        };
      }
      freshIdx++;
    }
  } catch (_) {}

  matches = findMatches();

  if (matches.length === 1) {
    const matchedEl = matches[0];
    matchedEl.setAttribute("data-zelyr-id", String(elemId));
    return { element: matchedEl, errorResult: null };
  }

  if (matches.length > 1) {
    return {
      element: null,
      errorResult: {
        success: false,
        error: `Ambiguous element resolution: ${matches.length} elements match fingerprint for ID ${elemId}.`,
        remedy_hint: "Call get_page_snapshot to re-index unique element IDs.",
        allowed_actions: ["get_page_snapshot"],
      },
    };
  }

  return {
    element: null,
    errorResult: {
      success: false,
      error: `Element ID ${elemId} not found on page.`,
      remedy_hint: "Call get_page_snapshot to refresh element IDs, or scroll_page down if the element is below the viewport.",
      allowed_actions: ["get_page_snapshot", "scroll_page"],
    },
  };
}

async function handleCommand(msg) {
  const { id, action } = msg;

  try {
    switch (action) {
      case "ping": {
        let extId = null;
        let extVersion = null;
        try {
          if (typeof chrome !== "undefined" && chrome.runtime) {
            extId = chrome.runtime.id || null;
            if (typeof chrome.runtime.getManifest === "function") {
              const mf = chrome.runtime.getManifest();
              extVersion = mf && mf.version ? String(mf.version) : null;
            }
          }
        } catch (_) {}
        sendReply({
          id: msg.id,
          action: "pong",
          success: true,
          extension_id: extId,
          extension_version: extVersion,
          transport: _replyTransports.get(msg.id) || "unknown",
        });
        return;
      }

      case "list_tabs":
      case "tabs": {
        const tabs = await chrome.tabs.query({});
        const tabList = tabs.map((t) => ({
          id: t.id,
          title: t.title || "",
          url: t.url || "",
          active: Boolean(t.active),
          windowId: t.windowId,
        }));
        sendReply({
          id,
          success: true,
          action: "list_tabs",
          tabs: tabList,
          count: tabList.length,
        });
        break;
      }

      case "switch_tab": {
        const query = (msg.query || msg.filter || msg.target || msg.title || msg.url || msg.text || "").toLowerCase().trim();
        const tabId = msg.tab_id ? Number(msg.tab_id) : null;
        const allTabs = await chrome.tabs.query({});

        let matched = null;
        if (tabId) {
          matched = allTabs.find((t) => t.id === tabId);
        } else if (query) {
          matched = allTabs.find(
            (t) =>
              (t.title && t.title.toLowerCase().includes(query)) ||
              (t.url && t.url.toLowerCase().includes(query))
          );
        }

        if (!matched) {
          const openTabs = allTabs.map((t) => ({
            id: t.id,
            title: t.title || "",
            url: t.url || "",
            active: Boolean(t.active),
          }));
          sendReply({
            id,
            success: false,
            action: "switch_tab",
            error: `No open tab matching query: '${query || tabId}'`,
            remedy_hint: `Call list_tabs to see valid targets, or open_tab with url='${query || "<url>"}' to launch it.`,
            allowed_actions: ["list_tabs", "open_tab"],
            open_tabs: openTabs,
          });
          return;
        }

        await chrome.tabs.update(matched.id, { active: true });
        if (matched.windowId && chrome.windows) {
          try {
            await chrome.windows.update(matched.windowId, { focused: true });
          } catch (_) {}
        }

        sendReply({
          id,
          success: true,
          action: "switch_tab",
          tab: {
            id: matched.id,
            title: matched.title || "",
            url: matched.url || "",
          },
        });
        break;
      }

      case "open_tab": {
        let url = (msg.url || msg.query || "about:blank").trim();
        if (url && !url.includes("://") && !url.startsWith("about:") && !url.startsWith("chrome:")) {
          url = `https://${url}`;
        }
        try {
          const tab = await chrome.tabs.create({ url, active: true });
          sendReply({
            id,
            success: true,
            action: "open_tab",
            tab_id: tab.id,
            title: tab.title || "",
            url: tab.url || url,
          });
        } catch (err) {
          sendReply({
            id,
            success: false,
            action: "open_tab",
            error: `Failed to open tab: ${err.message || String(err)}`,
          });
        }
        break;
      }

      case "navigate_url": {
        let url = (msg.url || msg.query || msg.target || "").trim();
        if (!url) {
          sendReply({ id, success: false, action: "navigate_url", error: "Missing url parameter" });
          return;
        }
        if (!url.includes("://") && !url.startsWith("about:") && !url.startsWith("chrome:")) {
          url = `https://${url}`;
        }

        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "navigate_url", error: "No target tab available to navigate" });
          return;
        }

        try {
          // Register onUpdated listener BEFORE chrome.tabs.update so fast/cached loads never miss completion.
          const waitCompletePromise = new Promise((resolve) => {
            let timer = null;
            let listener = null;

            const cleanup = () => {
              if (timer) clearTimeout(timer);
              if (listener && chrome.tabs && chrome.tabs.onUpdated && typeof chrome.tabs.onUpdated.removeListener === "function") {
                try { chrome.tabs.onUpdated.removeListener(listener); } catch (_) {}
              }
            };

            timer = setTimeout(() => {
              cleanup();
              resolve();
            }, 4000);

            listener = (updatedTabId, changeInfo) => {
              if (updatedTabId === tab.id && changeInfo.status === "complete") {
                cleanup();
                resolve();
              }
            };

            if (chrome.tabs && chrome.tabs.onUpdated && typeof chrome.tabs.onUpdated.addListener === "function") {
              try {
                chrome.tabs.onUpdated.addListener(listener);
              } catch (_) {
                cleanup();
                resolve();
              }
            } else {
              cleanup();
              resolve();
            }
          });

          await chrome.tabs.update(tab.id, { url });
          await waitCompletePromise;

          // Followed by waitForSettled in the page
          try {
            await chrome.scripting.executeScript({
              target: { tabId: tab.id },
              func: async () => {
                function waitForSettled(options = {}) {
                  const quietWindow = options.quietWindow || 75;
                  const maxTimeout = options.maxTimeout || 800;
                  return new Promise((resolve) => {
                    let timer = null;
                    let maxTimer = null;
                    let observer = null;
                    const cleanup = () => {
                      if (timer) clearTimeout(timer);
                      if (maxTimer) clearTimeout(maxTimer);
                      if (observer) {
                        try { observer.disconnect(); } catch (e) {}
                        observer = null;
                      }
                    };
                    const done = () => {
                      cleanup();
                      const raf = (typeof requestAnimationFrame === "function") ? requestAnimationFrame : (cb) => setTimeout(cb, 16);
                      raf(() => {
                        raf(() => resolve());
                      });
                    };
                    try {
                      const target = (typeof document !== "undefined") ? (document.body || document.documentElement) : null;
                      if (!target || typeof MutationObserver === "undefined") {
                        done();
                        return;
                      }
                      observer = new MutationObserver(() => {
                        clearTimeout(timer);
                        timer = setTimeout(done, quietWindow);
                      });
                      observer.observe(target, {
                        childList: true,
                        subtree: true,
                        attributes: true,
                        characterData: true,
                      });
                    } catch (e) {
                      done();
                      return;
                    }
                    timer = setTimeout(done, quietWindow);
                    maxTimer = setTimeout(done, maxTimeout);
                  });
                }
                await waitForSettled();
              },
            });
          } catch (_) {}

          let updatedTab = null;
          try {
            updatedTab = await chrome.tabs.get(tab.id);
          } catch (_) {}

          sendReply({
            id,
            success: true,
            action: "navigate_url",
            tab_id: tab.id,
            title: (updatedTab && updatedTab.title) || tab.title || "",
            url: (updatedTab && updatedTab.url) || url,
          });
        } catch (err) {
          sendReply({
            id,
            success: false,
            action: "navigate_url",
            error: `Failed to navigate tab: ${err.message || String(err)}`,
          });
        }
        break;
      }

      case "capture_tab_screenshot": {
        try {
          if (!chrome.tabs || typeof chrome.tabs.captureVisibleTab !== "function") {
            sendReply({
              id,
              success: false,
              action: "capture_tab_screenshot",
              error: "captureVisibleTab API is not supported in this browser context",
            });
            return;
          }

          const capturePromise = new Promise((resolve, reject) => {
            try {
              const res = chrome.tabs.captureVisibleTab(null, { format: "png" }, (result) => {
                if (chrome.runtime && chrome.runtime.lastError) {
                  reject(new Error(chrome.runtime.lastError.message));
                } else if (result) {
                  resolve(result);
                }
              });
              if (res && typeof res.then === "function") {
                res.then(resolve).catch(reject);
              }
            } catch (e) {
              reject(e);
            }
          });

          const dataUrl = await capturePromise;

          sendReply({
            id,
            success: true,
            action: "capture_tab_screenshot",
            format: "png",
            data_url: dataUrl,
            data_url_prefix: dataUrl ? dataUrl.slice(0, 30) : "",
            length: dataUrl ? dataUrl.length : 0,
          });
        } catch (err) {
          sendReply({
            id,
            success: false,
            action: "capture_tab_screenshot",
            error: `Failed to capture tab screenshot: ${err.message || String(err)}`,
          });
        }
        break;
      }

      case "get_active_tab": {
        try {
          let activeTabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
          if (!activeTabs || activeTabs.length === 0) {
            activeTabs = await chrome.tabs.query({ active: true });
          }
          if (!activeTabs || activeTabs.length === 0) {
            activeTabs = await chrome.tabs.query({});
          }

          if (activeTabs && activeTabs.length > 0) {
            const tab = activeTabs[0];
            sendReply({
              id,
              success: true,
              action: "get_active_tab",
              tab_id: tab.id,
              title: tab.title || "",
              url: tab.url || "",
              active: Boolean(tab.active),
            });
          } else {
            sendReply({
              id,
              success: false,
              action: "get_active_tab",
              error: "No active tab found",
            });
          }
        } catch (err) {
          sendReply({
            id,
            success: false,
            action: "get_active_tab",
            error: `Failed to get active tab: ${err.message || String(err)}`,
          });
        }
        break;
      }

      case "close_tab": {
        const tabId = msg.tab_id ? Number(msg.tab_id) : null;
        const query = (msg.query || msg.filter || msg.target || msg.title || msg.url || "").toLowerCase().trim();
        try {
          const allTabs = await chrome.tabs.query({});
          let target = null;
          if (tabId) {
            target = allTabs.find((t) => t.id === tabId);
          } else if (query) {
            target = allTabs.find(
              (t) =>
                (t.title && t.title.toLowerCase().includes(query)) ||
                (t.url && t.url.toLowerCase().includes(query))
            );
          } else {
            const activeTabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
            if (activeTabs && activeTabs.length > 0) {
              target = activeTabs[0];
            }
          }

          if (!target || !target.id) {
            sendReply({
              id,
              success: false,
              action: "close_tab",
              error: `No tab found to close matching '${query || tabId || "active"}'`,
            });
            return;
          }

          await chrome.tabs.remove(target.id);
          sendReply({
            id,
            success: true,
            action: "close_tab",
            closed_tab_id: target.id,
            title: target.title || "",
            url: target.url || "",
          });
        } catch (err) {
          sendReply({
            id,
            success: false,
            action: "close_tab",
            error: `Failed to close tab: ${err.message || String(err)}`,
          });
        }
        break;
      }

      case "click": {
        const selector = msg.selector;
        if (!selector) {
          sendReply({ id, success: false, action: "click", error: "Missing selector parameter" });
          return;
        }

        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "click", error: "No target tab available" });
          return;
        }

        const results = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: (sel) => {
            let el = null;
            try {
              el = document.querySelector(sel);
            } catch (err) {
              return {
                success: false,
                error: `Invalid CSS selector '${sel}': ${err && err.message ? err.message : String(err)}. Use standard CSS selectors or call get_page_snapshot then click_element(element_id=...).`,
              };
            }
            if (!el) {
              return { success: false, error: `Element not found for selector: '${sel}'` };
            }
            try {
              el.scrollIntoView({ behavior: "instant", block: "center" });
            } catch (_) {}
            el.click();
            return {
              success: true,
              result: `Clicked <${el.tagName.toLowerCase()}> element (${sel})`,
              tagName: el.tagName,
              dom_id: el.id,
            };
          },
          args: [selector],
        });

        const execResult = (results && results[0] && results[0].result != null) ? results[0].result : { success: false, error: "Script execution produced no result" };
        sendReply({ ...execResult, id, action: "click", selector });
        break;
      }

      case "type": {
        const selector = msg.selector;
        const text = msg.text || "";
        if (!selector) {
          sendReply({ id, success: false, action: "type", error: "Missing selector parameter" });
          return;
        }

        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "type", error: "No target tab available" });
          return;
        }

        const results = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: (sel, val) => {
            let el = null;
            try {
              el = document.querySelector(sel);
            } catch (err) {
              return {
                success: false,
                error: `Invalid CSS selector '${sel}': ${err && err.message ? err.message : String(err)}. Use standard CSS selectors or call get_page_snapshot then fill_element(element_id=...).`,
              };
            }
            if (!el) {
              return { success: false, error: `Element not found for selector: '${sel}'` };
            }
            try {
              el.focus();
            } catch (_) {}
            if ("value" in el) {
              el.value = val;
              el.dispatchEvent(new Event("input", { bubbles: true }));
              el.dispatchEvent(new Event("change", { bubbles: true }));
            } else {
              el.textContent = val;
            }
            return {
              success: true,
              result: `Typed '${val}' into <${el.tagName.toLowerCase()}>`,
              value: val,
            };
          },
          args: [selector, text],
        });

        const execResult = (results && results[0] && results[0].result != null) ? results[0].result : { success: false, error: "Script execution produced no result" };
        sendReply({ ...execResult, id, action: "type", selector });
        break;
      }

      case "get_dom":
      case "get_content": {
        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "get_dom", error: "No target tab available" });
          return;
        }

        const results = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: () => {
            return {
              title: document.title,
              url: window.location.href,
              content: document.body ? document.body.innerText.slice(0, 50000) : "",
            };
          },
        });

        const execResult = results && results[0] ? results[0].result : { success: false, error: "Script execution produced no result" };
        sendReply({ success: true, ...execResult, id, action: "get_dom" });
        break;
      }

      case "get_page_snapshot": {
        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "get_page_snapshot", error: "No target tab available" });
          return;
        }

        const results = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: () => {
            function isElementVisible(el) {
              if (!el) return false;
              if (typeof el.getBoundingClientRect === "function" && typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
                try {
                  const style = window.getComputedStyle(el);
                  if (style) {
                    if (
                      style.display === "none" ||
                      style.visibility === "hidden" ||
                      parseFloat(style.opacity || "1") === 0
                    ) {
                      return false;
                    }
                  }
                  const rect = el.getBoundingClientRect();
                  if (rect && rect.width === 0 && rect.height === 0 && el.offsetParent === null) {
                    const root = typeof el.getRootNode === "function" ? el.getRootNode() : null;
                    if (!root || root === document) {
                      return false;
                    }
                  }
                } catch (_) {}
              }
              return true;
            }

            function clearOldLabels(root, maxDepth = 10, currentDepth = 0, seenRoots = new Set()) {
              if (!root || currentDepth > maxDepth || seenRoots.has(root)) return;
              seenRoots.add(root);
              try {
                const old = Array.from(root.querySelectorAll("[data-zelyr-id]"));
                for (const el of old) el.removeAttribute("data-zelyr-id");
              } catch (_) {}
              try {
                const all = Array.from(root.querySelectorAll("*"));
                for (const el of all) {
                  if (el.shadowRoot && el.shadowRoot.mode === "open") {
                    clearOldLabels(el.shadowRoot, maxDepth, currentDepth + 1, seenRoots);
                  } else if (el.tagName === "IFRAME" || el.tagName === "FRAME") {
                    try {
                      const doc = el.contentDocument || (el.contentWindow && el.contentWindow.document);
                      if (doc) clearOldLabels(doc, maxDepth, currentDepth + 1, seenRoots);
                    } catch (_) {}
                  }
                }
              } catch (_) {}
            }

            function collectInteractiveElements(root, maxDepth = 10, currentDepth = 0, seenRoots = new Set(), extraSelector = "") {
              const interactive = [];
              if (!root || currentDepth > maxDepth || seenRoots.has(root)) return interactive;
              seenRoots.add(root);

              const baseSelector = [
                "a[href]",
                "button",
                "input",
                "textarea",
                "select",
                '[role="button"]',
                '[role="link"]',
                '[role="checkbox"]',
                '[role="tab"]',
                '[role="menuitem"]',
                "[onclick]",
                '[tabindex]:not([tabindex="-1"])',
              ].join(", ");

              const selector = extraSelector ? `${baseSelector}, ${extraSelector}` : baseSelector;

              try {
                const nodes = Array.from(root.querySelectorAll(selector));
                for (const el of nodes) {
                  if (isElementVisible(el)) {
                    interactive.push(el);
                  }
                }
              } catch (_) {}

              try {
                const allElements = Array.from(root.querySelectorAll("*"));
                for (const el of allElements) {
                  if (el.shadowRoot && el.shadowRoot.mode === "open") {
                    const shadowChildren = collectInteractiveElements(el.shadowRoot, maxDepth, currentDepth + 1, seenRoots, extraSelector);
                    for (const child of shadowChildren) {
                      interactive.push(child);
                    }
                  } else if (el.tagName === "IFRAME" || el.tagName === "FRAME") {
                    try {
                      const frameDoc = el.contentDocument || (el.contentWindow && el.contentWindow.document);
                      if (frameDoc && (frameDoc.body || frameDoc.documentElement)) {
                        const frameChildren = collectInteractiveElements(frameDoc, maxDepth, currentDepth + 1, seenRoots, extraSelector);
                        for (const child of frameChildren) {
                          interactive.push(child);
                        }
                      }
                    } catch (e) {
                      // Cross-origin SecurityError - ignore safely
                    }
                  }
                }
              } catch (_) {}

              return interactive;
            }

            // Clean up any old labels first
            clearOldLabels(document);

            window.__zelyrFingerprints = {};

            const candidates = collectInteractiveElements(document);
            const items = [];
            let index = 1;

            for (const el of candidates) {
              if (index > 50) break; // Capped at 50 most relevant elements

              if (!isElementVisible(el)) {
                continue;
              }

              // Tag element with transient attribute
              el.setAttribute("data-zelyr-id", String(index));

              const tag = (el.tagName || "").toLowerCase();
              const role = (typeof el.getAttribute === "function" ? el.getAttribute("role") : el.role) || "";
              const type = (typeof el.getAttribute === "function" ? el.getAttribute("type") : null) || el.type || "";
              const name = (typeof el.getAttribute === "function" ? el.getAttribute("name") : null) || el.name || "";
              const ariaLabel = (typeof el.getAttribute === "function" ? (el.getAttribute("aria-label") || el.getAttribute("aria-labelledby")) : null) || "";
              const textSnippet = (el.innerText || el.textContent || "").trim().slice(0, 40);

              window.__zelyrFingerprints[index] = {
                tag: tag,
                role: role,
                type: type,
                name: name,
                ariaLabel: ariaLabel,
                textSnippet: textSnippet,
              };

              const item = {
                id: index,
                tag: tag,
              };
              const domId = (typeof el.getAttribute === "function" ? (el.getAttribute("id") || "") : (el.id || "")).trim();
              if (domId && domId.length <= 40) item.dom_id = domId;
              if (domId && typeof document.querySelector === "function") {
                try {
                  const safeId = (typeof CSS !== "undefined" && typeof CSS.escape === "function") ? CSS.escape(domId) : domId.replace(/["\\]/g, "\\$&");
                  const lbl = document.querySelector(`label[for="${safeId}"]`);
                  if (lbl) {
                    const lblText = (lbl.innerText || lbl.textContent || "").trim().replace(/\s+/g, " ");
                    if (lblText) item.label = lblText.slice(0, 50);
                  }
                } catch (_) {}
              }

              if (tag === "input" || tag === "textarea") {
                if (type) item.type = type;
                if (el.placeholder) item.placeholder = el.placeholder.slice(0, 100);
                if (el.value) item.value = el.value.slice(0, 100);
                if (name && name !== domId && name.length <= 40) item.name = name;
              }

              if (ariaLabel) item.aria_label = ariaLabel.trim().slice(0, 100);

              const text = (el.innerText || el.textContent || "").trim().replace(/\s+/g, " ");
              if (text && tag !== "input") {
                item.text = text.slice(0, 100);
              }

              if (tag === "a") {
                const href = (typeof el.getAttribute === "function" ? el.getAttribute("href") : el.href) || "";
                if (href) item.href = href.slice(0, 120);
              }
              if (role) item.role = role;

              items.push(item);
              index++;
            }

            const summaryLines = items.map((it) => {
              const parts = [`[${it.id}] <${it.tag}`];
              if (it.type) parts.push(`type="${it.type}"`);
              if (it.dom_id) parts.push(`id="${it.dom_id}"`);
              if (it.placeholder) parts.push(`placeholder="${it.placeholder}"`);
              if (it.name && it.name !== it.dom_id) parts.push(`name="${it.name}"`);
              if (it.role) parts.push(`role="${it.role}"`);
              parts.push(">");
              if (it.label && !it.text && !it.aria_label) parts.push(`"${it.label}"`);
              if (it.text) parts.push(`"${it.text}"`);
              if (it.value) parts.push(`value="${it.value}"`);
              if (it.aria_label) parts.push(`(aria: "${it.aria_label}")`);
              if (it.href) parts.push(`(href: ${it.href})`);
              return parts.join(" ");
            });

            // Note any restricted cross-origin frames
            try {
              const allFrames = Array.from(document.querySelectorAll("iframe, frame"));
              for (const f of allFrames) {
                try {
                  const doc = f.contentDocument || (f.contentWindow && f.contentWindow.document);
                  if (!doc) {
                    summaryLines.push("[iframe: cross-origin restricted]");
                  }
                } catch (_) {
                  summaryLines.push("[iframe: cross-origin restricted]");
                }
              }
            } catch (_) {}

            return {
              title: document.title,
              url: window.location.href,
              elements: items,
              summary: summaryLines.join("\n"),
              count: items.length,
            };
          },
        });

        const execResult = results && results[0] ? results[0].result : { success: false, error: "Snapshot script produced no result" };
        sendReply({ success: true, ...execResult, tab_id: tab.id, id, action: "get_page_snapshot" });
        break;
      }

      case "click_element": {
        const elementId = msg.element_id != null ? Number(msg.element_id) : null;
        const selector = msg.selector || (elementId != null ? `[data-zelyr-id="${elementId}"]` : null);
        if (!selector) {
          sendReply({ id, success: false, action: "click_element", error: "Missing element_id or selector parameter" });
          return;
        }

        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "click_element", error: "No target tab available" });
          return;
        }

        const results = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: async (sel, elemId) => {
            function waitForSettled(options = {}) {
              const quietWindow = options.quietWindow || 75;
              const maxTimeout = options.maxTimeout || 800;
              return new Promise((resolve) => {
                let timer = null;
                let maxTimer = null;
                let observer = null;
                const cleanup = () => {
                  if (timer) clearTimeout(timer);
                  if (maxTimer) clearTimeout(maxTimer);
                  if (observer) {
                    try { observer.disconnect(); } catch (e) {}
                    observer = null;
                  }
                };
                const done = () => {
                  cleanup();
                  const raf = (typeof requestAnimationFrame === "function") ? requestAnimationFrame : (cb) => setTimeout(cb, 16);
                  raf(() => {
                    raf(() => resolve());
                  });
                };
                try {
                  const target = (typeof document !== "undefined") ? (document.body || document.documentElement) : null;
                  if (!target || typeof MutationObserver === "undefined") {
                    done();
                    return;
                  }
                  observer = new MutationObserver(() => {
                    clearTimeout(timer);
                    timer = setTimeout(done, quietWindow);
                  });
                  observer.observe(target, {
                    childList: true,
                    subtree: true,
                    attributes: true,
                    characterData: true,
                  });
                } catch (e) {
                  done();
                  return;
                }
                timer = setTimeout(done, quietWindow);
                maxTimer = setTimeout(done, maxTimeout);
              });
            }

            function isElementVisible(el) {
              if (!el) return false;
              if (typeof el.getBoundingClientRect === "function" && typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
                try {
                  const style = window.getComputedStyle(el);
                  if (style) {
                    if (
                      style.display === "none" ||
                      style.visibility === "hidden" ||
                      parseFloat(style.opacity || "1") === 0
                    ) {
                      return false;
                    }
                  }
                  const rect = el.getBoundingClientRect();
                  if (rect && rect.width === 0 && rect.height === 0 && el.offsetParent === null) {
                    const root = typeof el.getRootNode === "function" ? el.getRootNode() : null;
                    if (!root || root === document) {
                      return false;
                    }
                  }
                } catch (_) {}
              }
              return true;
            }

            function collectInteractiveElements(root, maxDepth = 10, currentDepth = 0, seenRoots = new Set(), extraSelector = "") {
              const interactive = [];
              if (!root || currentDepth > maxDepth || seenRoots.has(root)) return interactive;
              seenRoots.add(root);

              const baseSelector = [
                "a[href]",
                "button",
                "input",
                "textarea",
                "select",
                '[role="button"]',
                '[role="link"]',
                '[role="checkbox"]',
                '[role="tab"]',
                '[role="menuitem"]',
                "[onclick]",
                '[tabindex]:not([tabindex="-1"])',
              ].join(", ");

              const selector = extraSelector ? `${baseSelector}, ${extraSelector}` : baseSelector;

              try {
                const nodes = Array.from(root.querySelectorAll(selector));
                for (const el of nodes) {
                  if (isElementVisible(el)) {
                    interactive.push(el);
                  }
                }
              } catch (_) {}

              try {
                const allElements = Array.from(root.querySelectorAll("*"));
                for (const el of allElements) {
                  if (el.shadowRoot && el.shadowRoot.mode === "open") {
                    const shadowChildren = collectInteractiveElements(el.shadowRoot, maxDepth, currentDepth + 1, seenRoots, extraSelector);
                    for (const child of shadowChildren) {
                      interactive.push(child);
                    }
                  } else if (el.tagName === "IFRAME" || el.tagName === "FRAME") {
                    try {
                      const frameDoc = el.contentDocument || (el.contentWindow && el.contentWindow.document);
                      if (frameDoc && (frameDoc.body || frameDoc.documentElement)) {
                        const frameChildren = collectInteractiveElements(frameDoc, maxDepth, currentDepth + 1, seenRoots, extraSelector);
                        for (const child of frameChildren) {
                          interactive.push(child);
                        }
                      }
                    } catch (e) {
                      // Cross-origin SecurityError - ignore safely
                    }
                  }
                }
              } catch (_) {}

              return interactive;
            }

            function findDeepElement(root, selector, maxDepth = 10, currentDepth = 0, seenRoots = new Set()) {
              if (!root || currentDepth > maxDepth || seenRoots.has(root)) return null;
              seenRoots.add(root);

              try {
                const el = root.querySelector(selector);
                if (el) return el;
              } catch (_) {}

              try {
                const all = Array.from(root.querySelectorAll("*"));
                for (const node of all) {
                  if (node.shadowRoot && node.shadowRoot.mode === "open") {
                    const found = findDeepElement(node.shadowRoot, selector, maxDepth, currentDepth + 1, seenRoots);
                    if (found) return found;
                  } else if (node.tagName === "IFRAME" || node.tagName === "FRAME") {
                    try {
                      const frameDoc = node.contentDocument || (node.contentWindow && node.contentWindow.document);
                      if (frameDoc) {
                        const found = findDeepElement(frameDoc, selector, maxDepth, currentDepth + 1, seenRoots);
                        if (found) return found;
                      }
                    } catch (_) {}
                  }
                }
              } catch (_) {}

              return null;
            }

            function resolveElement(targetSel, targetElemId) {
              if (targetElemId == null) {
                let el = null;
                try {
                  el = document.querySelector(targetSel);
                } catch (_) {}
                if (!el) {
                  el = findDeepElement(document, targetSel);
                }
                if (!el) {
                  return {
                    element: null,
                    errorResult: {
                      success: false,
                      error: `Element not found for selector: '${targetSel}'`,
                      remedy_hint: "Call get_page_snapshot to refresh element IDs, or scroll_page down if the element is below the viewport.",
                      allowed_actions: ["get_page_snapshot", "scroll_page"],
                    },
                  };
                }
                return { element: el, errorResult: null };
              }

              // Fast-Path: Query [data-zelyr-id="${targetElemId}"]
              const fastSelector = `[data-zelyr-id="${targetElemId}"]`;
              let fastNode = null;
              try {
                fastNode = document.querySelector(fastSelector);
              } catch (_) {}
              if (!fastNode) {
                fastNode = findDeepElement(document, fastSelector);
              }
              if (fastNode && fastNode.isConnected) {
                return { element: fastNode, errorResult: null };
              }

              // Stale / Detached Fallback:
              const fingerprints = (typeof window !== "undefined" && window.__zelyrFingerprints) ? window.__zelyrFingerprints : {};
              const fp = fingerprints[targetElemId];
              if (!fp) {
                return {
                  element: null,
                  errorResult: {
                    success: false,
                    error: `Element ID ${targetElemId} not found on page.`,
                    remedy_hint: "Call get_page_snapshot to refresh element IDs, or scroll_page down if the element is below the viewport.",
                    allowed_actions: ["get_page_snapshot", "scroll_page"],
                  },
                };
              }

              const matchCandidate = (c) => {
                if (!c || !c.isConnected) return false;
                if (!isElementVisible(c)) {
                  return false;
                }

                if (fp.tag && c.tagName && c.tagName.toLowerCase() !== fp.tag.toLowerCase()) return false;
                const cRole = (typeof c.getAttribute === "function" ? c.getAttribute("role") : c.role) || "";
                if (fp.role && cRole !== fp.role) return false;
                const cType = (typeof c.getAttribute === "function" ? c.getAttribute("type") : null) || c.type || "";
                if (fp.type && cType !== fp.type) return false;
                const cName = (typeof c.getAttribute === "function" ? c.getAttribute("name") : null) || c.name || "";
                if (fp.name && cName !== fp.name) return false;

                const cAria = (
                  (typeof c.getAttribute === "function" ? (c.getAttribute("aria-label") || c.getAttribute("aria-labelledby")) : null) || ""
                ).trim().slice(0, 40);
                const cText = (c.innerText || c.textContent || "").trim().slice(0, 40);

                if (fp.ariaLabel && fp.textSnippet) {
                  if (cAria !== fp.ariaLabel && cText !== fp.textSnippet) return false;
                } else if (fp.ariaLabel) {
                  if (cAria !== fp.ariaLabel) return false;
                } else if (fp.textSnippet) {
                  if (cText !== fp.textSnippet) return false;
                }

                return true;
              };

              const findMatches = () => {
                const extra = (fp && fp.tag) ? fp.tag : "";
                const nodes = collectInteractiveElements(document, 10, 0, new Set(), extra);
                return nodes.filter(matchCandidate);
              };

              let matches = findMatches();
              if (matches.length === 1) {
                matches[0].setAttribute("data-zelyr-id", String(targetElemId));
                return { element: matches[0], errorResult: null };
              }

              if (matches.length > 1) {
                return {
                  element: null,
                  errorResult: {
                    success: false,
                    error: `Ambiguous element resolution: ${matches.length} elements match fingerprint for ID ${targetElemId}.`,
                    remedy_hint: "Call get_page_snapshot to re-index unique element IDs.",
                    allowed_actions: ["get_page_snapshot"],
                  },
                };
              }

              // 0 matches found: Trigger exactly one internal bounded retry
              try {
                const freshCandidates = collectInteractiveElements(document);
                let freshIdx = 1;
                for (const fel of freshCandidates) {
                  if (freshIdx > 50) break;
                  fel.setAttribute("data-zelyr-id", String(freshIdx));
                  const fTag = (fel.tagName || "").toLowerCase();
                  const fRole = (typeof fel.getAttribute === "function" ? fel.getAttribute("role") : fel.role) || "";
                  const fType = (typeof fel.getAttribute === "function" ? fel.getAttribute("type") : null) || fel.type || "";
                  const fName = (typeof fel.getAttribute === "function" ? fel.getAttribute("name") : null) || fel.name || "";
                  const fAria = (typeof fel.getAttribute === "function" ? (fel.getAttribute("aria-label") || fel.getAttribute("aria-labelledby")) : null) || "";
                  const fText = (fel.innerText || fel.textContent || "").trim().slice(0, 40);
                  if (typeof window !== "undefined") {
                    window.__zelyrFingerprints = window.__zelyrFingerprints || {};
                    window.__zelyrFingerprints[freshIdx] = {
                      tag: fTag,
                      role: fRole,
                      type: fType,
                      name: fName,
                      ariaLabel: fAria,
                      textSnippet: fText,
                    };
                  }
                  freshIdx++;
                }
              } catch (_) {}

              matches = findMatches();
              if (matches.length === 1) {
                matches[0].setAttribute("data-zelyr-id", String(targetElemId));
                return { element: matches[0], errorResult: null };
              }

              if (matches.length > 1) {
                return {
                  element: null,
                  errorResult: {
                    success: false,
                    error: `Ambiguous element resolution: ${matches.length} elements match fingerprint for ID ${targetElemId}.`,
                    remedy_hint: "Call get_page_snapshot to re-index unique element IDs.",
                    allowed_actions: ["get_page_snapshot"],
                  },
                };
              }

              return {
                element: null,
                errorResult: {
                  success: false,
                  error: `Element ID ${targetElemId} not found on page.`,
                  remedy_hint: "Call get_page_snapshot to refresh element IDs, or scroll_page down if the element is below the viewport.",
                  allowed_actions: ["get_page_snapshot", "scroll_page"],
                },
              };
            }

            const { element: el, errorResult } = resolveElement(sel, elemId);
            if (!el) {
              return errorResult;
            }

            try {
              el.scrollIntoView({ behavior: "instant", block: "center" });
            } catch (_) {}
            try {
              el.focus();
            } catch (_) {}

            // Visual Action Highlighting: 400ms high-contrast outline
            try {
              const origOutline = el.style.outline;
              const origBoxShadow = el.style.boxShadow;
              el.style.outline = "3px solid #7aa2f7";
              el.style.boxShadow = "0 0 10px rgba(122, 162, 247, 0.8)";
              setTimeout(() => {
                try {
                  el.style.outline = origOutline || "";
                  el.style.boxShadow = origBoxShadow || "";
                } catch (_) {}
              }, 400);
            } catch (_) {}

            const clickedId = elemId != null ? elemId : (el.getAttribute("data-zelyr-id") ? Number(el.getAttribute("data-zelyr-id")) : null);
            const clickedTag = el.tagName;
            const clickedText = (el.innerText || el.textContent || "").trim().slice(0, 100);
            const anchorEl = typeof el.closest === "function" ? el.closest("a[href]") : null;
            const hrefAttr = anchorEl ? (anchorEl.getAttribute("href") || "").trim() : "";
            const isCrossDocNav = Boolean(hrefAttr && !hrefAttr.startsWith("#") && !hrefAttr.toLowerCase().startsWith("javascript:"));

            el.click();

            // Skip post-click async settlement on cross-document navigation links so page unload does not void the result
            if (!isCrossDocNav) {
              await waitForSettled();
            }

            return {
              success: true,
              clicked_id: clickedId,
              tag: clickedTag,
              text: clickedText,
              url: window.location.href,
              title: document.title,
            };
          },
          args: [selector, elementId],
        });

        const execResult = (results && results[0] && results[0].result != null) ? results[0].result : { success: false, error: "Click script execution produced no result" };
        sendReply({ ...execResult, tab_id: tab.id, id, action: "click_element" });
        break;
      }

      case "fill_element": {
        const elementId = msg.element_id != null ? Number(msg.element_id) : null;
        const selector = msg.selector || (elementId != null ? `[data-zelyr-id="${elementId}"]` : null);
        const text = msg.text || "";
        const submit = Boolean(msg.submit);

        if (!selector) {
          sendReply({ id, success: false, action: "fill_element", error: "Missing element_id or selector parameter" });
          return;
        }

        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "fill_element", error: "No target tab available" });
          return;
        }

        const results = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: async (sel, val, doSubmit, elemId) => {
            function waitForSettled(options = {}) {
              const quietWindow = options.quietWindow || 75;
              const maxTimeout = options.maxTimeout || 800;
              return new Promise((resolve) => {
                let timer = null;
                let maxTimer = null;
                let observer = null;
                const cleanup = () => {
                  if (timer) clearTimeout(timer);
                  if (maxTimer) clearTimeout(maxTimer);
                  if (observer) {
                    try { observer.disconnect(); } catch (e) {}
                    observer = null;
                  }
                };
                const done = () => {
                  cleanup();
                  const raf = (typeof requestAnimationFrame === "function") ? requestAnimationFrame : (cb) => setTimeout(cb, 16);
                  raf(() => {
                    raf(() => resolve());
                  });
                };
                try {
                  const target = (typeof document !== "undefined") ? (document.body || document.documentElement) : null;
                  if (!target || typeof MutationObserver === "undefined") {
                    done();
                    return;
                  }
                  observer = new MutationObserver(() => {
                    clearTimeout(timer);
                    timer = setTimeout(done, quietWindow);
                  });
                  observer.observe(target, {
                    childList: true,
                    subtree: true,
                    attributes: true,
                    characterData: true,
                  });
                } catch (e) {
                  done();
                  return;
                }
                timer = setTimeout(done, quietWindow);
                maxTimer = setTimeout(done, maxTimeout);
              });
            }

            function isElementVisible(el) {
              if (!el) return false;
              if (typeof el.getBoundingClientRect === "function" && typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
                try {
                  const style = window.getComputedStyle(el);
                  if (style) {
                    if (
                      style.display === "none" ||
                      style.visibility === "hidden" ||
                      parseFloat(style.opacity || "1") === 0
                    ) {
                      return false;
                    }
                  }
                  const rect = el.getBoundingClientRect();
                  if (rect && rect.width === 0 && rect.height === 0 && el.offsetParent === null) {
                    const root = typeof el.getRootNode === "function" ? el.getRootNode() : null;
                    if (!root || root === document) {
                      return false;
                    }
                  }
                } catch (_) {}
              }
              return true;
            }

            function collectInteractiveElements(root, maxDepth = 10, currentDepth = 0, seenRoots = new Set(), extraSelector = "") {
              const interactive = [];
              if (!root || currentDepth > maxDepth || seenRoots.has(root)) return interactive;
              seenRoots.add(root);

              const baseSelector = [
                "a[href]",
                "button",
                "input",
                "textarea",
                "select",
                '[role="button"]',
                '[role="link"]',
                '[role="checkbox"]',
                '[role="tab"]',
                '[role="menuitem"]',
                "[onclick]",
                '[tabindex]:not([tabindex="-1"])',
              ].join(", ");

              const selector = extraSelector ? `${baseSelector}, ${extraSelector}` : baseSelector;

              try {
                const nodes = Array.from(root.querySelectorAll(selector));
                for (const el of nodes) {
                  if (isElementVisible(el)) {
                    interactive.push(el);
                  }
                }
              } catch (_) {}

              try {
                const allElements = Array.from(root.querySelectorAll("*"));
                for (const el of allElements) {
                  if (el.shadowRoot && el.shadowRoot.mode === "open") {
                    const shadowChildren = collectInteractiveElements(el.shadowRoot, maxDepth, currentDepth + 1, seenRoots, extraSelector);
                    for (const child of shadowChildren) {
                      interactive.push(child);
                    }
                  } else if (el.tagName === "IFRAME" || el.tagName === "FRAME") {
                    try {
                      const frameDoc = el.contentDocument || (el.contentWindow && el.contentWindow.document);
                      if (frameDoc && (frameDoc.body || frameDoc.documentElement)) {
                        const frameChildren = collectInteractiveElements(frameDoc, maxDepth, currentDepth + 1, seenRoots, extraSelector);
                        for (const child of frameChildren) {
                          interactive.push(child);
                        }
                      }
                    } catch (e) {
                      // Cross-origin SecurityError - ignore safely
                    }
                  }
                }
              } catch (_) {}

              return interactive;
            }

            function findDeepElement(root, selector, maxDepth = 10, currentDepth = 0, seenRoots = new Set()) {
              if (!root || currentDepth > maxDepth || seenRoots.has(root)) return null;
              seenRoots.add(root);

              try {
                const el = root.querySelector(selector);
                if (el) return el;
              } catch (_) {}

              try {
                const all = Array.from(root.querySelectorAll("*"));
                for (const node of all) {
                  if (node.shadowRoot && node.shadowRoot.mode === "open") {
                    const found = findDeepElement(node.shadowRoot, selector, maxDepth, currentDepth + 1, seenRoots);
                    if (found) return found;
                  } else if (node.tagName === "IFRAME" || node.tagName === "FRAME") {
                    try {
                      const frameDoc = node.contentDocument || (node.contentWindow && node.contentWindow.document);
                      if (frameDoc) {
                        const found = findDeepElement(frameDoc, selector, maxDepth, currentDepth + 1, seenRoots);
                        if (found) return found;
                      }
                    } catch (_) {}
                  }
                }
              } catch (_) {}

              return null;
            }

            function resolveElement(targetSel, targetElemId) {
              if (targetElemId == null) {
                let el = null;
                try {
                  el = document.querySelector(targetSel);
                } catch (_) {}
                if (!el) {
                  el = findDeepElement(document, targetSel);
                }
                if (!el) {
                  return {
                    element: null,
                    errorResult: {
                      success: false,
                      error: `Element not found for selector: '${targetSel}'`,
                      remedy_hint: "Call get_page_snapshot to refresh element IDs, or scroll_page down if the element is below the viewport.",
                      allowed_actions: ["get_page_snapshot", "scroll_page"],
                    },
                  };
                }
                return { element: el, errorResult: null };
              }

              // Fast-Path: Query [data-zelyr-id="${targetElemId}"]
              const fastSelector = `[data-zelyr-id="${targetElemId}"]`;
              let fastNode = null;
              try {
                fastNode = document.querySelector(fastSelector);
              } catch (_) {}
              if (!fastNode) {
                fastNode = findDeepElement(document, fastSelector);
              }
              if (fastNode && fastNode.isConnected) {
                return { element: fastNode, errorResult: null };
              }

              // Stale / Detached Fallback:
              const fingerprints = (typeof window !== "undefined" && window.__zelyrFingerprints) ? window.__zelyrFingerprints : {};
              const fp = fingerprints[targetElemId];
              if (!fp) {
                return {
                  element: null,
                  errorResult: {
                    success: false,
                    error: `Element ID ${targetElemId} not found on page.`,
                    remedy_hint: "Call get_page_snapshot to refresh element IDs, or scroll_page down if the element is below the viewport.",
                    allowed_actions: ["get_page_snapshot", "scroll_page"],
                  },
                };
              }

              const matchCandidate = (c) => {
                if (!c || !c.isConnected) return false;
                if (!isElementVisible(c)) {
                  return false;
                }

                if (fp.tag && c.tagName && c.tagName.toLowerCase() !== fp.tag.toLowerCase()) return false;
                const cRole = (typeof c.getAttribute === "function" ? c.getAttribute("role") : c.role) || "";
                if (fp.role && cRole !== fp.role) return false;
                const cType = (typeof c.getAttribute === "function" ? c.getAttribute("type") : null) || c.type || "";
                if (fp.type && cType !== fp.type) return false;
                const cName = (typeof c.getAttribute === "function" ? c.getAttribute("name") : null) || c.name || "";
                if (fp.name && cName !== fp.name) return false;

                const cAria = (
                  (typeof c.getAttribute === "function" ? (c.getAttribute("aria-label") || c.getAttribute("aria-labelledby")) : null) || ""
                ).trim().slice(0, 40);
                const cText = (c.innerText || c.textContent || "").trim().slice(0, 40);

                if (fp.ariaLabel && fp.textSnippet) {
                  if (cAria !== fp.ariaLabel && cText !== fp.textSnippet) return false;
                } else if (fp.ariaLabel) {
                  if (cAria !== fp.ariaLabel) return false;
                } else if (fp.textSnippet) {
                  if (cText !== fp.textSnippet) return false;
                }

                return true;
              };

              const findMatches = () => {
                const extra = (fp && fp.tag) ? fp.tag : "";
                const nodes = collectInteractiveElements(document, 10, 0, new Set(), extra);
                return nodes.filter(matchCandidate);
              };

              let matches = findMatches();
              if (matches.length === 1) {
                matches[0].setAttribute("data-zelyr-id", String(targetElemId));
                return { element: matches[0], errorResult: null };
              }

              if (matches.length > 1) {
                return {
                  element: null,
                  errorResult: {
                    success: false,
                    error: `Ambiguous element resolution: ${matches.length} elements match fingerprint for ID ${targetElemId}.`,
                    remedy_hint: "Call get_page_snapshot to re-index unique element IDs.",
                    allowed_actions: ["get_page_snapshot"],
                  },
                };
              }

              // 0 matches found: Trigger exactly one internal bounded retry
              try {
                const freshCandidates = collectInteractiveElements(document);
                let freshIdx = 1;
                for (const fel of freshCandidates) {
                  if (freshIdx > 50) break;
                  fel.setAttribute("data-zelyr-id", String(freshIdx));
                  const fTag = (fel.tagName || "").toLowerCase();
                  const fRole = (typeof fel.getAttribute === "function" ? fel.getAttribute("role") : fel.role) || "";
                  const fType = (typeof fel.getAttribute === "function" ? fel.getAttribute("type") : null) || fel.type || "";
                  const fName = (typeof fel.getAttribute === "function" ? fel.getAttribute("name") : null) || fel.name || "";
                  const fAria = (typeof fel.getAttribute === "function" ? (fel.getAttribute("aria-label") || fel.getAttribute("aria-labelledby")) : null) || "";
                  const fText = (fel.innerText || fel.textContent || "").trim().slice(0, 40);
                  if (typeof window !== "undefined") {
                    window.__zelyrFingerprints = window.__zelyrFingerprints || {};
                    window.__zelyrFingerprints[freshIdx] = {
                      tag: fTag,
                      role: fRole,
                      type: fType,
                      name: fName,
                      ariaLabel: fAria,
                      textSnippet: fText,
                    };
                  }
                  freshIdx++;
                }
              } catch (_) {}

              matches = findMatches();
              if (matches.length === 1) {
                matches[0].setAttribute("data-zelyr-id", String(targetElemId));
                return { element: matches[0], errorResult: null };
              }

              if (matches.length > 1) {
                return {
                  element: null,
                  errorResult: {
                    success: false,
                    error: `Ambiguous element resolution: ${matches.length} elements match fingerprint for ID ${targetElemId}.`,
                    remedy_hint: "Call get_page_snapshot to re-index unique element IDs.",
                    allowed_actions: ["get_page_snapshot"],
                  },
                };
              }

              return {
                element: null,
                errorResult: {
                  success: false,
                  error: `Element ID ${targetElemId} not found on page.`,
                  remedy_hint: "Call get_page_snapshot to refresh element IDs, or scroll_page down if the element is below the viewport.",
                  allowed_actions: ["get_page_snapshot", "scroll_page"],
                },
              };
            }

            const { element: el, errorResult } = resolveElement(sel, elemId);
            if (!el) {
              return errorResult;
            }

            try {
              el.scrollIntoView({ behavior: "instant", block: "center" });
            } catch (_) {}
            try {
              el.focus();
            } catch (_) {}

            const tag = el.tagName.toLowerCase();
            let currentVal = val;

            if (tag === "select") {
              const options = Array.from(el.options || []);
              const lowerVal = String(val).toLowerCase().trim();
              const matchedOpt = options.find((opt) =>
                (opt.value && opt.value.toLowerCase().trim() === lowerVal) ||
                (opt.text && opt.text.toLowerCase().trim() === lowerVal) ||
                (opt.text && opt.text.toLowerCase().trim().includes(lowerVal)) ||
                (opt.value && opt.value.toLowerCase().trim().includes(lowerVal))
              );
              if (matchedOpt) {
                el.value = matchedOpt.value;
                currentVal = el.value;
              } else if (val) {
                el.value = val;
                currentVal = el.value;
              }
              el.dispatchEvent(new Event("input", { bubbles: true }));
              el.dispatchEvent(new Event("change", { bubbles: true }));
            } else if (tag === "input" && (el.type === "checkbox" || el.type === "radio")) {
              const lowerVal = String(val).toLowerCase().trim();
              if (lowerVal === "true" || lowerVal === "1" || lowerVal === "check" || lowerVal === "checked") {
                el.checked = true;
              } else if (lowerVal === "false" || lowerVal === "0" || lowerVal === "uncheck" || lowerVal === "unchecked") {
                el.checked = false;
              } else {
                el.checked = !el.checked;
              }
              currentVal = el.checked;
              el.dispatchEvent(new Event("input", { bubbles: true }));
              el.dispatchEvent(new Event("change", { bubbles: true }));
            } else if ("value" in el) {
              // Use native prototype setter when available so React/Vue controlled inputs receive updates
              const proto = tag === "textarea"
                ? (typeof HTMLTextAreaElement !== "undefined" ? HTMLTextAreaElement.prototype : null)
                : (typeof HTMLInputElement !== "undefined" ? HTMLInputElement.prototype : null);
              const desc = proto ? Object.getOwnPropertyDescriptor(proto, "value") : null;
              if (desc && typeof desc.set === "function") {
                desc.set.call(el, val);
              } else {
                el.value = val;
              }
              el.dispatchEvent(new Event("input", { bubbles: true }));
              el.dispatchEvent(new Event("change", { bubbles: true }));
            } else {
              // Rich-text / contenteditable editors (e.g. Gemini Quill, ProseMirror)
              // ignore raw textContent assignment; focus + execCommand("insertText") first.
              try { el.focus(); } catch (_) {}
              let inserted = false;
              if (el.isContentEditable || el.getAttribute("contenteditable") !== null) {
                try {
                  const sel = window.getSelection ? window.getSelection() : null;
                  if (sel && document.createRange) {
                    const range = document.createRange();
                    range.selectNodeContents(el);
                    sel.removeAllRanges();
                    sel.addRange(range);
                  }
                  if (typeof document.execCommand === "function") {
                    inserted = document.execCommand("insertText", false, val);
                  }
                } catch (_) {
                  inserted = false;
                }
              }
              if (!inserted) {
                try {
                  el.dispatchEvent(new InputEvent("beforeinput", {
                    bubbles: true,
                    cancelable: true,
                    inputType: "insertText",
                    data: val,
                  }));
                } catch (_) {}
                el.textContent = val;
              }
              try {
                el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: val }));
              } catch (_) {
                el.dispatchEvent(new Event("input", { bubbles: true }));
              }
              el.dispatchEvent(new Event("change", { bubbles: true }));
            }

            let submitted = false;
            if (doSubmit) {
              if (el.form && typeof el.form.requestSubmit === "function") {
                try {
                  el.form.requestSubmit();
                  submitted = true;
                } catch (_) {
                  try {
                    el.form.submit();
                    submitted = true;
                  } catch (_) {}
                }
              } else if (el.form && typeof el.form.submit === "function") {
                try {
                  el.form.submit();
                  submitted = true;
                } catch (_) {}
              }
              if (!submitted) {
                const enterEvent = new KeyboardEvent("keydown", {
                  bubbles: true,
                  cancelable: true,
                  key: "Enter",
                  code: "Enter",
                  keyCode: 13,
                  which: 13,
                });
                el.dispatchEvent(enterEvent);
                submitted = true;
              }
            }

            // Await DOM settlement before completing
            await waitForSettled();

            const id = elemId != null ? elemId : (el.getAttribute("data-zelyr-id") ? Number(el.getAttribute("data-zelyr-id")) : null);
            return {
              success: true,
              element_id: id,
              element_type: tag,
              value: currentVal,
              text: val,
              submitted: submitted,
              url: window.location.href,
              title: document.title,
            };
          },
          args: [selector, text, submit, elementId],
        });

        const execResult = (results && results[0] && results[0].result != null) ? results[0].result : { success: false, error: "Fill script execution produced no result" };
        sendReply({ ...execResult, tab_id: tab.id, id, action: "fill_element" });
        break;
      }

      case "scroll_page": {
        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "scroll_page", error: "No target tab available" });
          return;
        }

        const direction = (msg.direction || "down").toLowerCase();
        const amount = Number(msg.amount) || 600;
        const reSnapshot = Boolean(msg.re_snapshot || msg.snapshot);

        const results = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: (dir, amt, doSnapshot) => {
            const initialY = window.scrollY;
            if (dir === "top") {
              window.scrollTo({ top: 0, behavior: "instant" });
            } else if (dir === "bottom") {
              window.scrollTo({ top: document.body ? document.body.scrollHeight : 10000, behavior: "instant" });
            } else if (dir === "up") {
              window.scrollBy({ top: -amt, behavior: "instant" });
            } else {
              window.scrollBy({ top: amt, behavior: "instant" });
            }

            const docHeight = Math.max(
              document.body ? document.body.scrollHeight : 0,
              document.documentElement ? document.documentElement.scrollHeight : 0
            );

            const scrollData = {
              success: true,
              scrollY: window.scrollY,
              scrollX: window.scrollX,
              innerHeight: window.innerHeight,
              scrollHeight: docHeight,
              deltaY: window.scrollY - initialY,
              direction: dir,
            };

            if (doSnapshot) {
              function isElementVisible(el) {
                if (!el) return false;
                if (typeof el.getBoundingClientRect === "function" && typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
                  try {
                    const style = window.getComputedStyle(el);
                    if (style) {
                      if (
                        style.display === "none" ||
                        style.visibility === "hidden" ||
                        parseFloat(style.opacity || "1") === 0
                      ) {
                        return false;
                      }
                    }
                    const rect = el.getBoundingClientRect();
                    if (rect && rect.width === 0 && rect.height === 0 && el.offsetParent === null) {
                      const root = typeof el.getRootNode === "function" ? el.getRootNode() : null;
                      if (!root || root === document) {
                        return false;
                      }
                    }
                  } catch (_) {}
                }
                return true;
              }

              function clearOldLabels(root, maxDepth = 10, currentDepth = 0, seenRoots = new Set()) {
                if (!root || currentDepth > maxDepth || seenRoots.has(root)) return;
                seenRoots.add(root);
                try {
                  const old = Array.from(root.querySelectorAll("[data-zelyr-id]"));
                  for (const el of old) el.removeAttribute("data-zelyr-id");
                } catch (_) {}
                try {
                  const all = Array.from(root.querySelectorAll("*"));
                  for (const el of all) {
                    if (el.shadowRoot && el.shadowRoot.mode === "open") {
                      clearOldLabels(el.shadowRoot, maxDepth, currentDepth + 1, seenRoots);
                    } else if (el.tagName === "IFRAME" || el.tagName === "FRAME") {
                      try {
                        const doc = el.contentDocument || (el.contentWindow && el.contentWindow.document);
                        if (doc) clearOldLabels(doc, maxDepth, currentDepth + 1, seenRoots);
                      } catch (_) {}
                    }
                  }
                } catch (_) {}
              }

              function collectInteractiveElements(root, maxDepth = 10, currentDepth = 0, seenRoots = new Set(), extraSelector = "") {
                const interactive = [];
                if (!root || currentDepth > maxDepth || seenRoots.has(root)) return interactive;
                seenRoots.add(root);

                const baseSelector = [
                  "a[href]",
                  "button",
                  "input",
                  "textarea",
                  "select",
                  '[role="button"]',
                  '[role="link"]',
                  '[role="checkbox"]',
                  '[role="tab"]',
                  '[role="menuitem"]',
                  "[onclick]",
                  '[tabindex]:not([tabindex="-1"])',
                ].join(", ");

                const selector = extraSelector ? `${baseSelector}, ${extraSelector}` : baseSelector;

                try {
                  const nodes = Array.from(root.querySelectorAll(selector));
                  for (const el of nodes) {
                    if (isElementVisible(el)) {
                      interactive.push(el);
                    }
                  }
                } catch (_) {}

                try {
                  const allElements = Array.from(root.querySelectorAll("*"));
                  for (const el of allElements) {
                    if (el.shadowRoot && el.shadowRoot.mode === "open") {
                      const shadowChildren = collectInteractiveElements(el.shadowRoot, maxDepth, currentDepth + 1, seenRoots, extraSelector);
                      for (const child of shadowChildren) {
                        interactive.push(child);
                      }
                    } else if (el.tagName === "IFRAME" || el.tagName === "FRAME") {
                      try {
                        const frameDoc = el.contentDocument || (el.contentWindow && el.contentWindow.document);
                        if (frameDoc && (frameDoc.body || frameDoc.documentElement)) {
                          const frameChildren = collectInteractiveElements(frameDoc, maxDepth, currentDepth + 1, seenRoots, extraSelector);
                          for (const child of frameChildren) {
                            interactive.push(child);
                          }
                        }
                      } catch (e) {
                        // Cross-origin SecurityError - ignore safely
                      }
                    }
                  }
                } catch (_) {}

                return interactive;
              }

              clearOldLabels(document);
              window.__zelyrFingerprints = {};

              const candidates = collectInteractiveElements(document);
              const items = [];
              let index = 1;

              for (const el of candidates) {
                if (index > 50) break;
                if (!isElementVisible(el)) continue;

                el.setAttribute("data-zelyr-id", String(index));
                const tag = (el.tagName || "").toLowerCase();
                const role = (typeof el.getAttribute === "function" ? el.getAttribute("role") : el.role) || "";
                const type = (typeof el.getAttribute === "function" ? el.getAttribute("type") : null) || el.type || "";
                const name = (typeof el.getAttribute === "function" ? el.getAttribute("name") : null) || el.name || "";
                const ariaLabel = (typeof el.getAttribute === "function" ? (el.getAttribute("aria-label") || el.getAttribute("aria-labelledby")) : null) || "";
                const textSnippet = (el.innerText || el.textContent || "").trim().slice(0, 40);

                window.__zelyrFingerprints[index] = {
                  tag,
                  role,
                  type,
                  name,
                  ariaLabel,
                  textSnippet,
                };

                const item = { id: index, tag };
                const domId = (typeof el.getAttribute === "function" ? (el.getAttribute("id") || "") : (el.id || "")).trim();
                if (domId && domId.length <= 40) item.dom_id = domId;
                if (domId && typeof document.querySelector === "function") {
                  try {
                    const safeId = (typeof CSS !== "undefined" && typeof CSS.escape === "function") ? CSS.escape(domId) : domId.replace(/["\\]/g, "\\$&");
                    const lbl = document.querySelector(`label[for="${safeId}"]`);
                    if (lbl) {
                      const lblText = (lbl.innerText || lbl.textContent || "").trim().replace(/\s+/g, " ");
                      if (lblText) item.label = lblText.slice(0, 50);
                    }
                  } catch (_) {}
                }
                if (tag === "input" || tag === "textarea") {
                  if (type) item.type = type;
                  if (el.placeholder) item.placeholder = el.placeholder.slice(0, 100);
                  if (el.value) item.value = el.value.slice(0, 100);
                  if (name && name !== domId && name.length <= 40) item.name = name;
                }
                if (ariaLabel) item.aria_label = ariaLabel.trim().slice(0, 100);
                const text = (el.innerText || el.textContent || "").trim().replace(/\s+/g, " ");
                if (text && tag !== "input") item.text = text.slice(0, 100);
                if (tag === "a") {
                  const href = (typeof el.getAttribute === "function" ? el.getAttribute("href") : el.href) || "";
                  if (href) item.href = href.slice(0, 120);
                }
                if (role) item.role = role;
                items.push(item);
                index++;
              }

              const summaryLines = items.map((it) => {
                const parts = [`[${it.id}] <${it.tag}`];
                if (it.type) parts.push(`type="${it.type}"`);
                if (it.dom_id) parts.push(`id="${it.dom_id}"`);
                if (it.placeholder) parts.push(`placeholder="${it.placeholder}"`);
                if (it.name && it.name !== it.dom_id) parts.push(`name="${it.name}"`);
                if (it.role) parts.push(`role="${it.role}"`);
                parts.push(">");
                if (it.label && !it.text && !it.aria_label) parts.push(`"${it.label}"`);
                if (it.text) parts.push(`"${it.text}"`);
                if (it.value) parts.push(`value="${it.value}"`);
                if (it.aria_label) parts.push(`(aria: "${it.aria_label}")`);
                if (it.href) parts.push(`(href: ${it.href})`);
                return parts.join(" ");
              });

              try {
                const allFrames = Array.from(document.querySelectorAll("iframe, frame"));
                for (const f of allFrames) {
                  try {
                    const doc = f.contentDocument || (f.contentWindow && f.contentWindow.document);
                    if (!doc) summaryLines.push("[iframe: cross-origin restricted]");
                  } catch (_) {
                    summaryLines.push("[iframe: cross-origin restricted]");
                  }
                }
              } catch (_) {}

              scrollData.elements = items;
              scrollData.summary = summaryLines.join("\n");
              scrollData.count = items.length;
            }

            return scrollData;
          },
          args: [direction, amount, reSnapshot],
        });

        const execResult = results && results[0] ? results[0].result : { success: false, error: "Scroll execution produced no result" };
        sendReply({ ...execResult, id, action: "scroll_page" });
        break;
      }

      case "extract_page_content": {
        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "extract_page_content", error: "No target tab available" });
          return;
        }

        const mode = (msg.mode || "readable").toLowerCase();
        const maxChars = Number(msg.max_chars) || 4000;

        const results = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: (extractMode, maxBudget) => {
            const mainRoot = document.querySelector("article, main, [role='main'], #content, .content, .post-content") || document.body;
            if (!mainRoot) {
              return { success: false, error: "No document body available" };
            }

            const clone = mainRoot.cloneNode(true);
            const noiseSelectors = [
              "script",
              "style",
              "noscript",
              "svg",
              "iframe",
              "nav",
              "footer",
              "header",
              "form",
              "[role='navigation']",
              "[role='banner']",
              "[role='complementary']",
              "[aria-hidden='true']",
              ".cookie",
              ".cookie-banner",
              ".cookies",
              "[id*='cookie']",
              "[class*='cookie']",
              "[id*='consent']",
              "[class*='consent']",
              ".popup",
              ".modal",
              ".advert",
              ".ad",
              "[class*='advertisement']",
            ];
            try {
              const toRemove = clone.querySelectorAll(noiseSelectors.join(", "));
              for (const el of toRemove) {
                el.remove();
              }
            } catch (_) {}

            function domToMarkdown(node) {
              if (node.nodeType === Node.TEXT_NODE) {
                return node.nodeValue.replace(/\s+/g, " ");
              }
              if (node.nodeType !== Node.ELEMENT_NODE) {
                return "";
              }

              const tag = node.tagName.toLowerCase();
              let childText = "";
              for (const child of node.childNodes) {
                childText += domToMarkdown(child);
              }
              childText = childText.trim();

              if (!childText && !["hr", "br", "img"].includes(tag)) {
                return "";
              }

              switch (tag) {
                case "h1":
                  return `\n\n# ${childText}\n\n`;
                case "h2":
                  return `\n\n## ${childText}\n\n`;
                case "h3":
                  return `\n\n### ${childText}\n\n`;
                case "h4":
                case "h5":
                case "h6":
                  return `\n\n#### ${childText}\n\n`;
                case "p":
                  return `\n\n${childText}\n\n`;
                case "li":
                  return `\n- ${childText}`;
                case "ul":
                case "ol":
                  return `\n\n${childText}\n\n`;
                case "pre":
                case "code":
                  if (tag === "pre" || (node.parentElement && node.parentElement.tagName.toLowerCase() !== "pre")) {
                    return `\n\`\`\`\n${node.innerText || childText}\n\`\`\`\n`;
                  }
                  return `\`${childText}\``;
                case "blockquote":
                  return `\n> ${childText.replace(/\n/g, "\n> ")}\n\n`;
                case "a": {
                  const href = node.getAttribute("href");
                  if (href && !href.startsWith("javascript:")) {
                    return `[${childText}](${href})`;
                  }
                  return childText;
                }
                case "strong":
                case "b":
                  return `**${childText}**`;
                case "em":
                case "i":
                  return `*${childText}*`;
                case "br":
                  return "\n";
                case "hr":
                  return "\n---\n";
                default:
                  if (["div", "section", "article", "main", "table", "tr"].includes(tag)) {
                    return `\n${childText}\n`;
                  }
                  return ` ${childText} `;
              }
            }

            let markdown = domToMarkdown(clone);
            markdown = markdown
              .replace(/[ \t]+/g, " ")
              .replace(/\n\s*\n\s*\n+/g, "\n\n")
              .trim();

            let truncated = false;
            if (markdown.length > maxBudget) {
              markdown = markdown.slice(0, maxBudget) + "\n\n[... content truncated for context budget]";
              truncated = true;
            }

            return {
              success: true,
              title: document.title,
              url: window.location.href,
              content: markdown,
              length: markdown.length,
              truncated,
            };
          },
          args: [mode, maxChars],
        });

        const execResult = results && results[0] ? results[0].result : { success: false, error: "Content extraction script produced no result" };
        sendReply({ ...execResult, tab_id: tab.id, id, action: "extract_page_content" });
        break;
      }

      case "evaluate_script": {
        const expression = msg.expression || msg.script || msg.code || "";
        if (!expression) {
          sendReply({ id, success: false, action: "evaluate_script", error: "Missing expression parameter" });
          return;
        }

        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "evaluate_script", error: "No target tab available" });
          return;
        }

        try {
          const results = await chrome.scripting.executeScript({
            target: { tabId: tab.id },
            func: (codeStr) => {
              try {
                const res = window.eval(codeStr);
                return { success: true, result: res };
              } catch (evalErr) {
                return { success: false, error: evalErr.message || String(evalErr) };
              }
            },
            args: [expression],
          });

          const execResult = results && results[0] ? results[0].result : { success: false, error: "Script execution produced no result" };
          sendReply({ ...execResult, id, action: "evaluate_script" });
        } catch (err) {
          sendReply({ id, success: false, action: "evaluate_script", error: `Failed to evaluate script: ${err.message || String(err)}` });
        }
        break;
      }

      case "duplicate_tab": {
        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "duplicate_tab", error: "No target tab found to duplicate" });
          return;
        }
        try {
          const duplicated = await chrome.tabs.duplicate(tab.id);
          sendReply({
            id,
            success: true,
            action: "duplicate_tab",
            tab_id: duplicated.id,
            title: duplicated.title || "",
            url: duplicated.url || "",
          });
        } catch (err) {
          sendReply({ id, success: false, action: "duplicate_tab", error: `Failed to duplicate tab: ${err.message || String(err)}` });
        }
        break;
      }

      case "reload_tab": {
        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "reload_tab", error: "No target tab found to reload" });
          return;
        }
        try {
          const bypassCache = Boolean(msg.bypass_cache || msg.bypassCache);
          await chrome.tabs.reload(tab.id, { bypassCache });
          sendReply({
            id,
            success: true,
            action: "reload_tab",
            tab_id: tab.id,
            title: tab.title || "",
            url: tab.url || "",
          });
        } catch (err) {
          sendReply({ id, success: false, action: "reload_tab", error: `Failed to reload tab: ${err.message || String(err)}` });
        }
        break;
      }

      case "pin_tab": {
        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "pin_tab", error: "No target tab found to pin" });
          return;
        }
        try {
          const pinned = msg.pinned !== undefined ? Boolean(msg.pinned) : !tab.pinned;
          const updated = await chrome.tabs.update(tab.id, { pinned });
          sendReply({
            id,
            success: true,
            action: "pin_tab",
            tab_id: updated.id,
            pinned: Boolean(updated.pinned),
            title: updated.title || "",
          });
        } catch (err) {
          sendReply({ id, success: false, action: "pin_tab", error: `Failed to update tab pin state: ${err.message || String(err)}` });
        }
        break;
      }

      case "manage_browser_tabs": {
        const subaction = (msg.operation || msg.tab_action || msg.subaction || "").toLowerCase().trim();
        if (subaction === "duplicate") {
          return handleCommand({ ...msg, action: "duplicate_tab" });
        } else if (subaction === "reload") {
          return handleCommand({ ...msg, action: "reload_tab" });
        } else if (subaction === "pin" || subaction === "unpin") {
          const pinVal = subaction === "pin";
          return handleCommand({ ...msg, action: "pin_tab", pinned: msg.pinned !== undefined ? msg.pinned : pinVal });
        } else if (subaction === "close") {
          return handleCommand({ ...msg, action: "close_tab" });
        } else if (subaction === "open") {
          return handleCommand({ ...msg, action: "open_tab" });
        } else if (subaction === "switch") {
          return handleCommand({ ...msg, action: "switch_tab" });
        } else if (subaction === "list") {
          return handleCommand({ ...msg, action: "list_tabs" });
        } else {
          sendReply({
            id,
            success: false,
            action: "manage_browser_tabs",
            error: `Unsupported tab operation: '${subaction}'. Supported: 'duplicate', 'reload', 'pin', 'close', 'open', 'switch', 'list'.`,
          });
        }
        break;
      }

      case "verify_dom_state": {
        const { tab, error: tabErr, errorCode } = await getStrictTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({
            id,
            success: false,
            action: "verify_dom_state",
            error_type: errorCode || "TAB_UNAVAILABLE",
            stale: true,
            error: tabErr || "No active browser tab available.",
          });
          return;
        }
        if (tab.discarded) {
          sendReply({
            id,
            success: false,
            action: "verify_dom_state",
            tab_id: tab.id,
            error_type: "TAB_DISCARDED",
            stale: true,
            error: `Target tab ${tab.id} is discarded.`,
          });
          return;
        }

        let liveTab = tab;
        if (liveTab.status === "loading") {
          const deadline = Date.now() + Math.min(Number(msg.wait_ms || 800), 2000);
          while (liveTab.status === "loading" && Date.now() < deadline) {
            await new Promise((r) => setTimeout(r, 50));
            try {
              liveTab = await chrome.tabs.get(tab.id);
            } catch (_) {
              sendReply({
                id,
                success: false,
                action: "verify_dom_state",
                tab_id: tab.id,
                error_type: "TAB_CLOSED",
                stale: true,
                error: `Target tab ${tab.id} closed while loading.`,
              });
              return;
            }
          }
          if (liveTab.status === "loading") {
            sendReply({
              id,
              success: false,
              action: "verify_dom_state",
              tab_id: liveTab.id,
              url: liveTab.url || "",
              title: liveTab.title || "",
              error_type: "PAGE_STALE_LOADING",
              stale: true,
              error: `Target tab ${liveTab.id} is still loading.`,
            });
            return;
          }
        }

        const tabUrl = String(liveTab.url || "");
        const mode = String(msg.mode || "snapshot").trim().toLowerCase();
        const selector = msg.selector !== undefined && msg.selector !== null ? String(msg.selector) : "";

        if (
          tabUrl.startsWith("chrome://") ||
          tabUrl.startsWith("devtools://") ||
          tabUrl.startsWith("chrome-extension://") ||
          tabUrl.startsWith("view-source:")
        ) {
          sendReply({
            id,
            success: false,
            action: "verify_dom_state",
            tab_id: liveTab.id,
            url: tabUrl,
            title: liveTab.title || "",
            error_type: "UNVERIFIABLE_INTERNAL_PAGE",
            stale: true,
            error: `Cannot inspect internal browser URL '${tabUrl}'.`,
          });
          return;
        }

        const expUrl = msg.expected_url ? String(msg.expected_url).trim() : "";
        const expOrigin = msg.expected_origin ? String(msg.expected_origin).trim() : "";
        const urlPrefix = msg.url_prefix ? String(msg.url_prefix).trim() : "";
        if (expUrl || expOrigin || urlPrefix) {
          let parsedTab = null;
          try {
            parsedTab = new URL(tabUrl);
          } catch (_) {
            parsedTab = null;
          }
          if (expOrigin && (!parsedTab || parsedTab.origin !== expOrigin.replace(/\/+$/, ""))) {
            sendReply({
              id,
              success: false,
              action: "verify_dom_state",
              tab_id: liveTab.id,
              url: tabUrl,
              origin: parsedTab ? parsedTab.origin : "",
              title: liveTab.title || "",
              context_mismatch: true,
              error_type: "CONTEXT_MISMATCH",
              error: `Active tab origin '${parsedTab ? parsedTab.origin : tabUrl}' does not match requested context origin '${expOrigin}'.`,
            });
            return;
          }
          if (expUrl && tabUrl.replace(/\/+$/, "") !== expUrl.replace(/\/+$/, "")) {
            sendReply({
              id,
              success: false,
              action: "verify_dom_state",
              tab_id: liveTab.id,
              url: tabUrl,
              origin: parsedTab ? parsedTab.origin : "",
              title: liveTab.title || "",
              context_mismatch: true,
              error_type: "CONTEXT_MISMATCH",
              error: `Active tab URL '${tabUrl}' does not match requested context URL '${expUrl}'.`,
            });
            return;
          }
          if (urlPrefix && !tabUrl.startsWith(urlPrefix)) {
            sendReply({
              id,
              success: false,
              action: "verify_dom_state",
              tab_id: liveTab.id,
              url: tabUrl,
              origin: parsedTab ? parsedTab.origin : "",
              title: liveTab.title || "",
              context_mismatch: true,
              error_type: "CONTEXT_MISMATCH",
              error: `Active tab URL '${tabUrl}' does not match requested prefix '${urlPrefix}'.`,
            });
            return;
          }
        }

        if (
          !tabUrl ||
          (!tabUrl.startsWith("http://") && !tabUrl.startsWith("https://"))
        ) {
          if (mode === "url" || mode === "origin" || mode === "title") {
            let obsOrigin = "";
            try {
              obsOrigin = tabUrl ? new URL(tabUrl).origin : "";
            } catch (_) {
              obsOrigin = "";
            }
            sendReply({
              id,
              success: true,
              action: "verify_dom_state",
              tab_id: liveTab.id,
              url: tabUrl,
              origin: obsOrigin,
              title: liveTab.title || "",
              ready_state: "complete",
              match_count: 0,
              visible_count: 0,
              matches: [],
            });
            return;
          }
          sendReply({
            id,
            success: false,
            action: "verify_dom_state",
            tab_id: liveTab.id,
            url: tabUrl,
            title: liveTab.title || "",
            error_type: "PAGE_NOT_HTTP",
            stale: true,
            error: `Active tab URL '${tabUrl || "empty"}' is not an HTTP/HTTPS document.`,
          });
          return;
        }

        const results = await chrome.scripting.executeScript({
          target: { tabId: liveTab.id },
          func: (selStr) => {
            function isElVisible(el) {
              if (!el || typeof window === "undefined" || typeof window.getComputedStyle !== "function") {
                return false;
              }
              try {
                let cur = el;
                while (cur && cur.nodeType === 1) {
                  if (cur.hidden) return false;
                  const style = window.getComputedStyle(cur);
                  if (
                    style.display === "none" ||
                    style.visibility === "hidden" ||
                    parseFloat(style.opacity || "1") === 0
                  ) {
                    return false;
                  }
                  cur = cur.parentElement;
                }
                const rect = el.getBoundingClientRect();
                if (rect && rect.width === 0 && rect.height === 0) {
                  return false;
                }
              } catch (_) {
                return false;
              }
              return true;
            }

            const baseInfo = {
              url: String(window.location.href || ""),
              origin: String(window.location.origin || ""),
              title: String(document.title || ""),
              ready_state: String(document.readyState || ""),
            };

            if (!selStr) {
              return {
                ...baseInfo,
                success: true,
                match_count: 0,
                visible_count: 0,
                matches: [],
              };
            }

            let nodes = [];
            try {
              // Validate selector syntax immediately on the top-level document
              document.querySelectorAll(selStr);
            } catch (selErr) {
              return {
                ...baseInfo,
                success: false,
                invalid_selector: true,
                error: `Invalid CSS selector '${selStr}': ${selErr.message || String(selErr)}`,
              };
            }

            const seenNodes = new Set();
            const collectDeepMatches = (root, depth) => {
              if (!root || depth > 10) return;
              try {
                for (const m of root.querySelectorAll(selStr)) {
                  if (!seenNodes.has(m)) {
                    seenNodes.add(m);
                    nodes.push(m);
                  }
                }
              } catch (_) {}
              try {
                for (const child of root.querySelectorAll("*")) {
                  if (child.shadowRoot) {
                    collectDeepMatches(child.shadowRoot, depth + 1);
                  }
                  if (child.tagName === "IFRAME" || child.tagName === "FRAME") {
                    try {
                      const doc = child.contentDocument || (child.contentWindow && child.contentWindow.document);
                      if (doc) collectDeepMatches(doc, depth + 1);
                    } catch (_) {}
                  }
                }
              } catch (_) {}
            };
            collectDeepMatches(document, 0);

            let visibleCount = 0;
            const matches = [];
            for (const el of nodes) {
              const vis = isElVisible(el);
              if (vis) visibleCount += 1;
              if (matches.length >= 5) continue;

              const tag = String(el.tagName || "").toLowerCase();
              const inputType = tag === "input" ? String(el.type || "text").toLowerCase() : "";
              const autoAttr = String(el.getAttribute && (el.getAttribute("autocomplete") || "")).toLowerCase();
              const isSensitive = (tag === "input" && inputType === "password") || autoAttr.includes("password");

              const visibleText = (!isSensitive && vis)
                ? String(el.innerText !== undefined ? el.innerText : (el.textContent || ""))
                    .trim()
                    .replace(/\s+/g, " ")
                    .slice(0, 2048)
                : "";
              const textContent = !isSensitive
                ? String(el.textContent || "").trim().replace(/\s+/g, " ").slice(0, 2048)
                : "";

              let fieldValue = null;
              let selectedOptions = null;
              if (!isSensitive && (tag === "input" || tag === "textarea" || tag === "select")) {
                fieldValue = String(el.value !== undefined && el.value !== null ? el.value : "").slice(0, 2048);
                if (tag === "select" && el.selectedOptions) {
                  selectedOptions = Array.from(el.selectedOptions)
                    .slice(0, 10)
                    .map((opt) => ({
                      value: String(opt.value || "").slice(0, 256),
                      text: String(opt.textContent || "").trim().slice(0, 256),
                    }));
                }
              }

              const checked = (inputType === "checkbox" || inputType === "radio")
                ? Boolean(el.checked)
                : (el.getAttribute && el.getAttribute("aria-checked") !== null
                    ? el.getAttribute("aria-checked") === "true"
                    : null);

              const disabled = Boolean(
                el.disabled || (el.getAttribute && el.getAttribute("aria-disabled") === "true")
              );
              const selected = (tag === "option")
                ? Boolean(el.selected)
                : (el.getAttribute && el.getAttribute("aria-selected") !== null
                    ? el.getAttribute("aria-selected") === "true"
                    : null);
              const focused = document.activeElement === el;

              matches.push({
                tag,
                input_type: inputType || null,
                visible: vis,
                disabled,
                checked,
                selected,
                focused,
                sensitive_redacted: isSensitive,
                visible_text: visibleText,
                text_content: textContent,
                value: fieldValue,
                selected_options: selectedOptions,
              });
            }

            return {
              ...baseInfo,
              success: true,
              match_count: nodes.length,
              visible_count: visibleCount,
              matches,
            };
          },
          args: [selector],
        });

        const execResult = results && results[0] && results[0].result
          ? results[0].result
          : { success: false, stale: true, error: "DOM verification script produced no result." };
        sendReply({
          ...execResult,
          id,
          action: "verify_dom_state",
          tab_id: liveTab.id,
        });
        break;
      }

      case "wait_for_selector": {
        const selector = (msg.selector || "").trim();
        if (!selector) {
          sendReply({ id, success: false, action: "wait_for_selector", error: "Missing selector parameter" });
          return;
        }
        const waitMs = Math.max(50, Math.min(Number(msg.wait_timeout_ms || 4000) || 4000, 30000));
        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "wait_for_selector", error_type: "TAB_NOT_FOUND", error: "No target tab available" });
          return;
        }

        const results = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: async (selStr, timeoutMs) => {
            try {
              document.querySelector(selStr);
            } catch (selErr) {
              return {
                success: false,
                invalid_selector: true,
                error: `Invalid CSS selector '${selStr}': ${selErr.message || String(selErr)}`,
              };
            }
            const findDeep = (root, depth) => {
              if (!root || depth > 10) return null;
              try {
                const hit = root.querySelector(selStr);
                if (hit) return hit;
              } catch (_) {}
              try {
                for (const child of root.querySelectorAll("*")) {
                  if (child.shadowRoot) {
                    const hit = findDeep(child.shadowRoot, depth + 1);
                    if (hit) return hit;
                  }
                  if (child.tagName === "IFRAME" || child.tagName === "FRAME") {
                    try {
                      const doc = child.contentDocument || (child.contentWindow && child.contentWindow.document);
                      if (doc) {
                        const hit = findDeep(doc, depth + 1);
                        if (hit) return hit;
                      }
                    } catch (_) {}
                  }
                }
              } catch (_) {}
              return null;
            };

            const deadline = Date.now() + timeoutMs;
            while (Date.now() <= deadline) {
              const found = findDeep(document, 0);
              if (found) {
                return {
                  success: true,
                  found: true,
                  selector: selStr,
                  url: window.location.href,
                  title: document.title,
                  text: String(found.innerText || found.textContent || "").trim().slice(0, 256),
                };
              }
              await new Promise((r) => setTimeout(r, 100));
            }
            return {
              success: false,
              found: false,
              timed_out: true,
              selector: selStr,
              url: window.location.href,
              title: document.title,
              error: `Timed out after ${timeoutMs}ms waiting for selector '${selStr}'.`,
            };
          },
          args: [selector, waitMs],
        });

        const execResult = results && results[0] && results[0].result
          ? results[0].result
          : { success: false, error: "wait_for_selector script produced no result" };
        sendReply({ ...execResult, tab_id: tab.id, id, action: "wait_for_selector" });
        break;
      }

      case "wait_for_navigation": {
        const waitMs = Math.max(50, Math.min(Number(msg.wait_timeout_ms || 4000) || 4000, 30000));
        const expectedUrl = String(msg.expected_url || msg.url || "").trim();
        const urlPrefix = String(msg.url_prefix || "").trim();
        const tab = await getTargetTab(msg);
        if (!tab || !tab.id) {
          sendReply({ id, success: false, action: "wait_for_navigation", error_type: "TAB_NOT_FOUND", error: "No target tab available" });
          return;
        }

        const deadline = Date.now() + waitMs;
        let currentTab = tab;
        while (Date.now() <= deadline) {
          try {
            currentTab = await chrome.tabs.get(tab.id);
          } catch (_) {
            sendReply({
              id,
              success: false,
              action: "wait_for_navigation",
              tab_id: tab.id,
              error_type: "TAB_CLOSED",
              error: `Target tab ${tab.id} closed during navigation wait.`,
            });
            return;
          }
          const curUrl = String(currentTab.url || "");
          const isComplete = currentTab.status !== "loading";
          const urlMatches =
            (!expectedUrl || curUrl === expectedUrl) &&
            (!urlPrefix || curUrl.startsWith(urlPrefix));
          if (isComplete && urlMatches) {
            sendReply({
              id,
              success: true,
              action: "wait_for_navigation",
              tab_id: currentTab.id,
              url: curUrl,
              title: String(currentTab.title || ""),
              status: currentTab.status || "complete",
            });
            return;
          }
          await new Promise((r) => setTimeout(r, 100));
        }
        sendReply({
          id,
          success: false,
          timed_out: true,
          action: "wait_for_navigation",
          tab_id: currentTab.id,
          url: String(currentTab.url || ""),
          title: String(currentTab.title || ""),
          error: `Timed out after ${waitMs}ms waiting for navigation completion.`,
        });
        break;
      }

      default:
        sendReply({
          id,
          success: false,
          error: `Unsupported action: '${action}'`,
          action,
        });
        break;
    }
  } catch (err) {
    sendReply({
      id,
      success: false,
      error: `Internal extension error: ${err.message || String(err)}`,
      action,
    });
  }
}

// Start connection immediately on extension load
if (typeof chrome !== "undefined" && chrome.runtime) {
  connect();
  connectNativeHost();
  if (chrome.runtime.onStartup) {
    chrome.runtime.onStartup.addListener(() => {
      connect();
      connectNativeHost();
    });
  }
  if (chrome.runtime.onInstalled) {
    chrome.runtime.onInstalled.addListener(() => {
      connect();
      connectNativeHost();
    });
  }
}

// Periodic alarm keep-alive to protect against Manifest V3 worker idle termination
if (typeof chrome !== "undefined" && chrome.alarms) {
  try {
    chrome.alarms.create("zelyr_keep_alive", { periodInMinutes: 0.33 }); // Every ~20s
    chrome.alarms.onAlarm.addListener((alarm) => {
      if (alarm.name === "zelyr_keep_alive") {
        log("Keep-alive alarm triggered: ensuring browser bridge links are active");
        if (!socket || socket.readyState !== WebSocket.OPEN) {
          connect();
        }
        if (!nativePort) {
          connectNativeHost();
        }
      }
    });
  } catch (err) {
    log("Failed to register chrome.alarms keep-alive:", err);
  }
}

if (typeof chrome !== "undefined" && chrome.runtime && chrome.runtime.onMessage) {
  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (!msg || typeof msg !== "object") return false;
    if (msg.type === "zelyr_get_status") {
      sendResponse(getStatusSnapshot());
      return true;
    }
    if (msg.type === "zelyr_clear_logs") {
      eventLog.length = 0;
      sendResponse(getStatusSnapshot());
      return true;
    }
    if (msg.type === "zelyr_settings_updated") {
      if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      if (nativeReconnectTimer) {
        clearTimeout(nativeReconnectTimer);
        nativeReconnectTimer = null;
      }
      loadBridgeSettings().then(() => {
        if (!autoReconnectEnabled) {
          log("Settings saved (auto-reconnect disabled).");
        } else {
          reconnectDelay = INITIAL_RECONNECT_DELAY;
          nativeReconnectDelay = INITIAL_RECONNECT_DELAY;
          log(`Settings saved (target=${activeWsUrl}).`);
        }
        sendResponse(getStatusSnapshot());
      });
      return true;
    }
    if (msg.type === "zelyr_reconnect") {
      reconnectDelay = INITIAL_RECONNECT_DELAY;
      nativeReconnectDelay = INITIAL_RECONNECT_DELAY;
      if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      if (nativeReconnectTimer) {
        clearTimeout(nativeReconnectTimer);
        nativeReconnectTimer = null;
      }
      connect(true).then(() => sendResponse(getStatusSnapshot()));
      return true;
    }
    return false;
  });
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    waitForSettled,
    resolveElement,
    collectInteractiveElements,
    findDeepElement,
    clearOldLabels,
    isElementVisible,
    handleCommand,
    connect,
  };
}
