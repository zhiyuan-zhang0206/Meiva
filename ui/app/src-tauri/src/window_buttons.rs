//! Where the three macOS window buttons sit: centred in the bar the console says
//! is under them. `AppKit` moves them back whenever it lays the title bar out
//! again, so they are placed again on the spot, before that layout is drawn.
//! Tauri can only set a position when it builds the window.

use std::ptr::NonNull;
use std::sync::atomic::{AtomicU64, Ordering};

use block2::RcBlock;
use objc2::msg_send;
use objc2::runtime::AnyObject;
use objc2_foundation::{ns_string, NSNotification, NSNotificationCenter, NSPoint, NSRect};
use tauri::WebviewWindow;

/// The bar assumed on a screen that reports none.
const NATIVE_BAR: f64 = 28.0;
const LEADING: f64 = 12.0;

/// Height of the console's bar as `f64` bits; zero when none is reported.
static BAR: AtomicU64 = AtomicU64::new(0);

/// Place the buttons now and again after every resize and full-screen exit.
/// Call once per window.
pub fn follow(window: &WebviewWindow) {
    on_ns_window(window, |ns_window| {
        let again = RcBlock::new(|notification: NonNull<NSNotification>| {
            // SAFETY: the centre passes a live notification, posted by the window on the main thread.
            if let Some(ns_window) = unsafe { notification.as_ref() }.object() {
                unsafe { place(&ns_window) };
            }
        });
        for name in [
            ns_string!("NSWindowDidResizeNotification"),
            ns_string!("NSWindowDidExitFullScreenNotification"),
        ] {
            // SAFETY: the block takes the notification the centre passes and captures nothing.
            unsafe {
                NSNotificationCenter::defaultCenter().addObserverForName_object_queue_usingBlock(
                    Some(name),
                    Some(ns_window),
                    None,
                    &again,
                );
            }
        }
        unsafe { place(ns_window) };
    });
}

/// Centre the buttons in a bar of this height, or restore their usual place.
pub fn set_bar(window: &WebviewWindow, height: Option<f64>) {
    BAR.store(height.unwrap_or(0.0).to_bits(), Ordering::Relaxed);
    reapply(window);
}

/// For a change of the title bar that posts neither notification.
pub fn reapply(window: &WebviewWindow) {
    on_ns_window(window, |ns_window| unsafe { place(ns_window) });
}

fn on_ns_window(window: &WebviewWindow, run: impl FnOnce(&AnyObject) + Send + 'static) {
    let result = window.with_webview(|webview| {
        // SAFETY: `ns_window()` is the live `NSWindow*` of this webview, used on the main thread.
        if let Some(ns_window) = unsafe { webview.ns_window().cast::<AnyObject>().as_ref() } {
            run(ns_window);
        }
    });
    if let Err(err) = result {
        log::warn!("could not place the window buttons: {err}");
    }
}

/// # Safety
/// `ns_window` is an `NSWindow`, and this runs on the main thread.
unsafe fn place(ns_window: &AnyObject) {
    // In full screen the buttons live in a bar that AppKit shows and hides itself.
    let style: usize = msg_send![ns_window, styleMask];
    if style & (1 << 14) != 0 {
        return;
    }
    let reported = f64::from_bits(BAR.load(Ordering::Relaxed));
    let bar = if reported > 0.0 { reported } else { NATIVE_BAR };
    let buttons: [Option<&AnyObject>; 3] =
        [0_usize, 1, 2].map(|kind| msg_send![ns_window, standardWindowButton: kind]);
    let [Some(close), Some(minimize), Some(zoom)] = buttons else {
        return;
    };
    let title_bar: Option<&AnyObject> = msg_send![close, superview];
    let container: Option<&AnyObject> = title_bar.and_then(|view| msg_send![view, superview]);
    let Some(container) = container else {
        return;
    };
    let window_frame: NSRect = msg_send![ns_window, frame];
    let mut frame: NSRect = msg_send![container, frame];
    frame.size.height = bar;
    frame.origin.y = window_frame.size.height - bar;
    let () = msg_send![container, setFrame: frame];
    let first: NSRect = msg_send![close, frame];
    let second: NSRect = msg_send![minimize, frame];
    let step = second.origin.x - first.origin.x;
    for (index, button) in [(0.0, close), (1.0, minimize), (2.0, zoom)] {
        let origin = NSPoint::new(LEADING + index * step, (bar - first.size.height) / 2.0);
        let () = msg_send![button, setFrameOrigin: origin];
    }
}
