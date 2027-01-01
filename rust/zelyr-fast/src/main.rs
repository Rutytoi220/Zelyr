use serde::Serialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::env;
use std::ffi::CString;
use std::fs;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process;

const MEMORY_BUDGET_CHARS: usize = 2000;
const DEFAULT_NUM_CTX: u64 = 131072;
const VERSION: &str = env!("CARGO_PKG_VERSION");
const BUILTIN_SKILL_ORDER: &[&str] = &[
    "pc-system-health",
    "pc-file-organizer",
    "pc-window-workspace",
    "pc-browser-research",
    "pc-port-debug",
];

#[derive(Debug, Clone, Serialize)]
struct SkillEntry {
    name: String,
    description: String,
    source: String,
    path: String,
    #[serde(skip_serializing)]
    body: String,
    #[serde(skip_serializing)]
    has_cached_trajectory: bool,
}

#[derive(Debug, Clone, Serialize)]
struct RecallHit {
    source: String,
    title: String,
    location: String,
    snippet: String,
    score: i64,
}

fn resolve_config_dir() -> PathBuf {
    if let Ok(val) = env::var("ZELYR_CONFIG_DIR") {
        let trimmed = val.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    if let Some(home) = dirs::home_dir() {
        return home.join(".config").join("zelyr");
    }
    PathBuf::from(".config/zelyr")
}

fn read_json_file(path: &Path) -> Value {
    fs::read_to_string(path)
        .ok()
        .and_then(|raw| serde_json::from_str::<Value>(&raw).ok())
        .unwrap_or_else(|| json!({}))
}

fn find_builtin_skills_dir() -> Option<PathBuf> {
    if let Ok(exe) = env::current_exe() {
        let mut cur = exe.parent();
        for _ in 0..5 {
            if let Some(dir) = cur {
                let candidate = dir.join("zelyr").join("skills_builtin");
                if candidate.is_dir() {
                    return Some(candidate);
                }
                let venv_lib = dir.join("lib");
                if venv_lib.is_dir() {
                    if let Ok(entries) = fs::read_dir(&venv_lib) {
                        for ent in entries.flatten() {
                            let sp = ent.path().join("site-packages").join("zelyr").join("skills_builtin");
                            if sp.is_dir() {
                                return Some(sp);
                            }
                        }
                    }
                }
                cur = dir.parent();
            } else {
                break;
            }
        }
    }
    if let Ok(cwd) = env::current_dir() {
        let candidate = cwd.join("zelyr").join("skills_builtin");
        if candidate.is_dir() {
            return Some(candidate);
        }
    }
    None
}

fn detect_py_extension() -> bool {
    let mut lib_roots: Vec<PathBuf> = Vec::new();
    if let Ok(venv) = env::var("VIRTUAL_ENV") {
        let trimmed = venv.trim();
        if !trimmed.is_empty() {
            lib_roots.push(PathBuf::from(trimmed).join("lib"));
        }
    }
    if let Ok(exe) = env::current_exe() {
        let mut cur = exe.parent();
        for _ in 0..5 {
            if let Some(dir) = cur {
                let venv_lib = dir.join(".venv").join("lib");
                if venv_lib.is_dir() {
                    lib_roots.push(venv_lib);
                }
                let direct_lib = dir.join("lib");
                if direct_lib.is_dir() {
                    lib_roots.push(direct_lib);
                }
                cur = dir.parent();
            } else {
                break;
            }
        }
    }
    if let Ok(cwd) = env::current_dir() {
        let cwd_venv = cwd.join(".venv").join("lib");
        if cwd_venv.is_dir() {
            lib_roots.push(cwd_venv);
        }
    }
    for lib_dir in lib_roots {
        if let Ok(entries) = fs::read_dir(&lib_dir) {
            for ent in entries.flatten() {
                let sp = ent.path().join("site-packages");
                if let Ok(pkgs) = fs::read_dir(&sp) {
                    for pkg in pkgs.flatten() {
                        if let Some(fname) = pkg.file_name().to_str() {
                            if fname.starts_with("zelyr_native")
                                && (fname.ends_with(".so") || fname.ends_with(".pyd"))
                            {
                                return true;
                            }
                            if fname == "zelyr_native" && pkg.path().is_dir() {
                                if let Ok(inner) = fs::read_dir(pkg.path()) {
                                    for sub in inner.flatten() {
                                        if let Some(sf) = sub.file_name().to_str() {
                                            if sf.ends_with(".so") || sf.ends_with(".pyd") {
                                                return true;
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    false
}

fn tokenize(text: &str) -> HashSet<String> {
    let mut tokens = HashSet::new();
    let mut cur = String::new();
    for ch in text.chars() {
        if ch.is_ascii_alphanumeric() {
            cur.push(ch.to_ascii_lowercase());
        } else if !cur.is_empty() {
            if cur.len() >= 2 {
                tokens.insert(std::mem::take(&mut cur));
            } else {
                cur.clear();
            }
        }
    }
    if cur.len() >= 2 {
        tokens.insert(cur);
    }
    tokens
}

fn score_skill(query: &str, name: &str, description: &str, body: &str) -> i64 {
    let q = tokenize(query);
    if q.is_empty() {
        return 0;
    }
    let q_low = query.trim().to_ascii_lowercase();
    let n_low = name.trim().to_ascii_lowercase();
    let n = tokenize(name);
    let d = tokenize(description);
    let b = tokenize(body);
    let mut score = 0i64;
    if !n_low.is_empty() && !q_low.is_empty() && (n_low.contains(&q_low) || q_low.contains(&n_low)) {
        score += 20;
    }
    for tok in &q {
        if n.contains(tok) {
            score += 5;
        }
        if d.contains(tok) {
            score += 3;
        }
        if b.contains(tok) {
            score += 1;
        }
    }
    score
}

fn parse_frontmatter(raw: &str) -> (Option<String>, Option<String>, String) {
    let trimmed = raw.trim_start_matches('\u{feff}');
    if let Some(rest) = trimmed.strip_prefix("---\n") {
        if let Some(end_idx) = rest.find("\n---") {
            let fm = &rest[..end_idx];
            let body = rest[end_idx + 4..].trim_start_matches('\n').to_string();
            let mut name = None;
            let mut desc = None;
            for line in fm.lines() {
                let l = line.trim();
                if let Some(v) = l.strip_prefix("name:") {
                    name = Some(v.trim().trim_matches('"').trim_matches('\'').to_string());
                } else if let Some(v) = l.strip_prefix("description:") {
                    desc = Some(v.trim().trim_matches('"').trim_matches('\'').to_string());
                }
            }
            return (name, desc, body);
        }
    }
    (None, None, raw.to_string())
}

fn load_one_skill(skill_md: &Path, source: &str) -> Option<SkillEntry> {
    if !skill_md.is_file() {
        return None;
    }
    let raw = fs::read_to_string(skill_md).ok()?;
    let folder_name = skill_md
        .parent()
        .and_then(|p| p.file_name())
        .and_then(|n| n.to_str())
        .unwrap_or("unknown")
        .to_string();
    let (fm_name, fm_desc, body) = parse_frontmatter(&raw);
    let name = fm_name.filter(|s| !s.is_empty()).unwrap_or(folder_name);
    let description = fm_desc.unwrap_or_default();
    let has_cached_trajectory = raw.contains("## Cached Trajectory") && raw.contains("```json");
    Some(SkillEntry {
        name,
        description,
        source: source.to_string(),
        path: skill_md.to_string_lossy().to_string(),
        body,
        has_cached_trajectory,
    })
}

fn load_skills(config_dir: &Path) -> Vec<SkillEntry> {
    let mut order: Vec<String> = Vec::new();
    let mut map: HashMap<String, SkillEntry> = HashMap::new();

    if let Some(builtin_dir) = find_builtin_skills_dir() {
        for name in BUILTIN_SKILL_ORDER {
            let md = builtin_dir.join(name).join("SKILL.md");
            if let Some(sk) = load_one_skill(&md, "builtin") {
                if !map.contains_key(&sk.name) {
                    order.push(sk.name.clone());
                }
                map.insert(sk.name.clone(), sk);
            }
        }
        if let Ok(entries) = fs::read_dir(&builtin_dir) {
            let mut dirs: Vec<PathBuf> = entries.flatten().map(|e| e.path()).filter(|p| p.is_dir()).collect();
            dirs.sort();
            for p in dirs {
                let md = p.join("SKILL.md");
                if let Some(sk) = load_one_skill(&md, "builtin") {
                    if !map.contains_key(&sk.name) {
                        order.push(sk.name.clone());
                        map.insert(sk.name.clone(), sk);
                    }
                }
            }
        }
    }

    let user_dir = config_dir.join("skills");
    if let Ok(entries) = fs::read_dir(&user_dir) {
        let mut dirs: Vec<PathBuf> = entries.flatten().map(|e| e.path()).filter(|p| p.is_dir()).collect();
        dirs.sort();
        for path in dirs {
            let md = path.join("SKILL.md");
            if let Some(sk) = load_one_skill(&md, "user") {
                if !map.contains_key(&sk.name) {
                    order.push(sk.name.clone());
                }
                map.insert(sk.name.clone(), sk);
            }
        }
    }

    order.into_iter().filter_map(|k| map.remove(&k)).collect()
}

fn load_memory_stats(config_dir: &Path) -> (PathBuf, String, usize, usize, usize, f64, bool) {
    let mem_path = config_dir.join("MEMORY.md");
    let content = fs::read_to_string(&mem_path).unwrap_or_default();
    let used_chars = content.chars().count();
    let remaining_chars = MEMORY_BUDGET_CHARS.saturating_sub(used_chars);
    let pct_used = memory_pct_used(used_chars, MEMORY_BUDGET_CHARS);
    let near_limit = pct_used >= 85.0;
    (
        mem_path,
        content,
        used_chars,
        MEMORY_BUDGET_CHARS,
        remaining_chars,
        pct_used,
        near_limit,
    )
}

fn load_routines(config_dir: &Path) -> Vec<Value> {
    let path = config_dir.join("routines.json");
    let val = read_json_file(&path);
    if let Some(arr) = val.as_array() {
        return arr.clone();
    }
    if let Some(arr) = val.get("routines").and_then(|v| v.as_array()) {
        return arr.clone();
    }
    Vec::new()
}

fn current_epoch_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = y - if m <= 2 { 1 } else { 0 };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let doy = (153 * (m + if m > 2 { -3 } else { 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}

fn parse_iso8601_utc_secs(raw: &str) -> Option<f64> {
    let s = raw.trim();
    if s.len() < 10 {
        return None;
    }
    let bytes = s.as_bytes();
    if bytes.get(4) != Some(&b'-') || bytes.get(7) != Some(&b'-') {
        return None;
    }
    let year: i64 = s[0..4].parse().ok()?;
    let month: i64 = s[5..7].parse().ok()?;
    let day: i64 = s[8..10].parse().ok()?;
    if !(1..=12).contains(&month) || !(1..=31).contains(&day) {
        return None;
    }
    let mut hour = 0i64;
    let mut min = 0i64;
    let mut sec = 0i64;
    let mut offset_secs = 0i64;
    if s.len() > 10 && (bytes[10] == b'T' || bytes[10] == b't' || bytes[10] == b' ') {
        let time_and_tz = &s[11..];
        let (time_part, tz_part) = if let Some(stripped) = time_and_tz.strip_suffix('Z').or_else(|| time_and_tz.strip_suffix('z')) {
            (stripped, "Z")
        } else if let Some(pos) = time_and_tz.rfind(['+', '-']) {
            if pos >= 5 {
                (&time_and_tz[..pos], &time_and_tz[pos..])
            } else {
                (time_and_tz, "")
            }
        } else {
            (time_and_tz, "")
        };
        let core_time = time_part.split('.').next().unwrap_or(time_part);
        let parts: Vec<&str> = core_time.split(':').collect();
        if parts.len() >= 2 {
            hour = parts[0].parse().ok()?;
            min = parts[1].parse().ok()?;
            if parts.len() >= 3 {
                sec = parts[2].parse().ok()?;
            }
        }
        if tz_part.starts_with('+') || tz_part.starts_with('-') {
            let sign = if tz_part.starts_with('-') { -1 } else { 1 };
            let tz_digits = tz_part[1..].replace(':', "");
            if tz_digits.len() >= 4 {
                let th: i64 = tz_digits[0..2].parse().ok()?;
                let tm: i64 = tz_digits[2..4].parse().ok()?;
                offset_secs = sign * (th * 3600 + tm * 60);
            }
        }
    }
    let days = days_from_civil(year, month, day);
    let total = days * 86400 + hour * 3600 + min * 60 + sec - offset_secs;
    Some(total as f64)
}

fn is_routine_due(routine: &Value, now_epoch: f64) -> bool {
    let enabled = routine.get("enabled").and_then(|v| v.as_bool()).unwrap_or(true);
    if !enabled {
        return false;
    }
    match routine.get("next_run_at") {
        None | Some(Value::Null) => true,
        Some(Value::Number(n)) => n.as_f64().map(|t| t <= now_epoch).unwrap_or(true),
        Some(Value::String(s)) => {
            let trimmed = s.trim();
            if trimmed.is_empty() {
                true
            } else if let Ok(epoch) = trimmed.parse::<f64>() {
                epoch <= now_epoch
            } else if let Some(epoch) = parse_iso8601_utc_secs(trimmed) {
                epoch <= now_epoch
            } else {
                true
            }
        }
        _ => true,
    }
}

fn count_due_routines(config_dir: &Path, now_epoch: f64) -> usize {
    load_routines(config_dir)
        .iter()
        .filter(|r| is_routine_due(r, now_epoch))
        .count()
}

fn load_routine_history(config_dir: &Path) -> Vec<Value> {
    let path = config_dir.join("routine_history.jsonl");
    let raw = match fs::read_to_string(&path) {
        Ok(s) => s,
        Err(_) => return Vec::new(),
    };
    raw.lines()
        .filter(|l| !l.trim().is_empty())
        .filter_map(|l| serde_json::from_str::<Value>(l).ok())
        .collect()
}

fn filter_routine_history(config_dir: &Path, filter: Option<&str>, limit: usize) -> Vec<Value> {
    let mut entries: Vec<Value> = load_routine_history(config_dir)
        .into_iter()
        .rev()
        .filter(|e| match filter {
            None => true,
            Some(f) => {
                e.get("skill_name").and_then(|v| v.as_str()) == Some(f)
                    || e.get("routine_id").and_then(|v| v.as_str()) == Some(f)
            }
        })
        .take(limit.max(1))
        .collect();
    entries.reverse();
    entries
}

fn load_mcp_servers(config: &Value) -> Vec<(String, Value)> {
    let mut servers = Vec::new();
    for key in ["mcp_servers", "mcpServers"] {
        if let Some(obj) = config.get(key).and_then(|v| v.as_object()) {
            for (name, cfg) in obj {
                servers.push((name.clone(), cfg.clone()));
            }
            break;
        }
    }
    servers.sort_by(|a, b| a.0.cmp(&b.0));
    servers
}

fn kv_prefix_hash(prefix: &str) -> String {
    if prefix.is_empty() {
        return String::new();
    }
    let mut hasher = Sha256::new();
    hasher.update(prefix.as_bytes());
    let digest = format!("{:x}", hasher.finalize());
    digest.chars().take(12).collect()
}

fn format_ts_value(v: Option<&Value>) -> String {
    match v {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Number(n)) => n.to_string(),
        _ => String::new(),
    }
}

fn build_doctor_payload(config_dir: &Path) -> Value {
    let config = read_json_file(&config_dir.join("config.json"));
    let active_preset = config
        .get("active_preset")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let model = config
        .get("model")
        .and_then(|v| v.as_str())
        .unwrap_or("qwen3.5:4b");
    let num_ctx = config
        .get("num_ctx")
        .and_then(|v| v.as_u64())
        .unwrap_or(DEFAULT_NUM_CTX);

    let (_, _, used_chars, budget_chars, _, pct_used, _) = load_memory_stats(config_dir);
    let skills = load_skills(config_dir);
    let skill_names: Vec<String> = skills.iter().map(|s| s.name.clone()).collect();
    let routines = load_routines(config_dir);
    let enabled_routines = routines
        .iter()
        .filter(|r| r.get("enabled").and_then(|v| v.as_bool()).unwrap_or(false))
        .count();
    let history = load_routine_history(config_dir);
    let recent_failures = history
        .iter()
        .rev()
        .take(25)
        .filter(|h| {
            matches!(
                h.get("status").and_then(|s| s.as_str()),
                Some("blocked") | Some("error") | Some("failed")
            )
        })
        .count();
    let mcp = load_mcp_servers(&config);
    let mcp_names: Vec<String> = mcp.iter().map(|(n, _)| n.clone()).collect();
    let rust_accel = json!({
        "py_extension": detect_py_extension(),
        "fast_cli": true,
        "fast_cli_stale": detect_fast_cli_stale(env::current_exe().ok().as_deref()),
    });

    let subsystems = json!({
        "memory": {
            "used_chars": used_chars,
            "budget_chars": budget_chars,
            "pct_used": pct_used,
        },
        "skills": {
            "count": skill_names.len(),
            "names": skill_names,
        },
        "routines": {
            "total": routines.len(),
            "enabled": enabled_routines,
            "recent_failures": recent_failures,
        },
        "mcp_servers": {
            "configured": mcp_names.len(),
            "names": mcp_names,
        },
        "pty_sessions": {
            "active": 0,
        },
        "rust_accel": rust_accel,
    });

    let est_tokens = if used_chars == 0 { 0 } else { (used_chars / 4).max(1) };
    let preset_label = if active_preset.is_empty() { "custom" } else { active_preset };
    let ctx_detail = format!(
        "preset={} model={} ctx={} used~{} (0%) KV=cold MEMORY.md={}/{} skills={} mcp={}",
        preset_label,
        model,
        num_ctx,
        est_tokens,
        used_chars,
        budget_chars,
        subsystems["skills"]["count"],
        subsystems["mcp_servers"]["configured"],
    );

    json!({
        "ready": true,
        "config_dir": config_dir.to_string_lossy(),
        "checks": [
            {
                "check": "context_kv_cache",
                "success": true,
                "detail": ctx_detail,
            }
        ],
        "fixes_applied": [],
        "subsystems": subsystems,
        "memory": subsystems["memory"],
        "skills": subsystems["skills"],
        "routines": subsystems["routines"],
        "mcp_servers": subsystems["mcp_servers"],
        "pty_sessions": subsystems["pty_sessions"],
        "rust_accel": subsystems["rust_accel"],
    })
}

fn build_context_payload(config_dir: &Path) -> Value {
    let config = read_json_file(&config_dir.join("config.json"));
    let active_preset = config
        .get("active_preset")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let provider = config
        .get("provider")
        .and_then(|v| v.as_str())
        .unwrap_or("ollama")
        .to_string();
    let model = config
        .get("model")
        .and_then(|v| v.as_str())
        .unwrap_or("qwen3.5:4b")
        .to_string();
    let ollama_base_url = config
        .get("ollama_base_url")
        .and_then(|v| v.as_str())
        .unwrap_or("http://127.0.0.1:11434")
        .to_string();
    let num_ctx = config
        .get("num_ctx")
        .and_then(|v| v.as_u64())
        .unwrap_or(DEFAULT_NUM_CTX);

    let (_, _, used_chars, budget_chars, remaining_chars, pct_used, near_limit) =
        load_memory_stats(config_dir);
    let estimated_tokens = if used_chars == 0 {
        0
    } else {
        (used_chars / 4).max(1)
    };
    let skills = load_skills(config_dir);
    let skill_names: Vec<String> = skills.iter().map(|s| s.name.clone()).collect();
    let mcp = load_mcp_servers(&config);
    let mcp_names: Vec<String> = mcp.iter().map(|(n, _)| n.clone()).collect();
    let prefix_seed = format!(
        "{active_preset}:{provider}:{model}:{used_chars}:{}",
        skills.len()
    );
    let remaining_tokens = num_ctx.saturating_sub(estimated_tokens as u64);
    let pct_ctx_used = if num_ctx > 0 {
        ((estimated_tokens as f64 / num_ctx as f64) * 1000.0).round() / 10.0
    } else {
        0.0
    };

    json!({
        "active_preset": active_preset,
        "provider": provider,
        "model": model,
        "ollama_base_url": ollama_base_url,
        "num_ctx": num_ctx,
        "memory": {
            "used_chars": used_chars,
            "max_chars": budget_chars,
            "budget_chars": budget_chars,
            "remaining_chars": remaining_chars,
            "pct_used": pct_used,
            "near_limit": near_limit,
            "estimated_tokens": estimated_tokens,
        },
        "skills": {
            "count": skill_names.len(),
            "names": skill_names,
        },
        "mcp_servers": {
            "count": mcp_names.len(),
            "names": mcp_names,
        },
        "conversation": {
            "message_count": 0,
            "estimated_tokens": 0,
        },
        "context": {
            "system_prompt_chars": used_chars,
            "system_prompt_tokens": estimated_tokens,
            "total_estimated_tokens": estimated_tokens,
            "remaining_tokens": remaining_tokens,
            "pct_context_used": pct_ctx_used,
        },
        "kv_cache": {
            "prefix_hash": kv_prefix_hash(&prefix_seed),
            "cache_warm": false,
        }
    })
}

fn build_memory_payload(config_dir: &Path) -> Value {
    let (mem_path, content, used_chars, budget_chars, remaining_chars, pct_used, near_limit) =
        load_memory_stats(config_dir);
    json!({
        "used_chars": used_chars,
        "max_chars": budget_chars,
        "remaining_chars": remaining_chars,
        "pct_used": pct_used,
        "near_limit": near_limit,
        "path": mem_path.to_string_lossy(),
        "budget_chars": budget_chars,
        "content": content,
    })
}

fn build_mcp_payload(config_dir: &Path) -> Value {
    let config = read_json_file(&config_dir.join("config.json"));
    let servers = load_mcp_servers(&config);
    let items: Vec<Value> = servers
        .iter()
        .map(|(name, cfg)| {
            let command = cfg.get("command").and_then(|v| v.as_str()).unwrap_or("");
            let args = cfg
                .get("args")
                .and_then(|v| v.as_array())
                .cloned()
                .unwrap_or_default();
            let enabled = cfg.get("enabled").and_then(|v| v.as_bool()).unwrap_or(true);
            json!({
                "name": name,
                "command": command,
                "args": args,
                "enabled": enabled,
                "config": cfg,
            })
        })
        .collect();
    json!({
        "count": items.len(),
        "servers": items,
        "presets": ["git", "fetch", "filesystem"],
    })
}

fn build_skill_show_payload(config_dir: &Path, target: &str) -> Option<Value> {
    let found = load_skills(config_dir)
        .into_iter()
        .find(|s| s.name == target)?;
    let content = fs::read_to_string(&found.path).unwrap_or_default();
    Some(json!({
        "name": found.name,
        "description": found.description,
        "source": found.source,
        "path": found.path,
        "content": content,
    }))
}

fn build_skill_match_payload(config_dir: &Path, query: &str, limit: usize) -> Value {
    let mut scored: Vec<(i64, SkillEntry)> = load_skills(config_dir)
        .into_iter()
        .map(|s| (score_skill(query, &s.name, &s.description, &s.body), s))
        .filter(|(sc, _)| *sc > 0)
        .collect();
    scored.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.name.cmp(&b.1.name)));
    scored.truncate(limit.max(1));
    let items: Vec<Value> = scored
        .iter()
        .map(|(sc, s)| {
            json!({
                "name": s.name,
                "description": s.description,
                "source": s.source,
                "path": s.path,
                "score": sc,
                "has_cached_trajectory": s.has_cached_trajectory,
            })
        })
        .collect();
    json!({
        "ok": true,
        "query": query,
        "count": items.len(),
        "matches": items,
    })
}

fn search_recall(config_dir: &Path, query: &str, limit: usize) -> Vec<RecallHit> {
    let q_tokens = tokenize(query);
    if q_tokens.is_empty() {
        return Vec::new();
    }
    let mut hits = Vec::new();

    let (mem_path, mem_content, _, _, _, _, _) = load_memory_stats(config_dir);
    for line in mem_content.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let line_tokens = tokenize(trimmed);
        let overlap = q_tokens.intersection(&line_tokens).count() as i64;
        if overlap > 0 {
            hits.push(RecallHit {
                source: "memory".to_string(),
                title: "MEMORY.md".to_string(),
                location: mem_path.to_string_lossy().to_string(),
                snippet: trimmed.chars().take(160).collect(),
                score: overlap * 4,
            });
        }
    }

    for skill in load_skills(config_dir) {
        let sc = score_skill(query, &skill.name, &skill.description, &skill.body);
        if sc > 0 {
            let snippet = if !skill.description.is_empty() {
                skill.description.clone()
            } else {
                skill
                    .body
                    .lines()
                    .next()
                    .unwrap_or("")
                    .chars()
                    .take(160)
                    .collect()
            };
            hits.push(RecallHit {
                source: "skill".to_string(),
                title: skill.name,
                location: skill.path,
                snippet,
                score: sc,
            });
        }
    }

    hits.sort_by(|a, b| b.score.cmp(&a.score).then_with(|| a.title.cmp(&b.title)));
    hits.truncate(limit.max(1));
    hits
}

fn has_flag(args: &[String], flag: &str) -> bool {
    args.iter().any(|a| a == flag)
}

fn parse_limit(args: &[String], default_limit: usize) -> usize {
    for i in 0..args.len() {
        if args[i] == "--limit" {
            if let Some(val) = args.get(i + 1).and_then(|s| s.parse::<usize>().ok()) {
                return val.max(1);
            }
        } else if let Some(rest) = args[i].strip_prefix("--limit=") {
            if let Ok(val) = rest.parse::<usize>() {
                return val.max(1);
            }
        }
    }
    default_limit
}

fn positional_args(args: &[String]) -> Vec<String> {
    let mut out = Vec::new();
    let mut skip_next = false;
    for a in args {
        if skip_next {
            skip_next = false;
            continue;
        }
        if a == "--limit" {
            skip_next = true;
            continue;
        }
        if a.starts_with("--") {
            continue;
        }
        out.push(a.clone());
    }
    out
}

fn build_status_payloads(config_dir: &Path) -> (Value, Value) {
    let doc = build_doctor_payload(config_dir);
    let ctx = build_context_payload(config_dir);
    let active_preset = ctx["active_preset"].as_str().unwrap_or("");
    let preset_label = if active_preset.is_empty() {
        "custom"
    } else {
        active_preset
    };
    let model = ctx["model"].as_str().unwrap_or("unknown");
    let used_chars = doc["memory"]["used_chars"].as_u64().unwrap_or(0);
    let budget_chars = doc["memory"]["budget_chars"].as_u64().unwrap_or(MEMORY_BUDGET_CHARS as u64);
    let pct_used = doc["memory"]["pct_used"].as_f64().unwrap_or(0.0);
    let skills_count = doc["skills"]["count"].as_u64().unwrap_or(0);
    let enabled = doc["routines"]["enabled"].as_u64().unwrap_or(0);
    let total = doc["routines"]["total"].as_u64().unwrap_or(0);
    let recent_failures = doc["routines"]["recent_failures"].as_u64().unwrap_or(0);
    let mcp_count = doc["mcp_servers"]["configured"].as_u64().unwrap_or(0);
    let py_ext = doc["rust_accel"]["py_extension"].as_bool().unwrap_or(false);
    let fast_cli = doc["rust_accel"]["fast_cli"].as_bool().unwrap_or(true);

    let waybar_class = if recent_failures > 0 { "alert" } else { "ok" };
    let text = format!("Zelyr · {preset_label} · R:{enabled}/{total}");
    let tooltip = format!(
        "Preset: {preset_label} ({model})\nMemory: {used_chars}/{budget_chars} ({pct_used}%)\nSkills: {skills_count} | MCP: {mcp_count}\nRoutines: {enabled}/{total} (alerts={recent_failures})\nRust: py={py_ext} cli={fast_cli}"
    );
    let waybar = json!({
        "text": text,
        "tooltip": tooltip,
        "class": waybar_class,
    });
    let structured = json!({
        "active_preset": preset_label,
        "provider": ctx["provider"],
        "model": model,
        "memory": doc["memory"],
        "skills": doc["skills"],
        "routines": doc["routines"],
        "mcp_servers": doc["mcp_servers"],
        "rust_accel": doc["rust_accel"],
    });
    (waybar, structured)
}

fn build_preset_map(config: &Value) -> Vec<(String, Value)> {
    let mut map: HashMap<String, Value> = HashMap::new();
    map.insert(
        "fast-local".to_string(),
        json!({
            "provider": "ollama",
            "model": "qwen3.5:4b",
            "num_ctx": 32768,
            "ollama_base_url": "http://127.0.0.1:11434",
        }),
    );
    map.insert(
        "deep-local".to_string(),
        json!({
            "provider": "ollama",
            "model": "qwen3.5:9b",
            "num_ctx": 32768,
            "ollama_base_url": "http://127.0.0.1:11434",
        }),
    );
    if let Some(custom) = config.get("model_presets").and_then(|v| v.as_object()) {
        for (name, raw) in custom {
            if let Some(obj) = raw.as_object() {
                let model = obj
                    .get("model")
                    .or_else(|| obj.get("ollama_model"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .trim();
                if !model.is_empty() {
                    let provider = obj
                        .get("provider")
                        .and_then(|v| v.as_str())
                        .unwrap_or("ollama");
                    let num_ctx = obj
                        .get("ollama_num_ctx")
                        .or_else(|| obj.get("num_ctx"))
                        .and_then(|v| v.as_u64())
                        .unwrap_or(32768);
                    let base_url = obj
                        .get("ollama_base_url")
                        .or_else(|| obj.get("base_url"))
                        .and_then(|v| v.as_str())
                        .unwrap_or("http://127.0.0.1:11434");
                    map.insert(
                        name.clone(),
                        json!({
                            "provider": provider,
                            "model": model,
                            "num_ctx": num_ctx,
                            "ollama_base_url": base_url,
                        }),
                    );
                }
            }
        }
    }
    let mut items: Vec<(String, Value)> = map.into_iter().collect();
    items.sort_by(|a, b| a.0.cmp(&b.0));
    items
}

fn build_preset_list_payload(config_dir: &Path) -> Value {
    let config = read_json_file(&config_dir.join("config.json"));
    let active = config
        .get("active_preset")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let presets: Vec<Value> = build_preset_map(&config)
        .into_iter()
        .map(|(pname, entry)| {
            json!({
                "name": pname,
                "active": pname == active,
                "provider": entry["provider"],
                "model": entry["model"],
                "num_ctx": entry["num_ctx"],
                "ollama_base_url": entry["ollama_base_url"],
            })
        })
        .collect();
    json!({
        "active_preset": active,
        "count": presets.len(),
        "presets": presets,
    })
}

fn build_preset_show_payload(config_dir: &Path) -> Value {
    let config = read_json_file(&config_dir.join("config.json"));
    let active = config
        .get("active_preset")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let presets = build_preset_map(&config);
    let active_entry = presets.iter().find(|(n, _)| n == active).map(|(_, v)| v);
    let provider = config
        .get("provider")
        .and_then(|v| v.as_str())
        .or_else(|| active_entry.and_then(|e| e["provider"].as_str()))
        .unwrap_or("ollama");
    let model = config
        .get("ollama_model")
        .or_else(|| config.get("model"))
        .and_then(|v| v.as_str())
        .or_else(|| active_entry.and_then(|e| e["model"].as_str()))
        .unwrap_or("qwen3:8b");
    let num_ctx = config
        .get("ollama_num_ctx")
        .or_else(|| config.get("num_ctx"))
        .and_then(|v| v.as_u64())
        .or_else(|| active_entry.and_then(|e| e["num_ctx"].as_u64()))
        .unwrap_or(32768);
    let base_url = config
        .get("ollama_base_url")
        .and_then(|v| v.as_str())
        .or_else(|| active_entry.and_then(|e| e["ollama_base_url"].as_str()))
        .unwrap_or("http://127.0.0.1:11434");

    json!({
        "active_preset": active,
        "provider": provider,
        "model": model,
        "num_ctx": num_ctx,
        "ollama_base_url": base_url,
    })
}

fn apply_preset_use(config_dir: &Path, target_name: &str) -> Result<Value, String> {
    let clean_name = target_name.trim().to_ascii_lowercase();
    if clean_name.is_empty() {
        return Err("Preset name cannot be empty.".to_string());
    }
    let cfg_path = config_dir.join("config.json");
    let existing = read_json_file(&cfg_path);
    let presets = build_preset_map(&existing);
    let Some((_, entry)) = presets.into_iter().find(|(n, _)| n == &clean_name) else {
        return Err(format!("Unknown preset '{target_name}'."));
    };

    if !config_dir.exists() {
        fs::create_dir_all(config_dir)
            .map_err(|e| format!("Failed creating {}: {e}", config_dir.display()))?;
        let _ = fs::set_permissions(config_dir, fs::Permissions::from_mode(0o700));
    }

    let mut root_map = existing.as_object().cloned().unwrap_or_default();
    root_map.insert("active_preset".to_string(), Value::String(clean_name.clone()));
    root_map.insert("provider".to_string(), entry["provider"].clone());
    root_map.insert("ollama_model".to_string(), entry["model"].clone());
    root_map.insert("ollama_base_url".to_string(), entry["ollama_base_url"].clone());
    root_map.insert("ollama_num_ctx".to_string(), entry["num_ctx"].clone());

    let serialized = serde_json::to_string_pretty(&Value::Object(root_map))
        .map_err(|e| format!("Failed serializing config JSON: {e}"))?;
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let tmp_path = config_dir.join(format!(".config.json.{}.{}.tmp", process::id(), nanos));
    fs::write(&tmp_path, format!("{serialized}\n"))
        .map_err(|e| format!("Failed writing {}: {e}", tmp_path.display()))?;
    if let Err(e) = fs::set_permissions(&tmp_path, fs::Permissions::from_mode(0o600)) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("Failed setting 0o600 on temp config: {e}"));
    }
    if let Err(e) = fs::rename(&tmp_path, &cfg_path) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("Failed replacing {}: {e}", cfg_path.display()));
    }
    let _ = fs::set_permissions(&cfg_path, fs::Permissions::from_mode(0o600));

    Ok(json!({
        "ok": true,
        "active_preset": clean_name,
        "provider": entry["provider"],
        "model": entry["model"],
        "num_ctx": entry["num_ctx"],
        "ollama_base_url": entry["ollama_base_url"],
        "config_path": cfg_path.to_string_lossy(),
    }))
}

fn write_json_atomic_0600(config_dir: &Path, path: &Path, value: &Value) -> Result<(), String> {
    if !config_dir.exists() {
        fs::create_dir_all(config_dir)
            .map_err(|e| format!("Failed creating {}: {e}", config_dir.display()))?;
    }
    // Mirror Python's `_write_raw_config_json`, which tightens the parent dir on every write.
    let _ = fs::set_permissions(config_dir, fs::Permissions::from_mode(0o700));
    let serialized = serde_json::to_string_pretty(value)
        .map_err(|e| format!("Failed serializing JSON: {e}"))?;
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let fname = path.file_name().and_then(|s| s.to_str()).unwrap_or("data.json");
    let tmp_path = config_dir.join(format!(".{}.{}.{}.tmp", fname, process::id(), nanos));
    fs::write(&tmp_path, format!("{serialized}\n"))
        .map_err(|e| format!("Failed writing {}: {e}", tmp_path.display()))?;
    if let Err(e) = fs::set_permissions(&tmp_path, fs::Permissions::from_mode(0o600)) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("Failed setting 0o600 on temp file: {e}"));
    }
    if let Err(e) = fs::rename(&tmp_path, path) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("Failed replacing {}: {e}", path.display()));
    }
    let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o600));
    Ok(())
}

/// Atomically write raw text to ``path`` with ``0o700`` parent dir and ``0o600`` file modes.
fn write_text_atomic_0600(config_dir: &Path, path: &Path, content: &str) -> Result<(), String> {
    if !config_dir.exists() {
        fs::create_dir_all(config_dir)
            .map_err(|e| format!("Failed creating {}: {e}", config_dir.display()))?;
    }
    // Mirror Python's `_atomic_write_private_text`, which tightens the parent dir on every write.
    let _ = fs::set_permissions(config_dir, fs::Permissions::from_mode(0o700));
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let fname = path.file_name().and_then(|s| s.to_str()).unwrap_or("data");
    let tmp_path = config_dir.join(format!(".{}.{}.{}.tmp", fname, process::id(), nanos));
    fs::write(&tmp_path, content)
        .map_err(|e| format!("Failed writing {}: {e}", tmp_path.display()))?;
    if let Err(e) = fs::set_permissions(&tmp_path, fs::Permissions::from_mode(0o600)) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("Failed setting 0o600 on temp file: {e}"));
    }
    if let Err(e) = fs::rename(&tmp_path, path) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("Failed replacing {}: {e}", path.display()));
    }
    let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o600));
    Ok(())
}

/// Normalize and validate a skill name into a safe single-segment kebab-case slug.
///
/// Mirrors Python's ``_normalize_skill_slug_strict``: separators, NUL bytes, and
/// traversal segments are rejected before any filesystem access happens.
fn normalize_skill_slug(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(format!(
            "Invalid skill name '{raw}': path separators and traversal segments are not allowed."
        ));
    }
    if trimmed.contains('/') || trimmed.contains('\\') || trimmed.contains("..") || trimmed.contains('\0') {
        return Err(format!(
            "Invalid skill name '{raw}': path separators and traversal segments are not allowed."
        ));
    }
    let mut slug = String::with_capacity(trimmed.len());
    let mut last_dash = false;
    for ch in trimmed.chars().flat_map(char::to_lowercase) {
        let mapped = if ch.is_whitespace() || ch == '_' { '-' } else { ch };
        if mapped == '-' {
            if !last_dash && !slug.is_empty() {
                slug.push('-');
            }
            last_dash = true;
        } else {
            slug.push(mapped);
            last_dash = false;
        }
    }
    let slug = slug.trim_end_matches('-').to_string();
    let valid = !slug.is_empty()
        && slug
            .chars()
            .next()
            .map(|c| c.is_ascii_lowercase() || c.is_ascii_digit())
            .unwrap_or(false)
        && slug
            .chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_');
    if !valid {
        return Err(format!(
            "Invalid skill name '{raw}': use lowercase letters, digits, or hyphens."
        ));
    }
    Ok(slug)
}

/// Remove a user ``<config_dir>/skills/<slug>`` directory without touching built-in skills.
fn remove_user_skill(config_dir: &Path, raw_name: &str) -> Result<Value, String> {
    let raw = raw_name.trim();
    let slug = normalize_skill_slug(raw)?;
    let skills_root = config_dir.join("skills");
    if !skills_root.is_dir() {
        return Err(format!("User skill '{raw}' not found."));
    }
    let root_resolved = fs::canonicalize(&skills_root).unwrap_or_else(|_| skills_root.clone());

    let mut candidates: Vec<String> = vec![raw.to_lowercase()];
    if slug != candidates[0] {
        candidates.push(slug);
    }

    for cand in candidates {
        let candidate = skills_root.join(&cand);
        let meta = match fs::symlink_metadata(&candidate) {
            Ok(m) => m,
            Err(_) => continue,
        };
        if meta.file_type().is_symlink() || !meta.is_dir() {
            continue;
        }
        let resolved = match fs::canonicalize(&candidate) {
            Ok(p) => p,
            Err(_) => continue,
        };
        if resolved.parent() != Some(root_resolved.as_path()) {
            continue;
        }
        let skill_file = resolved.join("SKILL.md");
        let skill_meta = match fs::symlink_metadata(&skill_file) {
            Ok(m) => m,
            Err(_) => continue,
        };
        if skill_meta.file_type().is_symlink() || !skill_meta.is_file() {
            continue;
        }
        fs::remove_dir_all(&resolved)
            .map_err(|e| format!("Failed removing user skill '{raw}': {e}"))?;
        return Ok(json!({ "ok": true, "removed": raw }));
    }
    Err(format!("User skill '{raw}' not found."))
}

fn format_thousands(value: usize) -> String {
    let digits = value.to_string();
    let mut out = String::with_capacity(digits.len() + digits.len() / 3);
    for (idx, ch) in digits.chars().enumerate() {
        if idx > 0 && (digits.len() - idx) % 3 == 0 {
            out.push(',');
        }
        out.push(ch);
    }
    out
}

/// Mirror of Python's ``DEFAULT_MEMORY_TEMPLATE`` used by ``UserMemory.ensure_template``.
const DEFAULT_MEMORY_TEMPLATE: &str = "# Zelyr Memory\n\n\
## User\n\
- Name:\n\
- Preferences:\n\
- Communication style:\n\n\
## Machine\n\
- Distro / desktop:\n\
- Primary editor / terminal:\n\
- GPU / VRAM:\n\
- Common projects:\n\n\
## Workflow Rules\n\
- Prefer safe, inspect-first actions.\n\
- Creating folders and moving files for an explicit organization request is allowed.\n\
- Ask before destructive operations such as deleting or overwriting files.\n\n\
## Homelab\n\
- Hosts:\n\
- Services:\n\
- Ports:\n";

/// Collapse runs of whitespace exactly like Python's ``" ".join(text.split())``.
fn collapse_whitespace(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// Mirror of Python's ``_clean_bullet``: collapse whitespace and trim.
fn clean_bullet(text: &str) -> String {
    collapse_whitespace(text.trim())
}

/// Strip leading bullet markers/whitespace (``"-*+ "``) like Python's `lstrip`.
fn strip_bullet_prefix(text: &str) -> &str {
    text.trim_start_matches(['-', '*', '+', ' ']).trim()
}

/// Mirror of Python's ``_bullet_key`` dedupe key for a MEMORY.md line.
fn bullet_key(line: &str) -> Option<String> {
    let stripped = line.trim();
    if stripped.is_empty() || stripped.starts_with('#') {
        return None;
    }
    let body = strip_bullet_prefix(stripped);
    let key = collapse_whitespace(&body.to_lowercase());
    if key.is_empty() {
        None
    } else {
        Some(key)
    }
}

/// Python-compatible 1-decimal percentage rounding for memory budget telemetry.
fn memory_pct_used(used_chars: usize, max_chars: usize) -> f64 {
    if max_chars == 0 {
        return 0.0;
    }
    let raw = (used_chars as f64 / max_chars as f64) * 100.0;
    // Python's `round(pct, 1)` is correctly-rounded decimal formatting.
    format!("{raw:.1}").parse::<f64>().unwrap_or(0.0)
}

/// Mirror of Python's ``get_memory_budget_stats`` payload fields.
fn memory_stats_payload(config_dir: &Path) -> Value {
    let (path, _, used_chars, max_chars, remaining_chars, pct_used, near_limit) =
        load_memory_stats(config_dir);
    json!({
        "used_chars": used_chars,
        "max_chars": max_chars,
        "remaining_chars": remaining_chars,
        "pct_used": pct_used,
        "near_limit": near_limit,
        "path": path.to_string_lossy(),
    })
}

/// Append a deduplicated bullet to ``MEMORY.md`` inside the 2,000-char budget.
///
/// Mirrors Python's ``append_memory_fact`` (bullet formatting, dedupe keys,
/// whitespace collapsing, budget warning) and seeds the default template when
/// ``MEMORY.md`` is absent, exactly like ``UserMemory.ensure_template``.
fn append_memory_entry(config_dir: &Path, fact: &str) -> Result<Value, String> {
    let mem_path = config_dir.join("MEMORY.md");
    let current = match fs::read_to_string(&mem_path) {
        Ok(raw) => raw,
        Err(_) => {
            write_text_atomic_0600(config_dir, &mem_path, DEFAULT_MEMORY_TEMPLATE)?;
            DEFAULT_MEMORY_TEMPLATE.to_string()
        }
    };
    let stats = memory_stats_payload(config_dir);

    let cleaned = strip_bullet_prefix(&clean_bullet(fact)).to_string();
    if cleaned.is_empty() {
        return Ok(json!({
            "used_chars": stats["used_chars"],
            "max_chars": stats["max_chars"],
            "remaining_chars": stats["remaining_chars"],
            "pct_used": stats["pct_used"],
            "near_limit": stats["near_limit"],
            "path": stats["path"],
            "added": false,
            "duplicate": false,
            "fact": "",
            "warning": "Empty fact; nothing appended.",
        }));
    }

    let new_line = format!("- {cleaned}");
    if let Some(new_key) = bullet_key(&new_line) {
        let existing = current
            .lines()
            .filter_map(bullet_key)
            .collect::<HashSet<String>>();
        if existing.contains(&new_key) {
            return Ok(json!({
                "used_chars": stats["used_chars"],
                "max_chars": stats["max_chars"],
                "remaining_chars": stats["remaining_chars"],
                "pct_used": stats["pct_used"],
                "near_limit": stats["near_limit"],
                "path": stats["path"],
                "added": false,
                "duplicate": true,
                "fact": cleaned,
                "warning": "Fact already present; skipped duplicate.",
            }));
        }
    }

    let body = current.trim_end();
    let candidate = if body.is_empty() {
        format!("{new_line}\n")
    } else {
        format!("{body}\n{new_line}\n")
    };
    if candidate.chars().count() > MEMORY_BUDGET_CHARS {
        return Ok(json!({
            "used_chars": stats["used_chars"],
            "max_chars": stats["max_chars"],
            "remaining_chars": stats["remaining_chars"],
            "pct_used": stats["pct_used"],
            "near_limit": stats["near_limit"],
            "path": stats["path"],
            "added": false,
            "duplicate": false,
            "fact": cleaned,
            "warning": format!(
                "Adding this fact would exceed {} chars (run /memory compact first).",
                format_thousands(MEMORY_BUDGET_CHARS)
            ),
        }));
    }

    write_text_atomic_0600(config_dir, &mem_path, &candidate)?;
    let updated = memory_stats_payload(config_dir);
    Ok(json!({
        "used_chars": updated["used_chars"],
        "max_chars": updated["max_chars"],
        "remaining_chars": updated["remaining_chars"],
        "pct_used": updated["pct_used"],
        "near_limit": updated["near_limit"],
        "path": updated["path"],
        "added": true,
        "duplicate": false,
        "fact": cleaned,
        "warning": "",
    }))
}

/// Mirror of Python's ``str.title()`` for hyphen-separated skill slugs.
fn slug_title(slug: &str) -> String {
    let spaced = slug.replace('-', " ");
    let mut out = String::with_capacity(spaced.len());
    let mut prev_cased = false;
    for ch in spaced.chars() {
        if ch.is_alphabetic() {
            if prev_cased {
                out.extend(ch.to_lowercase());
            } else {
                out.extend(ch.to_uppercase());
            }
            prev_cased = true;
        } else {
            out.push(ch);
            prev_cased = false;
        }
    }
    out
}

fn builtin_skill_exists(slug: &str) -> bool {
    match find_builtin_skills_dir() {
        Some(dir) => dir.join(slug).join("SKILL.md").is_file(),
        None => false,
    }
}

/// Scaffold ``<config_dir>/skills/<slug>/SKILL.md`` with Python template parity.
fn create_user_skill(config_dir: &Path, raw_name: &str, description: &str) -> Result<Value, String> {
    let slug = normalize_skill_slug(raw_name)?;
    let skills_root = config_dir.join("skills");
    fs::create_dir_all(&skills_root)
        .map_err(|e| format!("Failed creating {}: {e}", skills_root.display()))?;
    let _ = fs::set_permissions(&skills_root, fs::Permissions::from_mode(0o700));

    let skill_dir = skills_root.join(&slug);
    let target = skill_dir.join("SKILL.md");
    if target.exists() || builtin_skill_exists(&slug) {
        return Err(format!("Skill '{slug}' already exists."));
    }

    fs::create_dir_all(&skill_dir)
        .map_err(|e| format!("Failed creating {}: {e}", skill_dir.display()))?;
    let _ = fs::set_permissions(&skill_dir, fs::Permissions::from_mode(0o700));

    let trimmed_desc = description.trim();
    let mut clean_desc = if trimmed_desc.is_empty() {
        String::new()
    } else {
        clean_bullet(trimmed_desc)
    };
    if clean_desc.is_empty() {
        clean_desc = format!(
            "Reusable workflow playbook for {}.",
            slug.replace('-', " ")
        );
    }
    let desc_json = serde_json::to_string(&clean_desc).unwrap_or_else(|_| "\"\"".to_string());
    let triggers_json = serde_json::to_string(&slug).unwrap_or_else(|_| "\"\"".to_string());
    let content = [
        "---".to_string(),
        format!("name: {slug}"),
        format!("description: {desc_json}"),
        format!("triggers: {triggers_json}"),
        "---".to_string(),
        String::new(),
        format!("# {}", slug_title(&slug)),
        String::new(),
        "## Goal".to_string(),
        clean_desc.clone(),
        String::new(),
        "## Steps".to_string(),
        "1. Inspect the current workspace or system state before acting.".to_string(),
        "2. Execute the workflow safely using minimal, verifiable actions.".to_string(),
        String::new(),
        "## Verification".to_string(),
        "1. Confirm the resulting state or command output satisfies the goal.".to_string(),
        String::new(),
    ]
    .join("\n");

    write_text_atomic_0600(&skill_dir, &target, &content)?;
    Ok(json!({
        "ok": true,
        "name": slug,
        "path": target.to_string_lossy(),
    }))
}

/// Extract the value for a long/short string option, supporting ``--x value`` and ``--x=value``.
fn parse_string_flag(args: &[String], long: &str, short: &str) -> Option<String> {
    let long_eq = format!("{long}=");
    let short_eq = format!("{short}=");
    let mut idx = 0;
    while idx < args.len() {
        let arg = &args[idx];
        if arg == long || arg == short {
            return Some(args.get(idx + 1).cloned().unwrap_or_default());
        }
        if let Some(val) = arg.strip_prefix(&long_eq) {
            return Some(val.to_string());
        }
        if let Some(val) = arg.strip_prefix(&short_eq) {
            return Some(val.to_string());
        }
        idx += 1;
    }
    None
}

/// Positionals for ``skill new`` while skipping ``--description``/``-d`` values.
fn skill_new_positional(args: &[String]) -> Vec<String> {
    let mut out = Vec::new();
    let mut skip_next = false;
    for arg in args {
        if skip_next {
            skip_next = false;
            continue;
        }
        if arg == "--description" || arg == "-d" {
            skip_next = true;
            continue;
        }
        if arg.starts_with("--description=") || arg.starts_with("-d=") {
            continue;
        }
        if arg.starts_with('-') {
            continue;
        }
        out.push(arg.clone());
    }
    out
}

/// Mirror of Python's ``format_memory_budget`` line.
fn format_memory_budget(value: &Value) -> String {
    let used = value["used_chars"].as_u64().unwrap_or(0);
    let max = value["max_chars"]
        .as_u64()
        .unwrap_or(MEMORY_BUDGET_CHARS as u64);
    let pct = value["pct_used"].as_f64().unwrap_or(0.0);
    let mut line = format!(
        "Memory: {} / {} chars ({pct:.0}%)",
        format_thousands(used as usize),
        format_thousands(max as usize)
    );
    if value["near_limit"].as_bool().unwrap_or(false) {
        line.push_str(" ⚠ near limit");
    }
    line
}

/// Atomically clear ``MEMORY.md`` to ``""`` with ``0o600`` permissions.
fn clear_memory_file(config_dir: &Path) -> Result<Value, String> {
    let mem_path = config_dir.join("MEMORY.md");
    let before_chars = fs::read_to_string(&mem_path)
        .map(|raw| raw.chars().count())
        .unwrap_or(0);
    write_text_atomic_0600(config_dir, &mem_path, "")?;
    let (path, _, used_chars, budget_chars, remaining_chars, pct_used, near_limit) =
        load_memory_stats(config_dir);
    Ok(json!({
        "used_chars": used_chars,
        "max_chars": budget_chars,
        "remaining_chars": remaining_chars,
        "pct_used": pct_used,
        "near_limit": near_limit,
        "path": path.to_string_lossy(),
        "ok": true,
        "cleared": true,
        "before_chars": before_chars,
        "budget_chars": budget_chars,
    }))
}

/// Validate an MCP server name exactly like Python's ``_validate_mcp_server_name``.
fn validate_mcp_server_name(raw: &str) -> Result<String, String> {
    let cleaned = raw.trim();
    let valid = !cleaned.is_empty()
        && cleaned.chars().count() <= 64
        && cleaned
            .chars()
            .next()
            .map(|c| c.is_ascii_alphanumeric())
            .unwrap_or(false)
        && cleaned
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'));
    if !valid {
        return Err(
            "Invalid MCP server name. Use 1-64 characters matching \
             ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$."
                .to_string(),
        );
    }
    Ok(cleaned.to_string())
}

/// Upsert a stdio MCP server entry into `<config_dir>/config.json` (`0o600`).
fn upsert_mcp_server_fast(
    config_dir: &Path,
    raw_name: &str,
    raw_command: &str,
    args: &[String],
) -> Result<(Value, PathBuf), String> {
    let server_name = validate_mcp_server_name(raw_name)?;
    let command = raw_command.trim();
    if command.is_empty() {
        return Err("MCP server command must be non-empty.".to_string());
    }
    let cfg_path = config_dir.join("config.json");
    let mut data = read_json_file(&cfg_path);
    if !data.is_object() {
        data = json!({});
    }
    let map_key = if data.get("mcp_servers").map(|v| v.is_object()).unwrap_or(false) {
        "mcp_servers"
    } else if data.get("mcpServers").map(|v| v.is_object()).unwrap_or(false) {
        "mcpServers"
    } else {
        "mcp_servers"
    };
    let mut servers = data
        .get(map_key)
        .and_then(|v| v.as_object())
        .cloned()
        .unwrap_or_default();
    let mut entry = serde_json::Map::new();
    entry.insert("command".to_string(), json!(command));
    entry.insert(
        "args".to_string(),
        Value::Array(args.iter().map(|a| json!(a)).collect()),
    );
    servers.insert(server_name.clone(), Value::Object(entry));
    data[map_key] = Value::Object(servers);
    write_json_atomic_0600(config_dir, &cfg_path, &data)?;
    Ok((
        json!({
            "ok": true,
            "name": server_name,
            "command": command,
            "args": args,
            "env": {},
            "config_path": cfg_path.to_string_lossy(),
        }),
        cfg_path,
    ))
}

/// Remove an MCP server entry from `<config_dir>/config.json` (`0o600`).
fn remove_mcp_server_fast(config_dir: &Path, raw_name: &str) -> Result<bool, String> {
    let target = validate_mcp_server_name(raw_name)?;
    let cfg_path = config_dir.join("config.json");
    if !cfg_path.is_file() {
        return Ok(false);
    }
    let mut data = read_json_file(&cfg_path);
    if !data.is_object() {
        return Ok(false);
    }
    let mut removed = false;
    for key in ["mcp_servers", "mcpServers"] {
        if let Some(section) = data.get(key).and_then(|v| v.as_object()).cloned() {
            if section.contains_key(&target) {
                let mut updated = section;
                updated.remove(&target);
                data[key] = Value::Object(updated);
                removed = true;
            }
        }
    }
    if !removed {
        return Ok(false);
    }
    write_json_atomic_0600(config_dir, &cfg_path, &data)?;
    Ok(true)
}

/// Compare `rust/zelyr-fast/src/main.rs` mtime against the compiled binary mtime.
fn detect_fast_cli_stale(binary: Option<&Path>) -> bool {
    let Some(bin) = binary else {
        return false;
    };
    let Ok(bin_mtime) = fs::metadata(bin).and_then(|m| m.modified()) else {
        return false;
    };
    let mut cursor = bin.parent();
    for _ in 0..6 {
        let Some(dir) = cursor else {
            break;
        };
        let source = dir
            .join("rust")
            .join("zelyr-fast")
            .join("src")
            .join("main.rs");
        if source.is_file() {
            if let Ok(src_mtime) = fs::metadata(&source).and_then(|m| m.modified()) {
                return src_mtime > bin_mtime;
            }
        }
        cursor = dir.parent();
    }
    false
}

fn read_routines_container(config_dir: &Path) -> (Option<serde_json::Map<String, Value>>, Vec<Value>) {
    let path = config_dir.join("routines.json");
    let raw = read_json_file(&path);
    if let Some(arr) = raw.as_array() {
        return (None, arr.clone());
    }
    if let Some(mut obj) = raw.as_object().cloned() {
        let arr = obj
            .get("routines")
            .and_then(|v| v.as_array())
            .cloned()
            .unwrap_or_default();
        obj.entry("version".to_string()).or_insert_with(|| json!(1));
        return (Some(obj), arr);
    }
    let mut default_obj = serde_json::Map::new();
    default_obj.insert("version".to_string(), json!(1));
    (Some(default_obj), Vec::new())
}

fn save_routines_container(
    config_dir: &Path,
    wrapper: Option<serde_json::Map<String, Value>>,
    routines: Vec<Value>,
) -> Result<(), String> {
    let path = config_dir.join("routines.json");
    let out_val = match wrapper {
        Some(mut obj) => {
            obj.insert("routines".to_string(), Value::Array(routines));
            Value::Object(obj)
        }
        None => Value::Array(routines),
    };
    write_json_atomic_0600(config_dir, &path, &out_val)
}

fn matches_routine_target(entry: &Value, target: &str) -> bool {
    let id = entry.get("id").and_then(|v| v.as_str()).unwrap_or("");
    let skill = entry.get("skill_name").and_then(|v| v.as_str()).unwrap_or("");
    id == target || skill == target
}

fn set_routine_enabled(config_dir: &Path, target: &str, enabled: bool) -> Result<Value, String> {
    let clean = target.trim();
    if clean.is_empty() {
        return Err("Routine target cannot be empty.".to_string());
    }
    let (wrapper, mut routines) = read_routines_container(config_dir);
    let now = current_epoch_secs();
    let mut updated_entry: Option<Value> = None;

    for r in routines.iter_mut() {
        if matches_routine_target(r, clean) {
            if let Some(obj) = r.as_object_mut() {
                obj.insert("enabled".to_string(), Value::Bool(enabled));
                obj.insert("updated_at".to_string(), json!(now));
                if !enabled {
                    obj.insert("next_run_at".to_string(), Value::Null);
                } else if obj.get("next_run_at").is_none() || obj.get("next_run_at") == Some(&Value::Null) {
                    let stype = obj.get("schedule_type").and_then(|v| v.as_str()).unwrap_or("");
                    let sexpr = obj.get("schedule_expr").and_then(|v| v.as_str()).unwrap_or("");
                    if stype == "interval" {
                        if let Ok(secs) = sexpr.parse::<f64>() {
                            obj.insert("next_run_at".to_string(), json!(now + secs));
                        }
                    }
                }
            }
            updated_entry = Some(r.clone());
            break;
        }
    }

    let Some(updated) = updated_entry else {
        return Err(format!("Routine '{target}' not found."));
    };
    save_routines_container(config_dir, wrapper, routines)?;
    let id_val = updated.get("id").cloned().unwrap_or(json!(""));
    let skill_val = updated.get("skill_name").cloned().unwrap_or(json!(""));
    Ok(json!({
        "ok": true,
        "id": id_val,
        "skill_name": skill_val,
        "enabled": enabled,
        "routine": updated,
    }))
}

fn remove_routine_entry(config_dir: &Path, target: &str) -> Result<Value, String> {
    let clean = target.trim();
    if clean.is_empty() {
        return Err("Routine target cannot be empty.".to_string());
    }
    let (wrapper, routines) = read_routines_container(config_dir);
    let orig_len = routines.len();
    let remaining: Vec<Value> = routines
        .into_iter()
        .filter(|r| !matches_routine_target(r, clean))
        .collect();
    if remaining.len() == orig_len {
        return Err(format!("Routine '{target}' not found."));
    }
    save_routines_container(config_dir, wrapper, remaining)?;
    Ok(json!({
        "ok": true,
        "removed": clean,
    }))
}

/// Mirror of Python's ``_strip_quotes`` helper.
fn strip_quotes(value: &str) -> String {
    let trimmed = value.trim();
    let mut chars = trimmed.chars();
    if let (Some(first), Some(last)) = (chars.next(), trimmed.chars().last()) {
        if trimmed.chars().count() >= 2 && first == last && (first == '"' || first == '\'') {
            let mut inner = trimmed.chars();
            inner.next();
            inner.next_back();
            return inner.as_str().to_string();
        }
    }
    trimmed.to_string()
}

/// Parse python-compatible natural interval schedules (e.g. ``every 30m``,
/// ``2 hours``, ``3600s``) into ``(normalized_expr, interval_seconds)``.
///
/// Returns ``None`` when the expression is not an interval (cron, ``daily``,
/// shorthands, malformed), letting Python's full schedule parser handle it.
fn parse_interval_schedule(raw: &str) -> Option<Result<(String, f64), String>> {
    let cleaned = strip_quotes(raw);
    if cleaned.is_empty() {
        return None;
    }
    let lower = cleaned.to_lowercase();
    let body = if let Some(rest) = lower.strip_prefix("every") {
        if !rest.starts_with(char::is_whitespace) {
            return None;
        }
        rest.trim_start()
    } else {
        lower.as_str()
    };
    let num_end = body
        .find(|c: char| !(c.is_ascii_digit() || c == '.'))
        .unwrap_or(body.len());
    let (num_str, tail) = body.split_at(num_end);
    if num_str.is_empty() || num_str == "." || num_str.matches('.').count() > 1 {
        return None;
    }
    let Ok(val) = num_str.parse::<f64>() else {
        return None;
    };
    let unit = tail.trim();
    let mult = match unit {
        "" | "s" | "sec" | "seconds" => 1.0,
        "m" | "min" | "minutes" => 60.0,
        "h" | "hr" | "hours" => 3600.0,
        "d" | "days" => 86400.0,
        _ => return None,
    };
    let total_sec = val * mult;
    if total_sec <= 0.0 {
        return Some(Err(
            "Interval schedule must be greater than 0 seconds.".to_string()
        ));
    }
    let norm = if total_sec.fract() == 0.0 {
        format!("{}", total_sec as i64)
    } else {
        format!("{total_sec}")
    };
    Some(Ok((norm, total_sec)))
}

fn short_hex_id() -> String {
    use std::sync::atomic::{AtomicU64, Ordering};
    static COUNTER: AtomicU64 = AtomicU64::new(0);
    let count = COUNTER.fetch_add(1, Ordering::Relaxed);
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(0);
    let mixed = nanos
        ^ ((process::id() as u64) << 32)
        ^ count.wrapping_mul(0x9E37_79B9_7F4A_7C15);
    format!("rtn_{:08x}", (mixed & 0xffff_ffff) as u32)
}

#[repr(C)]
struct CTimeParts {
    tm_sec: std::os::raw::c_int,
    tm_min: std::os::raw::c_int,
    tm_hour: std::os::raw::c_int,
    tm_mday: std::os::raw::c_int,
    tm_mon: std::os::raw::c_int,
    tm_year: std::os::raw::c_int,
    tm_wday: std::os::raw::c_int,
    tm_yday: std::os::raw::c_int,
    tm_isdst: std::os::raw::c_int,
    tm_gmtoff: std::os::raw::c_long,
    tm_zone: *const std::os::raw::c_char,
}

extern "C" {
    fn localtime_r(timep: *const i64, result: *mut CTimeParts) -> *mut CTimeParts;
}

/// Format an epoch like Python's ``datetime.fromtimestamp(...).strftime``.
fn format_local_time(epoch: f64) -> String {
    let secs = epoch.floor() as i64;
    let mut parts: CTimeParts = unsafe { std::mem::zeroed() };
    let ok = unsafe { !localtime_r(&secs, &mut parts).is_null() };
    if !ok {
        return format!("{secs}");
    }
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}:{:02}",
        parts.tm_year + 1900,
        parts.tm_mon + 1,
        parts.tm_mday,
        parts.tm_hour,
        parts.tm_min,
        parts.tm_sec
    )
}

/// Resolve a routine's skill name against installed user and built-in skills.
fn find_skill_for_routine(config_dir: &Path, name: &str) -> Result<SkillEntry, String> {
    let raw = name.trim();
    let needle = raw.to_lowercase();
    // Fast path: read only the expected user skill file instead of scanning built-ins.
    let user_root = config_dir.join("skills");
    let mut candidates: Vec<String> = vec![needle.clone()];
    if let Ok(slug) = normalize_skill_slug(raw) {
        if !candidates.contains(&slug) {
            candidates.push(slug);
        }
    }
    for cand in &candidates {
        let md = user_root.join(cand).join("SKILL.md");
        if let Some(skill) = load_one_skill(&md, "user") {
            if skill.name.to_lowercase() == needle {
                return Ok(skill);
            }
        }
    }

    let skills = load_skills(config_dir);
    if let Some(found) = skills
        .iter()
        .find(|s| s.name.to_lowercase() == needle)
    {
        return Ok(found.clone());
    }
    let available = skills
        .iter()
        .map(|s| s.name.clone())
        .collect::<Vec<_>>()
        .join(", ");
    Err(format!(
        "Unknown skill '{}'. Available: {}",
        name,
        if available.is_empty() {
            "(none)".to_string()
        } else {
            available
        }
    ))
}

/// Schedule an interval routine, upserting by skill name like Python's
/// ``SkillRoutineStore.add_routine`` (preserving id/created_at/last_* fields).
fn add_interval_routine(
    config_dir: &Path,
    skill_name: &str,
    raw_schedule: &str,
    norm_expr: &str,
    interval: f64,
) -> Result<Value, String> {
    let skill = find_skill_for_routine(config_dir, skill_name)?;
    let clean_sched = strip_quotes(raw_schedule);
    let now = current_epoch_secs();
    let next_run = now + interval;
    let (wrapper, mut routines) = read_routines_container(config_dir);

    let mut updated: Option<Value> = None;
    for entry in routines.iter_mut() {
        let matches = entry
            .get("skill_name")
            .and_then(|v| v.as_str())
            .map(|s| s.eq_ignore_ascii_case(&skill.name))
            .unwrap_or(false);
        if matches {
            if let Some(obj) = entry.as_object_mut() {
                obj.insert("skill_name".to_string(), json!(skill.name));
                obj.insert("schedule".to_string(), json!(clean_sched));
                obj.insert("schedule_type".to_string(), json!("interval"));
                obj.insert("schedule_expr".to_string(), json!(norm_expr));
                obj.insert("enabled".to_string(), json!(true));
                obj.insert("updated_at".to_string(), json!(now));
                obj.insert("next_run_at".to_string(), json!(next_run));
            }
            updated = Some(entry.clone());
            break;
        }
    }

    let entry = match updated {
        Some(existing) => existing,
        None => {
            let created = json!({
                "id": short_hex_id(),
                "skill_name": skill.name,
                "schedule": clean_sched,
                "schedule_type": "interval",
                "schedule_expr": norm_expr,
                "enabled": true,
                "created_at": now,
                "updated_at": now,
                "next_run_at": next_run,
                "last_run_at": Value::Null,
                "last_status": Value::Null,
                "last_summary": "",
            });
            routines.push(created.clone());
            created
        }
    };

    save_routines_container(config_dir, wrapper, routines)?;
    Ok(json!({ "ok": true, "routine": entry }))
}

fn print_help() {
    println!(
        "zelyr-fast {VERSION} — Instant Rust CLI fast-path for Zelyr\n\n\
         Fast read-only subcommands:\n  \
           status [--waybar] [--json]       Show Waybar / status summary\n  \
           doctor [--json]                  Show subsystem telemetry\n  \
           context [--json]                 Show context window & KV-cache snapshot\n  \
           preset [list|show|use] [--json]  Inspect or switch model & context presets\n  \
           recall <query> [--limit N] [--json]  Search MEMORY.md and SKILL.md\n  \
           skill list|show|match|new|remove|rm [--json]  Inspect, scaffold, or remove SKILL.md playbooks\n  \
           routine list|add|history|pause|resume|remove|run-due [--json]  Manage or fast-check routines\n  \
           memory [show|add <text>|clear] [--json]  Inspect, append to, or clear MEMORY.md\n  \
           mcp [list|add <name> <command> [args...]|remove|rm] [--json]  Manage MCP servers\n\n\
         All other commands transparently delegate to `zelyr`."
    );
}

fn resolve_fallback_exe(current_exe: Option<&Path>) -> PathBuf {
    if let Some(cur) = current_exe {
        if let Some(parent) = cur.parent() {
            let sibling = parent.join("zelyr");
            if sibling.is_file() && sibling != cur {
                return sibling;
            }
        }
    }
    PathBuf::from("zelyr")
}

fn exec_python_fallback(raw_args: &[String]) -> ! {
    env::set_var("ZELYR_NO_RUST_FAST", "1");
    let current = env::current_exe().ok();
    let exe_path = resolve_fallback_exe(current.as_deref());
    let exe_cstr = CString::new(exe_path.as_os_str().as_bytes())
        .unwrap_or_else(|_| CString::new("zelyr").expect("static cstr"));
    let mut c_args = Vec::with_capacity(raw_args.len() + 1);
    c_args.push(exe_cstr.clone());
    for arg in raw_args {
        if let Ok(c) = CString::new(arg.as_bytes()) {
            c_args.push(c);
        }
    }
    let ptrs: Vec<*const libc_types::c_char> = c_args
        .iter()
        .map(|s| s.as_ptr())
        .chain(std::iter::once(std::ptr::null()))
        .collect();
    unsafe {
        libc_execvp(exe_cstr.as_ptr(), ptrs.as_ptr());
    }
    eprintln!(
        "zelyr-fast: failed to exec `{}` fallback",
        exe_path.display()
    );
    process::exit(127);
}

mod libc_types {
    #[allow(non_camel_case_types)]
    pub type c_char = std::os::raw::c_char;
}

extern "C" {
    #[link_name = "execvp"]
    fn libc_execvp(
        file: *const libc_types::c_char,
        argv: *const *const libc_types::c_char,
    ) -> std::os::raw::c_int;
}

fn main() {
    let raw_args: Vec<String> = env::args().skip(1).collect();
    if raw_args.is_empty() || raw_args[0] == "--help" || raw_args[0] == "-h" {
        print_help();
        return;
    }
    if raw_args[0] == "--version" || raw_args[0] == "-V" {
        println!("zelyr-fast {VERSION}");
        return;
    }

    let config_dir = resolve_config_dir();
    let cmd = raw_args[0].as_str();
    let rest = &raw_args[1..];
    let want_json = has_flag(rest, "--json");

    match cmd {
        "status" if !has_flag(rest, "--manifest") && !has_flag(rest, "-m") && !has_flag(rest, "--no-probe") => {
            let (waybar, structured) = build_status_payloads(&config_dir);
            if has_flag(rest, "--waybar") {
                println!("{}", serde_json::to_string(&waybar).unwrap());
            } else if want_json {
                println!("{}", serde_json::to_string_pretty(&structured).unwrap());
            } else {
                println!(
                    "{} | Mem: {}/{} ({}%) | Skills: {} | MCP: {} | Rust: py={} cli={}",
                    waybar["text"].as_str().unwrap_or("Zelyr"),
                    structured["memory"]["used_chars"],
                    structured["memory"]["budget_chars"],
                    structured["memory"]["pct_used"],
                    structured["skills"]["count"],
                    structured["mcp_servers"]["configured"],
                    structured["rust_accel"]["py_extension"],
                    structured["rust_accel"]["fast_cli"],
                );
            }
        }
        "doctor" if !has_flag(rest, "--fix") => {
            let payload = build_doctor_payload(&config_dir);
            if want_json {
                println!("{}", serde_json::to_string_pretty(&payload).unwrap());
            } else {
                println!(
                    "Memory: {}/{} chars ({}%) | Skills: {} | Routines: {}/{} | MCP: {} | Rust: py={} cli={}",
                    payload["memory"]["used_chars"],
                    payload["memory"]["budget_chars"],
                    payload["memory"]["pct_used"],
                    payload["skills"]["count"],
                    payload["routines"]["enabled"],
                    payload["routines"]["total"],
                    payload["mcp_servers"]["configured"],
                    payload["rust_accel"]["py_extension"],
                    payload["rust_accel"]["fast_cli"],
                );
            }
        }
        "context" => {
            let payload = build_context_payload(&config_dir);
            if want_json {
                println!("{}", serde_json::to_string_pretty(&payload).unwrap());
            } else {
                println!(
                    "Preset: {} ({}/{}) | KV Cache: {} ({}) | MEMORY.md: {}/{} chars ({}%) | Skills: {} | Prompt Budget: ~{} / {} tokens",
                    payload["active_preset"].as_str().unwrap_or("custom"),
                    payload["provider"].as_str().unwrap_or("ollama"),
                    payload["model"].as_str().unwrap_or("unknown"),
                    if payload["kv_cache"]["cache_warm"].as_bool().unwrap_or(false) { "warm" } else { "cold" },
                    payload["kv_cache"]["prefix_hash"].as_str().unwrap_or(""),
                    payload["memory"]["used_chars"],
                    payload["memory"]["budget_chars"],
                    payload["memory"]["pct_used"],
                    payload["skills"]["count"],
                    payload["context"]["total_estimated_tokens"],
                    payload["num_ctx"],
                );
            }
        }
        "preset" => {
            let sub = rest.first().map(|s| s.as_str()).unwrap_or("list");
            if sub == "list" || sub == "ls" || sub.starts_with("--") {
                let payload = build_preset_list_payload(&config_dir);
                if want_json {
                    println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                } else {
                    for p in payload["presets"].as_array().into_iter().flatten() {
                        let mark = if p["active"].as_bool().unwrap_or(false) { "*" } else { " " };
                        println!(
                            "{mark} {} ({} / {}, ctx={})",
                            p["name"].as_str().unwrap_or(""),
                            p["provider"].as_str().unwrap_or(""),
                            p["model"].as_str().unwrap_or(""),
                            p["num_ctx"],
                        );
                    }
                }
            } else if sub == "show" {
                let payload = build_preset_show_payload(&config_dir);
                if want_json {
                    println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                } else {
                    println!(
                        "Active preset: {} | {} / {} (ctx={})",
                        payload["active_preset"].as_str().unwrap_or("(custom)"),
                        payload["provider"].as_str().unwrap_or(""),
                        payload["model"].as_str().unwrap_or(""),
                        payload["num_ctx"],
                    );
                }
            } else if sub == "use" {
                let pos = positional_args(&rest[1..]);
                let Some(target) = pos.first() else {
                    eprintln!("Usage: zelyr-fast preset use <name> [--json]");
                    process::exit(2);
                };
                match apply_preset_use(&config_dir, target) {
                    Ok(payload) => {
                        if want_json {
                            println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                        } else {
                            println!(
                                "Activated preset {} ({} / {}, ctx={}) -> {}",
                                payload["active_preset"].as_str().unwrap_or(""),
                                payload["provider"].as_str().unwrap_or(""),
                                payload["model"].as_str().unwrap_or(""),
                                payload["num_ctx"],
                                payload["config_path"].as_str().unwrap_or(""),
                            );
                        }
                    }
                    Err(err) => {
                        if want_json {
                            println!(
                                "{}",
                                serde_json::to_string_pretty(&json!({ "ok": false, "error": err }))
                                    .unwrap()
                            );
                        } else {
                            eprintln!("Error: {err}");
                        }
                        process::exit(1);
                    }
                }
            } else {
                exec_python_fallback(&raw_args);
            }
        }
        "recall" => {
            let pos = positional_args(rest);
            if pos.is_empty() {
                eprintln!("Usage: zelyr-fast recall <query> [--limit N] [--json]");
                process::exit(2);
            }
            let query = pos.join(" ");
            let limit = parse_limit(rest, 10);
            let hits = search_recall(&config_dir, &query, limit);
            if want_json {
                println!(
                    "{}",
                    serde_json::to_string_pretty(&json!({
                        "query": query,
                        "count": hits.len(),
                        "hits": hits,
                    }))
                    .unwrap()
                );
            } else if hits.is_empty() {
                println!("No matches found.");
            } else {
                for h in hits {
                    println!(
                        "[{}] {}: {}",
                        h.source.to_ascii_uppercase(),
                        h.title,
                        h.snippet
                    );
                }
            }
        }
        "skill" => {
            let sub = rest.first().map(|s| s.as_str()).unwrap_or("list");
            match sub {
                "list" | "ls" => {
                    let skills = load_skills(&config_dir);
                    if want_json {
                        println!(
                            "{}",
                            serde_json::to_string_pretty(&json!({
                                "count": skills.len(),
                                "skills": skills,
                            }))
                            .unwrap()
                        );
                    } else if skills.is_empty() {
                        println!("No skills found.");
                    } else {
                        for s in skills {
                            println!("{} — {}", s.name, s.description);
                        }
                    }
                }
                "show" => {
                    let pos = positional_args(&rest[1..]);
                    let Some(target) = pos.first() else {
                        eprintln!("Usage: zelyr-fast skill show <name> [--json]");
                        process::exit(2);
                    };
                    if let Some(payload) = build_skill_show_payload(&config_dir, target) {
                        if want_json {
                            println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                        } else {
                            print!("{}", payload["content"].as_str().unwrap_or(""));
                        }
                    } else {
                        eprintln!("Skill not found: {target}");
                        process::exit(1);
                    }
                }
                "new" | "create" => {
                    let pos = skill_new_positional(&rest[1..]);
                    let Some(target) = pos.first() else {
                        eprintln!(
                            "Usage: zelyr-fast skill new <name> [--description TEXT] [--json]"
                        );
                        process::exit(2);
                    };
                    let description =
                        parse_string_flag(&rest[1..], "--description", "-d").unwrap_or_default();
                    match create_user_skill(&config_dir, target, &description) {
                        Ok(payload) => {
                            if want_json {
                                println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                            } else {
                                println!(
                                    "✓ Created SKILL.md template {} -> {}",
                                    payload["name"].as_str().unwrap_or(""),
                                    payload["path"].as_str().unwrap_or(""),
                                );
                            }
                        }
                        Err(err) => {
                            if want_json {
                                println!(
                                    "{}",
                                    serde_json::to_string_pretty(&json!({ "ok": false, "error": err }))
                                        .unwrap()
                                );
                            } else {
                                eprintln!("Error: {err}");
                            }
                            process::exit(1);
                        }
                    }
                }
                "remove" | "rm" => {
                    let pos = positional_args(&rest[1..]);
                    let Some(target) = pos.first() else {
                        eprintln!("Usage: zelyr-fast skill remove <name> [--json]");
                        process::exit(2);
                    };
                    match remove_user_skill(&config_dir, target) {
                        Ok(payload) => {
                            if want_json {
                                println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                            } else {
                                println!("✓ Removed skill {}.", target);
                            }
                        }
                        Err(err) => {
                            if want_json {
                                println!(
                                    "{}",
                                    serde_json::to_string_pretty(&json!({ "ok": false, "error": err }))
                                        .unwrap()
                                );
                            } else {
                                eprintln!("Error: {err}");
                            }
                            process::exit(1);
                        }
                    }
                }
                "match" => {
                    let pos = positional_args(&rest[1..]);
                    if pos.is_empty() {
                        eprintln!("Usage: zelyr-fast skill match <query> [--limit N] [--json]");
                        process::exit(2);
                    }
                    let query = pos.join(" ");
                    let limit = parse_limit(&rest[1..], 3);
                    let payload = build_skill_match_payload(&config_dir, &query, limit);
                    if want_json {
                        println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                    } else {
                        for item in payload["matches"].as_array().into_iter().flatten() {
                            println!(
                                "{} (score={}): {}",
                                item["name"].as_str().unwrap_or(""),
                                item["score"],
                                item["description"].as_str().unwrap_or(""),
                            );
                        }
                    }
                }
                _ => exec_python_fallback(&raw_args),
            }
        }
        "routine" => {
            let sub = rest.first().map(|s| s.as_str()).unwrap_or("list");
            match sub {
                "list" | "ls" => {
                    let routines = load_routines(&config_dir);
                    if want_json {
                        println!(
                            "{}",
                            serde_json::to_string_pretty(&json!({
                                "count": routines.len(),
                                "routines": routines,
                            }))
                            .unwrap()
                        );
                    } else if routines.is_empty() {
                        println!("No routines scheduled.");
                    } else {
                        for r in routines {
                            let id = r.get("id").and_then(|v| v.as_str()).unwrap_or("");
                            let skill = r.get("skill_name").and_then(|v| v.as_str()).unwrap_or("");
                            let sched = r.get("schedule").and_then(|v| v.as_str()).unwrap_or("");
                            println!("{id} ({skill}) @ {sched}");
                        }
                    }
                }
                "add" => {
                    let flags_to_python = ["--disabled", "--target", "--schedule", "-s", "--type", "--action", "--timeout", "-t"];
                    let unsupported = flags_to_python
                        .iter()
                        .any(|flag| has_flag(rest, flag) || rest.iter().any(|a| a.starts_with(&format!("{flag}="))));
                    let pos = positional_args(&rest[1..]);
                    if unsupported || pos.len() < 2 {
                        exec_python_fallback(&raw_args);
                    }
                    let skill_name = pos[0].clone();
                    let schedule = pos[1].clone();
                    match parse_interval_schedule(&schedule) {
                        Some(Ok((norm_expr, interval))) => {
                            match add_interval_routine(
                                &config_dir,
                                &skill_name,
                                &schedule,
                                &norm_expr,
                                interval,
                            ) {
                                Ok(payload) => {
                                    if want_json {
                                        println!(
                                            "{}",
                                            serde_json::to_string_pretty(&payload).unwrap()
                                        );
                                    } else {
                                        let routine = &payload["routine"];
                                        let next_run = routine["next_run_at"]
                                            .as_f64()
                                            .map(format_local_time)
                                            .unwrap_or_else(|| "Paused".to_string());
                                        println!(
                                            "✓ Added routine {} ({}: '{}')",
                                            routine["skill_name"].as_str().unwrap_or(""),
                                            routine["schedule_type"].as_str().unwrap_or(""),
                                            routine["schedule"].as_str().unwrap_or(""),
                                        );
                                        println!(
                                            "  ID: {} | Skill: {} | Next Run: {}",
                                            routine["id"].as_str().unwrap_or(""),
                                            routine["skill_name"].as_str().unwrap_or(""),
                                            next_run,
                                        );
                                    }
                                }
                                Err(err) => {
                                    if want_json {
                                        println!(
                                            "{}",
                                            serde_json::to_string_pretty(
                                                &json!({ "ok": false, "error": err })
                                            )
                                            .unwrap()
                                        );
                                    } else {
                                        println!("Error: {err}");
                                    }
                                    process::exit(1);
                                }
                            }
                        }
                        Some(Err(err)) => {
                            if want_json {
                                println!(
                                    "{}",
                                    serde_json::to_string_pretty(
                                        &json!({ "ok": false, "error": err })
                                    )
                                    .unwrap()
                                );
                            } else {
                                println!("Error: {err}");
                            }
                            process::exit(1);
                        }
                        None => exec_python_fallback(&raw_args),
                    }
                }
                "history" if !has_flag(rest, "--clear") => {
                    let pos = positional_args(&rest[1..]);
                    let filter = pos.first().map(|s| s.as_str());
                    let limit = parse_limit(&rest[1..], 20);
                    let entries = filter_routine_history(&config_dir, filter, limit);
                    if want_json {
                        println!(
                            "{}",
                            serde_json::to_string_pretty(&json!({
                                "count": entries.len(),
                                "history": entries,
                            }))
                            .unwrap()
                        );
                    } else {
                        for e in entries {
                            let ts = format_ts_value(e.get("timestamp"));
                            let skill = e.get("skill_name").and_then(|v| v.as_str()).unwrap_or("");
                            let status = e.get("status").and_then(|v| v.as_str()).unwrap_or("");
                            let mode_tag = if e.get("execution_mode").and_then(|v| v.as_str())
                                == Some("cached_trajectory")
                            {
                                "[cached]"
                            } else {
                                "[llm]"
                            };
                            println!("{ts} [{status}] {mode_tag} {skill}");
                        }
                    }
                }
                "run-due" => {
                    let due_count = count_due_routines(&config_dir, current_epoch_secs());
                    if due_count == 0 {
                        let dry_run = has_flag(rest, "--dry-run");
                        if want_json {
                            println!(
                                "{}",
                                serde_json::to_string_pretty(&json!({
                                    "ok": true,
                                    "dry_run": dry_run,
                                    "due_count": 0,
                                    "executed": [],
                                    "fast_path": true,
                                }))
                                .unwrap()
                            );
                        } else {
                            println!("No due routines.");
                        }
                    } else {
                        exec_python_fallback(&raw_args);
                    }
                }
                "pause" | "resume" => {
                    let enabled = sub == "resume";
                    let pos = positional_args(&rest[1..]);
                    let Some(target) = pos.first() else {
                        eprintln!("Usage: zelyr-fast routine {sub} <id_or_skill> [--json]");
                        process::exit(2);
                    };
                    match set_routine_enabled(&config_dir, target, enabled) {
                        Ok(payload) => {
                            if want_json {
                                println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                            } else {
                                let state_lbl = if enabled { "active" } else { "paused" };
                                println!(
                                    "Routine {} ({}) is now {}.",
                                    payload["skill_name"].as_str().unwrap_or(""),
                                    payload["id"].as_str().unwrap_or(""),
                                    state_lbl,
                                );
                            }
                        }
                        Err(err) => {
                            if want_json {
                                println!(
                                    "{}",
                                    serde_json::to_string_pretty(&json!({ "ok": false, "error": err }))
                                        .unwrap()
                                );
                            } else {
                                eprintln!("Error: {err}");
                            }
                            process::exit(1);
                        }
                    }
                }
                "remove" | "rm" => {
                    let pos = positional_args(&rest[1..]);
                    let Some(target) = pos.first() else {
                        eprintln!("Usage: zelyr-fast routine remove <id_or_skill> [--json]");
                        process::exit(2);
                    };
                    match remove_routine_entry(&config_dir, target) {
                        Ok(payload) => {
                            if want_json {
                                println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                            } else {
                                println!("Routine {} removed successfully.", target);
                            }
                        }
                        Err(err) => {
                            if want_json {
                                println!(
                                    "{}",
                                    serde_json::to_string_pretty(&json!({ "ok": false, "error": err }))
                                        .unwrap()
                                );
                            } else {
                                eprintln!("Error: {err}");
                            }
                            process::exit(1);
                        }
                    }
                }
                _ => exec_python_fallback(&raw_args),
            }
        }
        "memory" => {
            let sub = rest.first().map(|s| s.as_str()).unwrap_or("show");
            if sub == "show" || sub.starts_with("--") {
                let payload = build_memory_payload(&config_dir);
                if want_json {
                    println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                } else {
                    print!("{}", payload["content"].as_str().unwrap_or(""));
                }
            } else if sub == "clear" {
                match clear_memory_file(&config_dir) {
                    Ok(payload) => {
                        if want_json {
                            println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                        } else {
                            println!("✓ Cleared MEMORY.md ({})", format_memory_budget(&payload));
                        }
                    }
                    Err(err) => {
                        if want_json {
                            println!(
                                "{}",
                                serde_json::to_string_pretty(&json!({ "ok": false, "error": err }))
                                    .unwrap()
                            );
                        } else {
                            eprintln!("Error: {err}");
                        }
                        process::exit(1);
                    }
                }
            } else if sub == "add" {
                let text = positional_args(&rest[1..]).join(" ");
                match append_memory_entry(&config_dir, &text) {
                    Ok(mut payload) => {
                        let added = payload["added"].as_bool().unwrap_or(false);
                        let duplicate = payload["duplicate"].as_bool().unwrap_or(false);
                        let ok = added || duplicate;
                        let budget_chars = payload["max_chars"]
                            .as_u64()
                            .unwrap_or(MEMORY_BUDGET_CHARS as u64);
                        if let Some(obj) = payload.as_object_mut() {
                            obj.insert("ok".to_string(), json!(ok));
                            obj.insert("budget_chars".to_string(), json!(budget_chars));
                        }
                        if want_json {
                            println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                            if !ok {
                                process::exit(1);
                            }
                        } else if added {
                            println!("✓ Added to MEMORY.md ({})", format_memory_budget(&payload));
                        } else if duplicate {
                            println!(
                                "Note: {} ({})",
                                payload["warning"].as_str().unwrap_or(""),
                                format_memory_budget(&payload)
                            );
                        } else {
                            println!(
                                "Error: {}",
                                payload["warning"].as_str().unwrap_or("Could not append memory entry.")
                            );
                            process::exit(1);
                        }
                    }
                    Err(err) => {
                        if want_json {
                            println!(
                                "{}",
                                serde_json::to_string_pretty(&json!({ "ok": false, "error": err }))
                                    .unwrap()
                            );
                        } else {
                            eprintln!("Error: {err}");
                        }
                        process::exit(1);
                    }
                }
            } else {
                exec_python_fallback(&raw_args);
            }
        }
        "mcp" => {
            let sub = rest.first().map(|s| s.as_str()).unwrap_or("list");
            if sub == "list" || sub == "ls" || sub.starts_with("--") {
                let payload = build_mcp_payload(&config_dir);
                if want_json {
                    println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                } else {
                    let servers = payload["servers"].as_array().map(|v| v.as_slice()).unwrap_or(&[]);
                    if servers.is_empty() {
                        println!("No MCP servers configured.");
                    } else {
                        for s in servers {
                            println!("{}", s["name"].as_str().unwrap_or(""));
                        }
                    }
                }
            } else if sub == "add" {
                // One positional (curated preset) and --env handling stay single-sourced in Python.
                let has_env_flag = has_flag(rest, "--env")
                    || rest.iter().any(|a| a.starts_with("--env="));
                let pos = positional_args(&rest[1..]);
                if has_env_flag || pos.len() < 2 {
                    exec_python_fallback(&raw_args);
                }
                let name = pos[0].clone();
                let command = pos[1].clone();
                let extra_args = pos[2..].to_vec();
                match upsert_mcp_server_fast(&config_dir, &name, &command, &extra_args) {
                    Ok((payload, cfg_path)) => {
                        if want_json {
                            println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                        } else {
                            println!("✓ Saved MCP server {name} -> {}", cfg_path.display());
                        }
                    }
                    Err(err) => {
                        if want_json {
                            println!(
                                "{}",
                                serde_json::to_string_pretty(&json!({ "ok": false, "error": err }))
                                    .unwrap()
                            );
                        } else {
                            println!("Error: {err}");
                        }
                        process::exit(1);
                    }
                }
            } else if sub == "remove" || sub == "rm" {
                let pos = positional_args(&rest[1..]);
                let Some(target) = pos.first() else {
                    eprintln!("Usage: zelyr-fast mcp remove <name> [--json]");
                    process::exit(2);
                };
                match remove_mcp_server_fast(&config_dir, target) {
                    Ok(true) => {
                        let payload = json!({ "ok": true, "removed": target });
                        if want_json {
                            println!("{}", serde_json::to_string_pretty(&payload).unwrap());
                        } else {
                            println!("✓ Removed MCP server {target}.");
                        }
                    }
                    Ok(false) => {
                        let err = format!("MCP server '{target}' not found.");
                        if want_json {
                            println!(
                                "{}",
                                serde_json::to_string_pretty(&json!({ "ok": false, "error": err }))
                                    .unwrap()
                            );
                        } else {
                            println!("Error: {err}");
                        }
                        process::exit(1);
                    }
                    Err(err) => {
                        if want_json {
                            println!(
                                "{}",
                                serde_json::to_string_pretty(&json!({ "ok": false, "error": err }))
                                    .unwrap()
                            );
                        } else {
                            println!("Error: {err}");
                        }
                        process::exit(1);
                    }
                }
            } else {
                exec_python_fallback(&raw_args);
            }
        }
        _ => exec_python_fallback(&raw_args),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn make_temp_dir(label: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = env::temp_dir().join(format!("zelyr_fast_test_{label}_{nanos}"));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn test_doctor_and_context_json_on_temp_dir() {
        let dir = make_temp_dir("doctor_ctx");
        fs::write(dir.join("MEMORY.md"), "- Remembered fact\n").unwrap();
        fs::write(
            dir.join("config.json"),
            r#"{"active_preset":"fast","provider":"ollama","model":"qwen2.5:7b","num_ctx":16384,"mcp_servers":{"fs":{"command":"npx"}}}"#,
        )
        .unwrap();
        let skill_dir = dir.join("skills").join("deploy-check");
        fs::create_dir_all(&skill_dir).unwrap();
        fs::write(
            skill_dir.join("SKILL.md"),
            "---\nname: deploy-check\ndescription: \"Check deploy status\"\n---\n\n## Goal\nVerify deploy\n",
        )
        .unwrap();

        let doc = build_doctor_payload(&dir);
        assert!(doc["skills"]["count"].as_u64().unwrap() >= 1);
        assert_eq!(doc["mcp_servers"]["configured"], 1);
        assert!(doc["memory"]["used_chars"].as_u64().unwrap() > 0);
        assert_eq!(doc["rust_accel"]["fast_cli"], true);
        assert_eq!(doc["subsystems"]["rust_accel"]["fast_cli"], true);

        let ctx = build_context_payload(&dir);
        assert_eq!(ctx["active_preset"], "fast");
        assert_eq!(ctx["num_ctx"], 16384);
        assert_eq!(ctx["kv_cache"]["prefix_hash"].as_str().unwrap().len(), 12);
        assert!(ctx["conversation"].is_object());
        assert!(ctx["context"].is_object());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_recall_and_skill_match_and_routines() {
        let dir = make_temp_dir("recall_skills");
        fs::write(
            dir.join("MEMORY.md"),
            "- Docker registry runs on port 5000\n",
        )
        .unwrap();
        let skill_dir = dir.join("skills").join("docker-prune");
        fs::create_dir_all(&skill_dir).unwrap();
        fs::write(
            skill_dir.join("SKILL.md"),
            "---\nname: docker-prune\ndescription: \"Prune unused docker images\"\n---\n\n## Steps\nRun docker system prune\n",
        )
        .unwrap();
        fs::write(
            dir.join("routines.json"),
            r#"[{"id":"r1","skill_name":"docker-prune","schedule":"0 * * * *","enabled":true}]"#,
        )
        .unwrap();
        fs::write(
            dir.join("routine_history.jsonl"),
            concat!(
                "{\"timestamp\":\"2026-12-10T00:00:00Z\",\"routine_id\":\"r1\",\"skill_name\":\"docker-prune\",\"status\":\"ok\"}\n",
                "{\"timestamp\":\"2026-12-10T01:00:00Z\",\"routine_id\":\"r2\",\"skill_name\":\"other-skill\",\"status\":\"blocked\"}\n",
                "{\"timestamp\":\"2026-12-10T02:00:00Z\",\"routine_id\":\"r1\",\"skill_name\":\"docker-prune\",\"status\":\"error\"}\n",
            ),
        )
        .unwrap();

        let hits = search_recall(&dir, "docker", 5);
        assert_eq!(hits.len(), 2);
        assert!(load_skills(&dir).iter().any(|s| s.name == "docker-prune"));
        assert_eq!(load_routines(&dir).len(), 1);
        assert_eq!(load_routine_history(&dir).len(), 3);

        let filtered = filter_routine_history(&dir, Some("docker-prune"), 1);
        assert_eq!(filtered.len(), 1);
        assert_eq!(filtered[0]["status"], "error");

        let show = build_skill_show_payload(&dir, "docker-prune").unwrap();
        assert_eq!(show["name"], "docker-prune");
        assert!(show["content"].as_str().unwrap().contains("docker system prune"));
        assert!(build_skill_show_payload(&dir, "missing").is_none());

        let matched = build_skill_match_payload(&dir, "docker prune", 3);
        assert_eq!(matched["count"], 1);
        assert_eq!(matched["matches"][0]["name"], "docker-prune");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_memory_mcp_empty_defaults_and_sibling_exe_resolution() {
        let dir = make_temp_dir("empty_defaults");
        let doc = build_doctor_payload(&dir);
        assert_eq!(doc["routines"]["total"], 0);
        assert_eq!(doc["mcp_servers"]["configured"], 0);
        assert_eq!(doc["memory"]["used_chars"], 0);
        assert_eq!(doc["rust_accel"]["fast_cli"], true);

        let ctx = build_context_payload(&dir);
        assert_eq!(ctx["num_ctx"], DEFAULT_NUM_CTX);

        let mem = build_memory_payload(&dir);
        assert_eq!(mem["used_chars"], 0);
        assert_eq!(mem["budget_chars"], MEMORY_BUDGET_CHARS);
        assert_eq!(mem["content"], "");

        let mcp = build_mcp_payload(&dir);
        assert_eq!(mcp["count"], 0);
        assert_eq!(mcp["servers"].as_array().unwrap().len(), 0);

        let bin_dir = dir.join("venv_bin");
        fs::create_dir_all(&bin_dir).unwrap();
        let fast_exe = bin_dir.join("zelyr-fast");
        let py_exe = bin_dir.join("zelyr");
        fs::write(&fast_exe, "#!/bin/sh\n").unwrap();
        fs::write(&py_exe, "#!/bin/sh\n").unwrap();
        assert_eq!(resolve_fallback_exe(Some(&fast_exe)), py_exe);

        fs::remove_file(&py_exe).unwrap();
        assert_eq!(resolve_fallback_exe(Some(&fast_exe)), PathBuf::from("zelyr"));

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_status_waybar_and_json_alerts() {
        let dir = make_temp_dir("status_waybar");
        fs::write(dir.join("MEMORY.md"), "- Note 1\n").unwrap();
        fs::write(
            dir.join("config.json"),
            r#"{"active_preset":"local-dev","provider":"ollama","model":"qwen3.5:4b","num_ctx":32768}"#,
        )
        .unwrap();
        fs::write(
            dir.join("routines.json"),
            r#"[{"id":"r1","skill_name":"s1","schedule":"every 1h","enabled":true}]"#,
        )
        .unwrap();

        let (wb_ok, st) = build_status_payloads(&dir);
        assert_eq!(wb_ok["class"], "ok");
        assert!(wb_ok["text"].as_str().unwrap().contains("Zelyr · local-dev · R:1/1"));
        assert!(wb_ok["tooltip"].as_str().unwrap().contains("local-dev"));
        assert_eq!(st["active_preset"], "local-dev");
        assert_eq!(st["rust_accel"]["fast_cli"], true);

        fs::write(
            dir.join("routine_history.jsonl"),
            "{\"timestamp\":1700000000,\"routine_id\":\"r1\",\"skill_name\":\"s1\",\"status\":\"blocked\"}\n",
        )
        .unwrap();
        let (wb_alert, _) = build_status_payloads(&dir);
        assert_eq!(wb_alert["class"], "alert");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_routine_run_due_idle_fast_path_evaluations() {
        let dir = make_temp_dir("routine_idle");
        let now = 1_800_000_000.0;

        // Empty / missing routines.json -> 0 due
        assert_eq!(count_due_routines(&dir, now), 0);

        // Disabled routine & future RFC3339 / numeric routines -> 0 due
        fs::write(
            dir.join("routines.json"),
            serde_json::to_string(&json!([
                {"id": "r_disabled", "skill_name": "s1", "schedule": "every 1h", "enabled": false, "next_run_at": null},
                {"id": "r_future_num", "skill_name": "s2", "schedule": "every 1h", "enabled": true, "next_run_at": now + 3600.0},
                {"id": "r_future_iso", "skill_name": "s3", "schedule": "daily 09:00", "enabled": true, "next_run_at": "2099-01-01T00:00:00Z"},
            ]))
            .unwrap(),
        )
        .unwrap();
        assert_eq!(count_due_routines(&dir, now), 0);

        // Enabled routine with past ISO timestamp -> 1 due
        fs::write(
            dir.join("routines.json"),
            serde_json::to_string(&json!([
                {"id": "r_future", "skill_name": "s2", "schedule": "every 1h", "enabled": true, "next_run_at": now + 3600.0},
                {"id": "r_past", "skill_name": "s4", "schedule": "every 1h", "enabled": true, "next_run_at": "2020-01-01T00:00:00Z"},
            ]))
            .unwrap(),
        )
        .unwrap();
        assert_eq!(count_due_routines(&dir, now), 1);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_preset_list_and_show_json_on_temp_dir() {
        let dir = make_temp_dir("presets");
        let list_default = build_preset_list_payload(&dir);
        assert_eq!(list_default["count"], 2);
        assert_eq!(list_default["active_preset"], "");

        fs::write(
            dir.join("config.json"),
            r#"{"active_preset":"deep-local","provider":"ollama","ollama_model":"qwen3.5:9b","ollama_num_ctx":32768}"#,
        )
        .unwrap();
        let list_active = build_preset_list_payload(&dir);
        assert_eq!(list_active["active_preset"], "deep-local");
        let deep = list_active["presets"]
            .as_array()
            .unwrap()
            .iter()
            .find(|p| p["name"] == "deep-local")
            .unwrap();
        assert_eq!(deep["active"], true);

        let show = build_preset_show_payload(&dir);
        assert_eq!(show["active_preset"], "deep-local");
        assert_eq!(show["model"], "qwen3.5:9b");
        assert_eq!(show["num_ctx"], 32768);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_preset_use_atomic_0600_preserves_keys_and_rejects_unknown() {
        let dir = make_temp_dir("preset_use");
        let cfg_path = dir.join("config.json");
        fs::write(
            &cfg_path,
            r#"{"preserve_me":"keep-123","mcp_servers":{"fs":{"command":"npx"}}}"#,
        )
        .unwrap();

        let ok_res = apply_preset_use(&dir, "deep-local").unwrap();
        assert_eq!(ok_res["ok"], true);
        assert_eq!(ok_res["active_preset"], "deep-local");
        assert_eq!(ok_res["model"], "qwen3.5:9b");

        let mode = fs::metadata(&cfg_path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);

        let stored = read_json_file(&cfg_path);
        assert_eq!(stored["preserve_me"], "keep-123");
        assert_eq!(stored["mcp_servers"]["fs"]["command"], "npx");
        assert_eq!(stored["active_preset"], "deep-local");

        assert!(apply_preset_use(&dir, "no-such-preset").is_err());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_routine_pause_resume_remove_atomic_0600_and_missing() {
        let dir = make_temp_dir("routine_toggle_rm");
        let routines_path = dir.join("routines.json");
        fs::write(
            &routines_path,
            serde_json::to_string(&json!({
                "version": 1,
                "routines": [
                    {
                        "id": "rtn_1111",
                        "skill_name": "demo-job",
                        "schedule": "every 1h",
                        "schedule_type": "interval",
                        "schedule_expr": "3600",
                        "enabled": true,
                        "next_run_at": 1_900_000_000.0
                    }
                ]
            }))
            .unwrap(),
        )
        .unwrap();

        let paused = set_routine_enabled(&dir, "rtn_1111", false).unwrap();
        assert_eq!(paused["ok"], true);
        assert_eq!(paused["enabled"], false);
        assert_eq!(paused["routine"]["enabled"], false);
        assert_eq!(fs::metadata(&routines_path).unwrap().permissions().mode() & 0o777, 0o600);

        let resumed = set_routine_enabled(&dir, "demo-job", true).unwrap();
        assert_eq!(resumed["enabled"], true);
        assert_eq!(resumed["routine"]["enabled"], true);
        assert!(resumed["routine"]["next_run_at"].as_f64().is_some());

        let removed = remove_routine_entry(&dir, "rtn_1111").unwrap();
        assert_eq!(removed["ok"], true);
        assert_eq!(removed["removed"], "rtn_1111");
        assert!(load_routines(&dir).is_empty());

        assert!(set_routine_enabled(&dir, "missing", false).is_err());
        assert!(remove_routine_entry(&dir, "missing").is_err());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_skill_remove_user_skill_and_reject_traversal() {
        let dir = make_temp_dir("skill_remove");
        let skill_dir = dir.join("skills").join("deploy-check");
        fs::create_dir_all(&skill_dir).unwrap();
        fs::write(
            skill_dir.join("SKILL.md"),
            "---\nname: deploy-check\ndescription: \"Check deploy status\"\n---\n\n## Goal\nVerify deploy\n",
        )
        .unwrap();

        let removed = remove_user_skill(&dir, "deploy-check").unwrap();
        assert_eq!(removed["ok"], true);
        assert_eq!(removed["removed"], "deploy-check");
        assert!(!dir.join("skills").join("deploy-check").exists());

        // Built-in repo skills and anything outside `<config_dir>/skills` must be untouched.
        assert!(remove_user_skill(&dir, "../escape").is_err());
        assert!(remove_user_skill(&dir, "..").is_err());
        assert!(remove_user_skill(&dir, "nested/skill").is_err());
        assert!(remove_user_skill(&dir, "").is_err());
        assert!(remove_user_skill(&dir, "does-not-exist").is_err());

        // A directory without SKILL.md is not a removable playbook.
        let empty_dir = dir.join("skills").join("no-manifest");
        fs::create_dir_all(&empty_dir).unwrap();
        assert!(remove_user_skill(&dir, "no-manifest").is_err());
        assert!(empty_dir.exists());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_memory_clear_atomic_0600() {
        let dir = make_temp_dir("memory_clear");
        let mem_path = dir.join("MEMORY.md");
        fs::write(&mem_path, "# Notes\n- Remembered fact\n").unwrap();

        let payload = clear_memory_file(&dir).unwrap();
        assert_eq!(payload["ok"], true);
        assert_eq!(payload["cleared"], true);
        assert_eq!(payload["used_chars"], 0);
        assert!(payload["before_chars"].as_u64().unwrap() > 0);
        assert_eq!(fs::read_to_string(&mem_path).unwrap(), "");
        assert_eq!(fs::metadata(&mem_path).unwrap().permissions().mode() & 0o777, 0o600);
        assert_eq!(fs::metadata(&dir).unwrap().permissions().mode() & 0o777, 0o700);
        assert!(fs::read_dir(&dir)
            .unwrap()
            .flatten()
            .all(|e| !e.file_name().to_string_lossy().ends_with(".tmp")));

        // Clearing a missing MEMORY.md still creates a clean, private file.
        let second = make_temp_dir("memory_clear_missing");
        let missing_payload = clear_memory_file(&second).unwrap();
        assert_eq!(missing_payload["cleared"], true);
        assert_eq!(fs::read_to_string(second.join("MEMORY.md")).unwrap(), "");
        assert_eq!(
            fs::metadata(second.join("MEMORY.md")).unwrap().permissions().mode() & 0o777,
            0o600
        );

        let _ = fs::remove_dir_all(&dir);
        let _ = fs::remove_dir_all(&second);
    }

    #[test]
    fn test_memory_add_atomic_0600_dedup_and_budget() {
        let dir = make_temp_dir("memory_add");
        let mem_path = dir.join("MEMORY.md");

        let added = append_memory_entry(&dir, "Prefer Waybar JSONC").unwrap();
        assert_eq!(added["added"], true);
        assert_eq!(added["duplicate"], false);
        assert_eq!(added["fact"], "Prefer Waybar JSONC");
        assert_eq!(added["used_chars"], 445);
        assert_eq!(added["max_chars"], 2000);
        assert_eq!(added["pct_used"], 22.2);
        assert_eq!(fs::metadata(&mem_path).unwrap().permissions().mode() & 0o777, 0o600);
        assert_eq!(fs::metadata(&dir).unwrap().permissions().mode() & 0o777, 0o700);
        let stored = fs::read_to_string(&mem_path).unwrap();
        assert!(stored.starts_with("# Zelyr Memory\n"));
        assert!(stored.ends_with("- Prefer Waybar JSONC\n"));

        // Whitespace/case-insensitive dedupe matches Python's `_bullet_key`.
        let before = stored.clone();
        let dup = append_memory_entry(&dir, "  prefer   waybar jsonc  ").unwrap();
        assert_eq!(dup["added"], false);
        assert_eq!(dup["duplicate"], true);
        assert_eq!(dup["warning"], "Fact already present; skipped duplicate.");
        assert_eq!(fs::read_to_string(&mem_path).unwrap(), before);

        // Empty input is rejected without touching the file.
        let empty = append_memory_entry(&dir, "   ").unwrap();
        assert_eq!(empty["added"], false);
        assert_eq!(empty["duplicate"], false);
        assert_eq!(empty["warning"], "Empty fact; nothing appended.");
        assert_eq!(fs::read_to_string(&mem_path).unwrap(), before);

        // Budget overflow leaves MEMORY.md untouched.
        let long_fact = "x".repeat(1600);
        let overflow = append_memory_entry(&dir, &long_fact).unwrap();
        assert_eq!(overflow["added"], false);
        assert_eq!(
            overflow["warning"],
            "Adding this fact would exceed 2,000 chars (run /memory compact first)."
        );
        assert_eq!(fs::read_to_string(&mem_path).unwrap(), before);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_skill_new_atomic_0600_duplicate_and_invalid_slug() {
        let dir = make_temp_dir("skill_new");
        let created = create_user_skill(&dir, "backup-check", "Verify backups").unwrap();
        assert_eq!(created["ok"], true);
        assert_eq!(created["name"], "backup-check");
        let target = dir.join("skills").join("backup-check").join("SKILL.md");
        assert_eq!(created["path"].as_str().unwrap(), target.to_string_lossy());
        assert_eq!(fs::metadata(&target).unwrap().permissions().mode() & 0o777, 0o600);
        assert_eq!(
            fs::metadata(dir.join("skills").join("backup-check")).unwrap().permissions().mode()
                & 0o777,
            0o700
        );
        let content = fs::read_to_string(&target).unwrap();
        assert!(content.starts_with("---\nname: backup-check\ndescription: \"Verify backups\"\ntriggers: \"backup-check\"\n---\n"));
        assert!(content.contains("# Backup Check\n"));
        assert!(content.contains("## Goal\nVerify backups\n"));
        assert!(content.contains("## Steps\n"));
        assert!(content.contains("## Verification\n"));
        assert!(content.ends_with('\n'));

        // Existing user skills are rejected.
        let dup = create_user_skill(&dir, "backup-check", "").unwrap_err();
        assert_eq!(dup, "Skill 'backup-check' already exists.");

        // Default description/title parity for normalized slugs.
        let defaulted = create_user_skill(&dir, "My Cool Skill", "").unwrap();
        assert_eq!(defaulted["name"], "my-cool-skill");
        let default_content =
            fs::read_to_string(dir.join("skills").join("my-cool-skill").join("SKILL.md")).unwrap();
        assert!(default_content.contains("description: \"Reusable workflow playbook for my cool skill.\""));
        assert!(default_content.contains("# My Cool Skill\n"));

        // Path traversal and malformed slugs never touch the filesystem.
        assert!(create_user_skill(&dir, "../escape", "x").is_err());
        assert!(create_user_skill(&dir, "bad/name", "x").is_err());
        assert!(create_user_skill(&dir, "..", "x").is_err());
        assert!(!dir.join("escape").exists());
        assert!(!dir.join("skills").join("bad").exists());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_mcp_add_remove_atomic_0600_and_unknown() {
        let dir = make_temp_dir("mcp_add_remove");
        let cfg_path = dir.join("config.json");
        fs::write(&cfg_path, r#"{"provider":"ollama","preserve_me":42}"#).unwrap();

        let (payload, returned_path) =
            upsert_mcp_server_fast(&dir, "local-echo", "/bin/echo", &["hi".to_string()]).unwrap();
        assert_eq!(payload["ok"], true);
        assert_eq!(payload["name"], "local-echo");
        assert_eq!(payload["command"], "/bin/echo");
        assert_eq!(payload["args"], json!(["hi"]));
        assert_eq!(payload["env"], json!({}));
        assert_eq!(returned_path, cfg_path);
        assert_eq!(fs::metadata(&cfg_path).unwrap().permissions().mode() & 0o777, 0o600);
        assert_eq!(fs::metadata(&dir).unwrap().permissions().mode() & 0o777, 0o700);

        let stored = read_json_file(&cfg_path);
        assert_eq!(stored["preserve_me"], 42);
        assert_eq!(stored["mcp_servers"]["local-echo"]["command"], "/bin/echo");
        assert_eq!(stored["mcp_servers"]["local-echo"]["args"], json!(["hi"]));

        // Existing camelCase sections are preserved instead of duplicated.
        fs::write(&cfg_path, r#"{"mcpServers":{"keep":{"command":"keep"}}}"#).unwrap();
        upsert_mcp_server_fast(&dir, "extra", "srv", &[]).unwrap();
        let stored = read_json_file(&cfg_path);
        assert!(stored.get("mcp_servers").is_none());
        assert_eq!(stored["mcpServers"]["keep"]["command"], "keep");
        assert_eq!(stored["mcpServers"]["extra"]["command"], "srv");

        // Removal is atomic and reports whether anything was deleted.
        assert!(remove_mcp_server_fast(&dir, "extra").unwrap());
        let stored = read_json_file(&cfg_path);
        assert!(stored["mcpServers"].get("extra").is_none());
        assert_eq!(stored["mcpServers"]["keep"]["command"], "keep");
        assert_eq!(fs::metadata(&cfg_path).unwrap().permissions().mode() & 0o777, 0o600);
        assert!(!remove_mcp_server_fast(&dir, "extra").unwrap());
        assert!(!remove_mcp_server_fast(&dir, "ghost").unwrap());

        // Invalid names / empty commands are rejected before touching the file.
        assert!(upsert_mcp_server_fast(&dir, "../bad", "cmd", &[]).is_err());
        assert!(upsert_mcp_server_fast(&dir, "bad name", "cmd", &[]).is_err());
        assert!(upsert_mcp_server_fast(&dir, "ok-name", "   ", &[]).is_err());
        assert!(remove_mcp_server_fast(&dir, "../bad").is_err());

        let missing_dir = make_temp_dir("mcp_missing_cfg");
        assert!(!remove_mcp_server_fast(&missing_dir, "ghost").unwrap());
        let _ = fs::remove_dir_all(&missing_dir);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_fast_cli_staleness_detection() {
        let root = make_temp_dir("fast_cli_stale");
        let src = root.join("rust").join("zelyr-fast").join("src").join("main.rs");
        let bin = root
            .join("rust")
            .join("zelyr-fast")
            .join("target")
            .join("release")
            .join("zelyr-fast");
        fs::create_dir_all(src.parent().unwrap()).unwrap();
        fs::create_dir_all(bin.parent().unwrap()).unwrap();
        fs::write(&src, "fn main() {}\n").unwrap();
        fs::write(&bin, "binary\n").unwrap();

        let set_mtime = |path: &Path, secs: u64| {
            let handle = fs::File::options().write(true).open(path).unwrap();
            handle
                .set_modified(std::time::UNIX_EPOCH + std::time::Duration::from_secs(secs))
                .unwrap();
        };

        set_mtime(&bin, 1_700_000_000);
        set_mtime(&src, 1_700_000_100);
        assert!(detect_fast_cli_stale(Some(&bin)));

        set_mtime(&src, 1_699_999_900);
        assert!(!detect_fast_cli_stale(Some(&bin)));

        assert!(!detect_fast_cli_stale(None));
        assert!(!detect_fast_cli_stale(Some(&root.join("no-such-binary"))));

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn test_routine_add_interval_atomic_0600_and_missing_skill() {
        let dir = make_temp_dir("routine_add");
        let skill_dir = dir.join("skills").join("demo-one");
        fs::create_dir_all(&skill_dir).unwrap();
        fs::write(
            skill_dir.join("SKILL.md"),
            "---\nname: demo-one\ndescription: \"Demo\"\n---\n",
        )
        .unwrap();

        let payload = add_interval_routine(&dir, "demo-one", "every 30m", "1800", 1800.0).unwrap();
        assert_eq!(payload["ok"], true);
        let routine = &payload["routine"];
        assert_eq!(routine["skill_name"], "demo-one");
        assert_eq!(routine["schedule"], "every 30m");
        assert_eq!(routine["schedule_type"], "interval");
        assert_eq!(routine["schedule_expr"], "1800");
        assert_eq!(routine["enabled"], true);
        assert!(routine["id"].as_str().unwrap().starts_with("rtn_"));
        assert_eq!(routine["last_run_at"], Value::Null);
        assert_eq!(routine["last_status"], Value::Null);
        assert_eq!(routine["last_summary"], "");
        let created = routine["created_at"].as_f64().unwrap();
        assert!((routine["next_run_at"].as_f64().unwrap() - created - 1800.0).abs() < 1e-6);

        let path = dir.join("routines.json");
        assert_eq!(fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
        assert_eq!(fs::metadata(&dir).unwrap().permissions().mode() & 0o777, 0o700);
        let stored = read_json_file(&path);
        assert_eq!(stored["version"], 1);
        assert_eq!(stored["routines"][0]["skill_name"], "demo-one");
        let first_id = routine["id"].as_str().unwrap().to_string();

        // Upsert by skill name preserves id/created_at and updates the schedule.
        let updated = add_interval_routine(&dir, "demo-one", "every 1h", "3600", 3600.0).unwrap();
        assert_eq!(updated["routine"]["id"], first_id);
        assert_eq!(updated["routine"]["schedule_expr"], "3600");
        assert!(
            (updated["routine"]["created_at"].as_f64().unwrap() - created).abs() < 1e-9
        );
        assert_eq!(load_routines(&dir).len(), 1);

        let missing =
            add_interval_routine(&dir, "ghost", "every 30m", "1800", 1800.0).unwrap_err();
        assert!(missing.starts_with("Unknown skill 'ghost'. Available: "));
        assert_eq!(load_routines(&dir).len(), 1);

        // Interval parsing normalizes common units; cron defers to Python.
        assert_eq!(
            parse_interval_schedule("every 30m").unwrap().unwrap().0,
            "1800"
        );
        assert_eq!(
            parse_interval_schedule("2 hours").unwrap().unwrap().0,
            "7200"
        );
        assert_eq!(
            parse_interval_schedule("3600s").unwrap().unwrap().0,
            "3600"
        );
        assert!(parse_interval_schedule("0 8 * * *").is_none());
        assert!(parse_interval_schedule("every 0s").unwrap().is_err());

        let _ = fs::remove_dir_all(&dir);
    }
}
