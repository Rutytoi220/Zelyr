import { useEffect } from "react";
import type { KeyboardEvent, ReactNode, RefObject } from "react";
import { ArrowUp } from "lucide-react";
import { formatCombo, type Keybindings } from "../lib/keybindings";

function Kbd({ children }: { children: ReactNode }) {
  return <kbd className="kbd-badge">{children}</kbd>;
}

interface ComposerProps {
  draft: string;
  onChange: (value: string) => void;
  onSend: () => void;
  sending: boolean;
  /** True when the composer is the active keyboard zone. */
  zoneFocused: boolean;
  textareaRef: RefObject<HTMLTextAreaElement>;
  onFocus: () => void;
  onBlur: () => void;
  bindings: Keybindings;
}

export function Composer({
  draft,
  onChange,
  onSend,
  sending,
  zoneFocused,
  textareaRef,
  onFocus,
  onBlur,
  bindings,
}: ComposerProps) {
  const canSend = draft.trim().length > 0 && !sending;

  // Fluid auto-resize between 52px and 200px.
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    const next = Math.min(Math.max(el.scrollHeight, 52), 200);
    el.style.height = `${next}px`;
  }, [draft, textareaRef]);

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      onSend();
    }
  };

  return (
    <div className="shrink-0 px-6 pb-5">
      <div
        data-zone-focused={zoneFocused ? "true" : "false"}
        className="composer-surface mx-auto flex w-full max-w-3xl flex-col overflow-hidden rounded-2xl"
      >
        <textarea
          ref={textareaRef}
          rows={1}
          value={draft}
          onChange={(e) => onChange(e.target.value)}
          onKeyDown={handleKeyDown}
          onFocus={onFocus}
          onBlur={onBlur}
          placeholder="Ask Zelyr anything..."
          aria-label="Message"
          className="max-h-[200px] min-h-[52px] w-full resize-none bg-transparent px-4 pb-1 pt-3.5 text-[14.5px] leading-relaxed text-ink placeholder:text-faint focus:outline-none"
        />

        <div className="flex items-center justify-between gap-2 px-3 pb-2.5 pt-1">
          <div className="flex min-w-0 items-center gap-1.5 font-mono text-[10px] text-faint">
            <Kbd>{formatCombo(bindings.focusComposer)}</Kbd>
            <span className="hidden sm:inline">focus</span>
            <span className="mx-0.5 text-white/10" aria-hidden="true">
              ·
            </span>
            <Kbd>↵</Kbd>
            <span className="hidden sm:inline">send</span>
            <span className="hidden md:inline-flex md:items-center md:gap-1.5">
              <span className="mx-0.5 text-white/10" aria-hidden="true">
                ·
              </span>
              <Kbd>Shift ↵</Kbd>
              <span>new line</span>
            </span>
          </div>
          <button
            type="button"
            disabled={!canSend}
            onClick={onSend}
            title="Send message (Enter)"
            aria-label="Send message"
            className={`hypr-press flex h-8 w-8 shrink-0 items-center justify-center rounded-full ${
              canSend
                ? "bg-[#a78bfa] text-[#0b0b11] hover:bg-[#c4b5fd]"
                : "bg-white/[0.06] text-faint"
            } transition-colors duration-150 disabled:cursor-not-allowed`}
          >
            <ArrowUp className="h-4 w-4" strokeWidth={2.25} />
          </button>
        </div>
      </div>
    </div>
  );
}
