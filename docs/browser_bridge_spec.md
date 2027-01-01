# Zelyr Browser Bridge Specification ("Drawstring" v1)

**Contract version:** `"v": 1` (documentation freeze of the existing `ai.zelyr.browser_host` protocol implemented in `zelyr/tools/browser_native_host.py` and `zelyr/tools/extension/background.js`).

This specification exposes Zelyr's Chromium Native Messaging IPC bridge as a standalone local primitive. Any language or script can drive the connected browser extension directly over the user-private `AF_UNIX` socket without importing `NativeOrchestrator` or running `zelyr run`.

---

## 1. Architecture & Dual Wire Framing

There are two hops with **distinct framing**:

```text
[Standalone Client]  -- AF_UNIX (newline-delimited JSON) -->  [BrowserNativeHost]
[BrowserNativeHost]  -- stdio (4-byte LE uint32 + JSON)  -->  [Chromium Extension]
```

| Hop | Transport | Framing | Frame Limit |
| :--- | :--- | :--- | :--- |
| Local client <-> `BrowserNativeHost` | `AF_UNIX` stream socket | **UTF-8 JSON terminated by `\n`** (one request/response per connection) | `1 MiB` (`1,048,576` bytes) |
| `BrowserNativeHost` <-> Chromium | stdin / stdout pipes | **4-byte little-endian unsigned int (`<I`) length prefix + UTF-8 JSON** | `1 MiB` (`1,048,576` bytes) |

### Socket Path Resolution
1. `ZELYR_BROWSER_NATIVE_SOCKET` environment variable (if set).
2. `$XDG_RUNTIME_DIR/zelyr/browser_native_host.sock` (typically `/run/user/1000/zelyr/browser_native_host.sock`).
3. Fallback: `${XDG_DATA_HOME:-$HOME/.local/share}/zelyr/run/browser_native_host.sock`.

Directory permissions are `0o700`, socket permissions are `0o600`, and Linux `SO_PEERCRED` enforces that the connecting process shares the host's OS UID.

---

## 2. Request & Response Shapes (`"v": 1`)

### Request (client -> host)
A single-line JSON object ending in `\n`:

```json
{"id":"drawstring_a1b2c3d4e5f6","action":"get_page_snapshot"}
```

| Field | Type | Required | Constraints |
| :--- | :--- | :--- | :--- |
| `id` | `string` | **Yes** | Non-empty, `<= 128` chars, **unique per request** (replayed IDs are rejected). |
| `action` | `string` | **Yes** | Lowercase action name from the allowlist below. |
| `timeout` | `number` | No | Clamped by host to `[1.0, 60.0]` seconds (default `15.0`). |
| `v` | `integer` | No | Contract marker (`1`); ignored by host if absent. |
| *action params* | varies | Per action | See table in Section 3. |

### Success Response (host -> client)
A single-line JSON object ending in `\n` echoing `id`:

```json
{"id":"drawstring_a1b2c3d4e5f6","success":true,"title":"Example","url":"http://127.0.0.1:8080/","snapshot":"..."}
```

For `ping`, the host augments the reply with `"host_origin"`, `"host_pid"`, and `"transport": "native_messaging"`.

### Error Response (host -> client)

```json
{"id":"drawstring_a1b2c3d4e5f6","success":false,"status":"error","error_type":"POLICY_DENIED","error":"Action 'evaluate_script' is not permitted by native host policy."}
```

Known `error_type` values returned by the host / client:
- `POLICY_DENIED` — action not allowed, invalid parameters, blocked scheme/host, or forbidden selector.
- `REPLAY_REJECTED` — duplicate or already-completed request `id`.
- `TIMEOUT` — extension did not respond before `timeout` (also sets `"timed_out": true`).
- `BROWSER_DISCONNECTED` — socket missing, host closed connection, or forwarding failed.
- `STALE_RESPONSE` — response `id` did not match the request `id` (client-side check).

---

## 3. Permitted Actions (`ALLOWED_NATIVE_ACTIONS`)

Only the following actions are permitted by default in `BrowserNativeHost`:

| Action (and aliases) | Key Parameters | Notes |
| :--- | :--- | :--- |
| `ping` | *(none)* | Health check; host returns `host_origin`, `host_pid`, `transport`. |
| `get_active_tab` | *(none)* | Metadata for active tab. |
| `list_tabs` (`tabs`) | *(none)* | Lists open tabs (`tabs: [...]`). |
| `open_tab` (`new_tab`) | `url` (defaults to `about:blank`) | Opens a new tab; URL validated against scheme/host policy. |
| `navigate_url` (`navigate`) | `url` | Navigates active tab; URL validated. |
| `switch_tab` (`switch`) | `tab_id` | Switches active tab. |
| `close_tab` | `tab_id` | Closes tab. |
| `reload_tab`, `duplicate_tab`, `pin_tab`, `manage_browser_tabs` | tab args / optional `url` | Tab lifecycle controls. |
| `get_page_snapshot` (`snapshot`) | *(none)* | Compact interactive element snapshot with `id`, `name`, and `<label for="...">` hints. |
| `extract_page_content` (`get_dom`, `get_content`, `content`) | *(none)* | Extracts page text/DOM content. |
| `click_element`, `fill_element` | `element_id` (int >= 0), `text` (for fill) | Interacts with indexed snapshot elements. |
| `click`, `type` | `selector` (str, `<= 1024` chars), `text` (for type) | CSS selector interaction. |
| `scroll_page` (`scroll`) | scroll args | Scrolls the active page. |
| `capture_tab_screenshot` (`screenshot`) | *(none)* | Captures visible tab screenshot. |
| `verify_dom_state` | `mode`, optional `selector`, `tab_id`, `expected_url` | Read-only verification (`url`, `origin`, `title`, `element_present`, `element_absent`, `visible_text`, `element_state`, `field_value`, `snapshot`). |
| `wait_for_selector` | `selector`, optional `wait_timeout_ms` (`50..30000`) | Waits for selector. |
| `wait_for_navigation` | optional `expected_url`/`url`/`url_prefix`, `wait_timeout_ms` | Waits for navigation. |

Parameter caps enforced by the host:
- `MAX_NATIVE_MESSAGE_BYTES = 1048576` (1 MiB)
- `MAX_SELECTOR_LEN = 1024`
- `MAX_TEXT_LEN = 65536`
- `MAX_URL_LEN = 4096`

---

## 4. Security Model

- **No open TCP control server:** Local control uses a user-private `AF_UNIX` socket (`0o600` in a `0o700` directory) with Linux `SO_PEERCRED` UID checking.
- **Fail-closed origin allowlist:** `BrowserNativeHost` refuses to start unless the Chromium caller origin (`chrome-extension://<32-char a-p id>/`) matches `allowed_origins` in the installed `ai.zelyr.browser_host.json` manifest (or `ZELYR_BROWSER_ALLOWED_ORIGINS`).
- **Script execution blocked by default:** `evaluate_script` is **not** in `ALLOWED_NATIVE_ACTIONS` and is denied with `POLICY_DENIED` unless `ZELYR_BROWSER_ALLOW_EVALUATE_SCRIPT=1` is explicitly set in the host environment.
- **URL & metadata protection:** Only `http://`, `https://`, and `about:blank` are allowed. Cloud metadata hosts (`169.254.169.254`, `metadata.google.internal`, link-local IPs) are blocked. Optional `ZELYR_BROWSER_ALLOWED_HOSTS` / `ZELYR_BROWSER_DENIED_HOSTS` enforce host filtering.
- **Verification selector guard:** `verify_dom_state` rejects selectors referencing `document.cookie`, `localStorage`, `sessionStorage`, `indexedDB`, `chrome.cookies`, `javascript:`, `window.`, `eval(`, or `new Function`.
- **Replay protection:** Request IDs are tracked (rolling window of 512 completed IDs); duplicates return `REPLAY_REJECTED`.

---

## 5. Quickstart

1. Install the user-scoped host manifest (one-time):
   ```bash
   uv run zelyr browser install-host --browser chromium
   ```
2. Load the unpacked extension directory in Chromium at `chrome://extensions` (enable Developer Mode -> Load unpacked):
   ```text
   zelyr/tools/extension/
   ```
3. Confirm the host is live:
   ```bash
   uv run zelyr browser status
   ```
4. Run the dependency-free standalone client (stdlib Python only):
   ```bash
   python3 examples/standalone_browser_client.py --url http://127.0.0.1:8080/
   ```
