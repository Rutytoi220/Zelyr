use serde::{Deserialize, Serialize};
use std::env;
use std::fs;
use std::path::PathBuf;
use std::process::Command;
use std::time::Duration;
use tauri::Emitter;

const DEFAULT_PORT: u16 = 41146;

#[derive(Debug, Deserialize)]
struct RawGatewayConfig {
    host: Option<String>,
    port: Option<u16>,
    bearer_token: Option<String>,
}

/// Internal-only config struct. Never serialized to the WebView.
struct LocalGatewayAuth {
    base_url: String,
    bearer_token: String,
}

#[derive(Debug, Serialize)]
pub struct HealthResponse {
    pub online: bool,
    pub base_url: String,
    pub status: Option<String>,
    pub version: Option<String>,
    pub error: Option<String>,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct StatusResponse {
    pub ok: bool,
    pub data: serde_json::Value,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct ModelsResponse {
    pub ok: bool,
    pub provider: String,
    pub active_model: String,
    pub models: Vec<String>,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct SessionSummary {
    #[serde(alias = "id")]
    pub session_id: String,
    #[serde(default = "default_session_title")]
    pub title: String,
    #[serde(default)]
    pub model: Option<String>,
    #[serde(default)]
    pub updated_at: Option<serde_json::Value>,
    #[serde(default)]
    pub created_at: Option<serde_json::Value>,
    #[serde(default)]
    pub message_count: Option<u64>,
}

fn default_session_title() -> String {
    "New Session".to_string()
}

#[derive(Debug, Serialize, Deserialize)]
pub struct SessionsResponse {
    #[serde(default = "default_true")]
    pub ok: bool,
    #[serde(default)]
    pub sessions: Vec<SessionSummary>,
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Serialize, Deserialize)]
pub struct SessionMessage {
    #[serde(default = "default_role")]
    pub role: String,
    #[serde(default)]
    pub content: String,
    #[serde(default)]
    pub timestamp: Option<serde_json::Value>,
    #[serde(default)]
    pub thought: Option<String>,
}

fn default_role() -> String {
    "assistant".to_string()
}

#[derive(Debug, Serialize, Deserialize)]
pub struct SessionDetailResponse {
    #[serde(default = "default_true")]
    pub ok: bool,
    pub session: SessionSummary,
    #[serde(default)]
    pub messages: Vec<SessionMessage>,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct CreateSessionResponse {
    #[serde(default = "default_true")]
    pub ok: bool,
    pub session: SessionSummary,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct ChatResponse {
    #[serde(default = "default_true")]
    pub ok: bool,
    #[serde(default)]
    pub reply: String,
    #[serde(default)]
    pub session_id: String,
    #[serde(default = "default_session_title")]
    pub title: String,
    #[serde(default)]
    pub thought: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct ActionResult {
    pub ok: bool,
    pub message: String,
}

#[derive(Debug, Serialize)]
pub struct StreamStartResult {
    pub used_stream: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SseFrame {
    pub event: String,
    pub data: serde_json::Value,
}

fn parse_sse_frames(buffer: &mut String) -> Vec<SseFrame> {
    let mut frames = Vec::new();
    while let Some(sep_idx) = buffer.find("\n\n") {
        let raw_block = buffer[..sep_idx].to_string();
        buffer.drain(..sep_idx + 2);
        let mut event_name = String::new();
        let mut data_lines: Vec<String> = Vec::new();
        for line in raw_block.lines() {
            let line = line.trim_end_matches('\r');
            if let Some(rest) = line.strip_prefix("event:") {
                event_name = rest.trim().to_string();
            } else if let Some(rest) = line.strip_prefix("data:") {
                data_lines.push(rest.trim_start().to_string());
            }
        }
        if !event_name.is_empty() && !data_lines.is_empty() {
            let raw_data = data_lines.join("\n");
            let data = serde_json::from_str::<serde_json::Value>(&raw_data)
                .unwrap_or_else(|_| serde_json::json!({ "raw": raw_data }));
            frames.push(SseFrame {
                event: event_name,
                data,
            });
        }
    }
    frames
}

fn resolve_config_path(override_dir: Option<&str>, home: &str) -> PathBuf {
    if let Some(dir) = override_dir {
        let trimmed = dir.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed).join("gateway.json");
        }
    }
    let home_path = PathBuf::from(home);
    let primary = home_path.join(".config").join("zelyr").join("gateway.json");
    if primary.exists() {
        return primary;
    }
    let legacy = home_path.join(".config").join("axiom").join("gateway.json");
    if legacy.exists() {
        return legacy;
    }
    primary
}

fn resolve_home_dir(
    home: Option<&str>,
    userprofile: Option<&str>,
    appdata: Option<&str>,
) -> PathBuf {
    for candidate in [home, userprofile, appdata] {
        if let Some(val) = candidate {
            let trimmed = val.trim();
            if !trimmed.is_empty() {
                return PathBuf::from(trimmed);
            }
        }
    }
    PathBuf::from(".")
}

fn config_path() -> PathBuf {
    let override_dir = env::var("ZELYR_CONFIG_DIR").ok();
    let home = env::var("HOME").ok();
    let userprofile = env::var("USERPROFILE").ok();
    let appdata = env::var("APPDATA").ok();
    let base = resolve_home_dir(home.as_deref(), userprofile.as_deref(), appdata.as_deref());
    resolve_config_path(override_dir.as_deref(), &base.to_string_lossy())
}

fn load_local_auth() -> Result<LocalGatewayAuth, String> {
    let path = config_path();
    let raw_text = fs::read_to_string(&path)
        .map_err(|_| format!("Gateway config not found at {}", path.display()))?;
    let parsed: RawGatewayConfig = serde_json::from_str(&raw_text)
        .map_err(|_| "Gateway config JSON could not be parsed.".to_string())?;

    let port = parsed.port.unwrap_or(DEFAULT_PORT);
    let raw_host = parsed.host.unwrap_or_else(|| "127.0.0.1".to_string());
    // Always connect back to loopback from the local desktop shell.
    let connect_host = match raw_host.trim() {
        "" | "0.0.0.0" | "::" => "127.0.0.1",
        h => h,
    };
    let bearer_token = parsed.bearer_token.unwrap_or_default().trim().to_string();
    if bearer_token.is_empty() {
        return Err("Gateway bearer token is missing; refusing unauthenticated request.".to_string());
    }

    Ok(LocalGatewayAuth {
        base_url: format!("http://{connect_host}:{port}"),
        bearer_token,
    })
}

fn build_client(timeout_secs: u64) -> Result<reqwest::Client, String> {
    reqwest::Client::builder()
        .timeout(Duration::from_secs(timeout_secs))
        .build()
        .map_err(|e| format!("HTTP client error: {e}"))
}

fn is_valid_session_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 128
        && id
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
}

#[tauri::command]
pub async fn gateway_health() -> Result<HealthResponse, String> {
    let auth = match load_local_auth() {
        Ok(a) => a,
        Err(err) => {
            return Ok(HealthResponse {
                online: false,
                base_url: format!("http://127.0.0.1:{DEFAULT_PORT}"),
                status: None,
                version: None,
                error: Some(err),
            })
        }
    };

    let client = build_client(3)?;
    let url = format!("{}/v1/health", auth.base_url);
    match client.get(&url).send().await {
        Ok(resp) if resp.status().is_success() => {
            let body: serde_json::Value = resp.json().await.unwrap_or_default();
            Ok(HealthResponse {
                online: true,
                base_url: auth.base_url,
                status: body.get("status").and_then(|v| v.as_str()).map(String::from),
                version: body.get("version").and_then(|v| v.as_str()).map(String::from),
                error: None,
            })
        }
        Ok(resp) => Ok(HealthResponse {
            online: false,
            base_url: auth.base_url,
            status: None,
            version: None,
            error: Some(format!("Gateway returned HTTP {}", resp.status().as_u16())),
        }),
        Err(_) => Ok(HealthResponse {
            online: false,
            base_url: auth.base_url,
            status: None,
            version: None,
            error: Some("Gateway is offline.".to_string()),
        }),
    }
}

#[tauri::command]
pub async fn gateway_status() -> Result<StatusResponse, String> {
    let auth = load_local_auth()?;
    let client = build_client(5)?;
    let resp = client
        .get(format!("{}/v1/status", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .send()
        .await
        .map_err(|_| "Could not reach Zelyr gateway.".to_string())?;
    if !resp.status().is_success() {
        return Err(format!("Gateway returned HTTP {}", resp.status().as_u16()));
    }
    let data: serde_json::Value = resp.json().await.map_err(|_| "Invalid JSON from gateway.".to_string())?;
    Ok(StatusResponse { ok: true, data })
}

#[tauri::command]
pub async fn gateway_models() -> Result<ModelsResponse, String> {
    let auth = load_local_auth()?;
    let client = build_client(8)?;
    let resp = client
        .get(format!("{}/v1/models", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .send()
        .await
        .map_err(|_| "Could not load models from gateway.".to_string())?;
    if !resp.status().is_success() {
        return Err(format!("Gateway returned HTTP {}", resp.status().as_u16()));
    }
    let raw: serde_json::Value = resp.json().await.map_err(|_| "Invalid models JSON.".to_string())?;
    let models = raw
        .get("models")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|item| {
                    item.as_str()
                        .map(String::from)
                        .or_else(|| item.get("name").and_then(|n| n.as_str()).map(String::from))
                })
                .collect()
        })
        .unwrap_or_default();
    Ok(ModelsResponse {
        ok: true,
        provider: raw
            .get("provider")
            .and_then(|v| v.as_str())
            .unwrap_or("ollama")
            .to_string(),
        active_model: raw
            .get("active_model")
            .and_then(|v| v.as_str())
            .unwrap_or("unknown")
            .to_string(),
        models,
    })
}

fn parse_sessions_payload(raw: serde_json::Value) -> Result<SessionsResponse, String> {
    if raw.is_array() {
        let sessions: Vec<SessionSummary> = serde_json::from_value(raw)
            .map_err(|e| format!("Invalid sessions array JSON: {e}"))?;
        return Ok(SessionsResponse { ok: true, sessions });
    }
    serde_json::from_value::<SessionsResponse>(raw)
        .map_err(|e| format!("Invalid sessions JSON: {e}"))
}

#[tauri::command]
pub async fn gateway_list_sessions() -> Result<SessionsResponse, String> {
    let auth = load_local_auth()?;
    let client = build_client(5)?;
    let resp = client
        .get(format!("{}/v1/sessions", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .send()
        .await
        .map_err(|_| "Could not load sessions from gateway.".to_string())?;
    if !resp.status().is_success() {
        return Err(format!("Gateway returned HTTP {}", resp.status().as_u16()));
    }
    let raw: serde_json::Value = resp
        .json()
        .await
        .map_err(|_| "Invalid sessions JSON.".to_string())?;
    parse_sessions_payload(raw)
}

#[tauri::command]
pub async fn gateway_get_session(session_id: String) -> Result<SessionDetailResponse, String> {
    if !is_valid_session_id(&session_id) {
        return Err("Invalid session id.".to_string());
    }
    let auth = load_local_auth()?;
    let client = build_client(5)?;
    let resp = client
        .get(format!("{}/v1/sessions/{session_id}", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .send()
        .await
        .map_err(|_| "Could not load session messages.".to_string())?;
    if !resp.status().is_success() {
        return Err(format!("Gateway returned HTTP {}", resp.status().as_u16()));
    }
    resp.json::<SessionDetailResponse>()
        .await
        .map_err(|_| "Invalid session detail JSON.".to_string())
}

#[tauri::command]
pub async fn gateway_create_session(title: Option<String>) -> Result<CreateSessionResponse, String> {
    let auth = load_local_auth()?;
    let client = build_client(5)?;
    let payload = serde_json::json!({
        "title": title.unwrap_or_else(|| "New Session".to_string())
    });
    let resp = client
        .post(format!("{}/v1/sessions", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .json(&payload)
        .send()
        .await
        .map_err(|_| "Could not create session.".to_string())?;
    if !resp.status().is_success() {
        return Err(format!("Gateway returned HTTP {}", resp.status().as_u16()));
    }
    resp.json::<CreateSessionResponse>()
        .await
        .map_err(|_| "Invalid create session JSON.".to_string())
}

#[tauri::command]
pub async fn gateway_delete_session(session_id: String) -> Result<ActionResult, String> {
    if !is_valid_session_id(&session_id) {
        return Err("Invalid session id.".to_string());
    }
    let auth = load_local_auth()?;
    let client = build_client(5)?;
    let resp = client
        .delete(format!("{}/v1/sessions/{session_id}", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .send()
        .await
        .map_err(|_| "Could not delete session.".to_string())?;
    if !resp.status().is_success() {
        return Err(format!("Gateway returned HTTP {}", resp.status().as_u16()));
    }
    Ok(ActionResult {
        ok: true,
        message: "Session deleted.".to_string(),
    })
}

#[tauri::command]
pub async fn gateway_chat(
    message: String,
    session_id: Option<String>,
) -> Result<ChatResponse, String> {
    let trimmed = message.trim();
    if trimmed.is_empty() {
        return Err("Message cannot be empty.".to_string());
    }
    if let Some(ref sid) = session_id {
        if !sid.is_empty() && !is_valid_session_id(sid) {
            return Err("Invalid session id.".to_string());
        }
    }
    let auth = load_local_auth()?;
    let client = build_client(180)?;
    let mut payload = serde_json::json!({ "message": trimmed });
    if let Some(sid) = session_id {
        if !sid.is_empty() {
            payload["session_id"] = serde_json::Value::String(sid);
        }
    }
    let resp = client
        .post(format!("{}/v1/chat", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .json(&payload)
        .send()
        .await
        .map_err(|_| "Could not reach Zelyr gateway for chat.".to_string())?;
    if !resp.status().is_success() {
        return Err(format!("Gateway returned HTTP {}", resp.status().as_u16()));
    }
    resp.json::<ChatResponse>()
        .await
        .map_err(|_| "Invalid chat response JSON.".to_string())
}

#[tauri::command]
pub async fn gateway_chat_stream(
    app: tauri::AppHandle,
    message: String,
    session_id: Option<String>,
) -> Result<StreamStartResult, String> {
    let trimmed = message.trim();
    if trimmed.is_empty() {
        return Err("Message cannot be empty.".to_string());
    }
    if let Some(ref sid) = session_id {
        if !sid.is_empty() && !is_valid_session_id(sid) {
            return Err("Invalid session id.".to_string());
        }
    }
    let auth = load_local_auth()?;
    let client = build_client(300)?;
    let mut payload = serde_json::json!({ "message": trimmed });
    if let Some(sid) = session_id {
        if !sid.is_empty() {
            payload["session_id"] = serde_json::Value::String(sid);
        }
    }

    let mut resp = client
        .post(format!("{}/v1/chat/stream", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .header("Accept", "text/event-stream")
        .json(&payload)
        .send()
        .await
        .map_err(|_| "Could not reach Zelyr gateway for streaming chat.".to_string())?;

    if resp.status() == reqwest::StatusCode::NOT_FOUND {
        return Ok(StreamStartResult { used_stream: false });
    }
    if !resp.status().is_success() {
        return Err(format!("Gateway returned HTTP {}", resp.status().as_u16()));
    }

    let mut buffer = String::new();
    while let Some(chunk) = resp
        .chunk()
        .await
        .map_err(|_| "Stream interrupted.".to_string())?
    {
        buffer.push_str(&String::from_utf8_lossy(&chunk));
        for frame in parse_sse_frames(&mut buffer) {
            let mut event_payload = match frame.data {
                serde_json::Value::Object(map) => map,
                other => {
                    let mut m = serde_json::Map::new();
                    m.insert("data".to_string(), other);
                    m
                }
            };
            event_payload.insert(
                "type".to_string(),
                serde_json::Value::String(frame.event),
            );
            let _ = app.emit("zelyr-chat-stream", serde_json::Value::Object(event_payload));
        }
    }

    // Flush any trailing frame missing a final blank line.
    if !buffer.trim().is_empty() {
        buffer.push_str("\n\n");
        for frame in parse_sse_frames(&mut buffer) {
            let mut event_payload = match frame.data {
                serde_json::Value::Object(map) => map,
                other => {
                    let mut m = serde_json::Map::new();
                    m.insert("data".to_string(), other);
                    m
                }
            };
            event_payload.insert(
                "type".to_string(),
                serde_json::Value::String(frame.event),
            );
            let _ = app.emit("zelyr-chat-stream", serde_json::Value::Object(event_payload));
        }
    }

    Ok(StreamStartResult { used_stream: true })
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UndoBackupResponse {
    pub ok: bool,
    pub backup_id: String,
    pub status: String,
    pub error: Option<String>,
    pub message: String,
    pub original_path: Option<String>,
}

#[tauri::command]
pub async fn gateway_undo_backup(backup_id: String) -> Result<UndoBackupResponse, String> {
    let trimmed = backup_id.trim();
    if trimmed.is_empty()
        || !trimmed.starts_with("bk_")
        || !trimmed
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_')
    {
        return Err("Invalid backup id.".to_string());
    }
    let auth = load_local_auth()?;
    let client = build_client(30)?;
    let resp = client
        .post(format!("{}/v1/backups/undo", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .json(&serde_json::json!({ "backup_id": trimmed }))
        .send()
        .await
        .map_err(|_| "Could not reach Zelyr gateway to undo backup.".to_string())?;

    let val: serde_json::Value = resp
        .json()
        .await
        .map_err(|_| "Invalid undo response from gateway.".to_string())?;

    Ok(UndoBackupResponse {
        ok: val.get("ok").and_then(|v| v.as_bool()).unwrap_or(false),
        backup_id: val
            .get("backup_id")
            .and_then(|v| v.as_str())
            .unwrap_or(trimmed)
            .to_string(),
        status: val
            .get("status")
            .and_then(|v| v.as_str())
            .unwrap_or("failed")
            .to_string(),
        error: val.get("error").and_then(|v| v.as_str()).map(String::from),
        message: val
            .get("message")
            .and_then(|v| v.as_str())
            .unwrap_or("Undo request completed.")
            .to_string(),
        original_path: val
            .get("original_path")
            .and_then(|v| v.as_str())
            .map(String::from),
    })
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SettingsResponse {
    pub ok: bool,
    pub settings: serde_json::Value,
    pub wayland_backends: Vec<String>,
}

#[tauri::command]
pub async fn gateway_get_settings() -> Result<SettingsResponse, String> {
    let auth = load_local_auth()?;
    let client = build_client(15)?;
    let resp = client
        .get(format!("{}/v1/settings", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .send()
        .await
        .map_err(|_| "Could not reach Zelyr gateway to load settings.".to_string())?;
    if !resp.status().is_success() {
        return Err(format!("Gateway returned HTTP {}", resp.status().as_u16()));
    }
    let val: serde_json::Value = resp
        .json()
        .await
        .map_err(|_| "Invalid settings response from gateway.".to_string())?;
    let backends = val
        .get("wayland_backends")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str().map(String::from))
                .collect()
        })
        .unwrap_or_default();
    Ok(SettingsResponse {
        ok: val.get("ok").and_then(|v| v.as_bool()).unwrap_or(true),
        settings: val
            .get("settings")
            .cloned()
            .unwrap_or_else(|| serde_json::json!({})),
        wayland_backends: backends,
    })
}

#[tauri::command]
pub async fn gateway_update_settings(
    updates: serde_json::Value,
) -> Result<SettingsResponse, String> {
    if !updates.is_object() {
        return Err("Invalid settings payload.".to_string());
    }
    let auth = load_local_auth()?;
    let client = build_client(15)?;
    let resp = client
        .post(format!("{}/v1/settings", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .json(&updates)
        .send()
        .await
        .map_err(|_| "Could not reach Zelyr gateway to save settings.".to_string())?;
    let status = resp.status();
    let val: serde_json::Value = resp
        .json()
        .await
        .map_err(|_| "Invalid settings response from gateway.".to_string())?;
    if !status.is_success() {
        let msg = val
            .get("error")
            .and_then(|v| v.as_str())
            .unwrap_or("Failed to save settings.");
        return Err(msg.to_string());
    }
    let backends = val
        .get("wayland_backends")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str().map(String::from))
                .collect()
        })
        .unwrap_or_default();
    Ok(SettingsResponse {
        ok: val.get("ok").and_then(|v| v.as_bool()).unwrap_or(true),
        settings: val
            .get("settings")
            .cloned()
            .unwrap_or_else(|| serde_json::json!({})),
        wayland_backends: backends,
    })
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OllamaStatusResponse {
    pub ok: bool,
    pub installed: bool,
    pub running: bool,
    pub binary_path: Option<String>,
    pub base_url: Option<String>,
    pub download_url: Option<String>,
    pub install_hint: Option<String>,
    pub message: Option<String>,
}

fn parse_ollama_status(val: &serde_json::Value, fallback_ok: bool) -> OllamaStatusResponse {
    OllamaStatusResponse {
        ok: val.get("ok").and_then(|v| v.as_bool()).unwrap_or(fallback_ok),
        installed: val
            .get("installed")
            .and_then(|v| v.as_bool())
            .unwrap_or(false),
        running: val.get("running").and_then(|v| v.as_bool()).unwrap_or(false),
        binary_path: val
            .get("binary_path")
            .and_then(|v| v.as_str())
            .map(String::from),
        base_url: val
            .get("base_url")
            .and_then(|v| v.as_str())
            .map(String::from),
        download_url: val
            .get("download_url")
            .and_then(|v| v.as_str())
            .map(String::from),
        install_hint: val
            .get("install_hint")
            .and_then(|v| v.as_str())
            .map(String::from),
        message: val
            .get("message")
            .and_then(|v| v.as_str())
            .map(String::from),
    }
}

#[tauri::command]
pub async fn gateway_ollama_status() -> Result<OllamaStatusResponse, String> {
    let auth = load_local_auth()?;
    let client = build_client(10)?;
    let resp = client
        .get(format!("{}/v1/ollama/status", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .send()
        .await
        .map_err(|_| "Could not reach Zelyr gateway for Ollama status.".to_string())?;
    let val: serde_json::Value = resp
        .json()
        .await
        .map_err(|_| "Invalid Ollama status response.".to_string())?;
    Ok(parse_ollama_status(&val, true))
}

#[tauri::command]
pub async fn gateway_ollama_start() -> Result<OllamaStatusResponse, String> {
    let auth = load_local_auth()?;
    let client = build_client(20)?;
    let resp = client
        .post(format!("{}/v1/ollama/start", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .send()
        .await
        .map_err(|_| "Could not reach Zelyr gateway to start Ollama.".to_string())?;
    let ok = resp.status().is_success();
    let val: serde_json::Value = resp
        .json()
        .await
        .map_err(|_| "Invalid Ollama start response.".to_string())?;
    Ok(parse_ollama_status(&val, ok))
}

#[tauri::command]
pub async fn gateway_ollama_install() -> Result<OllamaStatusResponse, String> {
    let auth = load_local_auth()?;
    let client = build_client(310)?;
    let resp = client
        .post(format!("{}/v1/ollama/install", auth.base_url))
        .bearer_auth(&auth.bearer_token)
        .send()
        .await
        .map_err(|_| "Could not reach Zelyr gateway to install Ollama.".to_string())?;
    let ok = resp.status().is_success();
    let val: serde_json::Value = resp
        .json()
        .await
        .map_err(|_| "Invalid Ollama install response.".to_string())?;
    Ok(parse_ollama_status(&val, ok))
}

fn zelyr_bin_candidates(home: &PathBuf) -> Vec<PathBuf> {
    let mut candidates = Vec::new();
    #[cfg(windows)]
    {
        candidates.push(PathBuf::from("zelyr.exe"));
        candidates.push(PathBuf::from("zelyr"));
        candidates.push(home.join(".local").join("bin").join("zelyr.exe"));
        candidates.push(home.join(".local").join("bin").join("zelyr"));
    }
    #[cfg(not(windows))]
    {
        candidates.push(PathBuf::from("zelyr"));
        candidates.push(home.join(".local").join("bin").join("zelyr"));
    }
    candidates
}

#[tauri::command]
pub async fn gateway_start() -> Result<ActionResult, String> {
    let home = resolve_home_dir(
        env::var("HOME").ok().as_deref(),
        env::var("USERPROFILE").ok().as_deref(),
        env::var("APPDATA").ok().as_deref(),
    );

    let mut last_not_found = false;
    for bin in zelyr_bin_candidates(&home) {
        match Command::new(&bin)
            .args(["gateway", "start", "--no-token"])
            .output()
        {
            Ok(output) if output.status.success() => {
                return Ok(ActionResult {
                    ok: true,
                    message: "Gateway start requested.".to_string(),
                });
            }
            Ok(_) => {
                return Err("Failed to start Zelyr gateway.".to_string());
            }
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                last_not_found = true;
                continue;
            }
            Err(_) => {
                continue;
            }
        }
    }

    // Fallback: try `uv tool run` / `uv run` if uv is installed.
    if let Ok(output) = Command::new("uv")
        .args(["run", "zelyr", "gateway", "start", "--no-token"])
        .output()
    {
        if output.status.success() {
            return Ok(ActionResult {
                ok: true,
                message: "Gateway start requested via uv.".to_string(),
            });
        }
    }

    if last_not_found {
        return Err(
            "Zelyr backend ('zelyr') is not installed yet. Install uv (https://docs.astral.sh/uv/) and run: uv tool install zelyr-core"
                .to_string(),
        );
    }

    Err(
        "Could not start Zelyr gateway. Ensure 'zelyr' is installed (e.g. via `uv tool install zelyr-core`) and on PATH."
            .to_string(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_live_gateway_sessions_with_id_alias() {
        let payload = serde_json::json!({
            "ok": true,
            "sessions": [
                {
                    "id": "session_b892f417a442",
                    "title": "yo",
                    "model": "",
                    "message_count": 2,
                    "updated_at": 1798483550.7681534,
                    "created_at": 1798483540.4933164
                }
            ]
        });
        let parsed = parse_sessions_payload(payload).expect("should parse");
        assert!(parsed.ok);
        assert_eq!(parsed.sessions.len(), 1);
        assert_eq!(parsed.sessions[0].session_id, "session_b892f417a442");
        assert_eq!(parsed.sessions[0].title, "yo");
        assert_eq!(parsed.sessions[0].message_count, Some(2));
    }

    #[test]
    fn parses_bare_sessions_array() {
        let payload = serde_json::json!([
            {
                "id": "session_abc",
                "title": "Test"
            }
        ]);
        let parsed = parse_sessions_payload(payload).expect("should parse bare array");
        assert_eq!(parsed.sessions.len(), 1);
        assert_eq!(parsed.sessions[0].session_id, "session_abc");
    }

    #[test]
    fn parses_session_detail_with_id_alias() {
        let payload = serde_json::json!({
            "ok": true,
            "session": {
                "id": "session_b892f417a442",
                "title": "yo",
                "model": "",
                "message_count": 2,
                "updated_at": 1798483550.7681534,
                "created_at": 1798483540.4933164
            },
            "messages": [
                { "role": "user", "content": "yo", "timestamp": 1798483541.0 }
            ]
        });
        let parsed: SessionDetailResponse =
            serde_json::from_value(payload).expect("should parse detail");
        assert_eq!(parsed.session.session_id, "session_b892f417a442");
        assert_eq!(parsed.messages.len(), 1);
        assert_eq!(parsed.messages[0].role, "user");
    }

    #[test]
    fn parses_incremental_sse_frames() {
        let mut buf = String::from(
            "event: thought\ndata: {\"delta\":\"think\"}\n\n\
             event: tool\ndata: {\"name\":\"journalctl\",\"status\":\"running\"}\n\n\
             event: token\ndata: {\"delta\":\"hi\"",
        );
        let frames = parse_sse_frames(&mut buf);
        assert_eq!(frames.len(), 2);
        assert_eq!(frames[0].event, "thought");
        assert_eq!(frames[0].data["delta"], "think");
        assert_eq!(frames[1].event, "tool");
        assert_eq!(frames[1].data["name"], "journalctl");
        // Incomplete third frame stays in buffer until completed.
        buf.push_str("}\n\n");
        let tail = parse_sse_frames(&mut buf);
        assert_eq!(tail.len(), 1);
        assert_eq!(tail[0].event, "token");
        assert_eq!(tail[0].data["delta"], "hi");
    }

    #[test]
    fn resolves_config_path_prefers_zelyr_with_axiom_fallback() {
        let stamp = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .expect("clock")
            .as_nanos();
        let base = env::temp_dir().join(format!("zelyr-cfg-test-{stamp}"));
        let zelyr_dir = base.join(".config").join("zelyr");
        let axiom_dir = base.join(".config").join("axiom");
        fs::create_dir_all(&zelyr_dir).unwrap();
        fs::create_dir_all(&axiom_dir).unwrap();
        let home = base.to_string_lossy();

        // Override always wins.
        assert_eq!(
            resolve_config_path(Some("/custom/dir"), &home),
            PathBuf::from("/custom/dir/gateway.json")
        );
        // Neither exists -> defaults to .config/zelyr/gateway.json.
        assert_eq!(
            resolve_config_path(None, &home),
            zelyr_dir.join("gateway.json")
        );
        // Only legacy axiom exists -> falls back to axiom.
        let legacy = axiom_dir.join("gateway.json");
        fs::write(&legacy, "{}").unwrap();
        assert_eq!(resolve_config_path(None, &home), legacy);
        // Primary zelyr exists -> prefers zelyr over axiom.
        let primary = zelyr_dir.join("gateway.json");
        fs::write(&primary, "{}").unwrap();
        assert_eq!(resolve_config_path(None, &home), primary);

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn resolve_home_dir_falls_back_for_windows_env() {
        assert_eq!(
            resolve_home_dir(Some("/home/alice"), Some("C:\\Users\\alice"), None),
            PathBuf::from("/home/alice")
        );
        assert_eq!(
            resolve_home_dir(None, Some("C:\\Users\\alice"), Some("C:\\Users\\alice\\AppData\\Roaming")),
            PathBuf::from("C:\\Users\\alice")
        );
        assert_eq!(
            resolve_home_dir(Some("  "), None, Some("C:\\Users\\alice\\AppData\\Roaming")),
            PathBuf::from("C:\\Users\\alice\\AppData\\Roaming")
        );
        assert_eq!(resolve_home_dir(None, None, None), PathBuf::from("."));
    }

    #[test]
    fn zelyr_bin_candidates_includes_local_bin() {
        let home = PathBuf::from("/tmp/example-home");
        let candidates = zelyr_bin_candidates(&home);
        assert!(candidates.iter().any(|p| p == &PathBuf::from("zelyr")));
        assert!(candidates.iter().any(|p| p.ends_with(".local/bin/zelyr") || p.ends_with(".local\\bin\\zelyr.exe")));
    }
}
