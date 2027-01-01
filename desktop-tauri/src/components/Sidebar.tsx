import type { RefObject } from "react";
import {
  Keyboard,
  PanelLeftClose,
  Plus,
  PanelRight,
  Search,
  Settings,
  Trash2,
} from "lucide-react";
import type { SessionSummary } from "../types";
import { formatCombo, type Keybindings } from "../lib/keybindings";

interface SidebarProps {
  open: boolean;
  instant: boolean;
  onHide: () => void;
  onNewChat: () => void;
  search: string;
  onSearchChange: (value: string) => void;
  searchRef: RefObject<HTMLInputElement>;
  searchEditing: boolean;
  onSearchFocus: () => void;
  onSearchBlur: () => void;
  sessions: SessionSummary[];
  activeSessionId: string | null;
  focusedIndex: number;
  zoneFocused: boolean;
  onFocusSession: (index: number) => void;
  onOpenSession: (sessionId: string) => void;
  onDeleteSession: (sessionId: string) => void;
  healthOnline: boolean;
  onOpenSettings: () => void;
  onOpenShortcuts: () => void;
  onToggleAutonomy: () => void;
  bindings: Keybindings;
}

export function Sidebar({
  open,
  instant,
  onHide,
  onNewChat,
  search,
  onSearchChange,
  searchRef,
  searchEditing,
  onSearchFocus,
  onSearchBlur,
  sessions,
  activeSessionId,
  focusedIndex,
  zoneFocused,
  onFocusSession,
  onOpenSession,
  onDeleteSession,
  healthOnline,
  onOpenSettings,
  onOpenShortcuts,
  onToggleAutonomy,
  bindings,
}: SidebarProps) {
  const clampedIndex = sessions.length
    ? Math.min(Math.max(focusedIndex, 0), sessions.length - 1)
    : 0;

  return (
    <aside
      data-instant={instant ? "true" : "false"}
      className={`glass-surface-dense sidebar-panel fixed inset-y-0 left-0 z-20 flex w-[260px] shrink-0 flex-col border-r border-white/[0.07] ${
        instant ? "" : "sidebar-animate"
      } ${open ? "" : "sidebar-panel-closed"}`}
      aria-hidden={!open}
    >
      <div className="flex h-11 items-center justify-between px-4">
        <div className="flex items-center gap-1.5 whitespace-nowrap tracking-[-0.02em]">
          <span className="text-[13px] font-semibold text-ink">
            Z<span className="text-[#a78bfa]">.</span>
          </span>
          <span className="text-[13px] font-medium text-ink/90">Zelyr</span>
        </div>
        <button
          type="button"
          onClick={onHide}
          title={`Hide sidebar (${formatCombo(bindings.toggleSidebar)})`}
          aria-label="Hide sidebar"
          className="hypr-press flex h-7 w-7 items-center justify-center rounded-md text-faint hover:bg-white/[0.05] hover:text-ink"
        >
          <PanelLeftClose className="h-3.5 w-3.5" strokeWidth={1.75} />
        </button>
      </div>

      <div className="px-2.5 pb-2">
        <button
          type="button"
          onClick={onNewChat}
          title={`New chat (${formatCombo(bindings.newChat)})`}
          className="hypr-press flex h-8 w-full items-center gap-2 rounded-lg border border-white/[0.07] bg-white/[0.03] px-2.5 text-[12.5px] font-medium text-ink/90 hover:border-white/[0.12] hover:bg-white/[0.055]"
        >
          <Plus className="h-3.5 w-3.5 text-[#a78bfa]" strokeWidth={2} />
          <span>New Chat</span>
          <kbd className="kbd-badge ml-auto">{formatCombo(bindings.newChat)}</kbd>
        </button>
      </div>

      <div className="px-2.5 pb-2">
        <div
          className={`flex h-8 items-center gap-2 rounded-lg border border-white/[0.05] bg-white/[0.02] px-2.5 text-muted ${
            searchEditing ? "kbd-focus-top" : "focus-within:border-white/[0.1]"
          }`}
        >
          <Search className="h-3 w-3 shrink-0 text-faint" />
          <input
            ref={searchRef}
            type="text"
            value={search}
            onChange={(e) => onSearchChange(e.target.value)}
            onFocus={onSearchFocus}
            onBlur={onSearchBlur}
            placeholder="Search sessions..."
            className="w-full bg-transparent text-[12px] text-ink placeholder:text-faint focus:outline-none"
          />
          <kbd className="kbd-badge hidden shrink-0 sm:inline-flex">
            {formatCombo(bindings.focusSearch)}
          </kbd>
        </div>
      </div>

      <div
        className="flex-1 space-y-0.5 overflow-y-auto px-2.5 py-0.5"
        role="listbox"
        aria-label="Sessions"
      >
        {sessions.map((s, i) => {
          const active = s.session_id === activeSessionId;
          const focused = zoneFocused && i === clampedIndex;
          return (
            <div
              key={s.session_id}
              role="option"
              aria-selected={active}
              data-kbd-focused={focused ? "true" : "false"}
              className={`session-row group relative flex h-8 items-center gap-1 rounded-md px-2.5 text-[12.5px] transition-[background-color,color] duration-75 ${
                focused
                  ? "kbd-focus font-medium"
                  : active
                    ? "bg-white/[0.05] font-medium text-[#f4f4f9]"
                    : "text-[#a1a1b5] hover:bg-white/[0.03] hover:text-ink"
              }`}
            >
              {active && (
                <span
                  className="absolute inset-y-1.5 left-0 w-[2px] rounded-full bg-[#a78bfa]"
                  aria-hidden="true"
                />
              )}
              <button
                type="button"
                onClick={() => {
                  onFocusSession(i);
                  onOpenSession(s.session_id);
                }}
                className="min-w-0 flex-1 truncate text-left"
              >
                {s.title}
              </button>
              <button
                type="button"
                onClick={() => onDeleteSession(s.session_id)}
                title="Delete session"
                aria-label="Delete session"
                className="hidden h-5 w-5 shrink-0 items-center justify-center rounded text-faint hover:bg-white/[0.08] hover:text-red-400 group-hover:flex"
              >
                <Trash2 className="h-3 w-3" />
              </button>
            </div>
          );
        })}
        {sessions.length === 0 && (
          <p className="px-2.5 py-3 font-mono text-[11px] text-faint/80">No sessions</p>
        )}
      </div>

      <div className="flex h-10 items-center justify-between gap-2 border-t border-white/[0.06] px-4 font-mono text-[11px] text-faint">
        <div className="flex min-w-0 items-center gap-2">
          <span
            className={`h-1.5 w-1.5 shrink-0 rounded-full ${
              healthOnline ? "bg-emerald-400" : "bg-amber-400"
            }`}
          />
          <span className="truncate">{healthOnline ? "Local" : "Offline"}</span>
        </div>
        <div className="flex shrink-0 items-center gap-0.5">
          <button
            type="button"
            onClick={onToggleAutonomy}
            title={`Autonomy panel (${formatCombo(bindings.toggleAutonomy)})`}
            aria-label="Toggle Autonomy panel"
            className="flex h-6 w-6 items-center justify-center rounded-md text-faint transition-colors duration-75 hover:bg-white/[0.06] hover:text-ink"
          >
            <PanelRight className="h-3.5 w-3.5" strokeWidth={1.75} />
          </button>
          <button
            type="button"
            onClick={onOpenShortcuts}
            title={`Keyboard shortcuts (${formatCombo(bindings.openShortcutSettings)})`}
            aria-label="Open keyboard shortcuts"
            className="flex h-6 w-6 items-center justify-center rounded-md text-faint transition-colors duration-75 hover:bg-white/[0.06] hover:text-ink"
          >
            <Keyboard className="h-3.5 w-3.5" strokeWidth={1.75} />
          </button>
          <button
            type="button"
            onClick={onOpenSettings}
            title={`Settings (${formatCombo(bindings.openSettings)})`}
            aria-label="Open settings"
            className="flex h-6 w-6 items-center justify-center rounded-md text-faint transition-colors duration-75 hover:bg-white/[0.06] hover:text-ink"
          >
            <Settings className="h-3.5 w-3.5" strokeWidth={1.75} />
          </button>
        </div>
      </div>
    </aside>
  );
}
