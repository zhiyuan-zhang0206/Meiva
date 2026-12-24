# UI App — remaining distribution work

The app lives in `ui/app/` and is documented in [`app.md`](../ui/app/docs/app.md). This file tracks what is left.

## Signing and store distribution

- **Apple Developer ID and notarization.** Provision the credentials. Until then `release-client.yml` publishes a macOS
  app that is signed ad hoc, and an `app-v*` tag release fails.
- With them in place, verify a first installation and an update on a clean Mac.
- Decide whether the Android APK remains a direct GitHub Release download or is
  distributed through a store.

## Android closed-app notifications

The app polls the Host's `GET /api/notifications` snapshot while the
app's webview is running; there is no persistent foreground service and no
delivery log to replay. Force-stop/suspended-app delivery is impossible without
a push path. If that user experience becomes required, design it as a separate
Host-to-push-provider system (device registration, credential rotation,
payload privacy, opt-out), not as a larger retry loop in the app.

## Network hardening

Android network-security configuration accepts domain names but not RFC1918 or
VPN-overlay CIDR ranges. The current app therefore checks every resolved address
before persisting a cleartext endpoint. A stronger future boundary would pin a
private TLS origin or enforce destination IPs in a native request layer; either
choice needs a certificate/provisioning design for private clusters.
