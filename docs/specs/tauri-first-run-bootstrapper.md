# Spec: First-Run Tauri Backend Bootstrapper (Gap vs Local Agent Peers)

## Problem Statement
Today, Zelyr's Tauri 2 desktop installers (`Zelyr_1.6.0-alpha.3_x64-setup.exe`, `.dmg`, `.AppImage`, `.rpm`) ship as a lightweight ~3–5 MB shell that calls `zelyr gateway start --no-token` (`desktop-tauri/src-tauri/src/gateway.rs`). On a clean machine without `uv` or `zelyr-core` already installed, the user sees an error message telling them to run `uv tool install zelyr-core` manually.

## Current Verified State
- **Installer pipeline:** `.github/workflows/desktop-release.yml` builds Windows `.exe` (NSIS), macOS `.dmg`, and Linux `.deb`/`.rpm`/`.AppImage` and publishes `SHA256SUMS.txt`.
- **Gateway launcher:** `desktop-tauri/src-tauri/src/gateway.rs` checks `zelyr` / `zelyr.exe`, `~/.local/bin/zelyr`, and `uv run zelyr`, returning a friendly error string if missing.
- **Website:** `https://zelyr.org/desktop-latest.json` serves direct installer links synced from GitHub Releases every 15 minutes.

## Minimal Viable Change (<= 1 PR Scope)
1. Add a single opt-in Rust Tauri command `bootstrap_install_backend()` behind an explicit user click (**"Install Zelyr Backend"** button on the offline splash screen — never silent background install).
2. The command checks if `uv` exists; if missing, shows the official install command (or runs the platform-specific installer with visible streaming stdout/stderr).
3. Runs `uv tool install --upgrade zelyr-core` and streams progress lines over a Tauri event (`zelyr-bootstrap-log`).
4. On exit `0`, immediately retries `gateway_start()`.

## Explicit Non-Goals
- Do **not** bundle Python, PyTorch, or `spotless-arms/` checkpoints inside the Tauri installer.
- Do **not** modify `~/.config/axiom` or weaken gateway bearer-token authentication.
- Do **not** run automatic unprompted installs on app startup.

## Acceptance Test
- Run `cargo test` in `desktop-tauri/src-tauri` with a mocked `Command` runner covering: `uv` missing, install success → `gateway_start()` retry, and non-zero exit propagating readable stderr.
- On a clean VM (Windows or Linux), install the Tauri package, click **"Install Zelyr Backend"**, confirm `zelyr gateway` comes online at `http://127.0.0.1:41146/v1/health`.
