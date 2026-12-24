//! Where the three macOS window buttons sit: centred in the bar the console says
//! is under them. `AppKit` moves them back whenever it lays the title bar out
//! again, for reasons that cannot be listed (a resize, an appearance change, the
//! window-sharing indicator), so the views themselves are watched: whenever one
//! of their frames changes, they are placed again on the spot, before that layout
//! is drawn. `AppKit` silently refuses some of those writes while its layout is
//! still running, so each time they are also checked once more when the run loop
//! comes round. Tauri can only set a position when it builds the window.

use std::ptr::NonNull;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};

use block2::RcBlock;
use objc2::rc::Retained;
use objc2::runtime::AnyObject;
use objc2::{class, msg_send};
use objc2_foundation::{ns_string, NSNotification, NSNotificationCenter, NSPoint, NSRect};
use tauri::WebviewWindow;

/// The bar assumed on a screen that reports none.
const NATIVE_BAR: f64 = 28.0;
const LEADING: f64 = 12.0;

/// Height of the console's bar as `f64` bits; zero when none is reported.
static BAR: AtomicU64 = AtomicU64::new(0);

/// Distance between neighbouring buttons as `f64` bits, as the system lays them
/// out; zero until read. It is read once, before they are first moved: `AppKit`
/// moves them one at a time, so their positions cannot say it later.
static STEP: AtomicU64 = AtomicU64::new(0);

/// Set while `place` writes frames; a change seen meanwhile only sets `CHANGED`.
static PLACING: AtomicBool = AtomicBool::new(false);
static CHANGED: AtomicBool = AtomicBool::new(false);
/// Enough for `AppKit` to settle, and an end to it if it keeps moving them back.
const PASSES: usize = 5;

/// Set while a check is waiting for the run loop.
static CHECKING: AtomicBool = AtomicBool::new(false);

/// Place the buttons now and keep them there. Call once per window.
pub fn follow(window: &WebviewWindow) {
    on_ns_window(window, |ns_window| {
        let watched = std::ptr::from_ref(ns_window) as usize;
        // Every view posts this unless told not to. All of them are heard, not the
        // current buttons alone, so that views `AppKit` swaps in are watched too.
        let moved = RcBlock::new(move |notification: NonNull<NSNotification>| {
            // SAFETY: the centre passes a live notification.
            if let Some(view) = unsafe { notification.as_ref() }.object() {
                unsafe { place_if_title_bar_view(&view, watched) };
            }
        });
        // Leaving full screen brings the title bar back into the window, which can
        // happen without any frame changing afterwards.
        let left_full_screen = RcBlock::new(|notification: NonNull<NSNotification>| {
            // SAFETY: the centre passes a live notification, posted by the window on the main thread.
            if let Some(ns_window) = unsafe { notification.as_ref() }.object() {
                unsafe { place(&ns_window) };
            }
        });
        let centre = NSNotificationCenter::defaultCenter();
        // SAFETY: both blocks take the notification the centre passes and own what they capture.
        unsafe {
            centre.addObserverForName_object_queue_usingBlock(
                Some(ns_string!("NSViewFrameDidChangeNotification")),
                None,
                None,
                &moved,
            );
            centre.addObserverForName_object_queue_usingBlock(
                Some(ns_string!("NSWindowDidExitFullScreenNotification")),
                Some(ns_window),
                None,
                &left_full_screen,
            );
            place(ns_window);
        }
    });
}

/// Centre the buttons in a bar of this height, or restore their usual place.
pub fn set_bar(window: &WebviewWindow, height: Option<f64>) {
    BAR.store(height.unwrap_or(0.0).to_bits(), Ordering::Relaxed);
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

/// Place the buttons if `view` is one of the watched window's buttons, or one of
/// the two views holding them.
///
/// # Safety
/// `view` is an `NSView`. `watched` is only compared, never followed.
unsafe fn place_if_title_bar_view(view: &AnyObject, watched: usize) {
    let main_thread: bool = msg_send![class!(NSThread), isMainThread];
    if !main_thread {
        return;
    }
    let ns_window: Option<&AnyObject> = msg_send![view, window];
    let Some(ns_window) = ns_window.filter(|w| std::ptr::from_ref(*w) as usize == watched) else {
        return;
    };
    let Some(TitleBar { buttons, holders }) = title_bar(ns_window) else {
        return;
    };
    if buttons
        .iter()
        .chain(&holders)
        .any(|part| std::ptr::eq(*part, view))
    {
        place(ns_window);
    }
}

struct TitleBar<'a> {
    /// Close, minimise, zoom.
    buttons: [&'a AnyObject; 3],
    /// The title bar view and its container.
    holders: [&'a AnyObject; 2],
}

/// # Safety
/// `ns_window` is an `NSWindow`, and this runs on the main thread.
unsafe fn title_bar(ns_window: &AnyObject) -> Option<TitleBar<'_>> {
    let found: [Option<&AnyObject>; 3] =
        [0_usize, 1, 2].map(|kind| msg_send![ns_window, standardWindowButton: kind]);
    let [Some(close), Some(minimize), Some(zoom)] = found else {
        return None;
    };
    let title_bar: Option<&AnyObject> = msg_send![close, superview];
    let title_bar = title_bar?;
    let container: Option<&AnyObject> = msg_send![title_bar, superview];
    Some(TitleBar {
        buttons: [close, minimize, zoom],
        holders: [title_bar, container?],
    })
}

/// Place the buttons now, and check them again when the run loop comes round.
///
/// # Safety
/// `ns_window` is an `NSWindow`, and this runs on the main thread.
unsafe fn place(ns_window: &AnyObject) {
    write_until_still(ns_window);
    check_later(ns_window);
}

/// Place what `AppKit` moved back, or refused to move, once it is done.
///
/// # Safety
/// As for `place`.
unsafe fn check_later(ns_window: &AnyObject) {
    if CHECKING.swap(true, Ordering::Relaxed) {
        return;
    }
    let Some(window) = Retained::retain(std::ptr::from_ref(ns_window).cast_mut()) else {
        CHECKING.store(false, Ordering::Relaxed);
        return;
    };
    let check = RcBlock::new(move || {
        CHECKING.store(false, Ordering::Relaxed);
        // SAFETY: the run loop is the main one, and the block keeps the window alive.
        unsafe { write_until_still(&window) };
    });
    // The common modes include the one a live resize runs in.
    let modes: &AnyObject =
        msg_send![class!(NSArray), arrayWithObject: ns_string!("kCFRunLoopCommonModes")];
    let main: &AnyObject = msg_send![class!(NSRunLoop), mainRunLoop];
    let () = msg_send![main, performInModes: modes, block: &*check];
}

/// Write the frames, and again for as long as frames change while doing so.
///
/// # Safety
/// As for `place`.
unsafe fn write_until_still(ns_window: &AnyObject) {
    // In full screen the buttons live in a bar that AppKit shows and hides itself.
    let style: usize = msg_send![ns_window, styleMask];
    if style & (1 << 14) != 0 {
        return;
    }
    // Writing a frame calls this again before returning, as does a layout that
    // AppKit runs meanwhile. Either is left to the pass that follows.
    if PLACING.swap(true, Ordering::Relaxed) {
        CHANGED.store(true, Ordering::Relaxed);
        return;
    }
    for _ in 0..PASSES {
        CHANGED.store(false, Ordering::Relaxed);
        write_frames(ns_window);
        if !CHANGED.load(Ordering::Relaxed) {
            break;
        }
    }
    PLACING.store(false, Ordering::Relaxed);
}

/// Write only what differs, so that placed buttons change no frame.
///
/// # Safety
/// As for `place`.
unsafe fn write_frames(ns_window: &AnyObject) {
    let reported = f64::from_bits(BAR.load(Ordering::Relaxed));
    let bar = if reported > 0.0 { reported } else { NATIVE_BAR };
    let Some(TitleBar {
        buttons: [close, minimize, zoom],
        holders: [_, container],
    }) = title_bar(ns_window)
    else {
        return;
    };
    let first: NSRect = msg_send![close, frame];
    let mut step = f64::from_bits(STEP.load(Ordering::Relaxed));
    if step <= 0.0 {
        let second: NSRect = msg_send![minimize, frame];
        step = second.origin.x - first.origin.x;
        STEP.store(step.to_bits(), Ordering::Relaxed);
    }
    let differs = |a: f64, b: f64| (a - b).abs() > 0.5;
    let window_frame: NSRect = msg_send![ns_window, frame];
    let mut frame: NSRect = msg_send![container, frame];
    let top = window_frame.size.height - bar;
    if differs(frame.size.height, bar) || differs(frame.origin.y, top) {
        frame.size.height = bar;
        frame.origin.y = top;
        let () = msg_send![container, setFrame: frame];
    }
    for (index, button) in [(0.0, close), (1.0, minimize), (2.0, zoom)] {
        let origin = NSPoint::new(LEADING + index * step, (bar - first.size.height) / 2.0);
        let current: NSRect = msg_send![button, frame];
        if differs(current.origin.x, origin.x) || differs(current.origin.y, origin.y) {
            let () = msg_send![button, setFrameOrigin: origin];
        }
    }
}
