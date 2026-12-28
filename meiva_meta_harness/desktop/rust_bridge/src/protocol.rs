//! Pure newline-delimited MCP JSON-RPC 2.0 handler and camelCase wire normalization.
//! Mirrors `meiva_meta_harness/desktop/mcp_socket_bridge.py`.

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

/// The `id` of a request that is unreadable only for `\\uD83D`-like escapes without their other half.
///
/// JavaScript clients write these when they cut a string inside an emoji. Without the id the client
/// would never learn that its request failed. `Some(None)` is a notification, which gets no answer.
fn id_beside_lone_surrogates(raw_line: &[u8]) -> Option<Option<Value>> {
    let text = std::str::from_utf8(raw_line).ok()?;
    let mut readable = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(at) = rest.find('\\') {
        readable.push_str(&rest[..at]);
        rest = &rest[at..];
        let len = match (utf16_escape(rest), rest.get(6..).and_then(utf16_escape)) {
            (Some(0xD800..=0xDBFF), Some(0xDC00..=0xDFFF)) => 12,
            (Some(0xD800..=0xDFFF), _) => {
                readable.push('\u{FFFD}');
                rest = &rest[6..];
                continue;
            }
            (Some(_), _) => 6,
            (None, _) => 1 + rest[1..].chars().next()?.len_utf8(),
        };
        readable.push_str(&rest[..len]);
        rest = &rest[len..];
    }
    readable.push_str(rest);
    let Ok(Value::Object(mut obj)) = serde_json::from_str(&readable) else {
        return None;
    };
    Some(
        obj.remove("id")
            .map(|id| if is_valid_id(&id) { id } else { Value::Null }),
    )
}

/// The code unit of the `\\uXXXX` escape that `text` begins with.
fn utf16_escape(text: &str) -> Option<u16> {
    let digits = text.strip_prefix("\\u")?.get(..4)?;
    if !digits.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    u16::from_str_radix(digits, 16).ok()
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
            let req_id = match id_beside_lone_surrogates(raw_line) {
                Some(found) => found?,
                None => Value::Null,
            };
            return Some(jsonrpc_error(
                req_id,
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
    fn a_request_cut_inside_an_emoji_fails_under_its_own_id() {
        let mut caller = FakeCaller {
            replies: vec![Ok(json!({"content": []}))],
            seen: vec![],
        };
        let mut handle = |text: &str| {
            let line = format!(
                r#"{{"id":"a\\u\ud83d\ude00","method":"tools/call","params":{{"name":"type","arguments":{{"text":"{text}"}}}}}}"#
            );
            handle_jsonrpc_line(line.as_bytes(), "chrome", &mut caller).unwrap()
        };
        for cut in [
            r"cut \ud83d",
            r"\ude00 cut",
            r"\ud83d\ud83d\ude00",
            r"\ud83d\n",
        ] {
            let reply = handle(cut);
            assert_eq!(reply["error"]["code"], JSONRPC_PARSE_ERROR, "{cut}");
            assert_eq!(reply["id"], "a\\u\u{1f600}", "{cut}");
        }
        assert_eq!(
            handle(r"\\ud83d whole \ud83d\ude00")["result"]["content"],
            json!([])
        );

        let mut refuse = |line: &str| handle_jsonrpc_line(line.as_bytes(), "chrome", &mut caller);
        assert!(refuse(r#"{"method":"notifications/x","params":"\ud83d"}"#).is_none());
        for broken in [
            r#"{"id":1,"x":"\ud83d"#,
            r#"{"id":1,"x":"\ud83d\"#,
            r#"{"id":[],"x":"\ud83d"}"#,
        ] {
            assert_eq!(refuse(broken).unwrap()["id"], Value::Null, "{broken}");
        }
    }

    #[test]
    fn error_codes_match_python_bridge() {
        let mut caller = FakeCaller {
            replies: vec![Err("daemon refused".to_string())],
            seen: vec![],
        };
        let parse_err = handle_jsonrpc_line(b"{bad", "chrome", &mut caller).unwrap();
        assert_eq!(parse_err["error"]["code"], JSONRPC_PARSE_ERROR);
        assert_eq!(parse_err["id"], Value::Null);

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

    mod proptests {
        use super::*;
        use proptest::prelude::*;

        struct StaticCaller(Value);
        impl DaemonCaller for StaticCaller {
            fn call(&mut self, _payload: Map<String, Value>) -> Result<Value, String> {
                Ok(self.0.clone())
            }
        }

        fn arb_json_leaf() -> impl Strategy<Value = Value> {
            prop_oneof![
                Just(Value::Null),
                any::<bool>().prop_map(Value::Bool),
                any::<i64>().prop_map(Value::from),
                prop::collection::vec(
                    prop_oneof![
                        any::<char>(),
                        Just('\0'),
                        Just('\t'),
                        Just('\r'),
                        Just('\n'),
                    ],
                    0..24
                )
                .prop_map(|cs| Value::String(cs.into_iter().collect())),
            ]
        }

        fn arb_json_value() -> impl Strategy<Value = Value> {
            arb_json_leaf().prop_recursive(3, 24, 6, |inner| {
                prop_oneof![
                    prop::collection::vec(inner.clone(), 0..5).prop_map(Value::Array),
                    prop::collection::btree_map("[a-zA-Z_]{0,12}", inner, 0..5)
                        .prop_map(|m| Value::Object(m.into_iter().collect())),
                ]
            })
        }

        fn arb_opt_value() -> impl Strategy<Value = Option<Value>> {
            prop_oneof![Just(None), arb_json_value().prop_map(Some)]
        }

        proptest! {
            #![proptest_config(ProptestConfig::with_cases(256))]

            #[test]
            fn arbitrary_bytes_never_panic_and_return_bounded_error(raw in prop::collection::vec(any::<u8>(), 0..512)) {
                let mut caller = StaticCaller(json!([]));
                let out = handle_jsonrpc_line(&raw, "chrome", &mut caller);
                if let Some(val) = out {
                    prop_assert_eq!(&val["jsonrpc"], "2.0");
                    let is_err = val.get("error").is_some();
                    let is_res = val.get("result").is_some();
                    prop_assert!(is_err ^ is_res);
                }
            }

            #[test]
            fn deeply_nested_json_never_panics(depth in 1usize..2048, use_array in any::<bool>()) {
                let mut payload = Vec::with_capacity(depth * 2 + 8);
                if use_array {
                    payload.resize(depth, b'[');
                    payload.extend_from_slice(&vec![b']'; depth]);
                } else {
                    for _ in 0..depth {
                        payload.extend_from_slice(br#"{"a":"#);
                    }
                    payload.push(b'0');
                    payload.extend_from_slice(&vec![b'}'; depth]);
                }
                let mut caller = StaticCaller(json!([]));
                let reply = handle_jsonrpc_line(&payload, "chrome", &mut caller);
                if let Some(reply) = reply {
                    let code = reply["error"]["code"].as_i64().unwrap();
                    prop_assert!(code == JSONRPC_PARSE_ERROR || code == JSONRPC_INVALID_REQUEST);
                } else {
                    // Valid JSON object without an `id` field is treated as a notification (depth <= 128).
                    prop_assert!(!use_array && depth <= 128);
                }
            }

            #[test]
            fn tool_normalization_never_leaks_snake_case_and_preserves_camel(
                in_snake in arb_opt_value(),
                in_camel in arb_opt_value(),
                out_snake in arb_opt_value(),
                out_camel in arb_opt_value(),
                extra_name in "[a-z_]{1,16}",
            ) {
                let mut tool = Map::new();
                tool.insert("name".to_string(), Value::String(extra_name));
                if let Some(ref v) = in_snake {
                    tool.insert("input_schema".to_string(), v.clone());
                }
                if let Some(ref v) = in_camel {
                    tool.insert("inputSchema".to_string(), v.clone());
                }
                if let Some(ref v) = out_snake {
                    tool.insert("output_schema".to_string(), v.clone());
                }
                if let Some(ref v) = out_camel {
                    tool.insert("outputSchema".to_string(), v.clone());
                }
                let norm = normalize_tool(tool);
                let obj = norm.as_object().unwrap();
                prop_assert!(!obj.contains_key("input_schema"));
                prop_assert!(!obj.contains_key("output_schema"));
                prop_assert!(obj.get("inputSchema").is_some_and(Value::is_object));
                match (&in_camel, &in_snake) {
                    (Some(Value::Object(c)), _) => prop_assert_eq!(obj.get("inputSchema"), Some(&Value::Object(c.clone()))),
                    (Some(_), _) => prop_assert_eq!(obj.get("inputSchema"), Some(&json!({"type": "object"}))),
                    (None, Some(Value::Object(s))) => prop_assert_eq!(obj.get("inputSchema"), Some(&Value::Object(s.clone()))),
                    _ => prop_assert_eq!(obj.get("inputSchema"), Some(&json!({"type": "object"}))),
                }
                match (&out_camel, &out_snake) {
                    (Some(c), _) => prop_assert_eq!(obj.get("outputSchema"), Some(c)),
                    (None, Some(s)) => prop_assert_eq!(obj.get("outputSchema"), Some(s)),
                    (None, None) => prop_assert!(!obj.contains_key("outputSchema")),
                }
            }

            #[test]
            fn result_normalization_never_leaks_snake_case_and_preserves_camel(
                err_snake in arb_opt_value(),
                err_camel in arb_opt_value(),
                sc_snake in arb_opt_value(),
                sc_camel in arb_opt_value(),
                mime_snake in arb_opt_value(),
                mime_camel in arb_opt_value(),
                res_mime_snake in arb_opt_value(),
                res_mime_camel in arb_opt_value(),
            ) {
                let mut res = Map::new();
                if let Some(ref v) = err_snake { res.insert("is_error".to_string(), v.clone()); }
                if let Some(ref v) = err_camel { res.insert("isError".to_string(), v.clone()); }
                if let Some(ref v) = sc_snake { res.insert("structured_content".to_string(), v.clone()); }
                if let Some(ref v) = sc_camel { res.insert("structuredContent".to_string(), v.clone()); }
                let mut blk = Map::new();
                blk.insert("type".to_string(), Value::String("resource".to_string()));
                if let Some(ref v) = mime_snake { blk.insert("mime_type".to_string(), v.clone()); }
                if let Some(ref v) = mime_camel { blk.insert("mimeType".to_string(), v.clone()); }
                let mut rsrc = Map::new();
                if let Some(ref v) = res_mime_snake { rsrc.insert("mime_type".to_string(), v.clone()); }
                if let Some(ref v) = res_mime_camel { rsrc.insert("mimeType".to_string(), v.clone()); }
                blk.insert("resource".to_string(), Value::Object(rsrc));
                res.insert("content".to_string(), Value::Array(vec![Value::Object(blk), json!("raw")]));

                let norm = normalize_tool_result(res);
                let obj = norm.as_object().unwrap();
                prop_assert!(!obj.contains_key("is_error"));
                prop_assert!(!obj.contains_key("structured_content"));
                if let Some(ref c) = err_camel { prop_assert_eq!(obj.get("isError"), Some(c)); }
                if let Some(ref c) = sc_camel { prop_assert_eq!(obj.get("structuredContent"), Some(c)); }
                let b0 = obj["content"][0].as_object().unwrap();
                prop_assert!(!b0.contains_key("mime_type"));
                if let Some(ref c) = mime_camel { prop_assert_eq!(b0.get("mimeType"), Some(c)); }
                let r0 = b0["resource"].as_object().unwrap();
                prop_assert!(!r0.contains_key("mime_type"));
                if let Some(ref c) = res_mime_camel { prop_assert_eq!(r0.get("mimeType"), Some(c)); }
                prop_assert_eq!(&obj["content"][1], &json!("raw"));
            }
        }
    }
}
