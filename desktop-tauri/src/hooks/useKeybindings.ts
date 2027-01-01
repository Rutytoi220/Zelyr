import { useCallback, useEffect, useState } from "react";
import {
  DEFAULT_KEYBINDINGS,
  loadKeybindings,
  normalizeCombo,
  saveKeybindings,
  type KeybindingId,
  type Keybindings,
} from "../lib/keybindings";

export interface UseKeybindingsResult {
  bindings: Keybindings;
  setBinding: (id: KeybindingId, combo: string) => void;
  resetBindings: () => void;
}

/** React state wrapper around the localStorage-backed keybinding store. */
export function useKeybindings(): UseKeybindingsResult {
  const [bindings, setBindings] = useState<Keybindings>(() => loadKeybindings());

  useEffect(() => {
    saveKeybindings(bindings);
  }, [bindings]);

  const setBinding = useCallback((id: KeybindingId, combo: string) => {
    setBindings((prev) => ({ ...prev, [id]: normalizeCombo(combo) }));
  }, []);

  const resetBindings = useCallback(() => {
    setBindings({ ...DEFAULT_KEYBINDINGS });
  }, []);

  return { bindings, setBinding, resetBindings };
}
