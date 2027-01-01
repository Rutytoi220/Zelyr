import { Keyboard, Plus, Search, Settings, X } from "lucide-react";
import { formatCombo, type Keybindings } from "../lib/keybindings";
import type { HealthResponse } from "../types";

interface AutonomyDrawerProps {
  open: boolean;
  onClose: () => void;
  health: HealthResponse;
  activeModel: string;
  contextSize: string;
  thinkingOn: boolean;
  sessionsCount: number;
  modelsCount: number;
  activeTitle: string;
  bindings: Keybindings;
  onNewChat: () => void;
  onFocusSearch: () => void;
  onOpenShortcuts: () => void;
  onOpenSettings: () => void;
}

/** Closed-by-default right drawer; overlays the chat so it never crushes it. */
export function AutonomyDrawer({
  open,
  onClose,
  health,
  activeModel,
  contextSize,
  thinkingOn,
  sessionsCount,
  modelsCount,
  activeTitle,
  bindings,
  onNewChat,
  onFocusSearch,
  onOpenShortcuts,
  onOpenSettings,
}: AutonomyDrawerProps) {
  return (
    <>
      <div
        className={`fixed inset-0 z-40 bg-black/45 transition-opacity duration-150 ${
          open ? "opacity-100" : "pointer-events-none opacity-0"
        }`}
        onClick={onClose}
        aria-hidden="true"
      />
      <aside
        role="dialog"
        aria-label="Autonomy"
        aria-hidden={!open}
        className={`fixed inset-y-0 right-0 z-50 flex w-[320px] max-w-[88vw] flex-col border-l border-white/[0.07] bg-[#0b0b12]/95 backdrop-blur-xl transition-transform duration-150 ease-out ${
          open ? "translate-x-0" : "pointer-events-none translate-x-full"
        }`}
      >
        <div className="flex h-11 shrink-0 items-center justify-between border-b border-white/[0.06] px-4">
          <div className="flex items-center gap-2">
            <span className="text-[12.5px] font-semibold tracking-[-0.01em] text-ink">Autonomy</span>
            <span className="font-mono text-[10px] uppercase tracking-wider text-faint">
              {formatCombo(bindings.toggleAutonomy)}
            </span>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close Autonomy panel"
            className="hypr-press flex h-7 w-7 items-center justify-center rounded-md text-faint hover:bg-white/[0.05] hover:text-ink"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto px-4 py-4">
          <section>
            <h3 className="mb-1.5 font-mono text-[10px] uppercase tracking-wider text-faint">
              Session
            </h3>
            <div className="rounded-xl border border-white/[0.07] bg-white/[0.03] p-3">
              <div className="truncate text-[12.5px] font-medium text-ink">{activeTitle}</div>
              <dl className="mt-2 space-y-1.5 font-mono text-[11px]">
                <div className="flex justify-between gap-3">
                  <dt className="text-faint">Sessions</dt>
                  <dd className="text-muted">{sessionsCount}</dd>
                </div>
                <div className="flex justify-between gap-3">
                  <dt className="text-faint">Models</dt>
                  <dd className="text-muted">{modelsCount}</dd>
                </div>
              </dl>
            </div>
          </section>

          <section>
            <h3 className="mb-1.5 font-mono text-[10px] uppercase tracking-wider text-faint">
              Runtime
            </h3>
            <div className="rounded-xl border border-white/[0.07] bg-white/[0.03] p-3">
              <dl className="space-y-1.5 font-mono text-[11px]">
                <div className="flex justify-between gap-3">
                  <dt className="text-faint">Gateway</dt>
                  <dd
                    className={`inline-flex items-center gap-1.5 ${
                      health.online ? "text-emerald-300" : "text-amber-300"
                    }`}
                  >
                    <span
                      className={`h-1.5 w-1.5 rounded-full ${
                        health.online ? "bg-emerald-400" : "bg-amber-400"
                      }`}
                    />
                    {health.online ? "Local" : "Offline"}
                  </dd>
                </div>
                <div className="flex justify-between gap-3">
                  <dt className="text-faint">Model</dt>
                  <dd className="truncate text-muted">{activeModel}</dd>
                </div>
                <div className="flex justify-between gap-3">
                  <dt className="text-faint">Context</dt>
                  <dd className="text-muted">{contextSize}</dd>
                </div>
                <div className="flex justify-between gap-3">
                  <dt className="text-faint">Think</dt>
                  <dd className={thinkingOn ? "text-[#c4b5fd]" : "text-muted"}>
                    {thinkingOn ? "on" : "off"}
                  </dd>
                </div>
              </dl>
            </div>
          </section>

          <section>
            <h3 className="mb-1.5 font-mono text-[10px] uppercase tracking-wider text-faint">
              Quick actions
            </h3>
            <div className="divide-y divide-white/[0.05] overflow-hidden rounded-xl border border-white/[0.07] bg-white/[0.03]">
              {[
                { label: "New chat", combo: bindings.newChat, Icon: Plus, run: onNewChat },
                {
                  label: "Search sessions",
                  combo: bindings.focusSearch,
                  Icon: Search,
                  run: onFocusSearch,
                },
                {
                  label: "Keyboard shortcuts",
                  combo: bindings.openShortcutSettings,
                  Icon: Keyboard,
                  run: onOpenShortcuts,
                },
                {
                  label: "Settings",
                  combo: bindings.openSettings,
                  Icon: Settings,
                  run: onOpenSettings,
                },
              ].map(({ label, combo, Icon, run }) => (
                <button
                  key={label}
                  type="button"
                  onClick={run}
                  className="flex w-full items-center gap-2.5 px-3 py-2 text-left text-[12px] text-[#c9c9d9] transition-colors duration-100 hover:bg-white/[0.04] hover:text-ink"
                >
                  <Icon className="h-3.5 w-3.5 text-[#a78bfa]" strokeWidth={1.75} />
                  <span className="flex-1">{label}</span>
                  <kbd className="kbd-badge">{formatCombo(combo)}</kbd>
                </button>
              ))}
            </div>
          </section>
        </div>
      </aside>
    </>
  );
}
