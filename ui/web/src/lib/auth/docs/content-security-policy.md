# Browser origin and content security policy

The page and the API share one origin, so `connect-src` and `media-src` name only
`'self'` (media also allows object URLs).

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
