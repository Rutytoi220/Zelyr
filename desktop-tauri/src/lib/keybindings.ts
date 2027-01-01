/**
 * Centralised, fully customisable keyboard shortcut store.
 *
 * Bindings are persisted in localStorage (pure frontend preference).
 * Combos are stored as canonical lowercase strings like "ctrl+k" or "j".
 */

export type Modifier = "ctrl" | "alt" | "shift" | "meta";

export type KeybindingId =
  | "newChat"
  | "focusSearch"
  | "focusComposer"
  | "toggleSidebar"
  | "openModelMenu"
  | "toggleThink"
  | "openShortcutSettings"
  | "openSettings"
  | "toggleAutonomy"
  | "navUp"
  | "navDown"
  | "navLeft"
  | "navRight";

export interface KeybindingDef {
  id: KeybindingId;
  label: string;
  description: string;
  defaultCombo: string;
  group: "Global" | "Navigation";
}

export type Keybindings = Record<KeybindingId, string>;

export const KEYBINDING_DEFS: KeybindingDef[] = [
  {
    id: "newChat",
    label: "New chat",
    description: "Start a fresh conversation",
    defaultCombo: "Ctrl+N",
    group: "Global",
  },
  {
    id: "focusSearch",
    label: "Focus session search",
    description: "Jump to the session filter in the sidebar",
    defaultCombo: "Ctrl+F",
    group: "Global",
  },
  {
    id: "focusComposer",
    label: "Focus message input",
    description: "Jump straight to the composer",
    defaultCombo: "Ctrl+K",
    group: "Global",
  },
  {
    id: "toggleSidebar",
    label: "Toggle sidebar",
    description: "Show or hide the session sidebar",
    defaultCombo: "Ctrl+B",
    group: "Global",
  },
  {
    id: "openModelMenu",
    label: "Open model menu",
    description: "Open the model selector in the top bar",
    defaultCombo: "Ctrl+M",
    group: "Global",
  },
  {
    id: "toggleThink",
    label: "Toggle Think",
    description: "Switch reasoning display on or off",
    defaultCombo: "Ctrl+T",
    group: "Global",
  },
  {
    id: "openShortcutSettings",
    label: "Customise shortcuts",
    description: "Open this keyboard shortcut editor",
    defaultCombo: "Ctrl+/",
    group: "Global",
  },
  {
    id: "openSettings",
    label: "Open settings",
    description: "Open the Zelyr settings dialog",
    defaultCombo: "Ctrl+,",
    group: "Global",
  },
  {
    id: "toggleAutonomy",
    label: "Toggle Autonomy panel",
    description: "Open or close the right-hand Autonomy drawer",
    defaultCombo: "Ctrl+\\",
    group: "Global",
  },
  {
    id: "navUp",
    label: "Navigate up",
    description: "Move focus up inside the active zone",
    defaultCombo: "k",
    group: "Navigation",
  },
  {
    id: "navDown",
    label: "Navigate down",
    description: "Move focus down inside the active zone",
    defaultCombo: "j",
    group: "Navigation",
  },
  {
    id: "navLeft",
    label: "Zone left",
    description: "Move focus to the previous zone",
    defaultCombo: "h",
    group: "Navigation",
  },
  {
    id: "navRight",
    label: "Zone right",
    description: "Move focus to the next zone",
    defaultCombo: "l",
    group: "Navigation",
  },
];

export const KEYBINDINGS_STORAGE_KEY = "zelyr.keybindings.v1";

const MODIFIER_ALIASES: Record<string, Modifier> = {
  ctrl: "ctrl",
  control: "ctrl",
  alt: "alt",
  option: "alt",
  shift: "shift",
  meta: "meta",
  cmd: "meta",
  command: "meta",
  super: "meta",
  win: "meta",
};

const MODIFIER_ORDER: Modifier[] = ["ctrl", "alt", "shift", "meta"];

const MODIFIER_KEY_NAMES = new Set([
  "control",
  "shift",
  "alt",
  "meta",
  "altgraph",
  "capslock",
  "fn",
  "fnlock",
  "os",
  "super",
]);

const KEY_ALIASES: Record<string, string> = {
  esc: "escape",
  spacebar: "space",
  space: "space",
  del: "delete",
  ins: "insert",
  return: "enter",
  up: "arrowup",
  down: "arrowdown",
  left: "arrowleft",
  right: "arrowright",
  pgup: "pageup",
  pgdn: "pagedown",
};

function normalizeKey(raw: string): string {
  if (raw === " ") return "space";
  const trimmed = raw.trim();
  if (!trimmed) return "";
  if (trimmed === "+") return "plus";
  if (trimmed.length === 1) return trimmed.toLowerCase();
  const lower = trimmed.toLowerCase();
  return KEY_ALIASES[lower] ?? lower;
}

function serialize(mods: Modifier[], key: string): string {
  const set = new Set(mods);
  const ordered = MODIFIER_ORDER.filter((m) => set.has(m));
  return ordered.length > 0 ? `${ordered.join("+")}+${key}` : key;
}

export function parseCombo(combo: string): { mods: Modifier[]; key: string } | null {
  if (!combo) return null;
  const tokens = combo.split("+").map((t) => t.trim());
  const mods = new Set<Modifier>();
  let key = "";
  for (const token of tokens) {
    if (!token) {
      // "Ctrl++" splits into an empty token; keep the plus key.
      key = "plus";
      continue;
    }
    const modifier = MODIFIER_ALIASES[token.toLowerCase()];
    if (modifier && !key) {
      mods.add(modifier);
    } else {
      key = normalizeKey(token);
    }
  }
  if (!key) return null;
  const ordered = MODIFIER_ORDER.filter((m) => mods.has(m));
  return { mods: ordered, key };
}

export function normalizeCombo(combo: string): string {
  const parsed = parseCombo(combo);
  if (!parsed) return combo.trim().toLowerCase();
  return serialize(parsed.mods, parsed.key);
}

/** Return the canonical combo for a keyboard event, or null for pure modifier keys. */
export function eventToCombo(e: KeyboardEvent): string | null {
  if (MODIFIER_KEY_NAMES.has(e.key.toLowerCase())) return null;
  const key = normalizeKey(e.key);
  if (!key) return null;
  const mods: Modifier[] = [];
  if (e.ctrlKey) mods.push("ctrl");
  if (e.altKey) mods.push("alt");
  if (e.shiftKey) mods.push("shift");
  if (e.metaKey) mods.push("meta");
  return serialize(mods, key);
}

export function matchesCombo(e: KeyboardEvent, combo: string): boolean {
  const pressed = eventToCombo(e);
  return pressed !== null && pressed === normalizeCombo(combo);
}

/** True when the combo includes Ctrl, Alt or Meta (usable while typing in a field). */
export function hasStrongModifier(combo: string): boolean {
  const parsed = parseCombo(combo);
  if (!parsed) return false;
  return parsed.mods.some((m) => m === "ctrl" || m === "alt" || m === "meta");
}

const DISPLAY_KEY: Record<string, string> = {
  arrowup: "↑",
  arrowdown: "↓",
  arrowleft: "←",
  arrowright: "→",
  space: "Space",
  plus: "+",
  enter: "↵",
  escape: "Esc",
  delete: "Del",
  backspace: "⌫",
  tab: "Tab",
};

const DISPLAY_MOD: Record<Modifier, string> = {
  ctrl: "Ctrl",
  alt: "Alt",
  shift: "Shift",
  meta: "Meta",
};

export function formatCombo(combo: string): string {
  const parsed = parseCombo(combo);
  if (!parsed) return combo.toUpperCase();
  const keyLabel = DISPLAY_KEY[parsed.key] ?? parsed.key.toUpperCase();
  return [...parsed.mods.map((m) => DISPLAY_MOD[m]), keyLabel].join(" ");
}

// Declared after the alias tables so normalizeCombo works at module load.
export const DEFAULT_KEYBINDINGS: Keybindings = KEYBINDING_DEFS.reduce(
  (acc, def) => {
    acc[def.id] = normalizeCombo(def.defaultCombo);
    return acc;
  },
  {} as Keybindings,
);

export function loadKeybindings(): Keybindings {
  const result: Keybindings = { ...DEFAULT_KEYBINDINGS };
  try {
    if (typeof window === "undefined") return result;
    const raw = window.localStorage.getItem(KEYBINDINGS_STORAGE_KEY);
    if (!raw) return result;
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    for (const def of KEYBINDING_DEFS) {
      const value = parsed?.[def.id];
      if (typeof value === "string" && parseCombo(value)) {
        result[def.id] = normalizeCombo(value);
      }
    }
  } catch {
    // Ignore malformed stored preferences and fall back to defaults.
  }
  return result;
}

export function saveKeybindings(bindings: Keybindings): void {
  try {
    if (typeof window === "undefined") return;
    window.localStorage.setItem(KEYBINDINGS_STORAGE_KEY, JSON.stringify(bindings));
  } catch {
    // Storage may be unavailable; shortcuts still work for this session.
  }
}
