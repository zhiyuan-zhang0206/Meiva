# Markdown Surfaces

Text written as Markdown by a model or an author renders through the one `ChatMarkdown` surface — a lazy boundary (`components/content/markdown.tsx`) over the renderer (`components/content/chat-markdown/markdown-renderer.tsx`; the safe HTML subset, math and anchors are [their own node](markdown-safe-content.md), safe links):

- To user: root and linked Markdown documents, with their raw HTML rendered
  through the shared allowlist and local references resolved through the
  authenticated document resource API.
- Timeline: agent replies, human and inter-agent `inbound_chat` bodies, reasoning, compact summaries, system prompts, and system markers (`memory` / `agent_memory` / `inherited_memory` and guidance notes).
- Open-question content and memory-note bodies.
- Quotes in the composer, in the pending strip and in sent messages: one component (`components/content/quote-block.tsx`), three lines at most; a sent quote also opens in full and leads to its source — jumping back to the timeline row for message quotes (`Quoted · Agent` / `Quoted · User`), or opening the referenced file (`Quoted · to_user.md`, `Quoted · path`, `Quoted · path#L10-L12`) in the right-hand shared-context panel for file quotes. Selection popovers across both panes share `components/quote/`.

Ordinary Markdown images and the workspace file viewer (`WorkspaceFileView`)
share the same explicit workspace-agent resolution over the authenticated
workspace file endpoints. Absolute `.meiva/workspaces/<id>/<subpath>` references
name `<id>` as the file's agent, which can differ from the agent whose
conversation displays the image or file preview; relative and cwd references use
the selected conversation's agent. Inside a Markdown file opened in
`WorkspaceFileView`, relative links and images resolve against that viewed
file's directory and workspace agent without folding `..` across the workspace
boundary, while `activeFile.agentId` stays bound to the active conversation so
panel visibility and returning to `to_user.md` remain scoped to that thread.
The host retains user authentication and host placement checks while allowing
the file preview endpoints to read any local path readable by the host process
(including absolute paths, `~/...`, dotfiles, and symlinks pointing outside the
workspace). Remote and upload images keep their URLs. The To user panel's
explicit document resolver remains authoritative for its registered resources.
Only explicit Markdown links (`[label](target)`, including `file://` and workspace-relative targets) and standard protocol URLs (`http://`, `https://`) are clickable; plain text and inline code spans remain inert and are never heuristically turned into file links.

In current Host Chat, clicking a file link in a visible Agent reply opens the
existing Workspace pane. Live and imported replies carry their exact
`source_item_id` and original href to the conversation Agent's Host, including
relative paths, local file URIs, and line or heading fragments. Paths resembling
another Agent's workspace still go to the conversation Host. The file viewer
uses its existing line highlighting or Markdown heading, and refreshes the
preview from the host without filesystem path-scope restrictions.

Question titles and question option labels/descriptions use the same renderer in
inline mode, including resolved history. Emphasis, links and inline code render
inside phrasing-only spans, keeping headings and form labels valid and retaining
their compact typography. Paragraphs flatten to inline text; block layout and
code-copy controls stay in the full content surface. Inline mode narrows the HTML
allowlist before KaTeX runs, preserving its generated SVG and accessible MathML;
both modes keep the same safe URL handling. The lazy fallback also remains inline
inside these labels.
Queue-row titles render the same formatting but keep link labels inert inside
the row-selection button; links remain active in the question detail.

Default Markdown images outside the timeline render directly as a phrasing `<img>` inside `<p>`
(`MarkdownZoomableImage`) with no wrapper `<span>` or corner hover button.
Inside a `TimelineImageScope`, `MarkdownZoomableImage` wraps images in phrasing `<span>` slots
so known-dimension images (HTML `width`/`height` or session-cached natural dimensions) reserve
their aspect box with a centered `<Spinner />` before decode, while unknown-dimension images either
hold the initial cold-load reveal until settled (bounded at 2.5s) or preload hidden at `0×0` inside
their `TimelineItemImageBatch` and reveal together in one commit (bounded at 3s) so multi-image
messages never step-shift the timeline.
Standalone images carry `cursor-zoom-in` and open the shared `document.body`
edge-to-edge `ImageLightbox` portal (`data-testid="image-lightbox"`, or
`data-testid="attach-lightbox"` when opened from timeline attachment thumbnails
in `components/content/attachments.tsx`) when clicked directly. Portalling to
`document.body` escapes `content-visibility: auto` containment on timeline rows.
The lightbox pins to `--visual-viewport-width` / `--visual-viewport-height` with
zero padding and computes exact aspect-ratio-preserving dimensions via the pure
`lightbox-model.ts` / `lightbox-interactions.ts` helpers (rendered by `image-lightbox.tsx`): large images and SVGs scale flush to at least one
pair of viewport edges, while small raster bitmaps cap initial auto-upscale at
`2×` natural pixels to stay crisp. All zoom/pan/gesture interactions stay
centered on the same geometry model without cropping, distortion, borders,
rounded corners, or drop shadows: clicking the image toggles fit vs detail zoom
anchored at the pointer, wheel/trackpad and touch pinch zoom continuously in
`[1×, 5×]`, dragging pans when zoomed (clamped inside the viewport), touch
swipe-down dismisses at fit scale with fading backdrop opacity, `+`/`-`/`0`
zoom and reset from the keyboard, and native right-click saving stays intact.
The top-right pill bar offers two safe-area-offset controls — download original
(`image-lightbox-download`) and close (`image-lightbox-close`) — with `Tab` /
`Shift+Tab` focus trapped across both buttons and `Escape` or clicking the
`cursor-zoom-out` backdrop dismissing the modal. Images nested inside a Markdown link (`[![alt](img)](url)`) take
`[a_&]:cursor-pointer` and skip the lightbox on click so enclosing external or
workspace file links activate normally (when `src` is empty or stripped by
sanitization, the static fallback `<img>` renders without lightbox wiring;
inline mode continues to omit `<img>` via the phrasing allowlist). The To user
document, standalone workspace image viewer, and composer attachment thumbnails
(`ZoomableImage`, with an optional `overlay` slot used by composer thumbnails to
reveal a hover/focus-visible `ZoomIn` icon overlay) open the same
`document.body` lightbox when clicking the image directly.

The renderer arrives through the same chunk seam as the code highlighter
(`components/content/lazy-chunk.ts`): the boundary reads it from
`useChatMarkdownRenderer()`, production shares one chunk per page, and a test
supplies its own chunk with a fake renderer instead of swapping the module's
import.

Verbatim monospace `pre` stays for content that is not Markdown prose: command output, system-generated `inbound_chat` bodies, attach captions, compact requests, lifecycle markers, logs, JSON and code.

Mermaid fences load a shared diagram renderer only when mounted. Strict security
and disabled automatic startup apply to every render; diagrams follow the resolved
light/dark theme. Loading and invalid or incomplete streaming diagrams show copyable
source. Completed diagrams show SVG inside a horizontal-only `ScrollArea`, with source-copy controls. Fenced code, GFM tables and display formulas scroll the same way (`.md-scroll-code`, `.md-scroll-table`, `.md-scroll-math` in globals.css); the code frame carries the card chrome so the border stays put while long lines scroll.
Inline code remains literal. Tests inject a lazy renderer through
`MermaidRendererProvider` without requiring SVG layout in happy-dom.

Production diagrams use the trusted response nonce for both measurement and the
returned SVG's generated root stylesheet. Mermaid 12.3.0 has no nonce option, so
its pinned pnpm patch reads the caller-owned measurement host's nonce before
inserting that stylesheet. The renderer reapplies the nonce to the sanitized
root stylesheet because serialization hides it on connected elements. Labels
and other source-authored elements never receive the response nonce. Keep the
patch until an upstream nonce API covers measurement as well as returned SVG;
a dependency update must verify both under the production policy. The library's
internal sanitizer can still report a transient style rejection while parsing
its serialized stylesheet; final diagram styles are authorized. Strict security
and the production CSP remain required.
