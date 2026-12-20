//! What the notification bridge asks the native side to do with one notification.
//!
//! The server names each on-screen notification by a stable `tag` (`unread:<agent>`,
//! `question:<agent>:<question id>`). Android keys a shown notification by an `i32`, so the tag
//! is folded to a deterministic candidate id; the Android click plugin resolves that candidate
//! against its stored tag map and probes to a free id on a collision, so the same tag always
//! replaces or retracts the same notification across webview reloads and app restarts. macOS
//! keys by a string request identifier instead, derived from the same tag.

use serde::{Deserialize, Serialize};

/// Native notification limits, matching the wire contract's `subject` and `body` bounds.
pub const MAX_TITLE_CHARS: usize = 1024;
pub const MAX_BODY_CHARS: usize = 1024;
pub const MAX_TAG_CHARS: usize = 128;
/// Largest numeric Agent alias the browser wire contract can represent exactly.
#[cfg(test)]
pub const MAX_ALIAS: i64 = 9_007_199_254_740_991;

/// What a notification tap hands back to the bridge: the tapped tag and the agent UUID stored
/// with that notification when it was shown.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PendingClick {
    pub tag: String,
    pub agent: String,
}

/// A notification tag is a non-empty string within the wire contract's bound.
pub fn is_valid_tag(tag: &str) -> bool {
    !tag.is_empty() && tag.chars().count() <= MAX_TAG_CHARS
}

/// Whether `value` is the canonical lowercase UUIDv7 text of an agent address.
pub fn is_valid_agent(value: &str) -> bool {
    let bytes = value.as_bytes();
    if bytes.len() != 36 {
        return false;
    }
    for (index, &byte) in bytes.iter().enumerate() {
        let valid = match index {
            8 | 13 | 18 | 23 => byte == b'-',
            14 => byte == b'7',
            19 => matches!(byte, b'8' | b'9' | b'a' | b'b'),
            _ => matches!(byte, b'0'..=b'9' | b'a'..=b'f'),
        };
        if !valid {
            return false;
        }
    }
    true
}

/// Build the exact pending-click payload from native notification metadata.
pub fn pending_click(tag: &str, agent: &str) -> Option<PendingClick> {
    if !is_valid_tag(tag) || !is_valid_agent(agent) {
        return None;
    }
    Some(PendingClick {
        tag: tag.to_owned(),
        agent: agent.to_owned(),
    })
}

/// Validate the notification command's fields against the wire contract. Over-limit text is
/// rejected at this boundary rather than truncated, so the native notification matches the host
/// snapshot exactly.
pub fn validate_notification(
    mode: NotifyMode,
    tag: &str,
    title: &str,
    body: &str,
) -> Result<(), String> {
    if !is_valid_tag(tag) {
        return Err("notification tag must be 1-128 characters".to_string());
    }
    if mode != NotifyMode::Retract && title.is_empty() {
        return Err("notification title must not be empty".to_string());
    }
    if title.chars().count() > MAX_TITLE_CHARS {
        return Err("notification title must be at most 1024 characters".to_string());
    }
    if body.chars().count() > MAX_BODY_CHARS {
        return Err("notification body must be at most 1024 characters".to_string());
    }
    Ok(())
}

/// The three native operations for a notification snapshot entry.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum NotifyMode {
    /// Raise it with the platform's normal sound and banner.
    Alert,
    /// Swap the content of the notification already shown, without sound or banner.
    Replace,
    /// Take the notification away.
    Retract,
}

/// A stable, non-negative `i32` for a tag (FNV-1a, 32 bit). Android is the one platform that
/// keys notifications by id.
#[cfg(any(target_os = "android", test))]
pub fn notification_id(tag: &str) -> i32 {
    let mut hash: u32 = 0x811c_9dc5;
    for byte in tag.bytes() {
        hash ^= u32::from(byte);
        hash = hash.wrapping_mul(0x0100_0193);
    }
    (hash & 0x7fff_ffff) as i32
}

/// The request identifier macOS keys a notification by. Adding a request under an identifier
/// that is already delivered replaces that notification, so the identifier must be a pure
/// function of the tag.
#[cfg(any(target_os = "macos", test))]
const MAC_IDENTIFIER_PREFIX: &str = "meiva.notify.";

#[cfg(any(target_os = "macos", test))]
pub fn mac_identifier(tag: &str) -> String {
    format!("{MAC_IDENTIFIER_PREFIX}{tag}")
}

/// The tag carried by a macOS request identifier, or `None` for an identifier this app did not
/// create.
#[cfg(any(target_os = "macos", test))]
pub fn tag_from_mac_identifier(identifier: &str) -> Option<&str> {
    let tag = identifier.strip_prefix(MAC_IDENTIFIER_PREFIX)?;
    is_valid_tag(tag).then_some(tag)
}

/// The pending-click payload from a macOS notification response's request identifier and stored
/// agent metadata.
#[cfg(any(target_os = "macos", test))]
pub fn mac_pending_click(identifier: &str, agent: Option<&str>) -> Option<PendingClick> {
    pending_click(tag_from_mac_identifier(identifier)?, agent?)
}

/// Decode the Android click plugin's response: `{}` or null when no tap is pending, otherwise
/// exactly `{tag, agent}`.
#[cfg(any(target_os = "android", test))]
pub fn parse_pending_click_response(value: &serde_json::Value) -> Option<PendingClick> {
    match value {
        serde_json::Value::Null => None,
        serde_json::Value::Object(map) if map.is_empty() => None,
        _ => {
            let click: PendingClick = serde_json::from_value(value.clone()).ok()?;
            pending_click(&click.tag, &click.agent)
        }
    }
}

/// What the macOS layer does for one `app_notify` call.
#[cfg(any(target_os = "macos", test))]
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum MacOp {
    /// Post under `identifier`. `loud` raises it with sound and banner; otherwise it lands quietly
    /// in the notification centre (passive interruption level, no sound).
    Post { identifier: String, loud: bool },
    /// Remove the delivered notification under `identifier`.
    Remove { identifier: String },
    /// Do nothing.
    Skip,
}

/// Decide the macOS operation for a delivery.
///
/// `delivered` is the identifiers the notification centre still shows; only a replace reads it
/// (see [`mac_needs_delivered`]). A replace that finds its notification gone means the user
/// dismissed it, and a silent update must not pull it back, so it is skipped. An alert always
/// posts: it is the deliberate "tell the user again", and it overwrites a shown notification of
/// the same tag.
#[cfg(any(target_os = "macos", test))]
pub fn decide_mac(mode: NotifyMode, tag: &str, delivered: &[String]) -> MacOp {
    let identifier = mac_identifier(tag);
    match mode {
        NotifyMode::Alert => MacOp::Post {
            identifier,
            loud: true,
        },
        NotifyMode::Retract => MacOp::Remove { identifier },
        NotifyMode::Replace if delivered.contains(&identifier) => MacOp::Post {
            identifier,
            loud: false,
        },
        NotifyMode::Replace => MacOp::Skip,
    }
}

/// Whether [`decide_mac`] needs the delivered list for this mode.
#[cfg(any(target_os = "macos", test))]
pub fn mac_needs_delivered(mode: NotifyMode) -> bool {
    mode == NotifyMode::Replace
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const FIXTURE: &str =
        include_str!("../../../../base/api_contracts/tests/fixtures/notifications.json");

    #[derive(Deserialize)]
    struct FixtureSnapshotCase {
        snapshot: FixtureSnapshot,
    }

    #[derive(Deserialize)]
    struct FixtureSnapshot {
        unavailable_hosts: Vec<String>,
        notifications: Vec<FixtureNotification>,
    }

    #[derive(Deserialize)]
    struct FixtureNotification {
        tag: String,
        agent: String,
        alias: Option<i64>,
        subject: String,
        body: Option<String>,
    }

    #[derive(Deserialize)]
    struct FixtureAndroidClick {
        pending_keys: Vec<String>,
    }

    #[derive(Deserialize)]
    struct ReconciliationCase {
        name: String,
        expected_calls: Vec<NativeNotificationCall>,
    }

    #[derive(Deserialize)]
    struct PendingClickCase {
        name: String,
        timing: String,
        pending: PendingClick,
        expected_path: String,
    }

    #[derive(Deserialize)]
    struct Fixture {
        snapshots: Vec<FixtureSnapshotCase>,
        reconciliation: Vec<ReconciliationCase>,
        pending_clicks: Vec<PendingClickCase>,
        android_click: FixtureAndroidClick,
    }

    fn fixture() -> Fixture {
        serde_json::from_str(FIXTURE).expect("shared notification fixture must parse")
    }

    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct NativeNotificationCall {
        mode: NotifyMode,
        agent: String,
        tag: String,
        title: String,
        body: String,
    }

    #[test]
    fn a_tag_always_maps_to_the_same_non_negative_id() {
        assert_eq!(notification_id("unread:7"), notification_id("unread:7"));
        assert!(notification_id("unread:7") >= 0);
        assert!(notification_id("question:123456789") >= 0);
    }

    #[test]
    fn different_tags_get_different_ids() {
        assert_ne!(notification_id("unread:7"), notification_id("unread:8"));
        assert_ne!(notification_id("unread:7"), notification_id("question:7"));
    }

    #[test]
    fn the_mode_is_read_from_its_lowercase_name() {
        let mode: NotifyMode = serde_json::from_str("\"retract\"").unwrap();
        assert_eq!(mode, NotifyMode::Retract);
        assert!(serde_json::from_str::<NotifyMode>("\"Alert!\"").is_err());
    }

    fn shown(tags: &[&str]) -> Vec<String> {
        tags.iter().map(|tag| mac_identifier(tag)).collect()
    }

    #[test]
    fn the_mac_identifier_follows_the_tag() {
        assert_eq!(mac_identifier("unread:7"), mac_identifier("unread:7"));
        assert_ne!(mac_identifier("unread:7"), mac_identifier("unread:8"));
        assert_ne!(mac_identifier("unread:7"), mac_identifier("question:7"));
        assert_eq!(
            tag_from_mac_identifier(&mac_identifier("unread:7")),
            Some("unread:7")
        );
        assert_eq!(tag_from_mac_identifier("foreign.identifier"), None);
    }

    #[test]
    fn an_alert_always_posts_loudly() {
        let op = decide_mac(NotifyMode::Alert, "unread:7", &[]);
        assert_eq!(
            op,
            MacOp::Post {
                identifier: mac_identifier("unread:7"),
                loud: true
            }
        );
        // Even over a shown one: this is the "tell the user again" case.
        assert_eq!(
            op,
            decide_mac(NotifyMode::Alert, "unread:7", &shown(&["unread:7"]))
        );
    }

    #[test]
    fn a_replace_updates_a_shown_notification_quietly() {
        assert_eq!(
            decide_mac(
                NotifyMode::Replace,
                "unread:7",
                &shown(&["unread:7", "unread:8"])
            ),
            MacOp::Post {
                identifier: mac_identifier("unread:7"),
                loud: false
            }
        );
    }

    #[test]
    fn a_replace_does_not_bring_back_a_dismissed_notification() {
        assert_eq!(
            decide_mac(NotifyMode::Replace, "unread:7", &[]),
            MacOp::Skip
        );
        assert_eq!(
            decide_mac(NotifyMode::Replace, "unread:7", &shown(&["unread:8"])),
            MacOp::Skip
        );
    }

    #[test]
    fn a_retract_removes_by_identifier_whatever_is_shown() {
        assert_eq!(
            decide_mac(NotifyMode::Retract, "question:5", &[]),
            MacOp::Remove {
                identifier: mac_identifier("question:5")
            }
        );
    }

    #[test]
    fn only_a_replace_needs_the_delivered_list() {
        assert!(mac_needs_delivered(NotifyMode::Replace));
        assert!(!mac_needs_delivered(NotifyMode::Alert));
        assert!(!mac_needs_delivered(NotifyMode::Retract));
    }

    #[test]
    fn the_shared_fixture_native_calls_match_the_command_contract() {
        let fixture = fixture();
        let mut modes = Vec::new();
        for scenario in &fixture.reconciliation {
            assert!(
                !scenario.expected_calls.is_empty(),
                "{} has no native calls",
                scenario.name
            );
            for call in &scenario.expected_calls {
                modes.push(call.mode);
                assert!(is_valid_tag(&call.tag), "{}", scenario.name);
                assert!(is_valid_agent(&call.agent), "{}", scenario.name);
                assert!(
                    call.title.chars().count() <= MAX_TITLE_CHARS,
                    "{}",
                    scenario.name
                );
                assert!(
                    call.body.chars().count() <= MAX_BODY_CHARS,
                    "{}",
                    scenario.name
                );
                if call.mode == NotifyMode::Retract {
                    assert_eq!(call.title, "", "{}", scenario.name);
                    assert_eq!(call.body, "", "{}", scenario.name);
                } else {
                    assert!(!call.title.trim().is_empty(), "{}", scenario.name);
                }
            }
        }
        assert!(modes.contains(&NotifyMode::Alert));
        assert!(modes.contains(&NotifyMode::Replace));
        assert!(modes.contains(&NotifyMode::Retract));
        assert!(serde_json::from_str::<NotifyMode>(r#""unknown""#).is_err());
    }

    #[test]
    fn the_shared_fixture_pending_clicks_are_exact_tag_and_agent_payloads() {
        let fixture = fixture();
        assert!(!fixture.pending_clicks.is_empty());
        for case in &fixture.pending_clicks {
            assert!(
                case.timing == "after_snapshot" || case.timing == "before_snapshot",
                "{}",
                case.name
            );
            assert_eq!(
                case.expected_path,
                format!("/?agent_id={}", case.pending.agent),
                "{}",
                case.name
            );
            assert_eq!(
                pending_click(&case.pending.tag, &case.pending.agent),
                Some(case.pending.clone()),
                "{}",
                case.name
            );
            let value = serde_json::to_value(&case.pending).unwrap();
            assert_eq!(
                parse_pending_click_response(&value),
                Some(case.pending.clone())
            );

            let identifier = mac_identifier(&case.pending.tag);
            assert_eq!(
                mac_pending_click(&identifier, Some(&case.pending.agent)),
                Some(case.pending.clone()),
                "{}",
                case.name
            );
            assert_eq!(mac_pending_click(&identifier, None), None);
            assert_eq!(
                mac_pending_click(
                    &format!("other.{}", case.pending.tag),
                    Some(&case.pending.agent)
                ),
                None
            );
        }
    }

    #[test]
    fn fixture_snapshot_identities_are_valid_and_mac_identifiers_round_trip() {
        let fixture = fixture();
        assert!(!fixture.snapshots.is_empty());
        for case in &fixture.snapshots {
            assert!(case
                .snapshot
                .unavailable_hosts
                .windows(2)
                .all(|pair| pair[0] < pair[1]));
            for notification in &case.snapshot.notifications {
                assert!(is_valid_tag(&notification.tag));
                assert!(is_valid_agent(&notification.agent));
                assert!(notification.alias.is_none_or(|alias| alias <= MAX_ALIAS));
                assert!(notification.subject.chars().count() <= MAX_TITLE_CHARS);
                assert!(notification
                    .body
                    .as_deref()
                    .is_none_or(|body| body.chars().count() <= MAX_BODY_CHARS));
                assert_eq!(
                    tag_from_mac_identifier(&mac_identifier(&notification.tag)),
                    Some(notification.tag.as_str())
                );
            }
        }
    }

    #[test]
    fn the_shared_fixture_android_click_keys_match_pending_click() {
        let fixture = fixture();
        assert_eq!(fixture.android_click.pending_keys, vec!["tag", "agent"]);
        let value = serde_json::to_value(PendingClick {
            tag: "unread:agent".to_string(),
            agent: "0190a000-0000-7000-8000-000000000001".to_string(),
        })
        .unwrap();
        let keys: std::collections::BTreeSet<&str> = value
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        let expected: std::collections::BTreeSet<&str> = fixture
            .android_click
            .pending_keys
            .iter()
            .map(String::as_str)
            .collect();
        assert_eq!(keys, expected);
    }

    #[test]
    fn malformed_click_payloads_and_agents_are_rejected() {
        let fixture = fixture();
        let agent = fixture.pending_clicks[0].pending.agent.clone();
        for bad in [
            json!(null),
            json!({}),
            json!(true),
            json!("unread:agent"),
            json!({"tag": "unread:agent"}),
            json!({"tag": "unread:agent", "agent": "not-a-uuid"}),
            json!({"tag": "", "agent": agent}),
            json!({"tag": "unread:agent", "agent": agent, "extra": true}),
        ] {
            assert_eq!(parse_pending_click_response(&bad), None, "{bad}");
        }
        assert!(!is_valid_agent("0190a000-0000-4000-8000-000000000001"));
        assert!(!is_valid_agent("0190A000-0000-7000-8000-000000000001"));
        assert!(!is_valid_agent("0190a000-0000-7000-c000-000000000001"));
        assert!(!is_valid_tag(""));
        assert!(!is_valid_tag(&"t".repeat(MAX_TAG_CHARS + 1)));
        assert!(is_valid_tag(" "));
        assert!(is_valid_tag(&"🚀".repeat(MAX_TAG_CHARS)));
        assert!(!is_valid_tag(&"🚀".repeat(MAX_TAG_CHARS + 1)));
    }

    #[test]
    fn notification_text_limits_are_enforced_by_code_point() {
        let max_title = "🚀".repeat(MAX_TITLE_CHARS);
        let max_body = "é".repeat(MAX_BODY_CHARS);
        assert!(
            validate_notification(NotifyMode::Alert, "unread:7", &max_title, &max_body).is_ok()
        );
        assert!(validate_notification(
            NotifyMode::Alert,
            "unread:7",
            &"🚀".repeat(MAX_TITLE_CHARS + 1),
            ""
        )
        .is_err());
        assert!(validate_notification(
            NotifyMode::Alert,
            "unread:7",
            "Title",
            &"é".repeat(MAX_BODY_CHARS + 1)
        )
        .is_err());
        assert!(validate_notification(NotifyMode::Alert, "unread:7", "", "body").is_err());
        assert!(validate_notification(NotifyMode::Retract, "unread:7", "", "").is_ok());
        assert!(validate_notification(NotifyMode::Alert, " ", "Title", "body").is_ok());
        assert!(validate_notification(NotifyMode::Alert, "", "Title", "body").is_err());
    }
}
