use serde::Serialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::env;
use std::ffi::CString;
use std::fs;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::process;

const MEMORY_BUDGET_CHARS: usize = 2000;
const DEFAULT_NUM_CTX: u64 = 32768;
const VERSION: &str = env!("CARGO_PKG_VERSION");

#[derive(Debug, Clone, Serialize)]
struct SkillEntry {
    name: String,
    description: String,
    path: String,
    #[serde(skip_serializing)]
    body: String,
    has_cached_trajectory: bool,
}

#[derive(Debug, Clone, Serialize)]
struct RecallHit {
    source: String,
    title: String,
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
    let n = tokenize(name);
    let d = tokenize(description);
    let b = tokenize(body);
    let mut score = 0i64;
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

fn load_skills(config_dir: &Path) -> Vec<SkillEntry> {
    let skills_dir = config_dir.join("skills");
    let mut out = Vec::new();
    let entries = match fs::read_dir(&skills_dir) {
        Ok(e) => e,
        Err(_) => return out,
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if !path.is_dir() {
            continue;
        }
        let skill_md = path.join("SKILL.md");
        if !skill_md.is_file() {
            continue;
        }
        let raw = match fs::read_to_string(&skill_md) {
            Ok(s) => s,
            Err(_) => continue,
        };
        let folder_name = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("unknown")
            .to_string();
        let (fm_name, fm_desc, body) = parse_frontmatter(&raw);
        let name = fm_name.filter(|s| !s.is_empty()).unwrap_or(folder_name);
        let description = fm_desc.unwrap_or_default();
        let has_cached_trajectory = raw.contains("## Cached Trajectory") && raw.contains("```json");
        out.push(SkillEntry {
            name,
            description,
            path: skill_md.to_string_lossy().to_string(),
            body,
            has_cached_trajectory,
        });
    }
    out.sort_by(|a, b| a.name.cmp(&b.name));
    out
}

fn load_memory_stats(config_dir: &Path) -> (String, usize, usize, f64) {
    let mem_path = config_dir.join("MEMORY.md");
    let content = fs::read_to_string(&mem_path).unwrap_or_default();
    let used_chars = content.chars().count();
    let pct_used = ((used_chars as f64 / MEMORY_BUDGET_CHARS as f64) * 1000.0).round() / 10.0;
    (content, used_chars, MEMORY_BUDGET_CHARS, pct_used)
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

fn build_doctor_payload(config_dir: &Path) -> Value {
    let config = read_json_file(&config_dir.join("config.json"));
    let (_, used_chars, budget_chars, pct_used) = load_memory_stats(config_dir);
    let skills = load_skills(config_dir);
    let routines = load_routines(config_dir);
    let enabled_routines = routines
        .iter()
        .filter(|r| r.get("enabled").and_then(|v| v.as_bool()).unwrap_or(true))
        .count();
    let history = load_routine_history(config_dir);
    let recent_failures = history
        .iter()
        .rev()
        .take(20)
        .filter(|h| {
            matches!(
                h.get("status").and_then(|s| s.as_str()),
                Some("blocked") | Some("error")
            )
        })
        .count();
    let mcp = load_mcp_servers(&config);
    let mcp_names: Vec<String> = mcp.iter().map(|(n, _)| n.clone()).collect();

    json!({
        "ready": true,
        "config_dir": config_dir.to_string_lossy(),
        "memory": {
            "used_chars": used_chars,
            "budget_chars": budget_chars,
            "pct_used": pct_used,
        },
        "skills": {
            "count": skills.len(),
        },
        "routines": {
            "total": routines.len(),
            "enabled": enabled_routines,
            "recent_failures": recent_failures,
        },
        "mcp_servers": {
            "configured": mcp_names.len(),
            "names": mcp_names,
        }
    })
}

fn build_context_payload(config_dir: &Path) -> Value {
    let config = read_json_file(&config_dir.join("config.json"));
    let active_preset = config
        .get("active_preset")
        .and_then(|v| v.as_str())
        .unwrap_or("default")
        .to_string();
    let provider = config
        .get("provider")
        .and_then(|v| v.as_str())
        .unwrap_or("ollama")
        .to_string();
    let model = config
        .get("model")
        .and_then(|v| v.as_str())
        .unwrap_or("qwen2.5:7b")
        .to_string();
    let num_ctx = config
        .get("num_ctx")
        .and_then(|v| v.as_u64())
        .unwrap_or(DEFAULT_NUM_CTX);

    let (mem_content, used_chars, budget_chars, pct_used) = load_memory_stats(config_dir);
    let skills = load_skills(config_dir);
    let skill_names: Vec<String> = skills.iter().map(|s| s.name.clone()).collect();
    let mcp = load_mcp_servers(&config);
    let mcp_names: Vec<String> = mcp.iter().map(|(n, _)| n.clone()).collect();
    let prefix_seed = format!("{active_preset}:{provider}:{model}:{used_chars}:{}", skills.len());

    json!({
        "active_preset": active_preset,
        "provider": provider,
        "model": model,
        "num_ctx": num_ctx,
        "memory": {
            "used_chars": used_chars,
            "budget_chars": budget_chars,
            "pct_used": pct_used,
            "has_content": !mem_content.trim().is_empty(),
        },
        "skills": {
            "count": skill_names.len(),
            "names": skill_names,
        },
        "mcp_servers": {
            "count": mcp_names.len(),
            "names": mcp_names,
        },
        "kv_cache": {
            "prefix_hash": kv_prefix_hash(&prefix_seed),
            "cache_warm": false,
        }
    })
}

fn search_recall(config_dir: &Path, query: &str, limit: usize) -> Vec<RecallHit> {
    let q_tokens = tokenize(query);
    if q_tokens.is_empty() {
        return Vec::new();
    }
    let mut hits = Vec::new();

    let (mem_content, _, _, _) = load_memory_stats(config_dir);
    for line in mem_content.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let line_tokens = tokenize(trimmed);
        let overlap = q_tokens.intersection(&line_tokens).count() as i64;
        if overlap > 0 {
            hits.push(RecallHit {
                source: "MEMORY".to_string(),
                title: "MEMORY.md".to_string(),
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
                skill.body.lines().next().unwrap_or("").chars().take(160).collect()
            };
            hits.push(RecallHit {
                source: "SKILL".to_string(),
                title: skill.name,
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

fn print_help() {
    println!(
        "zelyr-fast {VERSION} — Instant Rust CLI fast-path for Zelyr\n\n\
         Fast read-only subcommands:\n  \
           doctor [--json]                  Show subsystem telemetry\n  \
           context [--json]                 Show context window & KV-cache snapshot\n  \
           recall <query> [--limit N] [--json]  Search MEMORY.md and SKILL.md\n  \
           skill list|show|match [--json]   Inspect local SKILL.md playbooks\n  \
           routine list|history [--json]    Inspect scheduled routines & history\n  \
           memory [show] [--json]           Inspect MEMORY.md and budget\n  \
           mcp [list] [--json]              List configured MCP servers\n\n\
         All other commands transparently delegate to `zelyr`."
    );
}

fn exec_python_fallback(raw_args: &[String]) -> ! {
    let exe_name = CString::new("zelyr").expect("static cstr");
    let mut c_args = Vec::with_capacity(raw_args.len() + 1);
    c_args.push(exe_name.clone());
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
        libc_execvp(exe_name.as_ptr(), ptrs.as_ptr());
    }
    eprintln!("zelyr-fast: failed to exec `zelyr` fallback");
    process::exit(127);
}

mod libc_types {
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
        "doctor" if !has_flag(rest, "--fix") => {
            let payload = build_doctor_payload(&config_dir);
            if want_json {
                println!("{}", serde_json::to_string_pretty(&payload).unwrap());
            } else {
                println!(
                    "Memory: {}/{} chars ({}%) | Skills: {} | Routines: {}/{} | MCP: {}",
                    payload["memory"]["used_chars"],
                    payload["memory"]["budget_chars"],
                    payload["memory"]["pct_used"],
                    payload["skills"]["count"],
                    payload["routines"]["enabled"],
                    payload["routines"]["total"],
                    payload["mcp_servers"]["configured"],
                );
            }
        }
        "context" => {
            let payload = build_context_payload(&config_dir);
            if want_json {
                println!("{}", serde_json::to_string_pretty(&payload).unwrap());
            } else {
                println!(
                    "Preset: {} ({}/{}) | num_ctx: {} | Memory: {}% | Skills: {} | KV: {}",
                    payload["active_preset"].as_str().unwrap_or("default"),
                    payload["provider"].as_str().unwrap_or("ollama"),
                    payload["model"].as_str().unwrap_or("unknown"),
                    payload["num_ctx"],
                    payload["memory"]["pct_used"],
                    payload["skills"]["count"],
                    payload["kv_cache"]["prefix_hash"].as_str().unwrap_or(""),
                );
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
                    serde_json::to_string_pretty(&json!({ "query": query, "results": hits })).unwrap()
                );
            } else if hits.is_empty() {
                println!("No matches found.");
            } else {
                for h in hits {
                    println!("[{}] {}: {}", h.source, h.title, h.snippet);
                }
            }
        }
        "skill" => {
            let sub = rest.first().map(|s| s.as_str()).unwrap_or("list");
            match sub {
                "list" => {
                    let skills = load_skills(&config_dir);
                    if want_json {
                        println!(
                            "{}",
                            serde_json::to_string_pretty(&json!({ "skills": skills })).unwrap()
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
                    let skills = load_skills(&config_dir);
                    if let Some(found) = skills.into_iter().find(|s| s.name == *target) {
                        let content = fs::read_to_string(&found.path).unwrap_or_default();
                        if want_json {
                            println!(
                                "{}",
                                serde_json::to_string_pretty(&json!({
                                    "name": found.name,
                                    "path": found.path,
                                    "content": content,
                                })).unwrap()
                            );
                        } else {
                            print!("{content}");
                        }
                    } else {
                        eprintln!("Skill not found: {target}");
                        process::exit(1);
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
                    let mut scored: Vec<(i64, SkillEntry)> = load_skills(&config_dir)
                        .into_iter()
                        .map(|s| (score_skill(&query, &s.name, &s.description, &s.body), s))
                        .filter(|(sc, _)| *sc > 0)
                        .collect();
                    scored.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.name.cmp(&b.1.name)));
                    scored.truncate(limit);
                    if want_json {
                        let items: Vec<Value> = scored
                            .iter()
                            .map(|(sc, s)| {
                                json!({
                                    "name": s.name,
                                    "description": s.description,
                                    "path": s.path,
                                    "score": sc,
                                    "has_cached_trajectory": s.has_cached_trajectory,
                                })
                            })
                            .collect();
                        println!(
                            "{}",
                            serde_json::to_string_pretty(&json!({ "query": query, "matches": items })).unwrap()
                        );
                    } else {
                        for (sc, s) in scored {
                            println!("{} (score={}): {}", s.name, sc, s.description);
                        }
                    }
                }
                _ => exec_python_fallback(&raw_args),
            }
        }
        "routine" => {
            let sub = rest.first().map(|s| s.as_str()).unwrap_or("list");
            match sub {
                "list" => {
                    let routines = load_routines(&config_dir);
                    if want_json {
                        println!(
                            "{}",
                            serde_json::to_string_pretty(&json!({ "routines": routines })).unwrap()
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
                "history" if !has_flag(rest, "--clear") => {
                    let pos = positional_args(&rest[1..]);
                    let filter = pos.first().map(|s| s.as_str());
                    let limit = parse_limit(&rest[1..], 20);
                    let mut entries: Vec<Value> = load_routine_history(&config_dir)
                        .into_iter()
                        .rev()
                        .filter(|e| match filter {
                            None => true,
                            Some(f) => {
                                e.get("skill_name").and_then(|v| v.as_str()) == Some(f)
                                    || e.get("routine_id").and_then(|v| v.as_str()) == Some(f)
                            }
                        })
                        .take(limit)
                        .collect();
                    entries.reverse();
                    if want_json {
                        println!(
                            "{}",
                            serde_json::to_string_pretty(&json!({ "history": entries })).unwrap()
                        );
                    } else {
                        for e in entries {
                            let ts = e.get("timestamp").and_then(|v| v.as_str()).unwrap_or("");
                            let skill = e.get("skill_name").and_then(|v| v.as_str()).unwrap_or("");
                            let status = e.get("status").and_then(|v| v.as_str()).unwrap_or("");
                            println!("{ts} [{status}] {skill}");
                        }
                    }
                }
                _ => exec_python_fallback(&raw_args),
            }
        }
        "memory" => {
            let sub = rest.first().map(|s| s.as_str()).unwrap_or("show");
            if sub == "show" || sub.starts_with("--") {
                let (content, used_chars, budget_chars, pct_used) = load_memory_stats(&config_dir);
                if want_json {
                    println!(
                        "{}",
                        serde_json::to_string_pretty(&json!({
                            "content": content,
                            "used_chars": used_chars,
                            "budget_chars": budget_chars,
                            "pct_used": pct_used,
                        })).unwrap()
                    );
                } else {
                    print!("{content}");
                }
            } else {
                exec_python_fallback(&raw_args);
            }
        }
        "mcp" => {
            let sub = rest.first().map(|s| s.as_str()).unwrap_or("list");
            if sub == "list" || sub.starts_with("--") {
                let config = read_json_file(&config_dir.join("config.json"));
                let servers = load_mcp_servers(&config);
                if want_json {
                    let items: Vec<Value> = servers
                        .iter()
                        .map(|(name, cfg)| json!({ "name": name, "config": cfg }))
                        .collect();
                    println!(
                        "{}",
                        serde_json::to_string_pretty(&json!({ "servers": items })).unwrap()
                    );
                } else if servers.is_empty() {
                    println!("No MCP servers configured.");
                } else {
                    for (name, _) in servers {
                        println!("{name}");
                    }
                }
            } else {
                exec_python_fallback(&raw_args);
            }
        }
        _ => exec_python_fallback(&raw_args),
    }
    let _ = Path::new("").as_os_str().as_bytes();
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
        assert_eq!(doc["skills"]["count"], 1);
        assert_eq!(doc["mcp_servers"]["configured"], 1);
        assert!(doc["memory"]["used_chars"].as_u64().unwrap() > 0);

        let ctx = build_context_payload(&dir);
        assert_eq!(ctx["active_preset"], "fast");
        assert_eq!(ctx["num_ctx"], 16384);
        assert_eq!(ctx["kv_cache"]["prefix_hash"].as_str().unwrap().len(), 12);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_recall_and_skill_match_and_routines() {
        let dir = make_temp_dir("recall_skills");
        fs::write(dir.join("MEMORY.md"), "- Docker registry runs on port 5000\n").unwrap();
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
            "{\"timestamp\":\"2026-12-10T00:00:00Z\",\"routine_id\":\"r1\",\"skill_name\":\"docker-prune\",\"status\":\"ok\"}\n",
        )
        .unwrap();

        let hits = search_recall(&dir, "docker", 5);
        assert_eq!(hits.len(), 2);
        assert_eq!(load_skills(&dir).len(), 1);
        assert_eq!(load_routines(&dir).len(), 1);
        assert_eq!(load_routine_history(&dir).len(), 1);

        let _ = fs::remove_dir_all(&dir);
    }
}
