import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ChevronRight,
  Folder,
  GitBranch,
  LayoutGrid,
  PanelLeftOpen,
  PanelRight,
  RefreshCw,
  Terminal,
  X,
} from "lucide-react";
import { listen } from "@tauri-apps/api/event";
import { Markdown } from "./components/Markdown";
import { Sidebar } from "./components/Sidebar";
import { TopControls } from "./components/TopControls";
import { Composer } from "./components/Composer";
import { ShortcutSettingsModal } from "./components/ShortcutSettingsModal";
import { StatusPopover } from "./components/StatusPopover";
import { AutonomyDrawer } from "./components/AutonomyDrawer";
import { useKeybindings } from "./hooks/useKeybindings";
import {
  eventToCombo,
  formatCombo,
  normalizeCombo,
  type KeybindingId,
} from "./lib/keybindings";
import { api } from "./lib/api";
import type {
  ChatStreamEvent,
  HealthResponse,
  SessionMessage,
  SessionSummary,
  UiSettings,
} from "./types";

const DEFAULT_UI_SETTINGS: UiSettings = {
  safety_mode: "ask",
  wayland_sandbox: "direct",
  tool_schema_mode: "auto",
  auto_syntax_check: true,
  show_thinking: true,
};

const STARTERS = [
  {
    index: "01",
    title: "Check recent errors",
    desc: "Inspect failing systemd units and journal logs",
    prompt: "Check failing systemd units and recent error entries in journalctl.",
    Icon: Terminal,
  },
  {
    index: "02",
    title: "Organize Files",
    desc: "Sort messy folders safely",
    prompt: "Help me organize the files in my Downloads folder safely.",
    Icon: Folder,
  },
  {
    index: "03",
    title: "Inspect Workspace",
    desc: "Git status and recent commits",
    prompt: "Inspect this workspace: summarize git status, recent commits, and project structure.",
    Icon: GitBranch,
  },
  {
    index: "04",
    title: "PC Automation",
    desc: "Open windows and local services",
    prompt: "List my open windows and check which local services are running.",
    Icon: LayoutGrid,
  },
] as const;

type FocusZone = "sidebar" | "actions" | "composer" | "top";
type TypingField = "composer" | "search" | null;
type ContextSize = "32k" | "64k" | "128k";

const TOP_CONTROL_COUNT = 3;

export default function App() {
  const [sidebarOpen, setSidebarOpen] = useState(() =>
    typeof window !== "undefined" ? window.innerWidth >= 760 : true,
  );
  const [sidebarInstant, setSidebarInstant] = useState(false);
  const lastWidthRef = useRef<number>(
    typeof window !== "undefined" ? window.innerWidth : 1220,
  );

  const [health, setHealth] = useState<HealthResponse>({
    online: false,
    base_url: "http://127.0.0.1:41146",
  });
  const [startingGateway, setStartingGateway] = useState(false);

  const [models, setModels] = useState<string[]>([]);
  const [activeModel, setActiveModel] = useState<string>("gemma4:e4b");
  const [contextSize, setContextSize] = useState<ContextSize>("128k");
  const [thinkingOn, setThinkingOn] = useState(true);

  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [search, setSearch] = useState("");
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [activeTitle, setActiveTitle] = useState("New Session");
  const [messages, setMessages] = useState<SessionMessage[]>([]);
  const [expandedThoughts, setExpandedThoughts] = useState<Record<number, boolean>>({});
  const [expandedTools, setExpandedTools] = useState<Record<string, boolean>>({});
  const [undoPending, setUndoPending] = useState<Record<string, boolean>>({});
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settings, setSettings] = useState<UiSettings>(DEFAULT_UI_SETTINGS);
  const [waylandBackends, setWaylandBackends] = useState<string[]>([]);
  const [settingsNote, setSettingsNote] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [autonomyOpen, setAutonomyOpen] = useState(false);

  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [thinkingElapsed, setThinkingElapsed] = useState(0);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);

  // Keyboard-navigation state (HJKL + arrows, instant logical focus).
  const [focusZone, setFocusZone] = useState<FocusZone>("composer");
  const [editing, setEditing] = useState<TypingField>(null);
  const [sidebarIdx, setSidebarIdx] = useState(0);
  const [actionsIdx, setActionsIdx] = useState(0);
  const [topIdx, setTopIdx] = useState(0);
  const [modelMenuOpen, setModelMenuOpen] = useState(false);
  const [modelMenuIdx, setModelMenuIdx] = useState(0);

  const { bindings, setBinding, resetBindings } = useKeybindings();

  const composerRef = useRef<HTMLTextAreaElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const scrollEndRef = useRef<HTMLDivElement>(null);
  const streamTargetIdxRef = useRef<number | null>(null);

  const refreshBackend = useCallback(async () => {
    try {
      const h = await api.health();
      setHealth(h);
      if (h.online) {
        setErrorBanner(null);
        const [mRes, sRes, cfgRes] = await Promise.allSettled([
          api.models(),
          api.listSessions(),
          api.getSettings(),
        ]);
        if (mRes.status === "fulfilled" && mRes.value.ok) {
          setModels(mRes.value.models);
          if (mRes.value.active_model) setActiveModel(mRes.value.active_model);
        }
        if (sRes.status === "fulfilled" && sRes.value.ok) {
          setSessions(sRes.value.sessions);
        }
        if (cfgRes.status === "fulfilled" && cfgRes.value.ok) {
          setSettings(cfgRes.value.settings);
          setThinkingOn(cfgRes.value.settings.show_thinking);
          setWaylandBackends(cfgRes.value.wayland_backends ?? []);
        }
      }
    } catch (err) {
      setHealth((prev) => ({
        ...prev,
        online: false,
        error: err instanceof Error ? err.message : String(err),
      }));
    }
  }, []);

  useEffect(() => {
    void refreshBackend();
  }, [refreshBackend]);

  useEffect(() => {
    scrollEndRef.current?.scrollIntoView({ behavior: "auto" });
  }, [messages.length, sending]);

  useEffect(() => {
    if (!sending) {
      setThinkingElapsed(0);
      return;
    }
    const started = performance.now();
    const id = window.setInterval(() => {
      setThinkingElapsed((performance.now() - started) / 1000);
    }, 100);
    return () => window.clearInterval(id);
  }, [sending]);

  // Sync real DOM focus with the logical keyboard editing state.
  useEffect(() => {
    if (editing === "composer") {
      composerRef.current?.focus();
    } else if (editing === "search") {
      searchRef.current?.focus();
    } else {
      const active = document.activeElement as HTMLElement | null;
      if (active && (active.tagName === "INPUT" || active.tagName === "TEXTAREA")) {
        active.blur();
      }
    }
  }, [editing]);

  // Listen for live SSE events forwarded from Rust (bearer token never leaves Rust).
  useEffect(() => {
    let disposed = false;
    let unlisten: (() => void) | null = null;
    void listen<ChatStreamEvent>("zelyr-chat-stream", (ev) => {
      if (disposed) return;
      const payload = ev.payload;
      const targetIdx = streamTargetIdxRef.current;

      if (payload.type === "thought") {
        setMessages((prev) => {
          const next = [...prev];
          const idx = targetIdx !== null && targetIdx < next.length ? targetIdx : next.length - 1;
          if (idx >= 0 && next[idx].role === "assistant") {
            next[idx] = {
              ...next[idx],
              thought: `${next[idx].thought ?? ""}${payload.delta}`,
            };
          }
          return next;
        });
      } else if (payload.type === "tool") {
        setMessages((prev) => {
          const next = [...prev];
          const idx = targetIdx !== null && targetIdx < next.length ? targetIdx : next.length - 1;
          if (idx >= 0 && next[idx].role === "assistant") {
            const tools = [...(next[idx].tools ?? [])];
            const callId = payload.id || payload.name;
            const existing = tools.findIndex((t) => t.id === callId);
            const entry = {
              id: callId,
              name: payload.name,
              status: payload.status,
              summary: payload.summary,
              args: payload.args,
              result: payload.result,
              duration_ms: payload.duration_ms,
              backup_id: payload.backup_id,
              backup_action: payload.backup_action,
              undo_available: payload.undo_available,
              undo_status: payload.undo_status,
            };
            if (existing >= 0) {
              tools[existing] = { ...tools[existing], ...entry };
            } else {
              tools.push(entry);
            }
            next[idx] = { ...next[idx], tools };
          }
          return next;
        });
      } else if (payload.type === "token") {
        setMessages((prev) => {
          const next = [...prev];
          const idx = targetIdx !== null && targetIdx < next.length ? targetIdx : next.length - 1;
          if (idx >= 0 && next[idx].role === "assistant") {
            next[idx] = {
              ...next[idx],
              content: `${next[idx].content}${payload.delta}`,
            };
          }
          return next;
        });
      } else if (payload.type === "done") {
        if (payload.session_id) setActiveSessionId(payload.session_id);
        if (payload.title) setActiveTitle(payload.title);
      } else if (payload.type === "error") {
        setErrorBanner(payload.message || "Streaming error.");
      }
    }).then((fn) => {
      if (disposed) {
        fn();
      } else {
        unlisten = fn;
      }
    });
    return () => {
      disposed = true;
      if (unlisten) unlisten();
    };
  }, []);

  const handleNewChat = useCallback(() => {
    setActiveSessionId(null);
    setActiveTitle("New Session");
    setMessages([]);
    setExpandedThoughts({});
    setErrorBanner(null);
    setModelMenuOpen(false);
    setFocusZone("composer");
    setEditing("composer");
    composerRef.current?.focus();
  }, []);

  // Auto-collapse sidebar synchronously when crossing below 760px.
  useEffect(() => {
    const onResize = () => {
      const w = window.innerWidth;
      const prev = lastWidthRef.current;
      lastWidthRef.current = w;
      if (w < 760 && prev >= 760) {
        setSidebarInstant(true);
        setSidebarOpen(false);
      } else if (w >= 760 && prev < 760) {
        setSidebarInstant(true);
        setSidebarOpen(true);
      }
    };
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  const openSession = useCallback(async (sid: string) => {
    setErrorBanner(null);
    setModelMenuOpen(false);
    try {
      const detail = await api.getSession(sid);
      setActiveSessionId(detail.session.session_id);
      setActiveTitle(detail.session.title || "Session");
      setMessages(detail.messages.map((m) => ({ ...m, animate: false })));
      setExpandedThoughts({});
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const deleteSession = useCallback(
    async (sid: string) => {
      try {
        await api.deleteSession(sid);
        setSessions((prev) => prev.filter((s) => s.session_id !== sid));
        if (activeSessionId === sid) handleNewChat();
      } catch (err) {
        setErrorBanner(err instanceof Error ? err.message : String(err));
      }
    },
    [activeSessionId, handleNewChat],
  );

  const sendMessage = useCallback(
    async (raw: string) => {
      const text = raw.trim();
      if (!text || sending) return;
      setDraft("");
      setErrorBanner(null);
      setModelMenuOpen(false);
      setFocusZone("composer");
      setEditing("composer");
      setSending(true);
      const placeholderIdx = messages.length + 1;
      streamTargetIdxRef.current = placeholderIdx;
      setMessages((prev) => [
        ...prev,
        { role: "user", content: text, animate: true },
        { role: "assistant", content: "", thought: "", tools: [], animate: true },
      ]);

      try {
        const streamRes = await api.chatStream(text, activeSessionId);
        if (!streamRes.used_stream) {
          // Graceful fallback to blocking /v1/chat when /v1/chat/stream returns 404.
          const resp = await api.chat(text, activeSessionId);
          setActiveSessionId(resp.session_id);
          setActiveTitle(resp.title || activeTitle);
          setMessages((prev) => {
            const next = [...prev];
            if (placeholderIdx < next.length && next[placeholderIdx].role === "assistant") {
              next[placeholderIdx] = {
                role: "assistant",
                content: resp.reply,
                thought: resp.thought ?? null,
                animate: false,
              };
            }
            return next;
          });
        }
        try {
          const sRes = await api.listSessions();
          if (sRes.ok) setSessions(sRes.sessions);
        } catch {
          // Keep completed reply intact if session refresh fails.
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        setErrorBanner(msg);
        // Remove empty placeholder on hard failure so no fake bubble remains.
        setMessages((prev) =>
          prev.filter(
            (m, i) => !(i === placeholderIdx && m.role === "assistant" && !m.content && !m.thought),
          ),
        );
      } finally {
        streamTargetIdxRef.current = null;
        setSending(false);
        setFocusZone("composer");
        setEditing("composer");
        composerRef.current?.focus();
      }
    },
    [activeSessionId, activeTitle, messages.length, sending],
  );

  const updateSetting = useCallback(async (patch: Partial<UiSettings>) => {
    setSettings((prev) => ({ ...prev, ...patch }));
    if (patch.show_thinking !== undefined) setThinkingOn(patch.show_thinking);
    setSettingsNote({ kind: "ok", text: "Saving..." });
    try {
      const res = await api.updateSettings(patch);
      setSettings(res.settings);
      setThinkingOn(res.settings.show_thinking);
      setWaylandBackends(res.wayland_backends ?? []);
      setSettingsNote({ kind: "ok", text: "Saved" });
    } catch (err) {
      setSettingsNote({
        kind: "err",
        text: err instanceof Error ? err.message : String(err),
      });
    }
  }, []);

  const openSettings = useCallback(() => {
    setSettingsNote(null);
    setModelMenuOpen(false);
    setEditing(null);
    setSettingsOpen(true);
    void api
      .getSettings()
      .then((res) => {
        if (res.ok) {
          setSettings(res.settings);
          setThinkingOn(res.settings.show_thinking);
          setWaylandBackends(res.wayland_backends ?? []);
        }
      })
      .catch((err) => {
        setSettingsNote({
          kind: "err",
          text: err instanceof Error ? err.message : String(err),
        });
      });
  }, []);

  const handleUndoBackup = useCallback(async (msgIdx: number, toolId: string, backupId: string) => {
    const key = `${msgIdx}:${toolId}`;
    setUndoPending((prev) => ({ ...prev, [key]: true }));
    try {
      const res = await api.undoBackup(backupId);
      setMessages((prev) => {
        const next = [...prev];
        const msg = next[msgIdx];
        if (!msg || !msg.tools) return prev;
        next[msgIdx] = {
          ...msg,
          tools: msg.tools.map((tool) =>
            tool.id === toolId
              ? {
                  ...tool,
                  undo_available: res.ok ? false : false,
                  undo_status: res.status || (res.ok ? "undone" : "failed"),
                  undo_message: res.message,
                }
              : tool,
          ),
        };
        return next;
      });
    } catch (err) {
      const errMsg = err instanceof Error ? err.message : String(err);
      setMessages((prev) => {
        const next = [...prev];
        const msg = next[msgIdx];
        if (!msg || !msg.tools) return prev;
        next[msgIdx] = {
          ...msg,
          tools: msg.tools.map((tool) =>
            tool.id === toolId
              ? {
                  ...tool,
                  undo_status: "failed",
                  undo_message: errMsg,
                }
              : tool,
          ),
        };
        return next;
      });
    } finally {
      setUndoPending((prev) => ({ ...prev, [key]: false }));
    }
  }, []);

  const handleStartGateway = useCallback(async () => {
    setStartingGateway(true);
    try {
      await api.startGateway();
      await new Promise((r) => setTimeout(r, 800));
      await refreshBackend();
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : String(err));
    } finally {
      setStartingGateway(false);
    }
  }, [refreshBackend]);

  const filteredSessions = useMemo(() => {
    const q = search.trim().toLowerCase();
    return sessions.filter((s) => {
      if ((s.message_count ?? 1) === 0 && s.session_id !== activeSessionId) return false;
      if (!q) return true;
      return s.title.toLowerCase().includes(q);
    });
  }, [sessions, search, activeSessionId]);

  const clampedSidebarIdx = filteredSessions.length
    ? Math.min(Math.max(sidebarIdx, 0), filteredSessions.length - 1)
    : 0;

  const modelOptions = useMemo(() => {
    const list = [activeModel, ...models].filter(Boolean);
    return Array.from(new Set(list));
  }, [activeModel, models]);

  // ---- Keyboard navigation actions -------------------------------------

  const openModelMenu = useCallback(() => {
    setEditing(null);
    setModelMenuOpen(false);
    setFocusZone("top");
    setTopIdx(0);
    setModelMenuIdx(Math.max(0, modelOptions.indexOf(activeModel)));
    setModelMenuOpen(true);
  }, [modelOptions, activeModel]);

  const selectModel = useCallback((model: string) => {
    setActiveModel(model);
    setModelMenuOpen(false);
    setFocusZone("top");
    setTopIdx(0);
  }, []);

  const cycleContext = useCallback(() => {
    setContextSize((prev) => (prev === "32k" ? "64k" : prev === "64k" ? "128k" : "32k"));
  }, []);

  const toggleThink = useCallback(() => {
    setThinkingOn((v) => !v);
  }, []);

  const moveWithin = useCallback(
    (dir: -1 | 1) => {
      if (focusZone === "sidebar") {
        const len = filteredSessions.length;
        if (!len) return;
        setSidebarIdx((prev) => (Math.min(prev, len - 1) + dir + len) % len);
      } else if (focusZone === "actions") {
        setActionsIdx((prev) => (prev + dir + STARTERS.length) % STARTERS.length);
      } else if (focusZone === "top") {
        setTopIdx((prev) => (prev + dir + TOP_CONTROL_COUNT) % TOP_CONTROL_COUNT);
      }
    },
    [focusZone, filteredSessions.length],
  );

  const moveZone = useCallback(
    (dir: -1 | 1) => {
      const zones: FocusZone[] =
        messages.length === 0
          ? ["sidebar", "actions", "composer", "top"]
          : ["sidebar", "composer", "top"];
      const current = zones.includes(focusZone) ? focusZone : "composer";
      const next = zones[(zones.indexOf(current) + dir + zones.length) % zones.length];
      setModelMenuOpen(false);
      setFocusZone(next);
      if (next === "composer") {
        setEditing("composer");
      } else {
        setEditing(null);
        if (next === "sidebar" && !sidebarOpen) {
          setSidebarInstant(true);
          setSidebarOpen(true);
        }
      }
    },
    [focusZone, messages.length, sidebarOpen],
  );

  const activate = useCallback(() => {
    if (focusZone === "sidebar") {
      const session = filteredSessions[clampedSidebarIdx];
      if (session) void openSession(session.session_id);
    } else if (focusZone === "actions") {
      const starter = STARTERS[Math.min(Math.max(actionsIdx, 0), STARTERS.length - 1)];
      setFocusZone("composer");
      void sendMessage(starter.prompt);
    } else if (focusZone === "composer") {
      setEditing("composer");
    } else if (focusZone === "top") {
      if (topIdx === 0) openModelMenu();
      else if (topIdx === 1) cycleContext();
      else toggleThink();
    }
  }, [
    focusZone,
    filteredSessions,
    clampedSidebarIdx,
    actionsIdx,
    topIdx,
    openSession,
    sendMessage,
    openModelMenu,
    cycleContext,
    toggleThink,
  ]);

  // Global keyboard handler: customisable shortcuts + HJKL/arrow navigation.
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      // The shortcuts modal owns its own key handling.
      if (shortcutsOpen) return;
      if (settingsOpen) {
        if (e.key === "Escape") {
          e.preventDefault();
          setSettingsOpen(false);
        }
        return;
      }

      const pressed = eventToCombo(e);
      if (!pressed) return;
      const is = (id: KeybindingId) => pressed === normalizeCombo(bindings[id]);
      const target = e.target as HTMLElement | null;
      const tag = target?.tagName;
      const typing =
        tag === "INPUT" || tag === "TEXTAREA" || target?.isContentEditable === true;

      // Modifier shortcuts stay active even while typing.
      if (is("openShortcutSettings")) {
        e.preventDefault();
        setModelMenuOpen(false);
        setEditing(null);
        setShortcutsOpen(true);
        return;
      }
      if (is("openSettings")) {
        e.preventDefault();
        openSettings();
        return;
      }
      if (is("newChat")) {
        e.preventDefault();
        handleNewChat();
        return;
      }
      if (is("toggleSidebar")) {
        e.preventDefault();
        setSidebarInstant(true);
        setSidebarOpen((v) => !v);
        return;
      }
      if (is("focusComposer")) {
        e.preventDefault();
        setModelMenuOpen(false);
        setFocusZone("composer");
        setEditing("composer");
        return;
      }
      if (is("focusSearch")) {
        e.preventDefault();
        setModelMenuOpen(false);
        setSidebarOpen(true);
        setFocusZone("sidebar");
        setEditing("search");
        return;
      }
      if (is("openModelMenu")) {
        e.preventDefault();
        openModelMenu();
        return;
      }
      if (is("toggleThink")) {
        e.preventDefault();
        toggleThink();
        return;
      }
      if (is("toggleAutonomy")) {
        e.preventDefault();
        setModelMenuOpen(false);
        setAutonomyOpen((v) => !v);
        return;
      }

      // Escape closes menus and leaves text inputs (works while typing).
      if (e.key === "Escape") {
        if (autonomyOpen) {
          e.preventDefault();
          setAutonomyOpen(false);
          return;
        }
        if (modelMenuOpen) {
          e.preventDefault();
          setModelMenuOpen(false);
          setFocusZone("top");
          setTopIdx(0);
          return;
        }
        if (editing) {
          e.preventDefault();
          setEditing(null);
          return;
        }
        if (errorBanner) {
          e.preventDefault();
          setErrorBanner(null);
        }
        return;
      }

      // Inside a text field, letters and arrows behave as normal text input.
      if (typing) return;

      const key = e.key;
      const navUp = is("navUp") || key === "ArrowUp";
      const navDown = is("navDown") || key === "ArrowDown";
      const navLeft = is("navLeft") || key === "ArrowLeft";
      const navRight = is("navRight") || key === "ArrowRight";

      if (modelMenuOpen) {
        if (navUp || navDown) {
          e.preventDefault();
          const len = modelOptions.length;
          if (len > 0) {
            setModelMenuIdx(
              (prev) =>
                (Math.min(Math.max(prev, 0), len - 1) + (navUp ? -1 : 1) + len) % len,
            );
          }
          return;
        }
        if (key === "Enter") {
          e.preventDefault();
          const choice =
            modelOptions[Math.min(Math.max(modelMenuIdx, 0), modelOptions.length - 1)];
          if (choice) selectModel(choice);
          return;
        }
        if (navLeft || navRight) {
          e.preventDefault();
          setModelMenuOpen(false);
          setFocusZone("top");
          setTopIdx(0);
        }
        return;
      }

      if (navUp) {
        e.preventDefault();
        moveWithin(-1);
        return;
      }
      if (navDown) {
        e.preventDefault();
        moveWithin(1);
        return;
      }
      if (navLeft) {
        e.preventDefault();
        moveZone(-1);
        return;
      }
      if (navRight) {
        e.preventDefault();
        moveZone(1);
        return;
      }
      if (key === "Enter") {
        e.preventDefault();
        activate();
      }
    };

    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [
    bindings,
    shortcutsOpen,
    settingsOpen,
    autonomyOpen,
    editing,
    focusZone,
    modelMenuOpen,
    modelMenuIdx,
    modelOptions,
    errorBanner,
    openSettings,
    handleNewChat,
    openModelMenu,
    selectModel,
    toggleThink,
    moveWithin,
    moveZone,
    activate,
  ]);

  const zoneForShortcuts = focusZone === "top" && !modelMenuOpen ? topIdx : -1;

  return (
    <div className="relative flex h-screen w-screen overflow-hidden bg-obsidian text-ink">
      {/* Restrained ambient obsidian wash */}
      <div className="ambient-canvas fixed inset-0 z-0" aria-hidden="true" />

      <Sidebar
        open={sidebarOpen}
        instant={sidebarInstant}
        onHide={() => {
          setSidebarInstant(false);
          setSidebarOpen(false);
        }}
        onNewChat={handleNewChat}
        search={search}
        onSearchChange={setSearch}
        searchRef={searchRef}
        searchEditing={editing === "search"}
        onSearchFocus={() => {
          setFocusZone("sidebar");
          setEditing("search");
        }}
        onSearchBlur={() => {
          setEditing((prev) => (prev === "search" ? null : prev));
        }}
        sessions={filteredSessions}
        activeSessionId={activeSessionId}
        focusedIndex={clampedSidebarIdx}
        zoneFocused={focusZone === "sidebar" && !editing}
        onFocusSession={(index) => {
          setFocusZone("sidebar");
          setSidebarIdx(index);
          setEditing(null);
        }}
        onOpenSession={(sid) => void openSession(sid)}
        onDeleteSession={(sid) => void deleteSession(sid)}
        healthOnline={health.online}
        onOpenSettings={openSettings}
        onOpenShortcuts={() => {
          setModelMenuOpen(false);
          setEditing(null);
          setShortcutsOpen(true);
        }}
        onToggleAutonomy={() => setAutonomyOpen((v) => !v)}
        bindings={bindings}
      />

      {/* Main Column */}
      <main
        className={`relative z-10 flex min-w-0 flex-1 flex-col ${sidebarOpen ? "md:pl-[260px]" : ""}`}
      >
        {/* Ultra-thin Linear Top Bar */}
        <header className="relative z-30 flex h-11 shrink-0 items-center gap-2 border-b border-white/[0.06] bg-[#09090d]/70 px-3 backdrop-blur-md sm:px-4">
          {!sidebarOpen && (
            <button
              type="button"
              onClick={() => {
                setSidebarInstant(false);
                setSidebarOpen(true);
              }}
              title={`Show sidebar (${formatCombo(bindings.toggleSidebar)})`}
              className="hypr-press flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-muted hover:bg-white/[0.05] hover:text-ink"
            >
              <PanelLeftOpen className="h-3.5 w-3.5" strokeWidth={1.75} />
            </button>
          )}

          <h1 className="min-w-0 max-w-[180px] flex-1 truncate text-[12.5px] font-medium tracking-[-0.015em] text-ink/90 sm:max-w-[240px]">
            {activeTitle}
          </h1>

          <div className="flex-1" />

          <StatusPopover
            health={health}
            activeModel={activeModel}
            contextSize={contextSize}
            thinkingOn={thinkingOn}
            sessionsCount={sessions.length}
            modelsCount={models.length}
          />

          <button
            type="button"
            onClick={() => setAutonomyOpen((v) => !v)}
            title={`Autonomy panel (${formatCombo(bindings.toggleAutonomy)})`}
            aria-label="Toggle Autonomy panel"
            className={`hypr-press flex h-7 w-7 shrink-0 items-center justify-center rounded-full transition-colors duration-75 ${
              autonomyOpen
                ? "bg-[#a78bfa]/15 text-[#c4b5fd]"
                : "text-faint hover:bg-white/[0.05] hover:text-muted"
            }`}
          >
            <PanelRight className="h-3.5 w-3.5" strokeWidth={1.75} />
          </button>

          <TopControls
            modelOptions={modelOptions}
            activeModel={activeModel}
            onSelectModel={selectModel}
            modelMenuOpen={modelMenuOpen}
            modelMenuIdx={modelMenuIdx}
            onOpenModelMenu={openModelMenu}
            onHoverModelIdx={setModelMenuIdx}
            contextSize={contextSize}
            onCycleContext={cycleContext}
            thinkingOn={thinkingOn}
            onToggleThink={toggleThink}
            zoneFocused={focusZone === "top"}
            focusedIndex={zoneForShortcuts}
            onFocusControl={(index) => {
              setFocusZone("top");
              setTopIdx(index);
              setEditing(null);
            }}
            bindings={bindings}
          />
        </header>

        {/* Offline Banner */}
        {!health.online && (
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-amber-500/20 bg-amber-500/[0.07] px-4 py-1.5 text-[12px] text-amber-200">
            <span className="font-mono text-[11px]">
              Gateway offline ({health.error || "unreachable"})
            </span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => void refreshBackend()}
                className="flex items-center gap-1 rounded-md px-2 py-1 text-[11px] text-ink/90 hover:bg-white/[0.06]"
              >
                <RefreshCw className="h-3 w-3" />
                Retry
              </button>
              <button
                type="button"
                disabled={startingGateway}
                onClick={() => void handleStartGateway()}
                className="rounded-md bg-accent px-2.5 py-1 text-[11px] font-medium text-obsidian hover:bg-accent-hover disabled:opacity-50"
              >
                {startingGateway ? "Starting..." : "Start gateway"}
              </button>
            </div>
          </div>
        )}

        {/* Transient Error Banner */}
        {errorBanner && health.online && (
          <div className="flex items-center justify-between border-b border-red-500/20 bg-red-500/[0.07] px-4 py-1.5 font-mono text-[11px] text-red-200">
            <span className="truncate">{errorBanner}</span>
            <button
              type="button"
              onClick={() => setErrorBanner(null)}
              className="ml-3 text-red-200/70 hover:text-red-100"
            >
              Dismiss
            </button>
          </div>
        )}

        {/* Viewport */}
        <div className="flex-1 overflow-y-auto">
          {messages.length === 0 ? (
            <div className="hero-enter flex min-h-full flex-col items-center justify-center px-6 py-10">
              <span className="mb-3.5 inline-flex items-center gap-1.5 rounded-full border border-white/[0.07] bg-white/[0.02] px-3 py-1 font-mono text-[10.5px] text-muted">
                <span className="h-1.5 w-1.5 rounded-full bg-accent" />
                Open source · Local-first
              </span>
              <h2 className="text-[42px] font-semibold leading-none tracking-[-0.04em] text-[#f8f8fc]">
                Zelyr<span className="text-accent">.</span>
              </h2>
              <p className="mt-2.5 text-[14px] tracking-[-0.01em] text-[#a3a6bd]">
                Your AI. Your machine. <span className="text-[#c4b5fd]">Your rules.</span>
              </p>

              {/* Unified Linear command panel */}
              <div className="command-panel mt-7 w-full max-w-3xl divide-y divide-white/[0.06] rounded-xl">
                {STARTERS.map(({ index, title, desc, prompt, Icon }, i) => {
                  const focused = focusZone === "actions" && actionsIdx === i;
                  return (
                    <button
                      key={index}
                      type="button"
                      data-kbd-focused={focused ? "true" : "false"}
                      onPointerMove={(e) => {
                        const rect = e.currentTarget.getBoundingClientRect();
                        e.currentTarget.style.setProperty("--mx", `${e.clientX - rect.left}px`);
                        e.currentTarget.style.setProperty("--my", `${e.clientY - rect.top}px`);
                      }}
                      onClick={() => {
                        setFocusZone("actions");
                        setActionsIdx(i);
                        setEditing(null);
                        void sendMessage(prompt);
                      }}
                      className={`command-row flex w-full items-center gap-3.5 px-4 py-3 text-left ${
                        focused ? "kbd-focus" : ""
                      }`}
                    >
                      <div className="relative z-10 flex shrink-0 items-center gap-3">
                        <span className="font-mono text-[10.5px] text-[#8c8fa6]">{index}</span>
                        <Icon className="h-[15px] w-[15px] text-accent" strokeWidth={1.75} />
                      </div>
                      <div className="relative z-10 flex min-w-0 flex-1 flex-col sm:flex-row sm:items-baseline sm:gap-2.5">
                        <span className="truncate text-[13px] font-medium tracking-[-0.01em] text-[#f4f4fa]">
                          {title}
                        </span>
                        <span className="truncate text-[12px] text-[#a3a6bd]">{desc}</span>
                      </div>
                      <span className="run-action relative z-10 shrink-0 font-mono text-[10.5px] text-[#b0b3c8]">
                        Run ↗
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          ) : (
            <div className="mx-auto flex w-full max-w-3xl flex-col gap-7 px-6 py-8">
              {messages.map((m, idx) => {
                if (m.role === "user") {
                  return (
                    <div
                      key={idx}
                      className={`flex justify-end ${m.animate ? "msg-enter-user" : ""}`}
                    >
                      <div className="w-fit max-w-[78%] whitespace-pre-wrap break-words rounded-2xl rounded-tr-sm border border-violet-400/20 bg-violet-500/15 px-4 py-2.5 text-[14.5px] leading-relaxed text-[#f4f4f9]">
                        {m.content}
                      </div>
                    </div>
                  );
                }
                const thoughtOpen = !!expandedThoughts[idx];
                return (
                  <div
                    key={idx}
                    className={`flex flex-col gap-2 ${m.animate ? "msg-enter-assistant" : ""}`}
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="mr-1 text-[12px] font-medium tracking-[-0.01em] text-[#a78bfa]">
                        Zelyr.
                      </span>
                      {m.thought && (
                        <button
                          type="button"
                          onClick={() =>
                            setExpandedThoughts((prev) => ({
                              ...prev,
                              [idx]: !thoughtOpen,
                            }))
                          }
                          aria-expanded={thoughtOpen}
                          className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 font-mono text-[10.5px] transition-colors duration-100 ${
                            thoughtOpen
                              ? "border-[#a78bfa]/30 bg-[#a78bfa]/10 text-[#c4b5fd]"
                              : "border-white/[0.07] bg-white/[0.03] text-[#a1a1b5] hover:border-white/[0.12] hover:text-ink"
                          }`}
                        >
                          <ChevronRight
                            className={`thought-chevron h-3 w-3 ${
                              thoughtOpen ? "thought-chevron-open" : ""
                            }`}
                          />
                          Thinking
                        </button>
                      )}
                    </div>
                    {m.thought && (
                      <div
                        className={
                          thoughtOpen
                            ? "thought-body max-h-48 overflow-y-auto whitespace-pre-wrap border-l border-white/[0.08] pl-3.5 font-mono text-[12px] leading-[1.6] text-muted/90"
                            : "hidden"
                        }
                      >
                        {m.thought}
                      </div>
                    )}
                    {m.tools && m.tools.length > 0 && (
                      <div className="flex flex-col gap-1.5">
                        {m.tools.map((t) => {
                          const key = `${idx}:${t.id}`;
                          const open = !!expandedTools[key];
                          const dotColor =
                            t.status === "running"
                              ? "bg-accent animate-pulse"
                              : t.status === "error"
                                ? "bg-red-400/80"
                                : "bg-emerald-400/90";
                          return (
                            <div
                              key={t.id}
                              className={`overflow-hidden border border-white/[0.07] ${
                                open
                                  ? "rounded-xl bg-white/[0.025]"
                                  : "rounded-full bg-white/[0.03]"
                              }`}
                            >
                              <button
                                type="button"
                                onClick={() =>
                                  setExpandedTools((prev) => ({ ...prev, [key]: !prev[key] }))
                                }
                                aria-expanded={open}
                                className={`flex w-full items-center gap-2.5 text-left transition-colors duration-100 hover:bg-white/[0.04] ${
                                  open ? "px-3 py-2" : "px-3 py-1.5"
                                }`}
                              >
                                <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${dotColor}`} />
                                <span className="shrink-0 font-mono text-[11.5px] font-medium text-ink/90">
                                  {t.name}
                                </span>
                                {t.summary && (
                                  <span className="min-w-0 flex-1 truncate font-mono text-[11px] text-faint">
                                    {t.summary}
                                  </span>
                                )}
                                {!t.summary && <span className="flex-1" />}
                                {typeof t.duration_ms === "number" && (
                                  <span className="shrink-0 font-mono text-[10.5px] text-faint">
                                    {t.duration_ms}ms
                                  </span>
                                )}
                                {t.backup_id && (
                                  <span
                                    className={`shrink-0 rounded px-1.5 py-0.5 font-mono text-[9.5px] uppercase tracking-wide ${
                                      t.undo_status === "undone"
                                        ? "bg-white/[0.06] text-muted"
                                        : t.undo_status === "conflict" || t.undo_status === "failed"
                                          ? "bg-red-500/15 text-red-300"
                                          : "bg-accent/15 text-accent"
                                    }`}
                                  >
                                    {t.undo_status === "undone"
                                      ? "Undone"
                                      : t.undo_status === "conflict"
                                        ? "Conflict"
                                        : t.undo_status === "failed"
                                          ? "Failed"
                                          : t.backup_action === "create"
                                            ? "New file"
                                            : "Backup"}
                                  </span>
                                )}
                                <ChevronRight
                                  className={`thought-chevron h-3.5 w-3.5 shrink-0 text-faint ${
                                    open ? "thought-chevron-open" : ""
                                  }`}
                                />
                              </button>
                              {open && (
                                <div className="thought-body space-y-2 border-t border-white/[0.06] px-3 py-2.5 font-mono text-[11px]">
                                  {t.backup_id && (
                                    <div className="flex flex-wrap items-center justify-between gap-2 rounded bg-[#0a0b12] px-2.5 py-1.5">
                                      <span className="text-[10.5px] text-muted">
                                        {t.undo_message
                                          ? t.undo_message
                                          : t.undo_status === "undone"
                                            ? "Reverted successfully."
                                            : t.undo_available
                                              ? t.backup_action === "create"
                                                ? "Created file tracked — undo will remove it if unchanged."
                                                : "Pre-edit snapshot saved."
                                              : `Backup status: ${t.undo_status || "unavailable"}`}
                                      </span>
                                      {t.undo_available && t.undo_status === "available" && (
                                        <button
                                          type="button"
                                          disabled={!!undoPending[key]}
                                          onClick={() =>
                                            void handleUndoBackup(idx, t.id, t.backup_id as string)
                                          }
                                          className="shrink-0 rounded border border-white/[0.1] bg-white/[0.05] px-2 py-0.5 font-mono text-[10px] font-medium text-ink transition-colors hover:bg-accent/20 hover:text-accent disabled:opacity-50"
                                        >
                                          {undoPending[key] ? "Undoing..." : "Undo"}
                                        </button>
                                      )}
                                    </div>
                                  )}
                                  {t.args && (
                                    <div>
                                      <div className="mb-1 text-[10px] uppercase tracking-wider text-faint">
                                        Arguments
                                      </div>
                                      <pre className="max-h-60 overflow-auto whitespace-pre-wrap break-words rounded bg-[#0a0b12] p-2 text-muted">
                                        {t.args}
                                      </pre>
                                    </div>
                                  )}
                                  {t.result && (
                                    <div>
                                      <div className="mb-1 text-[10px] uppercase tracking-wider text-faint">
                                        Output
                                      </div>
                                      <pre className="max-h-60 overflow-auto whitespace-pre-wrap break-words rounded bg-[#0a0b12] p-2 text-ink/85">
                                        {t.result}
                                      </pre>
                                    </div>
                                  )}
                                </div>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    )}
                    {m.content && (
                      <div className="w-full">
                        <Markdown content={m.content} />
                      </div>
                    )}
                  </div>
                );
              })}

              {sending && (
                <div className="flex items-center gap-2 py-1 font-mono text-[12px]">
                  <span className="thinking-text-shimmer font-medium">Thinking</span>
                  <span className="text-faint">· {thinkingElapsed.toFixed(1)}s</span>
                </div>
              )}
              <div ref={scrollEndRef} />
            </div>
          )}
        </div>

        <Composer
          draft={draft}
          onChange={setDraft}
          onSend={() => void sendMessage(draft)}
          sending={sending}
          zoneFocused={focusZone === "composer"}
          textareaRef={composerRef}
          onFocus={() => {
            setFocusZone("composer");
            setEditing("composer");
          }}
          onBlur={() => {
            setEditing((prev) => (prev === "composer" ? null : prev));
          }}
          bindings={bindings}
        />
      </main>

      <AutonomyDrawer
        open={autonomyOpen}
        onClose={() => setAutonomyOpen(false)}
        health={health}
        activeModel={activeModel}
        contextSize={contextSize}
        thinkingOn={thinkingOn}
        sessionsCount={sessions.length}
        modelsCount={models.length}
        activeTitle={activeTitle}
        bindings={bindings}
        onNewChat={() => {
          setAutonomyOpen(false);
          handleNewChat();
        }}
        onFocusSearch={() => {
          setAutonomyOpen(false);
          setSidebarOpen(true);
          setFocusZone("sidebar");
          setEditing("search");
        }}
        onOpenShortcuts={() => {
          setAutonomyOpen(false);
          setEditing(null);
          setShortcutsOpen(true);
        }}
        onOpenSettings={() => {
          setAutonomyOpen(false);
          openSettings();
        }}
      />

      {shortcutsOpen && (
        <ShortcutSettingsModal
          bindings={bindings}
          onChange={setBinding}
          onReset={resetBindings}
          onClose={() => setShortcutsOpen(false)}
        />
      )}

      {settingsOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 p-4"
          onClick={() => setSettingsOpen(false)}
          role="dialog"
          aria-modal="true"
          aria-label="Zelyr Settings"
        >
          <div
            className="w-full max-w-[460px] rounded-xl border border-white/[0.08] bg-[#0f101a] shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-white/[0.08] px-4 py-3">
              <div>
                <h2 className="text-[14px] font-semibold text-ink">Settings</h2>
                <p className="font-mono text-[10.5px] text-faint">
                  Safe defaults · saved to config.json
                </p>
              </div>
              <button
                type="button"
                onClick={() => setSettingsOpen(false)}
                aria-label="Close settings"
                className="flex h-7 w-7 items-center justify-center rounded-md text-faint hover:bg-white/[0.06] hover:text-ink"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="space-y-3.5 px-4 py-4">
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <div className="text-[12.5px] font-medium text-ink">Safety Mode</div>
                  <div className="text-[11px] text-faint">
                    Ask before risky changes, or run faster with fewer prompts.
                  </div>
                </div>
                <select
                  value={settings.safety_mode}
                  onChange={(e) =>
                    void updateSetting({
                      safety_mode: e.target.value as UiSettings["safety_mode"],
                    })
                  }
                  aria-label="Safety Mode"
                  className="shrink-0 rounded-md border border-white/[0.1] bg-[#07070d] px-2.5 py-1 font-mono text-[11px] text-ink focus:outline-none"
                >
                  <option value="ask">Ask first (default)</option>
                  <option value="autopilot">Autopilot</option>
                </select>
              </div>

              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <div className="text-[12.5px] font-medium text-ink">Desktop Isolation</div>
                  <div className="text-[11px] text-faint">
                    {waylandBackends.length > 0
                      ? `Headless available: ${waylandBackends.join(", ")}`
                      : "No headless compositor detected."}
                  </div>
                  {settings.wayland_sandbox === "headless" && waylandBackends.length === 0 && (
                    <div className="mt-0.5 text-[10.5px] text-amber-300/90">
                      Install weston or cage to enable headless Wayland isolation.
                    </div>
                  )}
                </div>
                <select
                  value={settings.wayland_sandbox}
                  onChange={(e) =>
                    void updateSetting({
                      wayland_sandbox: e.target.value as UiSettings["wayland_sandbox"],
                    })
                  }
                  aria-label="Desktop Isolation"
                  className="shrink-0 rounded-md border border-white/[0.1] bg-[#07070d] px-2.5 py-1 font-mono text-[11px] text-ink focus:outline-none"
                >
                  <option value="direct">Direct desktop (default)</option>
                  <option value="headless">Headless Wayland</option>
                </select>
              </div>

              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <div className="text-[12.5px] font-medium text-ink">Tool Schema Diet</div>
                  <div className="text-[11px] text-faint">
                    Compact (~474 tok) saves memory on 8 GB PCs; Full maximizes accuracy.
                  </div>
                </div>
                <select
                  value={settings.tool_schema_mode}
                  onChange={(e) =>
                    void updateSetting({
                      tool_schema_mode: e.target.value as UiSettings["tool_schema_mode"],
                    })
                  }
                  aria-label="Tool Schema Diet"
                  className="shrink-0 rounded-md border border-white/[0.1] bg-[#07070d] px-2.5 py-1 font-mono text-[11px] text-ink focus:outline-none"
                >
                  <option value="auto">Auto (default)</option>
                  <option value="compact">Compact</option>
                  <option value="full">Full</option>
                </select>
              </div>

              <div className="flex items-center justify-between gap-3">
                <div className="min-w-0">
                  <div className="text-[12.5px] font-medium text-ink">Post-Edit Syntax Check</div>
                  <div className="text-[11px] text-faint">
                    Catch broken JSON/JSONC/TOML/Python edits immediately.
                  </div>
                </div>
                <button
                  type="button"
                  role="switch"
                  aria-checked={settings.auto_syntax_check}
                  onClick={() =>
                    void updateSetting({ auto_syntax_check: !settings.auto_syntax_check })
                  }
                  className={`shrink-0 rounded-md border px-2.5 py-1 font-mono text-[11px] transition-colors ${
                    settings.auto_syntax_check
                      ? "border-accent/50 bg-accent/15 text-accent"
                      : "border-white/[0.1] bg-[#07070d] text-faint"
                  }`}
                >
                  {settings.auto_syntax_check ? "On" : "Off"}
                </button>
              </div>

              <div className="flex items-center justify-between gap-3">
                <div className="min-w-0">
                  <div className="text-[12.5px] font-medium text-ink">Show Thinking</div>
                  <div className="text-[11px] text-faint">
                    Stream Zelyr's reasoning live while generating replies.
                  </div>
                </div>
                <button
                  type="button"
                  role="switch"
                  aria-checked={settings.show_thinking}
                  onClick={() => void updateSetting({ show_thinking: !settings.show_thinking })}
                  className={`shrink-0 rounded-md border px-2.5 py-1 font-mono text-[11px] transition-colors ${
                    settings.show_thinking
                      ? "border-accent/50 bg-accent/15 text-accent"
                      : "border-white/[0.1] bg-[#07070d] text-faint"
                  }`}
                >
                  {settings.show_thinking ? "On" : "Off"}
                </button>
              </div>
            </div>

            <div className="flex items-center justify-between gap-3 border-t border-white/[0.08] px-4 py-2.5">
              <button
                type="button"
                onClick={() => void updateSetting(DEFAULT_UI_SETTINGS)}
                className="font-mono text-[11px] text-muted transition-colors hover:text-accent"
              >
                Reset to recommended defaults
              </button>
              <span
                className={`font-mono text-[11px] ${
                  settingsNote?.kind === "err" ? "text-red-300" : "text-emerald-300"
                }`}
              >
                {settingsNote ? settingsNote.text : ""}
              </span>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
