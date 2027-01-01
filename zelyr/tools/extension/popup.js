/* Zelyr Browser Bridge popup controller (pure vanilla JS, MV3). */
(function () {
  "use strict";

  const ext = typeof browser !== "undefined" ? browser : chrome;
  const DEFAULT_WS_URL = "ws://127.0.0.1:41144";
  const INSTALL_CMD = "uv run zelyr browser package --zip && uv run zelyr browser status";

  const statusBadge = document.getElementById("status-badge");
  const lastAttemptEl = document.getElementById("last-attempt");
  const wsUrlInput = document.getElementById("ws-url");
  const wsTokenInput = document.getElementById("ws-token");
  const autoReconnectInput = document.getElementById("auto-reconnect");
  const logCountEl = document.getElementById("log-count");
  const eventLogEl = document.getElementById("event-log");
  const toastEl = document.getElementById("toast");

  let latestLogs = [];
  let toastTimer = null;

  function showToast(msg) {
    toastEl.textContent = msg;
    toastEl.classList.remove("hidden");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.add("hidden"), 1800);
  }

  function storageGet(keys) {
    return new Promise((resolve) => {
      try {
        const res = ext.storage.local.get(keys, (items) => resolve(items || {}));
        if (res && typeof res.then === "function") {
          res.then((items) => resolve(items || {})).catch(() => resolve({}));
        }
      } catch (_) {
        resolve({});
      }
    });
  }

  function storageSet(obj) {
    return new Promise((resolve) => {
      try {
        const res = ext.storage.local.set(obj, () => resolve());
        if (res && typeof res.then === "function") {
          res.then(() => resolve()).catch(() => resolve());
        }
      } catch (_) {
        resolve();
      }
    });
  }

  function sendMsg(payload) {
    return new Promise((resolve) => {
      try {
        const res = ext.runtime.sendMessage(payload, (resp) => {
          resolve(resp || null);
        });
        if (res && typeof res.then === "function") {
          res.then((resp) => resolve(resp || null)).catch(() => resolve(null));
        }
      } catch (_) {
        resolve(null);
      }
    });
  }

  function renderStatus(data) {
    if (!data) return;
    const state = String(data.state || "DISCONNECTED").toUpperCase();
    statusBadge.textContent = state;
    statusBadge.className = "badge " + (
      state === "CONNECTED" ? "badge-connected" :
      state === "CONNECTING" ? "badge-connecting" :
      "badge-disconnected"
    );
    lastAttemptEl.textContent = data.lastAttemptAt || "never";

    latestLogs = Array.isArray(data.logs) ? data.logs : [];
    logCountEl.textContent = `${latestLogs.length}/${data.maxLogs || 30}`;
    if (!latestLogs.length) {
      eventLogEl.textContent = "No events yet.";
    } else {
      eventLogEl.textContent = latestLogs
        .map((e) => `[${e.ts}] ${e.level ? e.level.toUpperCase() + " " : ""}${e.msg}`)
        .join("\n");
      eventLogEl.scrollTop = eventLogEl.scrollHeight;
    }
  }

  async function loadSettings() {
    const items = await storageGet(["zelyr_ws_url", "zelyr_ws_token", "zelyr_auto_reconnect"]);
    wsUrlInput.value = items.zelyr_ws_url || DEFAULT_WS_URL;
    wsTokenInput.value = items.zelyr_ws_token || "";
    autoReconnectInput.checked = items.zelyr_auto_reconnect !== false;
  }

  async function saveSettings(triggerReconnect) {
    const url = (wsUrlInput.value || "").trim() || DEFAULT_WS_URL;
    wsUrlInput.value = url;
    await storageSet({
      zelyr_ws_url: url,
      zelyr_ws_token: (wsTokenInput.value || "").trim(),
      zelyr_auto_reconnect: Boolean(autoReconnectInput.checked),
    });
    const resp = await sendMsg({ type: triggerReconnect ? "zelyr_reconnect" : "zelyr_settings_updated" });
    renderStatus(resp);
    showToast(triggerReconnect ? "Reconnecting..." : "Settings saved");
  }

  document.getElementById("btn-save").addEventListener("click", () => saveSettings(false));
  document.getElementById("btn-reconnect").addEventListener("click", () => saveSettings(true));
  document.getElementById("btn-clear-token").addEventListener("click", async () => {
    wsTokenInput.value = "";
    await storageSet({ zelyr_ws_token: "" });
    showToast("Token cleared");
  });
  document.getElementById("btn-clear-log").addEventListener("click", async () => {
    const resp = await sendMsg({ type: "zelyr_clear_logs" });
    renderStatus(resp);
    showToast("Logs cleared");
  });
  document.getElementById("btn-copy-log").addEventListener("click", async () => {
    const text = latestLogs.length
      ? latestLogs.map((e) => `[${e.ts}] ${e.level ? e.level.toUpperCase() + " " : ""}${e.msg}`).join("\n")
      : "No events recorded.";
    try {
      await navigator.clipboard.writeText(text);
      showToast("Error log copied");
    } catch (_) {
      showToast("Clipboard unavailable");
    }
  });
  document.getElementById("btn-copy-cmd").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(INSTALL_CMD);
      showToast("Install command copied");
    } catch (_) {
      showToast("Clipboard unavailable");
    }
  });

  async function refresh() {
    const resp = await sendMsg({ type: "zelyr_get_status" });
    renderStatus(resp);
  }

  loadSettings().then(refresh);
  setInterval(refresh, 1500);
})();
