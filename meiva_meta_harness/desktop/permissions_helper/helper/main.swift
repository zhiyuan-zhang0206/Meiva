// MeivaPermissionsHelper — the macOS desktop-automation daemon.
//
// This binary is the one process that holds the machine's TCC grants (Screen
// Recording, Accessibility). It MUST be launched by launchd so it is its own
// "responsible process" — a binary forked from a terminal session inherits
// the terminal's TCC identity and can only borrow its grants, which is fragile
// (breaks under SSH, breaks on restart). Launched by launchd it has a stable,
// own identity; signed ad-hoc that identity is its code hash, so an unchanged
// binary keeps its grants and a rebuilt one needs them granted again.
//
// Synthetic HID events and accessibility-tree reads require this process's
// Accessibility grant. macOS silently drops synthetic events without it, so
// dispatch refuses those calls explicitly instead of reporting a success for
// work that never reached the desktop.
//
// It serves a line-delimited JSON request/response protocol over a Unix socket,
// mirroring the shared-daemon pattern used elsewhere in the system. Automation
// calls are served serially:
// the work is GUI automation against a single desktop, which is inherently
// serial on the main thread. Child spawning and SIGCHLD handling run on dispatch queues; their
// shared native ownership is guarded separately (`withChildOwnership`).
//
//   Request:  {"id": 1, "method": "ping"}
//             {"id": 2, "method": "screencapture_region", "x":0,"y":0,"w":800,"h":600,"path":"/tmp/x.png"}
//   Response: {"id": 1, "ok": true,  "result": {...}}
//             {"id": 2, "ok": false, "error": "message"}

import Darwin

let args = CommandLine.arguments
if args.count > 1, args[1] == "--run" {
    guard args.count >= 4, args[2] == "--", args[3].hasPrefix("/") else {
        fputs("usage: MeivaPermissionsHelper --run -- <absolute executable> [args...]\n", stderr)
        exit(2)
    }
    exit(runWrappedProcess(argv: CommandLine.unsafeArgv.advanced(by: 3)))
}

serve()
