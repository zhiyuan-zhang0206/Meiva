//! Command implementations for the single-entrypoint `meiva` CLI binary.

use crate::config::{
    load_host_config, read_token_file, require_browser_port, resolve_host_home, Env, HostConfig,
    MEIVA_TOKEN_FILE_NAME,
};
use crate::http::{percent_encode, send_request, HttpResponse, DEFAULT_TIMEOUT};
use crate::interrupt::NoticeOnCtrlC;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::fs::File;
use std::io::{self, Read, Write};
use std::net::{Ipv4Addr, SocketAddr, UdpSocket};

pub const USER_SEND_OPERATION_PREFIX: &str = "node-send-v2:";

/// Print a command's whole answer and a line end.
fn print_out(text: &str) -> Result<(), String> {
    let mut stdout = io::stdout().lock();
    writeln!(stdout, "{text}")
        .and_then(|()| stdout.flush())
        .map_err(|e| format!("cannot write to stdout: {e}"))
}

fn print_note(text: &str) {
    let _ = writeln!(io::stderr(), "{text}");
}

#[derive(Debug, Clone)]
pub enum AgentTarget {
    Alias(u64),
    Uuid(String),
}

impl AgentTarget {
    pub fn as_path_segment(&self) -> String {
        match self {
            Self::Alias(n) => n.to_string(),
            Self::Uuid(u) => u.clone(),
        }
    }
}

pub fn parse_agent_target(raw: &str) -> Result<AgentTarget, String> {
    if !raw.is_empty() && raw.bytes().all(|b| b.is_ascii_digit()) {
        let n = raw
            .parse::<u64>()
            .map_err(|_| format!("invalid integer agent alias: {raw:?}"))?;
        if n == 0 {
            return Err("agent alias must be >= 1".to_string());
        }
        return Ok(AgentTarget::Alias(n));
    }
    Ok(AgentTarget::Uuid(parse_uuid_v7(raw)?))
}

fn parse_uuid_v7(raw: &str) -> Result<String, String> {
    let hex: String = match raw.len() {
        36 => {
            let b = raw.as_bytes();
            if b[8] != b'-' || b[13] != b'-' || b[18] != b'-' || b[23] != b'-' {
                return Err("expected an integer agent ID or UUIDv7".to_string());
            }
            raw.chars().filter(|c| *c != '-').collect()
        }
        _ => raw.to_string(),
    };
    if hex.len() != 32 || !hex.bytes().all(|c| c.is_ascii_hexdigit()) {
        return Err("expected an integer agent ID or UUIDv7".to_string());
    }
    let mut octets = [0u8; 16];
    for (i, slot) in octets.iter_mut().enumerate() {
        *slot = u8::from_str_radix(&hex[i * 2..i * 2 + 2], 16)
            .map_err(|_| "expected an integer agent ID or UUIDv7".to_string())?;
    }
    if ((octets[6] >> 4) & 0x0f) != 7 || (octets[8] >> 6) != 0b10 {
        return Err("expected an agent UUIDv7".to_string());
    }
    Ok(format!(
        "{:02x}{:02x}{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}",
        octets[0], octets[1], octets[2], octets[3],
        octets[4], octets[5],
        octets[6], octets[7],
        octets[8], octets[9],
        octets[10], octets[11], octets[12], octets[13], octets[14], octets[15],
    ))
}

fn mint_operation_key() -> Result<String, String> {
    let mut bytes = [0u8; 16];
    let mut file =
        File::open("/dev/urandom").map_err(|e| format!("failed to open /dev/urandom: {e}"))?;
    file.read_exact(&mut bytes)
        .map_err(|e| format!("failed to read /dev/urandom: {e}"))?;
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    Ok(format!(
        "{USER_SEND_OPERATION_PREFIX}{:02x}{:02x}{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}",
        bytes[0], bytes[1], bytes[2], bytes[3],
        bytes[4], bytes[5],
        bytes[6], bytes[7],
        bytes[8], bytes[9],
        bytes[10], bytes[11], bytes[12], bytes[13], bytes[14], bytes[15],
    ))
}

fn node_http_error(resp: &HttpResponse) -> String {
    let status = format!("host returned HTTP {}", resp.status);
    if let Ok(Value::Object(obj)) = serde_json::from_slice::<Value>(&resp.body) {
        if let Some(Value::String(reason)) = obj.get("error") {
            return format!("{status}: {reason}");
        }
    }
    status
}

/// The answer to a GET, or why there is none.
fn get(addr: SocketAddr, path: &str, token: Option<&str>) -> Result<HttpResponse, String> {
    let resp = send_request(addr, "GET", path, token, None, DEFAULT_TIMEOUT)
        .map_err(|e| e.display(DEFAULT_TIMEOUT))?;
    if resp.is_success() {
        Ok(resp)
    } else {
        Err(node_http_error(&resp))
    }
}

fn parse_object(body: &[u8]) -> Result<Map<String, Value>, String> {
    match serde_json::from_slice(body) {
        Ok(Value::Object(obj)) => Ok(obj),
        Ok(_) => Err("invalid host response: expected object".to_string()),
        Err(e) => Err(format!("invalid host response: {e}")),
    }
}

struct RosterRow {
    raw: Value,
    alias: Option<u64>,
    agent: String,
    node: String,
    harness: String,
    display_to_user: bool,
    label: Option<String>,
    last_active_at: Option<String>,
    after_turn: String,
}

fn format_after_turn(pending: Option<&Value>) -> Result<String, String> {
    let Some(val) = pending else {
        return Ok("-".to_string());
    };
    if val.is_null() {
        return Ok("-".to_string());
    }
    let Some(obj) = val.as_object() else {
        return Err("pending_runtime must be an object".to_string());
    };
    let harness = obj
        .get("harness")
        .and_then(Value::as_str)
        .ok_or_else(|| "pending_runtime.harness must be a string".to_string())?;
    let mut parts = vec![harness.to_string()];
    if let Some(model) = obj.get("model").and_then(Value::as_str) {
        parts.push(model.to_string());
    }
    if let Some(effort) = obj.get("reasoning_effort").and_then(Value::as_str) {
        parts.push(effort.to_string());
    }
    let base = parts.join(" ");
    match obj.get("problem").and_then(Value::as_str) {
        Some(problem) => {
            let single = problem.split_whitespace().collect::<Vec<_>>().join(" ");
            Ok(format!("{base} ({single})"))
        }
        None => Ok(base),
    }
}

/// Escape tab and line-break control characters so one record stays on one TSV row.
pub fn escape_tsv_field(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for ch in input.chars() {
        match ch {
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            other => out.push(other),
        }
    }
    out
}

fn parse_ascii_digits(raw: &str) -> Option<u32> {
    if raw.is_empty() || !raw.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    raw.parse().ok()
}

fn is_leap_year(year: u32) -> bool {
    (year % 4 == 0 && year % 100 != 0) || year % 400 == 0
}

fn days_in_month(year: u32, month: u32) -> u32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if is_leap_year(year) => 29,
        2 => 28,
        _ => 0,
    }
}

/// Normalize a timezone-aware ISO-8601 timestamp to match Python `datetime.isoformat()`.
pub fn normalize_iso8601_timestamp(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.len() < 20 || !trimmed.is_ascii() {
        return Err("last_active_at must be a timezone-aware ISO-8601 timestamp".to_string());
    }
    let bytes = trimmed.as_bytes();
    let sep = bytes[10];
    if !matches!(sep, b'T' | b't' | b' ')
        || bytes[4] != b'-'
        || bytes[7] != b'-'
        || bytes[13] != b':'
        || bytes[16] != b':'
    {
        return Err("last_active_at must be a timezone-aware ISO-8601 timestamp".to_string());
    }
    let year = parse_ascii_digits(&trimmed[0..4])
        .ok_or_else(|| "invalid year in last_active_at".to_string())?;
    let month = parse_ascii_digits(&trimmed[5..7])
        .ok_or_else(|| "invalid month in last_active_at".to_string())?;
    let day = parse_ascii_digits(&trimmed[8..10])
        .ok_or_else(|| "invalid day in last_active_at".to_string())?;
    let hour = parse_ascii_digits(&trimmed[11..13])
        .ok_or_else(|| "invalid hour in last_active_at".to_string())?;
    let minute = parse_ascii_digits(&trimmed[14..16])
        .ok_or_else(|| "invalid minute in last_active_at".to_string())?;
    let second = parse_ascii_digits(&trimmed[17..19])
        .ok_or_else(|| "invalid second in last_active_at".to_string())?;
    if year == 0
        || !(1..=12).contains(&month)
        || day < 1
        || day > days_in_month(year, month)
        || hour > 23
        || minute > 59
        || second > 59
    {
        return Err("last_active_at timestamp out of range".to_string());
    }
    let rest = &trimmed[19..];
    let (micros, tz_part) = if let Some(after_dot) = rest.strip_prefix('.') {
        let frac_len = after_dot.bytes().take_while(u8::is_ascii_digit).count();
        if frac_len == 0 {
            return Err("invalid fractional seconds in last_active_at".to_string());
        }
        let frac = &after_dot[..frac_len];
        let mut buf = String::with_capacity(6);
        for ch in frac.chars().take(6) {
            buf.push(ch);
        }
        while buf.len() < 6 {
            buf.push('0');
        }
        let micros = buf
            .parse::<u32>()
            .map_err(|_| "invalid fractional seconds in last_active_at".to_string())?;
        (micros, &after_dot[frac_len..])
    } else {
        (0u32, rest)
    };
    let tz_norm = if tz_part == "Z" || tz_part == "z" {
        "+00:00".to_string()
    } else if (tz_part.len() == 6 && tz_part.as_bytes()[3] == b':') || tz_part.len() == 5 {
        let sign = match tz_part.as_bytes()[0] {
            b'+' => '+',
            b'-' => '-',
            _ => return Err("invalid timezone offset in last_active_at".to_string()),
        };
        let tz_h = parse_ascii_digits(&tz_part[1..3])
            .ok_or_else(|| "invalid timezone offset in last_active_at".to_string())?;
        let min_start = if tz_part.len() == 6 { 4 } else { 3 };
        let tz_m = parse_ascii_digits(&tz_part[min_start..min_start + 2])
            .ok_or_else(|| "invalid timezone offset in last_active_at".to_string())?;
        if tz_h > 23 || tz_m > 59 {
            return Err("timezone offset out of range in last_active_at".to_string());
        }
        if tz_h == 0 && tz_m == 0 {
            "+00:00".to_string()
        } else {
            format!("{sign}{tz_h:02}:{tz_m:02}")
        }
    } else {
        return Err("last_active_at must include a timezone offset".to_string());
    };
    if micros == 0 {
        Ok(format!(
            "{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}{tz_norm}"
        ))
    } else {
        Ok(format!(
            "{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}.{micros:06}{tz_norm}"
        ))
    }
}

fn parse_roster_row(raw: &Value) -> Result<RosterRow, String> {
    let Some(obj) = raw.as_object() else {
        return Err("row must be an object".to_string());
    };
    let raw_agent = obj
        .get("agent")
        .and_then(Value::as_str)
        .ok_or_else(|| "agent must be a UUIDv7 string".to_string())?;
    let agent = parse_uuid_v7(raw_agent)?;
    let harness = obj
        .get("harness")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty() && s.len() <= 64)
        .ok_or_else(|| "harness must be a non-empty string".to_string())?
        .to_string();
    let node = obj
        .get("node")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty() && s.len() <= 128)
        .ok_or_else(|| "node must be a non-empty string".to_string())?
        .to_string();
    let display_to_user = obj
        .get("display_to_user")
        .and_then(Value::as_bool)
        .ok_or_else(|| "display_to_user must be a bool".to_string())?;
    let alias = match obj.get("alias") {
        None | Some(Value::Null) => None,
        Some(Value::Number(n)) => Some(
            n.as_u64()
                .filter(|&v| v >= 1)
                .ok_or_else(|| "alias must be a positive integer or null".to_string())?,
        ),
        _ => return Err("alias must be a positive integer or null".to_string()),
    };
    let label = match obj.get("label") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(s.clone()),
        _ => return Err("label must be a string or null".to_string()),
    };
    let last_active_at = match obj.get("last_active_at") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(normalize_iso8601_timestamp(s)?),
        _ => return Err("last_active_at must be a string or null".to_string()),
    };
    let after_turn = format_after_turn(obj.get("pending_runtime"))?;
    Ok(RosterRow {
        raw: raw.clone(),
        alias,
        agent,
        node,
        harness,
        display_to_user,
        label,
        last_active_at,
        after_turn,
    })
}

fn load_context(env: &Env) -> Result<(HostConfig, String), String> {
    let host_home = resolve_host_home(env)?;
    let cfg = load_host_config(&host_home)?;
    let token = read_token_file(&host_home.join(MEIVA_TOKEN_FILE_NAME))?;
    Ok((cfg, token))
}

/// The Host's browser gateway, which listens on loopback only.
fn gateway_addr(cfg: &HostConfig) -> Result<SocketAddr, String> {
    Ok(SocketAddr::from((
        Ipv4Addr::LOCALHOST,
        require_browser_port(cfg)?,
    )))
}

fn fetch_roster(gateway: SocketAddr, token: &str) -> Result<(Vec<RosterRow>, Vec<String>), String> {
    let obj = parse_object(&get(gateway, "/api/agents", Some(token))?.body)?;
    let Some(Value::Array(raw_rows)) = obj.get("agents") else {
        return Err("invalid host response: missing agents array".to_string());
    };
    let mut rows = Vec::with_capacity(raw_rows.len());
    for (idx, raw) in raw_rows.iter().enumerate() {
        match parse_roster_row(raw) {
            Ok(row) => rows.push(row),
            Err(issue) => print_note(&format!("skipped roster row {}: {issue}", idx + 1)),
        }
    }
    let unavailable = obj
        .get("unavailable_hosts")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(ToString::to_string)
                .collect()
        })
        .unwrap_or_default();
    Ok((rows, unavailable))
}

fn row_matches_query(row: &RosterRow, query_lower: &str) -> bool {
    if query_lower.is_empty() {
        return true;
    }
    let haystack = format!(
        "{}\t{}\t{}\t{}\t{}\t{}",
        alias_text(row),
        row.agent,
        row.node,
        row.harness,
        yes_no(row.display_to_user),
        label_text(row)
    )
    .to_lowercase();
    haystack.contains(query_lower)
}

fn alias_text(row: &RosterRow) -> String {
    row.alias.map_or_else(|| "-".to_string(), |n| n.to_string())
}

fn label_text(row: &RosterRow) -> &str {
    row.label
        .as_deref()
        .filter(|s| !s.is_empty())
        .unwrap_or("-")
}

fn yes_no(value: bool) -> &'static str {
    if value {
        "yes"
    } else {
        "no"
    }
}

pub fn cmd_agents_ls(
    env: &Env,
    query: &str,
    limit: Option<usize>,
    as_json: bool,
) -> Result<i32, String> {
    if limit == Some(0) {
        return Err("Node agent list --limit must be at least 1".to_string());
    }
    let (cfg, token) = load_context(env)?;
    let (rows, unavailable) = fetch_roster(gateway_addr(&cfg)?, &token)?;
    let query_lower = query.to_lowercase();
    let selected: Vec<&RosterRow> = rows
        .iter()
        .filter(|row| row_matches_query(row, &query_lower))
        .collect();
    let shown = &selected[..selected.len().min(limit.unwrap_or(usize::MAX))];

    if as_json {
        let out = json!({
            "agents": shown.iter().map(|r| r.raw.clone()).collect::<Vec<_>>(),
            "unavailable_hosts": unavailable,
        });
        print_out(&format!("{out:#}"))?;
        return Ok(0);
    }
    let mut lines =
        vec!["alias\tuuid\tnode\tharness\tvisible\tlabel\tlast_active_at\tafter_turn".to_string()];
    lines.extend(shown.iter().map(|row| {
        [
            alias_text(row),
            row.agent.clone(),
            escape_tsv_field(&row.node),
            escape_tsv_field(&row.harness),
            yes_no(row.display_to_user).to_string(),
            escape_tsv_field(label_text(row)),
            row.last_active_at
                .clone()
                .unwrap_or_else(|| "-".to_string()),
            escape_tsv_field(&row.after_turn),
        ]
        .join("\t")
    }));
    print_out(&lines.join("\n"))?;
    for node in &unavailable {
        print_note(&format!("incomplete: {node}"));
    }
    if shown.len() < selected.len() {
        print_note(&format!(
            "{} more agent(s); raise --limit or narrow --query",
            selected.len() - shown.len()
        ));
    }
    Ok(0)
}

pub fn cmd_agents_status(env: &Env, target: &AgentTarget, as_json: bool) -> Result<i32, String> {
    let (cfg, token) = load_context(env)?;
    let gateway = gateway_addr(&cfg)?;
    let (rows, unavailable) = fetch_roster(gateway, &token)?;
    let matched = rows.iter().find(|row| match target {
        AgentTarget::Alias(n) => row.alias == Some(*n),
        AgentTarget::Uuid(u) => row.agent == *u,
    });
    let Some(row) = matched else {
        for node in &unavailable {
            print_note(&format!("incomplete: {node}"));
        }
        return Err(format!("no agent matches {}", target.as_path_segment()));
    };
    let path = format!("/api/agents/{}/timeline?limit=1", row.agent);
    let page = get(gateway, &path, Some(&token)).and_then(|resp| parse_object(&resp.body));
    let run_field = |key: &str| {
        page.as_ref()
            .ok()
            .and_then(|page| page.get(key))
            .cloned()
            .unwrap_or(Value::Null)
    };
    let run_fields = ["run_status", "active_turn_id", "head_seq"].map(|key| (key, run_field(key)));
    if as_json {
        let mut obj = row.raw.as_object().cloned().unwrap_or_default();
        for (key, value) in run_fields {
            obj.insert(key.to_string(), value);
        }
        print_out(&format!("{:#}", Value::Object(obj)))?;
    } else {
        let mut lines = vec![
            format!("alias: {}", alias_text(row)),
            format!("uuid: {}", row.agent),
            format!("node: {}", row.node),
            format!("harness: {}", row.harness),
            format!("visible: {}", yes_no(row.display_to_user)),
            format!("label: {}", label_text(row)),
            format!(
                "last_active_at: {}",
                row.last_active_at.as_deref().unwrap_or("-")
            ),
            format!("after_turn: {}", row.after_turn),
        ];
        lines.extend(
            run_fields.map(|(key, value)| format!("{key}: {}", value.as_str().unwrap_or("-"))),
        );
        print_out(&lines.join("\n"))?;
    }
    match page {
        Ok(_) => Ok(0),
        Err(reason) => Err(format!("the run status is missing: {reason}")),
    }
}

fn is_nonneg_decimal(s: &str) -> bool {
    s == "0" || (!s.is_empty() && !s.starts_with('0') && s.bytes().all(|b| b.is_ascii_digit()))
}

fn is_pos_decimal(s: &str) -> bool {
    !s.is_empty() && !s.starts_with('0') && s.bytes().all(|b| b.is_ascii_digit())
}

pub fn cmd_agents_timeline(
    env: &Env,
    target: &AgentTarget,
    after: Option<&str>,
    before: Option<&str>,
    limit: Option<usize>,
) -> Result<i32, String> {
    if after.is_some() && before.is_some() {
        return Err("--after and --before are mutually exclusive".to_string());
    }
    if let Some(a) = after {
        if !is_nonneg_decimal(a) {
            return Err(format!("invalid --after cursor: {a:?}"));
        }
    }
    if let Some(b) = before {
        if !is_pos_decimal(b) {
            return Err(format!("invalid --before cursor: {b:?}"));
        }
    }
    if limit == Some(0) {
        return Err("--limit must be at least 1".to_string());
    }
    let (cfg, token) = load_context(env)?;
    let mut query = Vec::new();
    if let Some(a) = after {
        query.push(format!("after_seq={}", percent_encode(a)));
    }
    if let Some(b) = before {
        query.push(format!("before_seq={}", percent_encode(b)));
    }
    if let Some(lim) = limit {
        query.push(format!("limit={lim}"));
    }
    let qs = if query.is_empty() {
        String::new()
    } else {
        format!("?{}", query.join("&"))
    };
    let path = format!("/api/agents/{}/timeline{qs}", target.as_path_segment());
    let resp = get(gateway_addr(&cfg)?, &path, Some(&token))?;
    let obj = parse_object(&resp.body)?;
    if !obj.contains_key("head_seq")
        || !obj.contains_key("items")
        || !obj.contains_key("run_status")
    {
        return Err("invalid timeline response payload".to_string());
    }
    let text = String::from_utf8(resp.body).map_err(|e| format!("invalid UTF-8 response: {e}"))?;
    print_out(&text)?;
    Ok(0)
}

/// The receipt for the operation `key`, as the Host wrote it.
fn receipt_for(key: &str, resp: HttpResponse) -> Result<String, String> {
    if !resp.is_success() {
        return Err(node_http_error(&resp));
    }
    let text = String::from_utf8(resp.body).map_err(|e| format!("invalid UTF-8 response: {e}"))?;
    let receipt: Value =
        serde_json::from_str(&text).map_err(|e| format!("invalid host response: {e}"))?;
    if receipt.get("operation_key").and_then(Value::as_str) != Some(key) {
        return Err("host returned a receipt for another operation".to_string());
    }
    Ok(text)
}

pub fn cmd_agents_send(
    env: &Env,
    target: &AgentTarget,
    content: &str,
    queue: bool,
    client_message_id: Option<&str>,
    new_operation: bool,
) -> Result<i32, String> {
    let key = match client_message_id {
        Some(id) => id.to_string(),
        None if new_operation => mint_operation_key()?,
        None => {
            return Err(
                "supply --new-operation for a new Node chat or --client-message-id to retry"
                    .to_string(),
            )
        }
    };
    let (cfg, token) = load_context(env)?;
    let gateway = gateway_addr(&cfg)?;
    let delivery = if queue { "queue" } else { "steer" };
    let body = serde_json::to_vec(&json!({
        "operation_key": key,
        "content": content,
        "delivery": delivery,
    }))
    .map_err(|e| e.to_string())?;
    let path = format!("/api/agents/{}/inbox", target.as_path_segment());
    let how_to_retry = client_message_id.is_none().then(|| {
        format!(
            "meiva agents: the message may or may not have arrived; to try again without a second one, use --client-message-id {key}"
        )
    });
    let on_ctrl_c = how_to_retry
        .as_ref()
        .map(|notice| NoticeOnCtrlC::new(format!("\n{notice}\n")));
    let answer = send_request(
        gateway,
        "POST",
        &path,
        Some(&token),
        Some(&body),
        DEFAULT_TIMEOUT,
    )
    .map_err(|e| e.display(DEFAULT_TIMEOUT));
    // Only a receipt says the message arrived, and only a 4xx says it did not.
    let refused = matches!(&answer, Ok(resp) if (400..500).contains(&resp.status));
    let receipt = answer.and_then(|resp| receipt_for(&key, resp));
    if let Some(notice) = how_to_retry.filter(|_| receipt.is_err() && !refused) {
        print_note(&notice);
    }
    drop(on_ctrl_c);
    print_out(&receipt?)?;
    Ok(0)
}

fn probe_healthz(cfg: &HostConfig) -> Value {
    let Ok(gateway) = gateway_addr(cfg) else {
        return json!({ "ok": false, "error": "deploy.browser_port not configured" });
    };
    match send_request(gateway, "GET", "/healthz", None, None, DEFAULT_TIMEOUT) {
        Ok(resp) if resp.is_success() => match parse_object(&resp.body) {
            Ok(health) => Value::Object(health),
            Err(reason) => json!({ "ok": false, "status": resp.status, "error": reason }),
        },
        Ok(resp) => json!({ "ok": false, "status": resp.status }),
        Err(err) => json!({ "ok": false, "error": err.display(DEFAULT_TIMEOUT) }),
    }
}

/// What `meiva-root` says of itself, or null; `command` then tells the user why.
fn probe_root_status(command: &str, addr: SocketAddr, token: &str) -> Value {
    // The token travels in the clear, so it goes to this machine only. While the peer network is
    // down its address is not ours, and a connection would leave through the default route.
    let status = UdpSocket::bind((addr.ip(), 0))
        .map_err(|e| format!("{} is not an address of this machine: {e}", addr.ip()))
        .and_then(|_| get(addr, "/root/v1/status", Some(token)))
        .and_then(|resp| parse_object(&resp.body));
    match status {
        Ok(status) => Value::Object(status),
        Err(reason) => {
            print_note(&format!("{command}: meiva-root at {addr}: {reason}"));
            Value::Null
        }
    }
}

pub fn cmd_status(env: &Env, as_json: bool) -> Result<i32, String> {
    let (cfg, token) = load_context(env)?;
    let health = probe_healthz(&cfg);
    let root = probe_root_status("meiva status", cfg.root_addr, &token);
    let host_ok = health.get("ok").and_then(Value::as_bool) == Some(true);
    let root_ok = !root.is_null();
    if as_json {
        let out = json!({
            "node": cfg.node,
            "browser_port": cfg.browser_port,
            "root_port": cfg.root_addr.port(),
            "host_health": health,
            "root_status": root,
        });
        print_out(&format!("{out:#}"))?;
    } else {
        let sha = health.get("sha").and_then(Value::as_str).unwrap_or("-");
        let mut lines = vec![format!(
            "node={} host_healthy={} sha={} root_reachable={}",
            cfg.node, host_ok, sha, root_ok
        )];
        if let Some(obj) = root.as_object() {
            let current = obj
                .get("current_release")
                .and_then(Value::as_str)
                .unwrap_or("-");
            let previous = obj
                .get("previous_release")
                .and_then(Value::as_str)
                .unwrap_or("-");
            let web_healthy = obj
                .get("web_healthy")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let bridges = obj
                .get("bridges")
                .and_then(Value::as_array)
                .map_or(0, Vec::len);
            lines.push(format!(
                "  current={current} previous={previous} web_healthy={web_healthy} bridges={bridges}"
            ));
            if let Some(degraded) = obj.get("degraded").and_then(Value::as_array) {
                lines.extend(
                    degraded
                        .iter()
                        .filter_map(Value::as_str)
                        .map(|line| format!("  does not work: {line}")),
                );
            }
        }
        print_out(&lines.join("\n"))?;
    }
    Ok(if host_ok || root_ok { 0 } else { 1 })
}

/// Every machine of `host.json`. What the Host did not say is null, `-` in the table.
pub fn cmd_machines(env: &Env, as_json: bool) -> Result<i32, String> {
    let (cfg, token) = load_context(env)?;
    let root = probe_root_status("meiva machines", cfg.root_addr, &token);
    let roster = gateway_addr(&cfg).and_then(|gateway| fetch_roster(gateway, &token));
    let agents_on = |node: &str| {
        let (rows, _) = roster.as_ref().ok()?;
        Some(rows.iter().filter(|row| row.node == node).count())
    };
    let reachable = |node: &String| {
        let (_, unavailable) = roster.as_ref().ok()?;
        Some(!unavailable.contains(node))
    };
    let mut nodes: BTreeMap<String, Value> = BTreeMap::new();
    nodes.insert(
        cfg.node.clone(),
        json!({
            "node": cfg.node,
            "role": "local",
            "endpoint": format!("http://{}", cfg.root_addr),
            "host_healthy": root.get("host_healthy").and_then(Value::as_bool),
            "agents": agents_on(&cfg.node),
            "reachable": reachable(&cfg.node),
        }),
    );
    for (peer_node, endpoint) in &cfg.peer_endpoints {
        if peer_node == &cfg.node {
            continue;
        }
        nodes.insert(
            peer_node.clone(),
            json!({
                "node": peer_node,
                "role": "peer",
                "endpoint": endpoint,
                "agents": agents_on(peer_node),
                "reachable": reachable(peer_node),
            }),
        );
    }
    if as_json {
        let out = json!({
            "machines": nodes.into_values().collect::<Vec<_>>(),
            "unavailable_hosts": roster.as_ref().ok().map(|(_, unavailable)| unavailable),
        });
        print_out(&format!("{out:#}"))?;
    } else {
        let mut lines = vec!["NODE\tROLE\tREACHABLE\tAGENTS\tENDPOINT".to_string()];
        lines.extend(nodes.values().map(|machine| {
            let text = |key: &str| machine[key].as_str().unwrap_or("-").to_string();
            [
                text("node"),
                text("role"),
                machine["reachable"]
                    .as_bool()
                    .map_or("-", yes_no)
                    .to_string(),
                machine["agents"]
                    .as_u64()
                    .map_or_else(|| "-".to_string(), |n| n.to_string()),
                text("endpoint"),
            ]
            .join("\t")
        }));
        print_out(&lines.join("\n"))?;
    }
    roster.map(|_| 0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    #[test]
    fn iso8601_normalization_matches_python_isoformat() {
        for (input, expected) in [
            ("2026-12-25T08:00:00Z", "2026-12-25T08:00:00+00:00"),
            ("2026-12-25T08:00:00z", "2026-12-25T08:00:00+00:00"),
            ("2026-12-25T08:00:00+00:00", "2026-12-25T08:00:00+00:00"),
            ("2026-12-25T08:00:00-00:00", "2026-12-25T08:00:00+00:00"),
            ("2026-12-25T08:00:00+0000", "2026-12-25T08:00:00+00:00"),
            ("2026-12-25T16:00:00+08:00", "2026-12-25T16:00:00+08:00"),
            ("2026-12-25T16:00:00+0800", "2026-12-25T16:00:00+08:00"),
            ("2026-12-25T08:00:00.1Z", "2026-12-25T08:00:00.100000+00:00"),
            ("2026-12-25T08:00:00.000Z", "2026-12-25T08:00:00+00:00"),
            (
                "2026-12-25T08:00:00.123456Z",
                "2026-12-25T08:00:00.123456+00:00",
            ),
            (
                "2026-12-25T08:00:00.123456789Z",
                "2026-12-25T08:00:00.123456+00:00",
            ),
            ("2026-12-25 08:00:00Z", "2026-12-25T08:00:00+00:00"),
            ("2024-02-29T00:00:00Z", "2024-02-29T00:00:00+00:00"),
        ] {
            assert_eq!(
                normalize_iso8601_timestamp(input).unwrap(),
                expected,
                "{input}"
            );
        }
        for bad in [
            "2026-12-25T08:00:00",
            "2026-02-29T08:00:00Z",
            "0000-01-01T00:00:00Z",
            "2026-12-25T24:00:00Z",
            "2026-12-25T08:00:00.",
            "not-a-timestamp",
        ] {
            assert!(normalize_iso8601_timestamp(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn roster_row_rejects_zero_alias() {
        let raw = json!({
            "agent": "0198c1a0-0000-7000-8000-000000000001",
            "harness": "meiva",
            "node": "demo",
            "display_to_user": true,
            "alias": 0,
            "label": "",
            "last_active_at": null
        });
        assert!(parse_roster_row(&raw).is_err());
    }

    proptest! {
        #[test]
        fn escape_tsv_field_never_emits_delimiters_and_preserves_unicode(s in "[\\PC\\t\\n\\r]{0,128}") {
            let escaped = escape_tsv_field(&s);
            prop_assert!(!escaped.contains('\t'));
            prop_assert!(!escaped.contains('\n'));
            prop_assert!(!escaped.contains('\r'));
            if !s.contains('\t') && !s.contains('\n') && !s.contains('\r') {
                prop_assert_eq!(escaped, s);
            }
        }

        #[test]
        fn iso8601_roundtrips_z_and_utc_offset(
            year in 1u32..=9999,
            month in 1u32..=12,
            day in 1u32..=28,
            hour in 0u32..=23,
            minute in 0u32..=59,
            second in 0u32..=59,
            frac in prop_oneof![Just(String::new()), "[0-9]{1,9}"],
        ) {
            let frac_part = if frac.is_empty() { String::new() } else { format!(".{frac}") };
            let z = format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}{frac_part}Z");
            let off = format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}{frac_part}+00:00");
            let nz = normalize_iso8601_timestamp(&z).unwrap();
            let no = normalize_iso8601_timestamp(&off).unwrap();
            prop_assert_eq!(&nz, &no);
            prop_assert!(nz.ends_with("+00:00"));
        }
    }
}
