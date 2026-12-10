use pyo3::prelude::*;
use sha2::{Digest, Sha256};
use std::collections::HashSet;

const SECRET_FLAGS: &[&str] = &[
    "--password",
    "--passwd",
    "--token",
    "--secret",
    "--api-key",
    "--apikey",
];

const SECRET_ENV_SUFFIXES: &[&str] = &["TOKEN", "API_KEY", "SECRET", "PASSWORD", "PASSWD"];

const STOPWORDS: &[&str] = &[
    "a", "an", "the", "and", "or", "but", "to", "of", "in", "on", "for", "with", "is", "are",
    "be", "this", "that", "these", "those", "it", "its", "as", "at", "by", "from", "into",
    "please", "can", "you", "i", "we", "me", "my", "our", "do", "does", "did", "how", "what",
    "when", "where", "why", "then", "than", "so", "if", "not", "no", "yes", "all", "any",
    "some", "just", "also", "use", "using", "make", "get", "got", "let", "lets", "need",
    "want", "would", "should", "could", "will", "work", "working", "now", "up", "out", "via",
    "run", "running",
];

fn is_word_boundary(ch: Option<char>) -> bool {
    match ch {
        None => true,
        Some(c) => !c.is_ascii_alphanumeric() && c != '_',
    }
}

fn is_secret_value_char(c: char) -> bool {
    !c.is_whitespace() && c != '\'' && c != '"'
}

/// Redact `--password`, `--token`, `--secret`, `--api-key`, and `TOKEN=`/`API_KEY=`/`SECRET=`/`PASSWORD=` values.
#[pyfunction]
pub fn redact_secret_text(text: &str) -> String {
    if text.is_empty() {
        return String::new();
    }
    let bytes = text.as_bytes();
    let len = bytes.len();
    let mut out = String::with_capacity(len);
    let mut i = 0;

    while i < len {
        let rest = &text[i..];
        let prev_char = if i == 0 { None } else { text[..i].chars().next_back() };

        // 1. Check `--flag=val` or `--flag val`
        let mut matched_flag = false;
        if rest.starts_with("--") && is_word_boundary(prev_char) {
            let lower_prefix: String = rest
                .chars()
                .take(16)
                .collect::<String>()
                .to_ascii_lowercase();
            for &flag in SECRET_FLAGS {
                if lower_prefix.starts_with(flag) {
                    let after_flag_idx = i + flag.len();
                    if after_flag_idx < len {
                        let sep = bytes[after_flag_idx] as char;
                        if sep == '=' {
                            let val_start = after_flag_idx + 1;
                            let mut val_end = val_start;
                            while val_end < len {
                                let ch = text[val_end..].chars().next().unwrap();
                                if is_secret_value_char(ch) {
                                    val_end += ch.len_utf8();
                                } else {
                                    break;
                                }
                            }
                            if val_end > val_start {
                                out.push_str(&text[i..=after_flag_idx]);
                                out.push_str("[REDACTED]");
                                i = val_end;
                                matched_flag = true;
                                break;
                            }
                        } else if sep.is_ascii_whitespace() {
                            let mut val_start = after_flag_idx;
                            while val_start < len && (bytes[val_start] as char).is_ascii_whitespace() {
                                val_start += 1;
                            }
                            let mut val_end = val_start;
                            while val_end < len {
                                let ch = text[val_end..].chars().next().unwrap();
                                if is_secret_value_char(ch) {
                                    val_end += ch.len_utf8();
                                } else {
                                    break;
                                }
                            }
                            if val_end > val_start {
                                out.push_str(&text[i..after_flag_idx]);
                                out.push(' ');
                                out.push_str("[REDACTED]");
                                i = val_end;
                                matched_flag = true;
                                break;
                            }
                        }
                    }
                }
            }
        }
        if matched_flag {
            continue;
        }

        // 2. Check `KEY=VAL` where KEY ends with TOKEN/API_KEY/SECRET/PASSWORD/PASSWD
        let cur_ch = text[i..].chars().next().unwrap();
        if (cur_ch.is_ascii_alphanumeric() || cur_ch == '_') && is_word_boundary(prev_char) {
            let mut key_end = i;
            while key_end < len {
                let c = bytes[key_end] as char;
                if c.is_ascii_alphanumeric() || c == '_' {
                    key_end += 1;
                } else {
                    break;
                }
            }
            if key_end > i && key_end < len {
                let key_upper = text[i..key_end].to_ascii_uppercase();
                if SECRET_ENV_SUFFIXES.iter().any(|sfx| key_upper.ends_with(sfx)) {
                    let mut eq_idx = key_end;
                    while eq_idx < len && (bytes[eq_idx] as char).is_ascii_whitespace() {
                        eq_idx += 1;
                    }
                    if eq_idx < len && bytes[eq_idx] == b'=' {
                        let mut val_start = eq_idx + 1;
                        while val_start < len && (bytes[val_start] as char).is_ascii_whitespace() {
                            val_start += 1;
                        }
                        let mut val_end = val_start;
                        while val_end < len {
                            let ch = text[val_end..].chars().next().unwrap();
                            if is_secret_value_char(ch) {
                                val_end += ch.len_utf8();
                            } else {
                                break;
                            }
                        }
                        if val_end > val_start {
                            out.push_str(&text[i..key_end]);
                            out.push_str("=[REDACTED]");
                            i = val_end;
                            continue;
                        }
                    }
                }
            }
        }

        out.push(cur_ch);
        i += cur_ch.len_utf8();
    }
    out
}

/// Fast single-pass VT100/ANSI CSI/OSC escape sequence stripper.
#[pyfunction]
pub fn strip_ansi_sequences(text: &str) -> String {
    if text.is_empty() {
        return String::new();
    }
    let bytes = text.as_bytes();
    let len = bytes.len();
    let mut out = String::with_capacity(len);
    let mut i = 0;

    while i < len {
        if bytes[i] == 0x1B {
            if i + 1 < len {
                match bytes[i + 1] {
                    b'[' => {
                        // CSI sequence: ESC [ ... <final byte 0x40..=0x7E>
                        i += 2;
                        while i < len && !(0x40..=0x7E).contains(&bytes[i]) {
                            i += 1;
                        }
                        if i < len {
                            i += 1;
                        }
                        continue;
                    }
                    b']' => {
                        // OSC sequence: ESC ] ... (BEL or ST)
                        i += 2;
                        while i < len {
                            if bytes[i] == 0x07 {
                                i += 1;
                                break;
                            }
                            if bytes[i] == 0x1B && i + 1 < len && bytes[i + 1] == b'\\' {
                                i += 2;
                                break;
                            }
                            i += 1;
                        }
                        continue;
                    }
                    0x40..=0x5F => {
                        i += 2;
                        continue;
                    }
                    _ => {
                        i += 2;
                        continue;
                    }
                }
            } else {
                i += 1;
                continue;
            }
        }
        let ch = text[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn tokenize_terms(text: &str) -> HashSet<String> {
    let lower = text.to_ascii_lowercase();
    let mut terms = HashSet::new();
    let mut current = String::new();

    let flush_chunk = |chunk: &str, set: &mut HashSet<String>| {
        if chunk.len() > 1 && !STOPWORDS.contains(&chunk) {
            set.insert(chunk.to_string());
        }
        for sub in chunk.split(|c| c == '_' || c == '.' || c == '-') {
            if sub.len() > 1 && !STOPWORDS.contains(&sub) {
                set.insert(sub.to_string());
            }
        }
    };

    for ch in lower.chars() {
        if ch.is_ascii_alphanumeric() || ch == '_' || ch == '.' || ch == '-' {
            current.push(ch);
        } else if !current.is_empty() {
            flush_chunk(&current, &mut terms);
            current.clear();
        }
    }
    if !current.is_empty() {
        flush_chunk(&current, &mut terms);
    }
    terms
}

/// Deterministic token-overlap scorer for SKILL.md playbook matching.
#[pyfunction]
pub fn score_skill_match(query: &str, name: &str, description: &str, body: &str) -> i64 {
    let q_terms = tokenize_terms(query);
    if q_terms.is_empty() {
        return 0;
    }
    let q_low = query.trim().to_ascii_lowercase();
    let name_low = name.trim().to_ascii_lowercase();
    let name_terms = tokenize_terms(&name_low);
    let desc_terms = tokenize_terms(description);
    let body_terms = tokenize_terms(body);

    let mut score: i64 = 0;
    if !name_low.is_empty() && !q_low.is_empty() && (name_low.contains(&q_low) || q_low.contains(&name_low)) {
        score += 20;
    }
    score += 12 * (q_terms.intersection(&name_terms).count() as i64);
    score += 6 * (q_terms.intersection(&desc_terms).count() as i64);
    score += 4 * (q_terms.intersection(&body_terms).count() as i64);
    score
}

/// Fast SHA-256 hex digest (first 12 hex chars) for KV-cache prefix stability checks.
#[pyfunction]
pub fn kv_prefix_hash(prefix: &str) -> String {
    if prefix.is_empty() {
        return String::new();
    }
    let mut hasher = Sha256::new();
    hasher.update(prefix.as_bytes());
    let digest = hasher.finalize();
    let mut hex_str = String::with_capacity(12);
    for byte in &digest[..6] {
        hex_str.push_str(&format!("{:02x}", byte));
    }
    hex_str
}

#[pymodule]
fn zelyr_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(redact_secret_text, m)?)?;
    m.add_function(wrap_pyfunction!(strip_ansi_sequences, m)?)?;
    m.add_function(wrap_pyfunction!(score_skill_match, m)?)?;
    m.add_function(wrap_pyfunction!(kv_prefix_hash, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_redact_secret_text_masks_flags_and_assignments() {
        let raw = "python -i --password hunter2 --token=tok_123 TOKEN=abc123 API_KEY=ak_live SECRET=xyz";
        let out = redact_secret_text(raw);
        assert!(!out.contains("hunter2"));
        assert!(!out.contains("tok_123"));
        assert!(!out.contains("abc123"));
        assert!(!out.contains("ak_live"));
        assert!(!out.contains("xyz"));
        assert!(out.contains("--password [REDACTED]"));
        assert!(out.contains("--token=[REDACTED]"));
        assert!(out.contains("TOKEN=[REDACTED]"));
        assert!(out.contains("API_KEY=[REDACTED]"));
        assert!(out.contains("SECRET=[REDACTED]"));
    }

    #[test]
    fn test_strip_ansi_sequences_removes_csi_and_osc() {
        let raw = "\x1b[32mOK\x1b[0m \x1b]0;Title\x07done";
        assert_eq!(strip_ansi_sequences(raw), "OK done");
    }

    #[test]
    fn test_score_skill_match_ranks_name_and_overlap() {
        let high = score_skill_match(
            "check systemd service",
            "systemd-triage",
            "Audit failed systemd services",
            "Run systemctl --failed",
        );
        let low = score_skill_match(
            "check systemd service",
            "disk-cleanup",
            "Clean temporary files",
            "Remove tmp cache",
        );
        assert!(high > low);
        assert_eq!(low, 0);
    }

    #[test]
    fn test_kv_prefix_hash_is_12_hex_chars() {
        let h = kv_prefix_hash("system prompt prefix");
        assert_eq!(h.len(), 12);
        assert!(h.chars().all(|c| c.is_ascii_hexdigit()));
        assert_eq!(kv_prefix_hash(""), "");
    }
}
