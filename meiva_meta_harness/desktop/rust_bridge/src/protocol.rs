//! Pure newline-delimited MCP JSON-RPC 2.0 handler and camelCase wire normalization.
//! Mirrors `meiva_meta_harness/desktop/mcp_socket_bridge.py` verbatim.

use serde_json::{json, Map, Value};

pub const HANDSHAKE_PROTOCOL_VERSIONS: &[&str] =
    &["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"];
pub const LATEST_HANDSHAKE_VERSION: &str = "2025-11-25";

pub const JSONRPC_PARSE_ERROR: i64 = -32700;
pub const JSONRPC_INVALID_REQUEST: i64 = -32600;
pub const JSONRPC_METHOD_NOT_FOUND: i64 = -32601;
pub const JSONRPC_INVALID_PARAMS: i64 = -32602;
pub const JSONRPC_INTERNAL_ERROR: i64 = -32603;

const TOOL_KEY_ALIASES: &[(&str, &str)] = &[
    ("input_schema", "inputSchema"),
    ("output_schema", "outputSchema"),
];
const CALL_RESULT_KEY_ALIASES: &[(&str, &str)] = &[
    ("is_error", "isError"),
    ("structured_content", "structuredContent"),
];
const CONTENT_BLOCK_KEY_ALIASES: &[(&str, &str)] = &[("mime_type", "mimeType")];

pub trait DaemonCaller {
    fn call(&mut self, payload: Map<String, Value>) -> Result<Value, String>;
}

fn rename_keys(obj: &mut Map<String, Value>, aliases: &[(&str, &str)]) {
    for &(snake, camel) in aliases {
        if let Some(value) = obj.remove(snake) {
            if !obj.contains_key(camel) {
                obj.insert(camel.to_string(), value);
            }
        }
    }
}

pub fn normalize_tool(mut tool: Map<String, Value>) -> Value {
    rename_keys(&mut tool, TOOL_KEY_ALIASES);
    if !matches!(tool.get("inputSchema"), Some(Value::Object(_))) {
        tool.insert("inputSchema".to_string(), json!({ "type": "object" }));
    }
    Value::Object(tool)
}

fn normalize_content_block(block: Value) -> Value {
    let Value::Object(mut map) = block else {
        return block;
    };
    rename_keys(&mut map, CONTENT_BLOCK_KEY_ALIASES);
    if let Some(Value::Object(mut resource)) = map.remove("resource") {
        rename_keys(&mut resource, CONTENT_BLOCK_KEY_ALIASES);
        map.insert("resource".to_string(), Value::Object(resource));
    }
    Value::Object(map)
}

pub fn normalize_tool_result(mut result: Map<String, Value>) -> Value {
    rename_keys(&mut result, CALL_RESULT_KEY_ALIASES);
    if let Some(Value::Array(blocks)) = result.remove("content") {
        let normalized = blocks.into_iter().map(normalize_content_block).collect();
        result.insert("content".to_string(), Value::Array(normalized));
    }
    Value::Object(result)
}

fn jsonrpc_result(req_id: Value, result: Value) -> Value {
    json!({ "jsonrpc": "2.0", "id": req_id, "result": result })
}

fn jsonrpc_error(req_id: Value, code: i64, message: impl Into<String>) -> Value {
    json!({
        "jsonrpc": "2.0",
        "id": req_id,
        "error": { "code": code, "message": message.into() }
    })
}

fn is_valid_id(value: &Value) -> bool {
    match value {
        Value::Null | Value::String(_) => true,
        Value::Number(n) => n.is_i64() || n.is_u64(),
        _ => false,
    }
}

fn negotiate_protocol(params: Option<&Value>) -> &'static str {
    if let Some(Value::Object(map)) = params {
        if let Some(Value::String(requested)) = map.get("protocolVersion") {
            if let Some(&matched) = HANDSHAKE_PROTOCOL_VERSIONS
                .iter()
                .find(|&&v| v == requested.as_str())
            {
                return matched;
            }
        }
    }
    LATEST_HANDSHAKE_VERSION
}

fn handle_tools_list(req_id: Value, server_name: &str, caller: &mut dyn DaemonCaller) -> Value {
    let mut payload = Map::new();
    payload.insert(
        "method".to_string(),
        Value::String("list_tools".to_string()),
    );
    let tools = match caller.call(payload) {
        Ok(value) => value,
        Err(msg) => return jsonrpc_error(req_id, JSONRPC_INTERNAL_ERROR, msg),
    };
    let Value::Array(items) = tools else {
        return jsonrpc_error(
            req_id,
            JSONRPC_INTERNAL_ERROR,
            format!(
                "the {server_name} daemon answered list_tools with something other than a list"
            ),
        );
    };
    let mut normalized_tools = Vec::with_capacity(items.len());
    for item in items {
        let Value::Object(map) = item else {
            return jsonrpc_error(
                req_id,
                JSONRPC_INTERNAL_ERROR,
                format!(
                    "the {server_name} daemon answered list_tools with something other than a list"
                ),
            );
        };
        normalized_tools.push(normalize_tool(map));
    }
    jsonrpc_result(req_id, json!({ "tools": normalized_tools }))
}

fn handle_tools_call(
    req_id: Value,
    params: Option<&Value>,
    server_name: &str,
    caller: &mut dyn DaemonCaller,
) -> Value {
    let Some(Value::Object(map)) = params else {
        return jsonrpc_error(
            req_id,
            JSONRPC_INVALID_PARAMS,
            "Invalid params: expected object",
        );
    };
    let Some(Value::String(tool_name)) = map.get("name") else {
        return jsonrpc_error(
            req_id,
            JSONRPC_INVALID_PARAMS,
            "Invalid params: missing tool name",
        );
    };
    if tool_name.is_empty() {
        return jsonrpc_error(
            req_id,
            JSONRPC_INVALID_PARAMS,
            "Invalid params: missing tool name",
        );
    }
    let args = match map.get("arguments") {
        None | Some(Value::Null) => Value::Object(Map::new()),
        Some(Value::Object(obj)) => Value::Object(obj.clone()),
        _ => {
            return jsonrpc_error(
                req_id,
                JSONRPC_INVALID_PARAMS,
                "Invalid params: arguments must be an object",
            );
        }
    };
    let mut payload = Map::new();
    payload.insert("method".to_string(), Value::String("call_tool".to_string()));
    payload.insert("tool".to_string(), Value::String(tool_name.clone()));
    payload.insert("args".to_string(), args);

    let result = match caller.call(payload) {
        Ok(value) => value,
        Err(msg) => return jsonrpc_error(req_id, JSONRPC_INTERNAL_ERROR, msg),
    };
    let Value::Object(result_map) = result else {
        return jsonrpc_error(
            req_id,
            JSONRPC_INTERNAL_ERROR,
            format!(
                "the {server_name} daemon answered call_tool with something other than an object"
            ),
        );
    };
    jsonrpc_result(req_id, normalize_tool_result(result_map))
}

/// Handle one newline-delimited MCP JSON-RPC message; returns `None` for notifications.
pub fn handle_jsonrpc_line(
    raw_line: &[u8],
    server_name: &str,
    caller: &mut dyn DaemonCaller,
) -> Option<Value> {
    let parsed: Value = match serde_json::from_slice(raw_line) {
        Ok(val) => val,
        Err(err) => {
            return Some(jsonrpc_error(
                Value::Null,
                JSONRPC_PARSE_ERROR,
                format!("Parse error: {err}"),
            ));
        }
    };
    let Value::Object(mut obj) = parsed else {
        return Some(jsonrpc_error(
            Value::Null,
            JSONRPC_INVALID_REQUEST,
            "Invalid Request: expected object",
        ));
    };
    let req_id = obj.remove("id")?;
    if !is_valid_id(&req_id) {
        return Some(jsonrpc_error(
            Value::Null,
            JSONRPC_INVALID_REQUEST,
            "Invalid Request: bad id",
        ));
    }
    let Some(Value::String(method)) = obj.get("method") else {
        return Some(jsonrpc_error(
            req_id,
            JSONRPC_INVALID_REQUEST,
            "Invalid Request: missing method",
        ));
    };
    let params = obj.get("params");
    match method.as_str() {
        "initialize" => Some(jsonrpc_result(
            req_id,
            json!({
                "protocolVersion": negotiate_protocol(params),
                "capabilities": { "tools": { "listChanged": false } },
                "serverInfo": { "name": server_name, "version": "1.0.0" }
            }),
        )),
        "ping" => Some(jsonrpc_result(req_id, json!({}))),
        "tools/list" => Some(handle_tools_list(req_id, server_name, caller)),
        "tools/call" => Some(handle_tools_call(req_id, params, server_name, caller)),
        other => Some(jsonrpc_error(
            req_id,
            JSONRPC_METHOD_NOT_FOUND,
            format!("Method not found: {other}"),
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    struct FakeCaller {
        replies: Vec<Result<Value, String>>,
        seen: Vec<Map<String, Value>>,
    }

    impl DaemonCaller for FakeCaller {
        fn call(&mut self, payload: Map<String, Value>) -> Result<Value, String> {
            self.seen.push(payload);
            self.replies.remove(0)
        }
    }

    #[test]
    fn handshake_ping_and_notification() {
        let mut caller = FakeCaller {
            replies: vec![],
            seen: vec![],
        };
        let init = handle_jsonrpc_line(
            br#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}"#,
            "chrome",
            &mut caller,
        )
        .unwrap();
        assert_eq!(init["result"]["protocolVersion"], "2025-06-18");
        assert_eq!(init["result"]["serverInfo"]["name"], "chrome");

        let unknown_ver = handle_jsonrpc_line(
            br#"{"jsonrpc":"2.0","id":2,"method":"initialize","params":{"protocolVersion":"2099-01-01"}}"#,
            "chrome",
            &mut caller,
        )
        .unwrap();
        assert_eq!(unknown_ver["result"]["protocolVersion"], "2025-11-25");

        assert!(handle_jsonrpc_line(
            br#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#,
            "chrome",
            &mut caller,
        )
        .is_none());

        let ping = handle_jsonrpc_line(
            br#"{"jsonrpc":"2.0","id":3,"method":"ping"}"#,
            "chrome",
            &mut caller,
        )
        .unwrap();
        assert_eq!(ping, json!({"jsonrpc":"2.0","id":3,"result":{}}));
    }

    #[test]
    fn normalizes_snake_case_and_preserves_camel_case() {
        let mut caller = FakeCaller {
            replies: vec![
                Ok(json!([
                    {"name": "legacy", "input_schema": {"type": "object", "properties": {}}, "output_schema": {"type": "object"}},
                    {"name": "camel", "inputSchema": {"title": "keep"}, "input_schema": {"title": "drop"}, "outputSchema": {"title": "ok"}, "output_schema": {"title": "no"}},
                    {"name": "bare"}
                ])),
                Ok(json!({
                    "content": [
                        {"type": "image", "data": "AA==", "mime_type": "image/png"},
                        {"type": "image", "data": "AA==", "mimeType": "image/jpeg", "mime_type": "image/png"},
                        {"type": "resource", "resource": {"uri": "file:///x", "mime_type": "text/plain"}}
                    ],
                    "is_error": true,
                    "structured_content": {"ok": false}
                })),
            ],
            seen: vec![],
        };
        let list = handle_jsonrpc_line(
            br#"{"jsonrpc":"2.0","id":1,"method":"tools/list"}"#,
            "computer_use",
            &mut caller,
        )
        .unwrap();
        let tools = list["result"]["tools"].as_array().unwrap();
        assert!(tools[0].get("input_schema").is_none());
        assert_eq!(
            tools[0]["inputSchema"],
            json!({"type": "object", "properties": {}})
        );
        assert_eq!(tools[0]["outputSchema"], json!({"type": "object"}));
        assert_eq!(tools[1]["inputSchema"], json!({"title": "keep"}));
        assert_eq!(tools[1]["outputSchema"], json!({"title": "ok"}));
        assert_eq!(tools[2]["inputSchema"], json!({"type": "object"}));

        let call = handle_jsonrpc_line(
            br#"{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"snap"}}"#,
            "computer_use",
            &mut caller,
        )
        .unwrap();
        let res = &call["result"];
        assert!(res.get("is_error").is_none());
        assert!(res.get("structured_content").is_none());
        assert_eq!(res["isError"], true);
        assert_eq!(res["structuredContent"], json!({"ok": false}));
        assert_eq!(res["content"][0]["mimeType"], "image/png");
        assert!(res["content"][0].get("mime_type").is_none());
        assert_eq!(res["content"][1]["mimeType"], "image/jpeg");
        assert_eq!(res["content"][2]["resource"]["mimeType"], "text/plain");
        assert!(res["content"][2]["resource"].get("mime_type").is_none());
    }

    #[test]
    fn error_codes_match_python_bridge() {
        let mut caller = FakeCaller {
            replies: vec![Err("daemon refused".to_string())],
            seen: vec![],
        };
        let parse_err = handle_jsonrpc_line(b"{bad", "chrome", &mut caller).unwrap();
        assert_eq!(parse_err["error"]["code"], JSONRPC_PARSE_ERROR);

        let non_obj = handle_jsonrpc_line(b"[1,2]", "chrome", &mut caller).unwrap();
        assert_eq!(non_obj["error"]["code"], JSONRPC_INVALID_REQUEST);

        let bad_id =
            handle_jsonrpc_line(br#"{"id":true,"method":"ping"}"#, "chrome", &mut caller).unwrap();
        assert_eq!(bad_id["error"]["code"], JSONRPC_INVALID_REQUEST);

        let float_id =
            handle_jsonrpc_line(br#"{"id":1.5,"method":"ping"}"#, "chrome", &mut caller).unwrap();
        assert_eq!(float_id["error"]["code"], JSONRPC_INVALID_REQUEST);

        let unknown =
            handle_jsonrpc_line(br#"{"id":4,"method":"nope"}"#, "chrome", &mut caller).unwrap();
        assert_eq!(unknown["error"]["code"], JSONRPC_METHOD_NOT_FOUND);

        let missing_name = handle_jsonrpc_line(
            br#"{"id":5,"method":"tools/call","params":{"arguments":{}}}"#,
            "chrome",
            &mut caller,
        )
        .unwrap();
        assert_eq!(missing_name["error"]["code"], JSONRPC_INVALID_PARAMS);

        let daemon_err = handle_jsonrpc_line(
            br#"{"id":6,"method":"tools/call","params":{"name":"boom"}}"#,
            "chrome",
            &mut caller,
        )
        .unwrap();
        assert_eq!(daemon_err["error"]["code"], JSONRPC_INTERNAL_ERROR);
        assert_eq!(daemon_err["error"]["message"], "daemon refused");
    }
}
