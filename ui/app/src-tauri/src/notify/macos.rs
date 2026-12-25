//! macOS notifications through `UNUserNotificationCenter`.
//!
//! The notification plugin posts through the legacy API and has no identifier, so it can neither
//! replace nor withdraw a notification. This module is the thin native layer that can: a request
//! added under an identifier that is already delivered replaces it, and
//! `removeDeliveredNotifications` withdraws it. What to do is decided by the pure
//! `notify::decide_mac`; this file only talks to the system.
//!
//! `UNUserNotificationCenter` exists only for a process inside a `.app` bundle with a bundle
//! identifier. `tauri dev` runs the bare binary, where asking for the centre raises an
//! Objective-C exception, so [`is_available`] gates every call and the caller falls back to the
//! plugin there.

use std::collections::HashMap;
use std::ptr::NonNull;
use std::sync::{Mutex, MutexGuard, OnceLock};

use block2::RcBlock;
use objc2::rc::Retained;
use objc2::runtime::{NSObject, NSObjectProtocol};
use objc2::{define_class, msg_send, sel, AnyThread};
use objc2_foundation::{NSArray, NSBundle, NSDictionary, NSError, NSString};
use objc2_user_notifications::{
    UNAuthorizationOptions, UNMutableNotificationContent, UNNotification,
    UNNotificationDefaultActionIdentifier, UNNotificationInterruptionLevel,
    UNNotificationPresentationOptions, UNNotificationRequest, UNNotificationResponse,
    UNNotificationSound, UNUserNotificationCenter, UNUserNotificationCenterDelegate,
};
use tauri::{AppHandle, Manager};

use crate::notify::{
    decide_mac, mac_needs_delivered, mac_pending_click, MacOp, NotifyMode, PendingClick,
};

/// The tapped notification's `{tag, agent}` payload, consumed by `app_take_pending_click`.
static PENDING_CLICK: Mutex<Option<PendingClick>> = Mutex::new(None);
const AGENT_USER_INFO_KEY: &str = "agent";
static APP: OnceLock<AppHandle> = OnceLock::new();
static OPERATIONS: OnceLock<Mutex<HashMap<String, u64>>> = OnceLock::new();

fn operations() -> MutexGuard<'static, HashMap<String, u64>> {
    OPERATIONS
        .get_or_init(|| Mutex::new(HashMap::new()))
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

/// Serialize notification operations for one tag: the latest operation wins, and an earlier
/// asynchronous replace that resolves after a newer operation is skipped instead of posting
/// stale content over it.
fn next_generation(tag: &str) -> u64 {
    let mut operations = operations();
    let next = operations.entry(tag.to_owned()).or_insert(0);
    *next += 1;
    *next
}

/// Whether this process can use the notification centre: it is the main executable of a `.app`
/// bundle that has a bundle identifier.
pub fn is_available() -> bool {
    let bundle = NSBundle::mainBundle();
    bundle.bundleIdentifier().is_some() && bundle.bundlePath().to_string().ends_with(".app")
}

/// Consume the pending tap, if any.
pub fn take_pending_click() -> Option<PendingClick> {
    PENDING_CLICK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .take()
}

define_class!(
    /// Shows notifications while the app is in the foreground and turns a tap into "open the
    /// window". The centre keeps only a weak reference to its delegate, so the instance is
    /// leaked on purpose in [`install`].
    #[unsafe(super(NSObject))]
    #[name = "MeivaNotificationDelegate"]
    struct Delegate;

    unsafe impl NSObjectProtocol for Delegate {}

    unsafe impl UNUserNotificationCenterDelegate for Delegate {
        #[unsafe(method(userNotificationCenter:willPresentNotification:withCompletionHandler:))]
        fn will_present(
            &self,
            _center: &UNUserNotificationCenter,
            notification: &UNNotification,
            handler: &block2::DynBlock<dyn Fn(UNNotificationPresentationOptions)>,
        ) {
            let quiet = notification.request().content().interruptionLevel()
                == UNNotificationInterruptionLevel::Passive;
            handler.call((presentation_options(quiet),));
        }

        #[unsafe(method(userNotificationCenter:didReceiveNotificationResponse:withCompletionHandler:))]
        fn did_receive_response(
            &self,
            _center: &UNUserNotificationCenter,
            response: &UNNotificationResponse,
            handler: &block2::DynBlock<dyn Fn()>,
        ) {
            // Dismiss (the clear action) is not a tap on the notification; only the default
            // action opens the agent.
            let action = response.actionIdentifier();
            // SAFETY: the constant is an immutable framework string exported by
            // UserNotifications.
            let default_action = unsafe { UNNotificationDefaultActionIdentifier };
            if !action.isEqualToString(default_action) {
                handler.call(());
                return;
            }
            let request = response.notification().request();
            let identifier = request.identifier().to_string();
            let user_info = request.content().userInfo();
            // SAFETY: the notification content we post stores only string keys and values.
            let user_info: &NSDictionary<NSString, NSString> =
                unsafe { user_info.cast_unchecked() };
            let agent = user_info
                .objectForKey(&NSString::from_str(AGENT_USER_INFO_KEY))
                .map(|value| value.to_string());
            if let Some(click) = mac_pending_click(&identifier, agent.as_deref()) {
                *PENDING_CLICK
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(click);
            }
            if let Some(app) = APP.get() {
                crate::desktop::show_main_window(app);
                if let Some(window) = app.get_webview_window(crate::window::MAIN_WINDOW) {
                    let _ =
                        window.eval("window.dispatchEvent(new Event('meiva-notification-tap'));");
                }
            }
            handler.call(());
        }
    }
);

/// What the foreground app shows: a quiet update only lands in the notification centre list; an
/// alert also gets its banner and sound.
fn presentation_options(quiet: bool) -> UNNotificationPresentationOptions {
    if quiet {
        UNNotificationPresentationOptions::List
    } else {
        UNNotificationPresentationOptions::List
            | UNNotificationPresentationOptions::Banner
            | UNNotificationPresentationOptions::Sound
    }
}

/// Install the delegate. Call once at startup, before the app finishes launching, so a tap that
/// launched the app is delivered.
pub fn install(app: &AppHandle) {
    if !is_available() {
        log::info!("not running from an app bundle: notifications use the legacy path");
        return;
    }
    let _ = APP.set(app.clone());
    let delegate: Retained<Delegate> = unsafe { msg_send![Delegate::alloc(), init] };
    UNUserNotificationCenter::currentNotificationCenter()
        .setDelegate(Some(objc2::runtime::ProtocolObject::from_ref(&*delegate)));
    std::mem::forget(delegate);
}

/// Ask for permission to alert and play sounds. The system shows its one-time prompt the first
/// time and remembers the answer; later calls are silent.
pub fn request_authorization() {
    let handler = RcBlock::new(|granted: objc2::runtime::Bool, error: *mut NSError| {
        if !error.is_null() {
            log::warn!("notification authorization failed: {:?}", unsafe {
                &*error
            });
        } else if !granted.as_bool() {
            log::info!("notification authorization was not granted");
        }
    });
    UNUserNotificationCenter::currentNotificationCenter()
        .requestAuthorizationWithOptions_completionHandler(
            UNAuthorizationOptions::Alert | UNAuthorizationOptions::Sound,
            &handler,
        );
}

/// Run one delivery against the notification centre.
pub fn apply(mode: NotifyMode, agent: &str, tag: &str, title: String, body: String) {
    if mac_needs_delivered(mode) {
        // Only a replace needs to know what is still shown; the answer arrives asynchronously.
        let tag = tag.to_owned();
        let agent = agent.to_owned();
        let generation = next_generation(&tag);
        let handler = RcBlock::new(move |shown: NonNull<NSArray<UNNotification>>| {
            let delivered: Vec<String> = unsafe { shown.as_ref() }
                .iter()
                .map(|n| n.request().identifier().to_string())
                .collect();
            let op = decide_mac(mode, &tag, &delivered);
            let operations = operations();
            if operations.get(&tag).copied() == Some(generation) {
                run(op, &agent, &title, &body);
            } else {
                log::debug!("replace skipped: a newer notification operation superseded it");
            }
        });
        UNUserNotificationCenter::currentNotificationCenter()
            .getDeliveredNotificationsWithCompletionHandler(&handler);
    } else {
        let generation = next_generation(tag);
        let operations = operations();
        if operations.get(tag).copied() == Some(generation) {
            run(decide_mac(mode, tag, &[]), agent, &title, &body);
        }
    }
}

fn run(op: MacOp, agent: &str, title: &str, body: &str) {
    let center = UNUserNotificationCenter::currentNotificationCenter();
    match op {
        MacOp::Skip => log::debug!("replace skipped: the notification is no longer shown"),
        MacOp::Remove { identifier } => {
            let ids = NSArray::from_retained_slice(&[NSString::from_str(&identifier)]);
            center.removeDeliveredNotificationsWithIdentifiers(&ids);
        }
        MacOp::Post { identifier, loud } => {
            let content = UNMutableNotificationContent::new();
            content.setTitle(&NSString::from_str(title));
            content.setBody(&NSString::from_str(body));
            let key = NSString::from_str(AGENT_USER_INFO_KEY);
            let value = NSString::from_str(agent);
            let user_info = NSDictionary::<NSString, NSString>::from_slices(&[&*key], &[&*value]);
            unsafe {
                content.setUserInfo(user_info.cast_unchecked());
            }
            if loud {
                content.setSound(Some(&UNNotificationSound::defaultSound()));
            } else if content.respondsToSelector(sel!(setInterruptionLevel:)) {
                // Passive (macOS 12+) updates the notification centre without banner or sound.
                content.setInterruptionLevel(UNNotificationInterruptionLevel::Passive);
            }
            let request = UNNotificationRequest::requestWithIdentifier_content_trigger(
                &NSString::from_str(&identifier),
                &content,
                None,
            );
            let done = RcBlock::new(|error: *mut NSError| {
                if !error.is_null() {
                    log::error!("could not post a notification: {:?}", unsafe { &*error });
                }
            });
            center.addNotificationRequest_withCompletionHandler(&request, Some(&done));
        }
    }
}
