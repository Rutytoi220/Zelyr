import { Check, ChevronDown, Cpu, Gauge, Sparkles } from "lucide-react";
import { formatCombo, type Keybindings } from "../lib/keybindings";

type ContextSize = "32k" | "64k" | "128k";

interface TopControlsProps {
  modelOptions: string[];
  activeModel: string;
  onSelectModel: (model: string) => void;
  modelMenuOpen: boolean;
  modelMenuIdx: number;
  onOpenModelMenu: () => void;
  onHoverModelIdx: (index: number) => void;
  contextSize: ContextSize;
  onCycleContext: () => void;
  thinkingOn: boolean;
  onToggleThink: () => void;
  /** True when keyboard navigation is currently in the top zone. */
  zoneFocused: boolean;
  /** Focused control index: 0 = model, 1 = context, 2 = Think. */
  focusedIndex: number;
  onFocusControl: (index: number) => void;
  bindings: Keybindings;
}

export function TopControls({
  modelOptions,
  activeModel,
  onSelectModel,
  modelMenuOpen,
  modelMenuIdx,
  onOpenModelMenu,
  onHoverModelIdx,
  contextSize,
  onCycleContext,
  thinkingOn,
  onToggleThink,
  zoneFocused,
  focusedIndex,
  onFocusControl,
  bindings,
}: TopControlsProps) {
  const clampedMenuIdx = modelOptions.length
    ? Math.min(Math.max(modelMenuIdx, 0), modelOptions.length - 1)
    : 0;

  return (
    <div className="relative flex shrink-0 items-center">
      <div className="control-pill flex h-8 items-center gap-0.5 rounded-full border border-white/[0.07] bg-white/[0.03] px-1 backdrop-blur-md">
        <button
          type="button"
          onClick={() => {
            onFocusControl(0);
            onOpenModelMenu();
          }}
          title={`Model (${formatCombo(bindings.openModelMenu)})`}
          aria-label="Model"
          aria-haspopup="listbox"
          aria-expanded={modelMenuOpen}
          className={`flex h-7 min-w-0 items-center gap-1.5 rounded-full px-2.5 text-[12px] font-medium text-ink/90 transition-none hover:bg-white/[0.05] ${
            zoneFocused && focusedIndex === 0 ? "kbd-focus-top" : ""
          }`}
        >
          <Cpu className="h-3.5 w-3.5 shrink-0 text-[#a78bfa]" strokeWidth={1.75} />
          <span className="max-w-[112px] truncate sm:max-w-[170px]">{activeModel}</span>
          <ChevronDown
            className={`h-3 w-3 shrink-0 text-faint transition-transform duration-100 ${
              modelMenuOpen ? "rotate-180" : ""
            }`}
            strokeWidth={2}
          />
        </button>

        <span className="h-4 w-px shrink-0 bg-white/[0.08]" aria-hidden="true" />

        <button
          type="button"
          onClick={() => {
            onFocusControl(1);
            onCycleContext();
          }}
          title="Context window · Enter to cycle"
          aria-label="Context window"
          className={`flex h-7 items-center gap-1.5 rounded-full px-2.5 text-[11.5px] text-[#a1a1b5] transition-none hover:bg-white/[0.05] hover:text-ink ${
            zoneFocused && focusedIndex === 1 ? "kbd-focus-top" : ""
          }`}
        >
          <Gauge className="h-3.5 w-3.5 shrink-0 text-faint" strokeWidth={1.75} />
          <span className="font-mono">{contextSize}</span>
          <ChevronDown className="h-3 w-3 shrink-0 text-faint" strokeWidth={2} />
        </button>

        <span className="h-4 w-px shrink-0 bg-white/[0.08]" aria-hidden="true" />

        <button
          type="button"
          role="switch"
          aria-checked={thinkingOn}
          onClick={() => {
            onFocusControl(2);
            onToggleThink();
          }}
          title={`Toggle Think (${formatCombo(bindings.toggleThink)})`}
          className={`flex h-7 items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 text-[12px] font-medium transition-none ${
            thinkingOn
              ? "border border-[#a78bfa]/30 bg-[#a78bfa]/15 text-[#c4b5fd]"
              : "border border-transparent bg-transparent text-faint hover:bg-white/[0.05] hover:text-muted"
          } ${zoneFocused && focusedIndex === 2 ? "kbd-focus-top" : ""}`}
        >
          <span
            className={`h-1.5 w-1.5 shrink-0 rounded-full ${
              thinkingOn
                ? "bg-[#c4b5fd] shadow-[0_0_6px_1px_rgba(167,139,250,0.85)]"
                : "bg-white/20"
            }`}
            aria-hidden="true"
          />
          <Sparkles className="h-3 w-3 shrink-0" strokeWidth={1.75} />
          <span>Think</span>
        </button>
      </div>

      {modelMenuOpen && (
        <div
          role="listbox"
          aria-label="Model"
          className="absolute right-0 top-[calc(100%+8px)] z-40 w-[240px] overflow-hidden rounded-xl border border-white/[0.08] bg-[#0c0c14]/95 p-1 shadow-2xl backdrop-blur-xl"
        >
          {modelOptions.map((m, i) => {
            const focused = i === clampedMenuIdx;
            return (
              <button
                key={m}
                type="button"
                role="option"
                aria-selected={m === activeModel}
                onMouseEnter={() => onHoverModelIdx(i)}
                onClick={() => onSelectModel(m)}
                className={`flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left font-mono text-[11.5px] transition-none ${
                  focused
                    ? "kbd-focus-top text-ink"
                    : "text-[#a1a1b5] hover:bg-white/[0.04] hover:text-ink"
                }`}
              >
                <span className="truncate">{m}</span>
                {m === activeModel && <Check className="h-3 w-3 shrink-0 text-[#a78bfa]" />}
              </button>
            );
          })}
          {modelOptions.length === 0 && (
            <p className="px-2.5 py-1.5 font-mono text-[11px] text-faint">No models</p>
          )}
        </div>
      )}
    </div>
  );
}
