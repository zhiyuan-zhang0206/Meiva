# Browser origin and content security policy

The gate connects to a loopback Next.js listener. It must forward the browser's
host and protocol so origin derivation uses the public address. The URL helper
uses the first forwarded value, accepts HTTP or HTTPS protocol values and falls
back to Host when X-Forwarded-Host is absent.

Assigning the forwarded hostname alone would retain the listener's port. The
implementation also assigns the parsed port, including the empty default port.

The connection directive names the gateway origin of the page being served: on a page whose
origin is one of the configured same-origin browser entries (`MEIVA_BROWSER_ORIGINS`, baked as
`NEXT_PUBLIC_BROWSER_ORIGINS`) that is the page's own origin, so each entry's page allows its own
origin and no other entry; elsewhere it is the page's host on the gateway port.

React's dynamic layouts use style attributes. The attribute directive does not
relax the production directive for style elements. The sandboxed reader can
display shared HTTP(S) links through frame-src. Development adds the allowances
tested by the same suite; they are not production guarantees.

The root nonce provider exposes the page nonce to React-owned styles and
sets it in `get-nonce` before overlay effects run. Radix's modal menus lock
scrolling through `react-remove-scroll`. Its stylesheet is injected by
`react-style-singleton`, which reads that nonce as it creates the style tag.

A pending attachment previews from an object URL, and the browser matches that
`blob:` scheme against img-src rather than treating it as the page's own origin.
The image directive therefore names `blob:` beside same-origin, `data:` and HTTP(S)
sources; without it every attachment renders as a broken thumbnail.

Media (`media-src`) loads from the page's own origin, object URLs and the gateway origin, which
serves workspace video and audio through `/files/raw`. Without it the default-src rejected every
gateway video on a page served from another origin than the gateway (user report 2026-11-21).
