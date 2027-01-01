---
name: pc-window-workspace
description: Inspect and focus Hyprland windows or switch workspaces
triggers: [window, workspace, hyprland, focus, switch, tile, floating, monitor]
---

# PC Window & Workspace

Use `manage_desktop_window` for Hyprland IPC; do not use vision for window management.

1. Inspect current state:
   - `manage_desktop_window` action `list`
   - `manage_desktop_window` action `get_active`
   - `manage_desktop_window` action `monitors` when multi-monitor matters
2. Choose a target by exact class/title match from the observed list.
3. Focus with `manage_desktop_window` action `focus_window`.
4. Switch workspace with `manage_desktop_window` action `switch_workspace`.
5. Toggle floating or fullscreen only when explicitly requested.
6. Re-inspect after the action and report the observed active window/workspace.
7. If the target is a browser, window focus is allowed, but web interaction must use `interact_with_browser`.
