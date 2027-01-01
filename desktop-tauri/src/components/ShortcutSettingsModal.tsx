import { useEffect, useState } from "react";
import { Keyboard, RotateCcw, X } from "lucide-react";
import {
  KEYBINDING_DEFS,
  eventToCombo,
  formatCombo,
  normalizeCombo,
  type KeybindingId,
  type Keybindings,
} from "../lib/keybindings";

interface ShortcutSettingsModalProps {
  bindings: Keybindings;
  onChange: (id: KeybindingId, combo: string) => void;
  onReset: () => void;
  onClose: () => void;
}

const GROUPS: Array<"Global" | "Navigation"> = ["Global", "Navigation"];

export function ShortcutSettingsModal({
  bindings,
  onChange,
  onReset,
  onClose,
}: ShortcutSettingsModalProps) {
  const [selectedIdx, setSelectedIdx] = useState(0);
  const [recordingId, setRecordingId] = useState<KeybindingId | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      e.stopPropagation();

      if (recordingId) {
        e.preventDefault();
        // Escape alone cancels recording; Escape with modifiers is a valid combo.
        if (e.key === "Escape" && !e.ctrlKey && !e.altKey && !e.metaKey) {
          setRecordingId(null);
          setNotice(null);
          return;
        }
        const combo = eventToCombo(e);
        if (!combo) return;
        const conflict = KEYBINDING_DEFS.find(
          (d) => d.id !== recordingId && normalizeCombo(bindings[d.id]) === combo,
        );
        if (conflict) {
          setNotice(`"${formatCombo(combo)}" is already used by "${conflict.label}".`);
          return;
        }
        onChange(recordingId, combo);
        setRecordingId(null);
        setNotice(null);
        return;
      }

      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
        return;
      }

      const pressed = eventToCombo(e);
      const up =
        e.key === "ArrowUp" || (pressed !== null && pressed === normalizeCombo(bindings.navUp));
      const down =
        e.key === "ArrowDown" || (pressed !== null && pressed === normalizeCombo(bindings.navDown));

      if (up || down) {
        e.preventDefault();
        setNotice(null);
        setSelectedIdx((prev) => {
          const len = KEYBINDING_DEFS.length;
          return (prev + (up ? -1 : 1) + len) % len;
        });
        return;
      }

      if (e.key === "Enter") {
        e.preventDefault();
        setNotice(null);
        setRecordingId(KEYBINDING_DEFS[selectedIdx].id);
      }
    };

    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [bindings, onChange, onClose, recordingId, selectedIdx]);

  const startRecording = (id: KeybindingId) => {
    setRecordingId(id);
    setNotice(null);
  };

  let rowCounter = -1;

  return (
    <div
      className="fixed inset-0 z-[60] flex items-center justify-center bg-black/65 p-4"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
      aria-label="Keyboard shortcuts"
    >
      <div
        className="flex max-h-[86vh] w-full max-w-[560px] flex-col rounded-xl border border-white/[0.08] bg-[#0f101a] shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-white/[0.08] px-4 py-3">
          <div className="flex items-center gap-2">
            <Keyboard className="h-4 w-4 text-accent" strokeWidth={1.75} />
            <div>
              <h2 className="text-[14px] font-semibold text-ink">Keyboard shortcuts</h2>
              <p className="font-mono text-[10.5px] text-faint">
                Saved locally · Enter to record · Esc to cancel
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close keyboard shortcuts"
            className="flex h-7 w-7 items-center justify-center rounded-md text-faint hover:bg-white/[0.06] hover:text-ink"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex-1 overflow-y-auto px-3 py-3">
          {GROUPS.map((group) => (
            <div key={group} className="mb-3 last:mb-0">
              <div className="mb-1.5 px-1 font-mono text-[10px] uppercase tracking-wider text-faint">
                {group}
              </div>
              <div className="space-y-px">
                {KEYBINDING_DEFS.filter((d) => d.group === group).map((def) => {
                  rowCounter += 1;
                  const idx = rowCounter;
                  const focused = idx === selectedIdx;
                  const recording = recordingId === def.id;
                  return (
                    <button
                      key={def.id}
                      type="button"
                      onClick={() => {
                        setSelectedIdx(idx);
                        startRecording(def.id);
                      }}
                      className={`flex w-full items-center justify-between gap-3 rounded-md px-2.5 py-2 text-left transition-none ${
                        focused ? "kbd-focus" : "hover:bg-white/[0.03]"
                      }`}
                    >
                      <span className="min-w-0">
                        <span className="block truncate text-[12.5px] font-medium text-ink">
                          {def.label}
                        </span>
                        <span className="block truncate text-[11px] text-muted">
                          {def.description}
                        </span>
                      </span>
                      <kbd
                        className={`kbd-badge shrink-0 ${
                          recording
                            ? "border-accent/60 bg-accent/15 text-accent"
                            : focused
                              ? "border-accent/40 text-ink"
                              : ""
                        }`}
                      >
                        {recording ? "Press keys…" : formatCombo(bindings[def.id])}
                      </kbd>
                    </button>
                  );
                })}
              </div>
            </div>
          ))}
        </div>

        <div className="flex items-center justify-between gap-3 border-t border-white/[0.08] px-4 py-2.5">
          <button
            type="button"
            onClick={() => {
              setRecordingId(null);
              onReset();
              setNotice("Shortcuts reset to defaults.");
            }}
            className="inline-flex items-center gap-1.5 font-mono text-[11px] text-muted transition-colors duration-75 hover:text-accent"
          >
            <RotateCcw className="h-3 w-3" />
            Reset to defaults
          </button>
          <span
            className={`truncate font-mono text-[10.5px] ${
              notice?.includes("already") ? "text-red-300" : "text-emerald-300"
            }`}
          >
            {notice ?? ""}
          </span>
        </div>
      </div>
    </div>
  );
}
