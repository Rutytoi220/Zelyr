"use strict";

const TOKEN_STORAGE_KEY = "zelyr_gateway_token";
const SESSION_STORAGE_KEY = "zelyr_gateway_session_id";
const PREFS_STORAGE_KEY = "zelyr_ui_prefs_v1";
const HEX_RE = /^#[0-9a-fA-F]{6}$/;

const THEME_PRESETS = [
  { id: "obsidian", label: "Obsidian" },
  { id: "oled", label: "OLED Black" },
  { id: "tokyo-night", label: "Tokyo Night" },
  { id: "nord", label: "Nord" },
  { id: "emerald", label: "Emerald" },
  { id: "amber", label: "Amber" },
  { id: "rose", label: "Rose" },
  { id: "light", label: "Light" },
];

const DEFAULT_STARTER_CARDS = [
  { label: "PC Status", desc: "Host telemetry & model", prompt: "/status" },
  { label: "System Health", desc: "Run heartbeat diagnostics", prompt: "/heartbeat" },
  { label: "Workflows", desc: "List configured flows", prompt: "/flow list" },
  { label: "Usage", desc: "Token & session stats", prompt: "/usage" },
];

function defaultPrefs() {
  return {
    theme: "obsidian",
    accent: "",
    bg: "grid",
    glow: true,
    corners: "sharp",
    density: "default",
    width: "focused",
    thinkingStyle: "shimmer",
    title: "Zelyr.",
    tagline: "Your AI. Your machine. Your rules.",
    showStarters: true,
    showStatusBadge: true,
    showTimestamps: false,
    starterCards: DEFAULT_STARTER_CARDS.map((c) => Object.assign({}, c)),
  };
}

const state = {
  token: "",
  sessionId: "",
  sending: false,
  pcAccent: "",
  prefs: defaultPrefs(),
  drawerRoot: "",
  drawerDir: "",
  drawerQuery: "",
  drawerSearchTimer: null,
};

function $(id) {
  return document.getElementById(id);
}

function clearChildren(el) {
  while (el && el.firstChild) {
    el.removeChild(el.firstChild);
  }
}

function sanitizeCards(raw) {
  if (!Array.isArray(raw)) {
    return DEFAULT_STARTER_CARDS.map((c) => Object.assign({}, c));
  }
  const out = [];
  for (let i = 0; i < raw.length && out.length < 8; i += 1) {
    const item = raw[i];
    if (!item || typeof item !== "object") continue;
    const label = String(item.label || "").trim().slice(0, 32);
    const desc = String(item.desc || "").trim().slice(0, 64);
    const prompt = String(item.prompt || "").trim().slice(0, 160);
    if (!label || !prompt) continue;
    out.push({ label: label, desc: desc || prompt, prompt: prompt });
  }
  return out;
}

function validatePrefs(raw) {
  const def = defaultPrefs();
  if (!raw || typeof raw !== "object") return def;

  const validThemes = new Set(THEME_PRESETS.map((p) => p.id));
  const theme = validThemes.has(raw.theme) ? raw.theme : def.theme;
  const accentRaw = String(raw.accent || "").trim();
  const accent = HEX_RE.test(accentRaw) ? accentRaw.toLowerCase() : "";
  const bg = ["grid", "dots", "none"].includes(raw.bg) ? raw.bg : def.bg;
  const corners = ["sharp", "balanced", "rounded"].includes(raw.corners) ? raw.corners : def.corners;
  const density = ["compact", "default", "comfortable"].includes(raw.density) ? raw.density : def.density;
  const width = ["focused", "wide", "full"].includes(raw.width) ? raw.width : def.width;
  const thinkingStyle = ["shimmer", "pulse", "minimal"].includes(raw.thinkingStyle) ? raw.thinkingStyle : def.thinkingStyle;
  const title = String(raw.title || def.title).trim().slice(0, 32) || def.title;
  const tagline = String(raw.tagline || def.tagline).trim().slice(0, 90) || def.tagline;

  return {
    theme: theme,
    accent: accent,
    bg: bg,
    glow: raw.glow !== false,
    corners: corners,
    density: density,
    width: width,
    thinkingStyle: thinkingStyle,
    title: title,
    tagline: tagline,
    showStarters: raw.showStarters !== false,
    showStatusBadge: raw.showStatusBadge !== false,
    showTimestamps: Boolean(raw.showTimestamps),
    starterCards: sanitizeCards(raw.starterCards),
  };
}

function loadPrefs() {
  try {
    const raw = localStorage.getItem(PREFS_STORAGE_KEY);
    if (!raw) return defaultPrefs();
    return validatePrefs(JSON.parse(raw));
  } catch (_err) {
    return defaultPrefs();
  }
}

function savePrefs() {
  try {
    localStorage.setItem(PREFS_STORAGE_KEY, JSON.stringify(state.prefs));
  } catch (_err) {
    // Ignore storage quota errors.
  }
}

function hexToRgb(hex) {
  const clean = hex.slice(1);
  return {
    r: parseInt(clean.slice(0, 2), 16),
    g: parseInt(clean.slice(2, 4), 16),
    b: parseInt(clean.slice(4, 6), 16),
  };
}

function renderBrandWord(el, title) {
  if (!el) return;
  clearChildren(el);
  const clean = String(title || "Zelyr.").trim() || "Zelyr.";
  if (clean.endsWith(".")) {
    el.appendChild(document.createTextNode(clean.slice(0, -1)));
    const dot = document.createElement("span");
    dot.className = "brand-dot";
    dot.textContent = ".";
    el.appendChild(dot);
  } else {
    el.appendChild(document.createTextNode(clean));
  }
}

function renderStarterGrid() {
  const grid = $("starter-grid");
  if (!grid) return;
  clearChildren(grid);
  grid.classList.toggle("hidden", !state.prefs.showStarters);
  if (!state.prefs.showStarters) return;

  const cards = state.prefs.starterCards;
  for (let i = 0; i < cards.length; i += 1) {
    const c = cards[i];
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "starter-card";
    const strong = document.createElement("strong");
    strong.textContent = c.label;
    const desc = document.createElement("span");
    desc.className = "starter-desc";
    desc.textContent = c.desc;
    btn.appendChild(strong);
    btn.appendChild(desc);
    btn.addEventListener("click", () => sendMessage(c.prompt));
    grid.appendChild(btn);
  }
}

function applyPrefs() {
  const p = state.prefs;
  const root = document.documentElement;
  root.setAttribute("data-theme", p.theme);
  root.setAttribute("data-bg", p.bg);
  root.setAttribute("data-glow", p.glow ? "on" : "off");
  root.setAttribute("data-corners", p.corners);
  root.setAttribute("data-density", p.density);
  root.setAttribute("data-width", p.width);
  root.setAttribute("data-thinking", p.thinkingStyle || "shimmer");

  if (p.accent && HEX_RE.test(p.accent)) {
    const rgb = hexToRgb(p.accent);
    const luma = (0.299 * rgb.r + 0.587 * rgb.g + 0.114 * rgb.b) / 255;
    root.style.setProperty("--accent", p.accent);
    root.style.setProperty("--accent-strong", p.accent);
    root.style.setProperty("--accent-soft", p.accent);
    root.style.setProperty("--accent-tint", "rgba(" + rgb.r + ", " + rgb.g + ", " + rgb.b + ", 0.14)");
    root.style.setProperty("--accent-border", "rgba(" + rgb.r + ", " + rgb.g + ", " + rgb.b + ", 0.38)");
    root.style.setProperty("--accent-fg", luma > 0.62 ? "#100e17" : "#ffffff");
  } else {
    root.style.removeProperty("--accent");
    root.style.removeProperty("--accent-strong");
    root.style.removeProperty("--accent-soft");
    root.style.removeProperty("--accent-tint");
    root.style.removeProperty("--accent-border");
    root.style.removeProperty("--accent-fg");
  }

  document.title = p.title;
  renderBrandWord($("header-brand-text"), p.title);
  renderBrandWord($("empty-title"), p.title);
  const tagEl = $("empty-tagline");
  if (tagEl) tagEl.textContent = p.tagline;

  const badge = $("conn-pill");
  if (badge) badge.classList.toggle("hidden", !p.showStatusBadge);

  renderStarterGrid();
}

function saveSessionId(sid) {
  state.sessionId = sid || "";
  try {
    if (sid) {
      localStorage.setItem(SESSION_STORAGE_KEY, sid);
    } else {
      localStorage.removeItem(SESSION_STORAGE_KEY);
    }
  } catch (_err) {
    // Ignore storage errors.
  }
}

function loadSavedSessionId() {
  try {
    return (localStorage.getItem(SESSION_STORAGE_KEY) || "").trim();
  } catch (_err) {
    return "";
  }
}

function saveToken(tok) {
  state.token = tok;
  try {
    if (tok) {
      localStorage.setItem(TOKEN_STORAGE_KEY, tok);
    } else {
      localStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  } catch (_err) {
    // Ignore storage errors.
  }
}

function loadSavedToken() {
  try {
    return (localStorage.getItem(TOKEN_STORAGE_KEY) || "").trim();
  } catch (_err) {
    return "";
  }
}

function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    return navigator.clipboard.writeText(text).catch(() => fallbackCopy(text));
  }
  return fallbackCopy(text);
}

function fallbackCopy(text) {
  return new Promise((resolve) => {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    document.body.appendChild(ta);
    try {
      ta.select();
      document.execCommand("copy");
    } catch (_err) {
      // Ignore copy failure.
    } finally {
      document.body.removeChild(ta);
      resolve();
    }
  });
}

function formatBytes(n) {
  const num = Number(n) || 0;
  if (num < 1024) return num + " B";
  if (num < 1024 * 1024) return (num / 1024).toFixed(1) + " KB";
  return (num / (1024 * 1024)).toFixed(1) + " MB";
}

async function apiFetch(path, options) {
  const opts = options ? Object.assign({}, options) : {};
  const headers = new Headers(opts.headers || {});
  if (state.token) {
    headers.set("Authorization", "Bearer " + state.token);
  }
  if (opts.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  opts.headers = headers;
  const res = await fetch(path, opts);
  if (res.status === 401) {
    throw new Error("Unauthorized (invalid or expired token)");
  }
  return res;
}

/* ── View Switching & Status ────────────────────────────────────────────── */
function showPairView(errMsg) {
  $("chat-view").classList.add("hidden");
  $("pair-view").classList.remove("hidden");
  const errEl = $("pair-error");
  if (errMsg) {
    errEl.textContent = errMsg;
    errEl.classList.remove("hidden");
  } else {
    errEl.textContent = "";
    errEl.classList.add("hidden");
  }
}

function showChatView() {
  $("pair-view").classList.add("hidden");
  $("chat-view").classList.remove("hidden");
}

async function refreshStatus() {
  const pill = $("conn-pill");
  const label = $("conn-label");
  const tele = $("telemetry-pill");
  const emptyTele = $("empty-telemetry");
  try {
    const res = await apiFetch("/v1/status");
    const data = await res.json();
    pill.classList.remove("is-offline");
    label.textContent = "Live";
    if (data && data.accent && HEX_RE.test(String(data.accent))) {
      state.pcAccent = String(data.accent).toLowerCase();
      const pcBtn = $("pc-accent-btn");
      if (pcBtn) pcBtn.classList.remove("hidden");
    }
    const t = data && (data.status || data.telemetry) ? data.status || data.telemetry : null;
    if (t) {
      const mem = t.memory && typeof t.memory.pct_used === "number" ? "memory " + t.memory.pct_used + "%" : "";
      const skills = t.skills && typeof t.skills.count === "number" ? t.skills.count + " skills" : "";
      const parts = [mem, skills, "gateway"].filter(Boolean);
      const summary = parts.join(" · ");
      if (summary) {
        tele.textContent = summary;
        tele.classList.remove("hidden");
        if (emptyTele) {
          emptyTele.textContent = summary;
          emptyTele.classList.remove("hidden");
        }
      }
    }
    return true;
  } catch (err) {
    pill.classList.add("is-offline");
    label.textContent = "Offline";
    if (String(err && err.message).includes("Unauthorized")) {
      saveToken("");
      showPairView("Session expired or invalid token. Please reconnect.");
    }
    return false;
  }
}

/* ── Safe DOM Rendering (Zero HTML strings) ─────────────────────────────── */
function appendInlineFormatted(container, text) {
  const parts = String(text || "").split(/(`[^`]+`)/g);
  for (let i = 0; i < parts.length; i += 1) {
    const part = parts[i];
    if (!part) continue;
    if (part.startsWith("`") && part.endsWith("`") && part.length >= 2) {
      const code = document.createElement("code");
      code.className = "inline-code";
      code.textContent = part.slice(1, -1);
      container.appendChild(code);
    } else {
      container.appendChild(document.createTextNode(part));
    }
  }
}

function renderAssistantContent(parent, text) {
  const raw = String(text || "");
  if (/[╭╮╰╯┌┐└┘│─]{2,}/.test(raw)) {
    const box = document.createElement("div");
    box.className = "box-fallback";
    const pre = document.createElement("pre");
    pre.className = "code-pre";
    pre.textContent = raw;
    box.appendChild(pre);
    parent.appendChild(box);
    return;
  }

  const segments = raw.split(/(```[\s\S]*?```)/g);
  for (let i = 0; i < segments.length; i += 1) {
    const seg = segments[i];
    if (!seg) continue;
    if (seg.startsWith("```") && seg.endsWith("```")) {
      const inner = seg.slice(3, -3);
      const nlIdx = inner.indexOf("\n");
      const lang = nlIdx >= 0 ? inner.slice(0, nlIdx).trim() : "";
      const codeText = nlIdx >= 0 ? inner.slice(nlIdx + 1) : inner;

      const block = document.createElement("div");
      block.className = "code-block";

      const head = document.createElement("div");
      head.className = "code-head";
      const langSpan = document.createElement("span");
      langSpan.textContent = lang || "code";
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "copy-mini-btn";
      copyBtn.textContent = "Copy";
      copyBtn.addEventListener("click", () => {
        copyText(codeText).then(() => {
          copyBtn.textContent = "Copied";
          window.setTimeout(() => {
            copyBtn.textContent = "Copy";
          }, 1200);
        });
      });
      head.appendChild(langSpan);
      head.appendChild(copyBtn);

      const pre = document.createElement("pre");
      pre.className = "code-pre";
      pre.textContent = codeText;

      block.appendChild(head);
      block.appendChild(pre);
      parent.appendChild(block);
    } else {
      const lines = seg.split(/\n{2,}/);
      for (let j = 0; j < lines.length; j += 1) {
        const para = lines[j].trim();
        if (!para) continue;
        const p = document.createElement("p");
        appendInlineFormatted(p, para);
        parent.appendChild(p);
      }
    }
  }
}

function renderStatCard(cardData) {
  const card = document.createElement("div");
  card.className = "stat-card";

  const head = document.createElement("div");
  head.className = "stat-card-head";
  const headLeft = document.createElement("div");
  const title = document.createElement("span");
  title.className = "stat-card-title";
  title.textContent = cardData.title || "Details";
  headLeft.appendChild(title);
  if (cardData.subtitle) {
    const sub = document.createElement("span");
    sub.className = "stat-card-sub";
    sub.textContent = cardData.subtitle;
    headLeft.appendChild(sub);
  }
  head.appendChild(headLeft);
  if (cardData.badge) {
    const badge = document.createElement("span");
    badge.className = "stat-badge";
    badge.textContent = cardData.badge;
    head.appendChild(badge);
  }
  card.appendChild(head);

  if (Array.isArray(cardData.metrics) && cardData.metrics.length > 0) {
    const grid = document.createElement("div");
    grid.className = "stat-metrics";
    for (let i = 0; i < cardData.metrics.length; i += 1) {
      const m = cardData.metrics[i];
      const cell = document.createElement("div");
      cell.className = "stat-metric";
      const lbl = document.createElement("span");
      lbl.className = "stat-metric-label";
      lbl.textContent = m.label || "";
      const val = document.createElement("span");
      val.className = "stat-metric-value";
      val.textContent = m.value || "";
      cell.appendChild(lbl);
      cell.appendChild(val);
      grid.appendChild(cell);
    }
    card.appendChild(grid);
  }

  if (Array.isArray(cardData.items) && cardData.items.length > 0) {
    const items = document.createElement("div");
    items.className = "stat-items";
    for (let i = 0; i < cardData.items.length; i += 1) {
      const it = cardData.items[i];
      const row = document.createElement("div");
      row.className = "stat-item-row";
      const k = document.createElement("span");
      k.className = "stat-item-k";
      k.textContent = it.label || "";
      const v = document.createElement("span");
      v.className = "stat-item-v";
      v.textContent = it.value || "";
      row.appendChild(k);
      row.appendChild(v);
      items.appendChild(row);
    }
    card.appendChild(items);
  }

  if (cardData.note) {
    const note = document.createElement("div");
    note.className = "stat-note";
    note.textContent = cardData.note;
    card.appendChild(note);
  }

  if (Array.isArray(cardData.models) && cardData.models.length > 0) {
    const pills = document.createElement("div");
    pills.className = "model-pills";
    const activeName = String(cardData.active_model || "");
    for (let i = 0; i < cardData.models.length; i += 1) {
      const mName = String(cardData.models[i] || "");
      if (!mName) continue;
      const pBtn = document.createElement("button");
      pBtn.type = "button";
      pBtn.className = "model-pill" + (mName === activeName ? " is-active" : "");
      pBtn.textContent = mName;
      pBtn.addEventListener("click", () => sendMessage("/model " + mName));
      pills.appendChild(pBtn);
    }
    card.appendChild(pills);
  }

  return card;
}

/* ── File Download & Tappable Choice Cards ──────────────────────────────── */
async function downloadAttachment(att, btn) {
  if (!att || !att.download_url) return;
  const origLabel = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Saving...";
  }
  try {
    const res = await apiFetch(att.download_url);
    if (!res.ok) {
      throw new Error("Download failed (" + res.status + ")");
    }
    const blob = await res.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = att.filename || "download";
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.setTimeout(() => URL.revokeObjectURL(objUrl), 2500);
    if (btn) btn.textContent = "Saved";
  } catch (err) {
    if (btn) btn.textContent = "Failed";
    appendAssistantTurn("Download error: " + (err && err.message ? err.message : "failed"));
  } finally {
    if (btn) {
      window.setTimeout(() => {
        btn.disabled = false;
        btn.textContent = origLabel || "Download";
      }, 1500);
    }
  }
}

async function shareAndDownloadFile(root, relPath, btn) {
  const origLabel = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Preparing...";
  }
  try {
    const res = await apiFetch("/v1/files/share", {
      method: "POST",
      body: JSON.stringify({ root: root || "", path: relPath }),
    });
    const data = await res.json();
    if (!res.ok || !data.ok || !data.attachment) {
      throw new Error((data && data.error) || "Cannot share file");
    }
    await downloadAttachment(data.attachment, btn);
  } catch (err) {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origLabel || "Download";
    }
    appendAssistantTurn("File share error: " + (err && err.message ? err.message : "failed"));
  }
}

function hideEmptyState() {
  const empty = $("empty-state");
  if (empty) empty.classList.add("hidden");
}

function scrollMessagesBottom() {
  const box = $("messages");
  box.scrollTop = box.scrollHeight;
}

function nowTimeLabel() {
  const d = new Date();
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function appendUserTurn(text) {
  hideEmptyState();
  const turn = document.createElement("div");
  turn.className = "turn turn-user";
  const tag = document.createElement("span");
  tag.className = "user-tag";
  tag.textContent = "you \u203a";
  turn.appendChild(tag);
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  bubble.textContent = text;
  turn.appendChild(bubble);
  $("messages").appendChild(turn);
  scrollMessagesBottom();
}

function extractThinkBlocks(text) {
  const raw = String(text || "");
  const thoughts = [];
  let cleaned = raw.replace(/<think\b[^>]*>([\s\S]*?)<\/think>/gi, (_m, inner) => {
    const trimmed = String(inner || "").trim();
    if (trimmed) thoughts.push(trimmed);
    return "";
  });
  const unclosed = cleaned.match(/<think\b[^>]*>([\s\S]*)$/i);
  if (unclosed) {
    const trimmed = String(unclosed[1] || "").trim();
    if (trimmed) thoughts.push(trimmed);
    cleaned = cleaned.slice(0, unclosed.index);
  }
  cleaned = cleaned.replace(/<\/think>/gi, "").trim();
  return {
    text: cleaned,
    thought: thoughts.join("\n\n").trim(),
  };
}

function appendAssistantTurn(text, attachments, choices, cardData, thoughtText, toolCalls) {
  hideEmptyState();
  const scrubbed = extractThinkBlocks(text);
  const visibleText = scrubbed.text;
  const combinedThought = [String(thoughtText || "").trim(), scrubbed.thought].filter(Boolean).join("\n\n");
  const tools = Array.isArray(toolCalls) ? toolCalls : [];

  const turn = document.createElement("div");
  turn.className = "turn turn-assistant";

  const head = document.createElement("div");
  head.className = "turn-head";
  const tag = document.createElement("span");
  tag.className = "assistant-tag";
  tag.textContent = "zelyr. \u203a";
  head.appendChild(tag);
  if (state.prefs.showTimestamps) {
    const ts = document.createElement("span");
    ts.className = "turn-time";
    ts.textContent = nowTimeLabel();
    head.appendChild(ts);
  }
  turn.appendChild(head);

  if (combinedThought || tools.length > 0) {
    const traceWrap = document.createElement("div");
    traceWrap.className = "trace-wrap";
    const traceBar = document.createElement("div");
    traceBar.className = "trace-bar";
    traceWrap.appendChild(traceBar);

    if (combinedThought) {
      const tBtn = document.createElement("button");
      tBtn.type = "button";
      tBtn.className = "thought-toggle";
      tBtn.setAttribute("aria-expanded", "false");
      tBtn.textContent = "\u25b8 Thought";
      const tBody = document.createElement("div");
      tBody.className = "thought-body hidden";
      tBody.textContent = combinedThought;
      tBtn.addEventListener("click", () => {
        const closed = tBody.classList.toggle("hidden");
        const expanded = !closed;
        tBtn.setAttribute("aria-expanded", expanded ? "true" : "false");
        tBtn.textContent = (expanded ? "\u25be" : "\u25b8") + " Thought";
      });
      traceBar.appendChild(tBtn);
      traceWrap.appendChild(tBody);
    }

    if (tools.length > 0) {
      const toolsBtn = document.createElement("button");
      toolsBtn.type = "button";
      toolsBtn.className = "thought-toggle";
      toolsBtn.setAttribute("aria-expanded", "false");
      toolsBtn.textContent = "\u25b8 Tools (" + tools.length + ")";
      const toolsBody = document.createElement("div");
      toolsBody.className = "tools-body hidden";
      for (let i = 0; i < tools.length; i += 1) {
        const tc = tools[i];
        const row = document.createElement("div");
        row.className = "tool-trace-row";
        const branchEl = document.createElement("span");
        branchEl.className = "tool-branch";
        branchEl.textContent = i === tools.length - 1 ? "\u2514" : "\u251c";
        const statusEl = document.createElement("span");
        statusEl.className = tc.ok !== false ? "tool-ok" : "tool-err";
        statusEl.textContent = tc.ok !== false ? "\u2713" : "\u2717";
        const nameEl = document.createElement("span");
        nameEl.className = "tool-name";
        nameEl.textContent = String(tc.name || "tool");
        row.appendChild(branchEl);
        row.appendChild(statusEl);
        row.appendChild(nameEl);
        if (tc.args) {
          const argsEl = document.createElement("span");
          argsEl.className = "tool-args";
          argsEl.textContent = String(tc.args);
          row.appendChild(argsEl);
        }
        toolsBody.appendChild(row);
        if (tc.ok === false && (tc.summary || tc.error)) {
          const errEl = document.createElement("div");
          errEl.className = "tool-trace-error";
          errEl.textContent = String(tc.summary || tc.error);
          toolsBody.appendChild(errEl);
        }
      }
      toolsBtn.addEventListener("click", () => {
        const closed = toolsBody.classList.toggle("hidden");
        const expanded = !closed;
        toolsBtn.setAttribute("aria-expanded", expanded ? "true" : "false");
        toolsBtn.textContent = (expanded ? "\u25be" : "\u25b8") + " Tools (" + tools.length + ")";
      });
      traceBar.appendChild(toolsBtn);
      traceWrap.appendChild(toolsBody);
    }

    turn.appendChild(traceWrap);
  }

  if (cardData && typeof cardData === "object") {
    turn.appendChild(renderStatCard(cardData));
  } else if (visibleText) {
    const body = document.createElement("div");
    body.className = "assistant-body";
    renderAssistantContent(body, visibleText);
    turn.appendChild(body);
  }

  if (Array.isArray(attachments) && attachments.length > 0) {
    const list = document.createElement("div");
    list.className = "att-list";
    for (let i = 0; i < attachments.length; i += 1) {
      const att = attachments[i];
      const card = document.createElement("div");
      card.className = "att-card";

      const meta = document.createElement("div");
      meta.className = "att-meta";
      const name = document.createElement("span");
      name.className = "att-name";
      name.textContent = att.filename || "file";
      const sub = document.createElement("span");
      sub.className = "att-sub";
      sub.textContent = formatBytes(att.size_bytes) + " · " + (att.mime_type || "file");
      meta.appendChild(name);
      meta.appendChild(sub);

      const dlBtn = document.createElement("button");
      dlBtn.type = "button";
      dlBtn.className = "att-dl-btn";
      dlBtn.textContent = "Download";
      dlBtn.addEventListener("click", () => downloadAttachment(att, dlBtn));

      card.appendChild(meta);
      card.appendChild(dlBtn);
      list.appendChild(card);
    }
    turn.appendChild(list);
  }

  if (Array.isArray(choices) && choices.length > 0) {
    const cList = document.createElement("div");
    cList.className = "choice-list";
    for (let i = 0; i < choices.length; i += 1) {
      const ch = choices[i];
      const card = document.createElement("div");
      card.className = "choice-card";

      const meta = document.createElement("div");
      meta.className = "choice-meta";
      const name = document.createElement("span");
      name.className = "choice-name";
      name.textContent = ch.name || ch.rel_path || "file";
      const sub = document.createElement("span");
      sub.className = "choice-sub";
      const folderLabel = ch.root ? ch.root + "/" + ch.rel_path : ch.rel_path;
      sub.textContent = folderLabel + " · " + formatBytes(ch.size_bytes);
      meta.appendChild(name);
      meta.appendChild(sub);

      const pickBtn = document.createElement("button");
      pickBtn.type = "button";
      pickBtn.className = "choice-btn";
      pickBtn.textContent = "Download";
      pickBtn.addEventListener("click", () => shareAndDownloadFile(ch.root, ch.rel_path, pickBtn));

      card.appendChild(meta);
      card.appendChild(pickBtn);
      cList.appendChild(card);
    }
    turn.appendChild(cList);
  }

  $("messages").appendChild(turn);
  scrollMessagesBottom();
}

/* ── Chat Sending & Thinking Indicator ──────────────────────────────────── */
function createThinkingTurn() {
  hideEmptyState();
  const turn = document.createElement("div");
  turn.id = "thinking-turn";
  turn.className = "turn turn-assistant thinking-turn";
  turn.setAttribute("role", "status");
  turn.setAttribute("aria-live", "polite");

  const head = document.createElement("div");
  head.className = "turn-head";

  const brand = document.createElement("span");
  brand.className = "thinking-brand";
  brand.appendChild(document.createTextNode("zelyr"));
  const bDot = document.createElement("span");
  bDot.className = "thinking-brand-dot";
  bDot.textContent = ".";
  brand.appendChild(bDot);
  brand.appendChild(document.createTextNode(" \u203a"));

  const timerEl = document.createElement("span");
  timerEl.className = "thinking-timer";
  timerEl.textContent = "0s";

  head.appendChild(brand);
  head.appendChild(timerEl);
  turn.appendChild(head);

  const row = document.createElement("div");
  row.className = "thinking-row";

  const ring = document.createElement("span");
  ring.className = "thinking-pulse-ring";
  ring.setAttribute("aria-hidden", "true");

  const label = document.createElement("span");
  label.className = "thinking-label";
  label.textContent = state.prefs.thinkingStyle === "pulse" ? "Zelyr is thinking" : "Thinking...";

  const dots = document.createElement("span");
  dots.className = "thinking-dots";
  dots.setAttribute("aria-hidden", "true");
  for (let i = 0; i < 3; i += 1) {
    dots.appendChild(document.createElement("i"));
  }

  row.appendChild(ring);
  row.appendChild(label);
  row.appendChild(dots);
  turn.appendChild(row);

  $("messages").appendChild(turn);
  if (typeof turn.scrollIntoView === "function") {
    turn.scrollIntoView({ behavior: "smooth", block: "end" });
  } else {
    scrollMessagesBottom();
  }

  const startedAt = Date.now();
  const intervalId = window.setInterval(() => {
    const secs = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
    timerEl.textContent = secs + "s";
    if (secs >= 4 && label.textContent !== "Still working...") {
      label.textContent = "Still working...";
    }
  }, 1000);

  return {
    remove() {
      window.clearInterval(intervalId);
      if (turn.parentNode) {
        turn.parentNode.removeChild(turn);
      }
    },
  };
}

async function sendMessage(rawText) {
  const text = String(rawText || "").trim();
  if (!text || state.sending) return;

  state.sending = true;
  $("send-btn").disabled = true;
  appendUserTurn(text);

  const input = $("message-input");
  input.value = "";
  autoSizeInput();

  const thinking = createThinkingTurn();
  try {
    const res = await apiFetch("/v1/chat", {
      method: "POST",
      body: JSON.stringify({ message: text, session_id: state.sessionId }),
    });
    const data = await res.json();
    thinking.remove();
    if (!res.ok || !data.ok) {
      appendAssistantTurn("Error: " + ((data && data.error) || "Request failed"));
    } else {
      if (data.session_id) saveSessionId(data.session_id);
      appendAssistantTurn(
        data.reply || "",
        data.attachments || [],
        data.choices || [],
        data.card || null,
        data.thought || "",
        data.tool_calls || []
      );
    }
  } catch (err) {
    thinking.remove();
    appendAssistantTurn("Error: " + (err && err.message ? err.message : "Network error"));
  } finally {
    thinking.remove();
    state.sending = false;
    $("send-btn").disabled = false;
    input.focus();
  }
}

function autoSizeInput() {
  const input = $("message-input");
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, 140) + "px";
}

/* ── Files Browser Drawer ───────────────────────────────────────────────── */
function setDrawerStatus(msg) {
  const el = $("drawer-status");
  if (msg) {
    el.textContent = msg;
    el.classList.remove("hidden");
  } else {
    el.textContent = "";
    el.classList.add("hidden");
  }
}

async function loadDrawerFiles() {
  setDrawerStatus("Loading...");
  const listEl = $("drawer-list");
  clearChildren(listEl);

  const params = new URLSearchParams();
  if (state.drawerRoot) params.set("root", state.drawerRoot);
  if (state.drawerDir) params.set("dir", state.drawerDir);
  if (state.drawerQuery) params.set("q", state.drawerQuery);

  try {
    const res = await apiFetch("/v1/files/list?" + params.toString());
    const data = await res.json();
    if (!res.ok || !data.ok) {
      setDrawerStatus((data && data.error) || "Could not list files.");
      return;
    }

    state.drawerRoot = data.active_root || "";
    state.drawerDir = data.dir || "";
    $("drawer-path").textContent = state.drawerDir
      ? state.drawerRoot + "/" + state.drawerDir
      : state.drawerRoot || "Allowed folders";
    $("drawer-up-btn").classList.toggle("hidden", !state.drawerDir);

    const rootsEl = $("drawer-roots");
    clearChildren(rootsEl);
    const roots = Array.isArray(data.roots) ? data.roots : [];
    for (let i = 0; i < roots.length; i += 1) {
      const rName = roots[i];
      const tab = document.createElement("button");
      tab.type = "button";
      tab.className = "root-tab" + (rName === state.drawerRoot ? " is-active" : "");
      tab.textContent = rName;
      tab.addEventListener("click", () => {
        state.drawerRoot = rName;
        state.drawerDir = "";
        loadDrawerFiles();
      });
      rootsEl.appendChild(tab);
    }

    const dirs = Array.isArray(data.dirs) ? data.dirs : [];
    const files = Array.isArray(data.files) ? data.files : [];
    if (dirs.length === 0 && files.length === 0) {
      setDrawerStatus("No shareable files found here.");
      return;
    }
    setDrawerStatus("");

    for (let i = 0; i < dirs.length; i += 1) {
      const d = dirs[i];
      const row = document.createElement("div");
      row.className = "drawer-item";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "drawer-dir-btn";

      const meta = document.createElement("div");
      meta.className = "drawer-item-meta";
      const name = document.createElement("span");
      name.className = "drawer-item-name";
      name.textContent = d.name + "/";
      const sub = document.createElement("span");
      sub.className = "drawer-item-sub";
      sub.textContent = "Folder";
      meta.appendChild(name);
      meta.appendChild(sub);
      btn.appendChild(meta);
      btn.addEventListener("click", () => {
        state.drawerDir = d.rel_path;
        state.drawerQuery = "";
        $("drawer-search").value = "";
        loadDrawerFiles();
      });
      row.appendChild(btn);
      listEl.appendChild(row);
    }

    for (let i = 0; i < files.length; i += 1) {
      const f = files[i];
      const row = document.createElement("div");
      row.className = "drawer-item";

      const meta = document.createElement("div");
      meta.className = "drawer-item-meta";
      const name = document.createElement("span");
      name.className = "drawer-item-name";
      name.textContent = f.name;
      const sub = document.createElement("span");
      sub.className = "drawer-item-sub";
      sub.textContent = formatBytes(f.size_bytes) + " · " + (f.mime_type || "file");
      meta.appendChild(name);
      meta.appendChild(sub);

      const dlBtn = document.createElement("button");
      dlBtn.type = "button";
      dlBtn.className = "att-dl-btn";
      dlBtn.textContent = "Download";
      dlBtn.addEventListener("click", () => shareAndDownloadFile(f.root, f.rel_path, dlBtn));

      row.appendChild(meta);
      row.appendChild(dlBtn);
      listEl.appendChild(row);
    }
  } catch (err) {
    setDrawerStatus(err && err.message ? err.message : "Failed to load files.");
  }
}

function openFilesDrawer() {
  closeCustomizeDrawer();
  closeChatsDrawer();
  $("files-backdrop").classList.remove("hidden");
  $("files-drawer").classList.remove("hidden");
  loadDrawerFiles();
}

function closeFilesDrawer() {
  $("files-backdrop").classList.add("hidden");
  $("files-drawer").classList.add("hidden");
}

/* ── Chats / History Drawer ─────────────────────────────────────────────── */
function formatRelativeTime(tsSec) {
  const ts = Number(tsSec) || 0;
  if (!ts) return "";
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (diff < 60) return "just now";
  if (diff < 3600) return Math.floor(diff / 60) + "m ago";
  if (diff < 86400) return Math.floor(diff / 3600) + "h ago";
  return Math.floor(diff / 86400) + "d ago";
}

function clearChatMessages() {
  const box = $("messages");
  const turns = box.querySelectorAll(".turn");
  for (let i = 0; i < turns.length; i += 1) {
    box.removeChild(turns[i]);
  }
  const empty = $("empty-state");
  if (empty) empty.classList.remove("hidden");
}

async function loadSession(sid) {
  if (!sid) return false;
  try {
    const res = await apiFetch("/v1/sessions/" + encodeURIComponent(sid));
    if (!res.ok) return false;
    const data = await res.json();
    if (!data.ok || !data.session) return false;
    saveSessionId(data.session.id);
    clearChatMessages();
    const msgs = Array.isArray(data.messages) ? data.messages : [];
    for (let i = 0; i < msgs.length; i += 1) {
      const m = msgs[i];
      if (m.role === "user") {
        appendUserTurn(m.content || "");
      } else {
        appendAssistantTurn(m.content || "", [], [], null, m.thought || "", m.tool_calls || []);
      }
    }
    return true;
  } catch (_err) {
    return false;
  }
}

async function createNewChat() {
  try {
    const res = await apiFetch("/v1/sessions", {
      method: "POST",
      body: JSON.stringify({ title: "New Session" }),
    });
    const data = await res.json();
    if (res.ok && data.ok && data.session) {
      saveSessionId(data.session.id);
    } else {
      saveSessionId("");
    }
  } catch (_err) {
    saveSessionId("");
  }
  clearChatMessages();
  closeChatsDrawer();
}

function setChatsStatus(msg) {
  const el = $("chats-status");
  if (!el) return;
  if (msg) {
    el.textContent = msg;
    el.classList.remove("hidden");
  } else {
    el.textContent = "";
    el.classList.add("hidden");
  }
}

async function loadSessions() {
  setChatsStatus("Loading...");
  const listEl = $("chats-list");
  clearChildren(listEl);
  try {
    const res = await apiFetch("/v1/sessions");
    const data = await res.json();
    if (!res.ok || !data.ok) {
      setChatsStatus((data && data.error) || "Could not load sessions.");
      return;
    }
    const sessions = Array.isArray(data.sessions) ? data.sessions : [];
    if (sessions.length === 0) {
      setChatsStatus("No saved chats yet.");
      return;
    }
    setChatsStatus("");
    for (let i = 0; i < sessions.length; i += 1) {
      const s = sessions[i];
      const item = document.createElement("div");
      item.className = "chat-sess-item" + (s.id === state.sessionId ? " is-active" : "");

      const top = document.createElement("div");
      top.className = "chat-sess-top";

      const mainBtn = document.createElement("button");
      mainBtn.type = "button";
      mainBtn.className = "chat-sess-main";
      const titleEl = document.createElement("span");
      titleEl.className = "chat-sess-title";
      titleEl.textContent = s.title || "New Session";
      const metaEl = document.createElement("span");
      metaEl.className = "chat-sess-meta";
      const rel = formatRelativeTime(s.updated_at);
      metaEl.textContent = (s.message_count || 0) + " msg" + (rel ? " · " + rel : "");
      mainBtn.appendChild(titleEl);
      mainBtn.appendChild(metaEl);
      mainBtn.addEventListener("click", async () => {
        await loadSession(s.id);
        closeChatsDrawer();
      });

      const acts = document.createElement("div");
      acts.className = "chat-sess-actions";

      const renBtn = document.createElement("button");
      renBtn.type = "button";
      renBtn.className = "copy-mini-btn";
      renBtn.textContent = "Rename";

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "copy-mini-btn danger-btn";
      delBtn.textContent = "Del";
      delBtn.addEventListener("click", async () => {
        await apiFetch("/v1/sessions/" + encodeURIComponent(s.id), { method: "DELETE" });
        if (s.id === state.sessionId) {
          saveSessionId("");
          clearChatMessages();
        }
        loadSessions();
      });

      acts.appendChild(renBtn);
      acts.appendChild(delBtn);
      top.appendChild(mainBtn);
      top.appendChild(acts);
      item.appendChild(top);

      const renRow = document.createElement("div");
      renRow.className = "chat-rename-row hidden";
      const renInp = document.createElement("input");
      renInp.type = "text";
      renInp.maxLength = 120;
      renInp.className = "custom-input";
      renInp.value = s.title || "";
      const renSave = document.createElement("button");
      renSave.type = "button";
      renSave.className = "copy-mini-btn";
      renSave.textContent = "Save";
      renSave.addEventListener("click", async () => {
        const nextTitle = renInp.value.trim();
        if (!nextTitle) return;
        const r = await apiFetch("/v1/sessions/" + encodeURIComponent(s.id), {
          method: "PATCH",
          body: JSON.stringify({ title: nextTitle }),
        });
        if (r.ok) {
          loadSessions();
        }
      });
      renRow.appendChild(renInp);
      renRow.appendChild(renSave);
      item.appendChild(renRow);

      renBtn.addEventListener("click", () => {
        renRow.classList.toggle("hidden");
        if (!renRow.classList.contains("hidden")) renInp.focus();
      });

      listEl.appendChild(item);
    }
  } catch (err) {
    setChatsStatus(err && err.message ? err.message : "Failed to load sessions.");
  }
}

function openChatsDrawer() {
  closeFilesDrawer();
  closeCustomizeDrawer();
  $("chats-backdrop").classList.remove("hidden");
  $("chats-drawer").classList.remove("hidden");
  loadSessions();
}

function closeChatsDrawer() {
  $("chats-backdrop").classList.add("hidden");
  $("chats-drawer").classList.add("hidden");
}

/* ── Customize Drawer ───────────────────────────────────────────────────── */
function showCustomMsg(msg) {
  const el = $("custom-msg");
  if (!el) return;
  if (msg) {
    el.textContent = msg;
    el.classList.remove("hidden");
    window.setTimeout(() => el.classList.add("hidden"), 2200);
  } else {
    el.classList.add("hidden");
  }
}

function renderSegButtons(containerId, options, activeVal, onSelect) {
  const el = $(containerId);
  if (!el) return;
  clearChildren(el);
  for (let i = 0; i < options.length; i += 1) {
    const opt = options[i];
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "seg-btn" + (opt.id === activeVal ? " is-active" : "");
    btn.textContent = opt.label;
    btn.addEventListener("click", () => onSelect(opt.id));
    el.appendChild(btn);
  }
}

function renderCardsEditor() {
  const box = $("cards-editor");
  if (!box) return;
  clearChildren(box);
  const cards = state.prefs.starterCards;
  for (let i = 0; i < cards.length; i += 1) {
    const c = cards[i];
    const row = document.createElement("div");
    row.className = "card-edit-row";

    const lblInp = document.createElement("input");
    lblInp.className = "custom-input";
    lblInp.type = "text";
    lblInp.maxLength = 32;
    lblInp.placeholder = "Label";
    lblInp.value = c.label;

    const descInp = document.createElement("input");
    descInp.className = "custom-input";
    descInp.type = "text";
    descInp.maxLength = 64;
    descInp.placeholder = "Subtitle";
    descInp.value = c.desc;

    const prmInp = document.createElement("input");
    prmInp.className = "custom-input";
    prmInp.type = "text";
    prmInp.maxLength = 160;
    prmInp.placeholder = "Prompt or /command";
    prmInp.value = c.prompt;

    const syncRow = () => {
      const nl = lblInp.value.trim();
      const np = prmInp.value.trim();
      if (nl && np) {
        c.label = nl;
        c.desc = descInp.value.trim() || np;
        c.prompt = np;
        savePrefs();
        renderStarterGrid();
      }
    };
    lblInp.addEventListener("input", syncRow);
    descInp.addEventListener("input", syncRow);
    prmInp.addEventListener("input", syncRow);

    const acts = document.createElement("div");
    acts.className = "card-edit-actions";

    const upBtn = document.createElement("button");
    upBtn.type = "button";
    upBtn.className = "copy-mini-btn";
    upBtn.textContent = "Up";
    upBtn.disabled = i === 0;
    upBtn.addEventListener("click", () => {
      if (i <= 0) return;
      const tmp = cards[i - 1];
      cards[i - 1] = cards[i];
      cards[i] = tmp;
      savePrefs();
      renderStarterGrid();
      renderCardsEditor();
    });

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "copy-mini-btn danger-btn";
    delBtn.textContent = "Remove";
    delBtn.addEventListener("click", () => {
      cards.splice(i, 1);
      savePrefs();
      renderStarterGrid();
      renderCardsEditor();
    });

    acts.appendChild(upBtn);
    acts.appendChild(delBtn);
    row.appendChild(lblInp);
    row.appendChild(descInp);
    row.appendChild(prmInp);
    row.appendChild(acts);
    box.appendChild(row);
  }
}

function renderCustomizeDrawer() {
  const p = state.prefs;
  const presetGrid = $("preset-grid");
  clearChildren(presetGrid);
  for (let i = 0; i < THEME_PRESETS.length; i += 1) {
    const tp = THEME_PRESETS[i];
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "preset-btn" + (p.theme === tp.id ? " is-active" : "");
    btn.setAttribute("data-preset-id", tp.id);
    const sw = document.createElement("span");
    sw.className = "preset-swatch preset-swatch-" + tp.id;
    const lbl = document.createElement("span");
    lbl.textContent = tp.label;
    btn.appendChild(sw);
    btn.appendChild(lbl);
    btn.addEventListener("click", () => {
      state.prefs.theme = tp.id;
      state.prefs.accent = "";
      savePrefs();
      applyPrefs();
      renderCustomizeDrawer();
    });
    presetGrid.appendChild(btn);
  }

  const hexVal = p.accent && HEX_RE.test(p.accent) ? p.accent : "#a998ff";
  $("accent-picker").value = hexVal;
  $("accent-hex").value = hexVal;

  renderSegButtons("seg-bg", [{ id: "grid", label: "Grid" }, { id: "dots", label: "Dots" }, { id: "none", label: "None" }], p.bg, (v) => {
    state.prefs.bg = v;
    savePrefs();
    applyPrefs();
    renderCustomizeDrawer();
  });
  renderSegButtons("seg-corners", [{ id: "sharp", label: "Sharp" }, { id: "balanced", label: "Balanced" }, { id: "rounded", label: "Rounded" }], p.corners, (v) => {
    state.prefs.corners = v;
    savePrefs();
    applyPrefs();
    renderCustomizeDrawer();
  });
  renderSegButtons("seg-density", [{ id: "compact", label: "Compact" }, { id: "default", label: "Default" }, { id: "comfortable", label: "Comfortable" }], p.density, (v) => {
    state.prefs.density = v;
    savePrefs();
    applyPrefs();
    renderCustomizeDrawer();
  });
  renderSegButtons("seg-width", [{ id: "focused", label: "Focused" }, { id: "wide", label: "Wide" }, { id: "full", label: "Full" }], p.width, (v) => {
    state.prefs.width = v;
    savePrefs();
    applyPrefs();
    renderCustomizeDrawer();
  });
  renderSegButtons("seg-thinking", [{ id: "shimmer", label: "Shimmer" }, { id: "pulse", label: "Pulse" }, { id: "minimal", label: "Minimal" }], p.thinkingStyle || "shimmer", (v) => {
    state.prefs.thinkingStyle = v;
    savePrefs();
    applyPrefs();
    renderCustomizeDrawer();
  });

  $("toggle-glow").checked = p.glow;
  $("custom-title-input").value = p.title;
  $("custom-tagline-input").value = p.tagline;
  $("toggle-starters").checked = p.showStarters;
  $("toggle-status-badge").checked = p.showStatusBadge;
  $("toggle-timestamps").checked = p.showTimestamps;
  renderCardsEditor();
}

function openCustomizeDrawer() {
  closeFilesDrawer();
  closeChatsDrawer();
  renderCustomizeDrawer();
  $("custom-backdrop").classList.remove("hidden");
  $("custom-drawer").classList.remove("hidden");
}

function closeCustomizeDrawer() {
  $("custom-backdrop").classList.add("hidden");
  $("custom-drawer").classList.add("hidden");
}

/* ── Boot ───────────────────────────────────────────────────────────────── */
async function attemptConnect(tok) {
  const clean = String(tok || "").trim();
  if (!clean) {
    showPairView("Bearer token is required.");
    return;
  }
  saveToken(clean);
  const btn = $("connect-btn");
  btn.disabled = true;
  try {
    const res = await apiFetch("/v1/status");
    if (!res.ok) throw new Error("Connection failed (" + res.status + ")");
    showChatView();
    await refreshStatus();
    if (state.sessionId) {
      const loaded = await loadSession(state.sessionId);
      if (!loaded) saveSessionId("");
    }
  } catch (err) {
    saveToken("");
    showPairView(err && err.message ? err.message : "Could not connect.");
  } finally {
    btn.disabled = false;
  }
}

function init() {
  state.sessionId = loadSavedSessionId();
  state.prefs = loadPrefs();
  applyPrefs();

  let saved = loadSavedToken();
  if (window.location.hash && window.location.hash.length > 1) {
    const hashParams = new URLSearchParams(window.location.hash.slice(1));
    const hashToken = (hashParams.get("token") || "").trim();
    if (hashToken) {
      window.history.replaceState(null, "", window.location.pathname + window.location.search);
      saveToken(hashToken);
      saved = hashToken;
    }
  }

  if ("serviceWorker" in navigator && window.isSecureContext) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }

  $("pair-form").addEventListener("submit", (e) => {
    e.preventDefault();
    attemptConnect($("token-input").value);
  });

  $("toggle-token-btn").addEventListener("click", () => {
    const inp = $("token-input");
    inp.type = inp.type === "password" ? "text" : "password";
  });

  $("paste-token-btn").addEventListener("click", async () => {
    if (navigator.clipboard && window.isSecureContext) {
      try {
        const clip = await navigator.clipboard.readText();
        if (clip) $("token-input").value = clip.trim();
        return;
      } catch (_err) {
        // Fall through to focus input.
      }
    }
    $("token-input").focus();
  });

  $("copy-cmd-btn").addEventListener("click", () => {
    copyText("zelyr gateway").then(() => {
      $("copy-cmd-btn").textContent = "Copied";
      window.setTimeout(() => {
        $("copy-cmd-btn").textContent = "Copy";
      }, 1200);
    });
  });

  $("refresh-btn").addEventListener("click", () => refreshStatus());
  $("disconnect-btn").addEventListener("click", () => {
    saveToken("");
    showPairView("");
  });

  const msgInput = $("message-input");
  msgInput.addEventListener("input", autoSizeInput);
  msgInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage(msgInput.value);
    }
  });

  $("composer").addEventListener("submit", (e) => {
    e.preventDefault();
    sendMessage(msgInput.value);
  });

  $("files-btn").addEventListener("click", openFilesDrawer);
  $("drawer-close-btn").addEventListener("click", closeFilesDrawer);
  $("files-backdrop").addEventListener("click", closeFilesDrawer);

  $("chats-btn").addEventListener("click", openChatsDrawer);
  $("chats-close-btn").addEventListener("click", closeChatsDrawer);
  $("chats-backdrop").addEventListener("click", closeChatsDrawer);
  $("new-chat-btn").addEventListener("click", createNewChat);
  $("drawer-up-btn").addEventListener("click", () => {
    if (!state.drawerDir) return;
    const idx = state.drawerDir.lastIndexOf("/");
    state.drawerDir = idx >= 0 ? state.drawerDir.slice(0, idx) : "";
    loadDrawerFiles();
  });
  $("drawer-search").addEventListener("input", (e) => {
    state.drawerQuery = (e.target.value || "").trim();
    if (state.drawerSearchTimer) window.clearTimeout(state.drawerSearchTimer);
    state.drawerSearchTimer = window.setTimeout(loadDrawerFiles, 180);
  });

  // Customize drawer bindings
  $("customize-btn").addEventListener("click", openCustomizeDrawer);
  $("custom-close-btn").addEventListener("click", closeCustomizeDrawer);
  $("custom-backdrop").addEventListener("click", closeCustomizeDrawer);

  $("accent-picker").addEventListener("input", (e) => {
    const val = String(e.target.value || "").trim().toLowerCase();
    if (HEX_RE.test(val)) {
      state.prefs.accent = val;
      $("accent-hex").value = val;
      savePrefs();
      applyPrefs();
    }
  });
  $("accent-hex").addEventListener("input", (e) => {
    const val = String(e.target.value || "").trim().toLowerCase();
    if (HEX_RE.test(val)) {
      state.prefs.accent = val;
      $("accent-picker").value = val;
      savePrefs();
      applyPrefs();
    }
  });
  $("pc-accent-btn").addEventListener("click", () => {
    if (!state.pcAccent || !HEX_RE.test(state.pcAccent)) return;
    state.prefs.accent = state.pcAccent;
    savePrefs();
    applyPrefs();
    renderCustomizeDrawer();
    showCustomMsg("Applied PC accent " + state.pcAccent);
  });

  $("toggle-glow").addEventListener("change", (e) => {
    state.prefs.glow = Boolean(e.target.checked);
    savePrefs();
    applyPrefs();
  });
  $("custom-title-input").addEventListener("input", (e) => {
    state.prefs.title = String(e.target.value || "").trim().slice(0, 32) || "Zelyr.";
    savePrefs();
    applyPrefs();
  });
  $("custom-tagline-input").addEventListener("input", (e) => {
    state.prefs.tagline = String(e.target.value || "").trim().slice(0, 90) || "Your AI. Your machine. Your rules.";
    savePrefs();
    applyPrefs();
  });
  $("toggle-starters").addEventListener("change", (e) => {
    state.prefs.showStarters = Boolean(e.target.checked);
    savePrefs();
    applyPrefs();
  });
  $("toggle-status-badge").addEventListener("change", (e) => {
    state.prefs.showStatusBadge = Boolean(e.target.checked);
    savePrefs();
    applyPrefs();
  });
  $("toggle-timestamps").addEventListener("change", (e) => {
    state.prefs.showTimestamps = Boolean(e.target.checked);
    savePrefs();
  });

  $("add-card-btn").addEventListener("click", () => {
    if (state.prefs.starterCards.length >= 8) {
      showCustomMsg("Maximum 8 starter cards.");
      return;
    }
    state.prefs.starterCards.push({ label: "New Card", desc: "Quick action", prompt: "/status" });
    savePrefs();
    applyPrefs();
    renderCardsEditor();
  });

  $("export-cfg-btn").addEventListener("click", () => {
    const blob = new Blob([JSON.stringify(state.prefs, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "zelyr-webui-config.json";
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.setTimeout(() => URL.revokeObjectURL(url), 2000);
    showCustomMsg("Exported config JSON.");
  });

  $("import-cfg-btn").addEventListener("click", () => $("import-cfg-file").click());
  $("import-cfg-file").addEventListener("change", (e) => {
    const file = e.target.files && e.target.files[0];
    e.target.value = "";
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      try {
        const parsed = JSON.parse(String(reader.result || "{}"));
        state.prefs = validatePrefs(parsed);
        savePrefs();
        applyPrefs();
        renderCustomizeDrawer();
        showCustomMsg("Imported config.");
      } catch (_err) {
        showCustomMsg("Invalid JSON config.");
      }
    };
    reader.readAsText(file);
  });

  $("reset-cfg-btn").addEventListener("click", () => {
    state.prefs = defaultPrefs();
    savePrefs();
    applyPrefs();
    renderCustomizeDrawer();
    showCustomMsg("Reset to defaults.");
  });

  if (saved) {
    $("token-input").value = saved;
    attemptConnect(saved);
  } else {
    showPairView("");
  }
}

document.addEventListener("DOMContentLoaded", init);
