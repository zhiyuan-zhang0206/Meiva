"""Appended to HTML responses inside the opaque preview frame."""

HTML_BRIDGE = b"""
<script>
(() => {
  if (window.parent === window) return;

  // The first three path components name the API, the preview route and the grant.
  // URL resolution collapses dot segments before we check the directory boundary.
  const prefix = location.pathname.split('/').slice(0, 4).join('/') + '/';
  document.addEventListener('click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey) return;
    const link = event.target.closest('a[href]');
    if (!link || link.hasAttribute('download')) return;
    const href = link.getAttribute('href').trim();
    if (!href || href.startsWith('#')) return;
    const url = new URL(href, location.href);
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return;
    if (url.origin !== location.origin) {
      link.setAttribute('target', '_blank');
      link.setAttribute('rel', 'noopener noreferrer');
      return;
    }
    event.preventDefault();
    if (!url.pathname.startsWith(prefix)) return;
    try {
      const path = decodeURIComponent(url.pathname.slice(prefix.length));
      const anchor = decodeURIComponent(url.hash.slice(1));
      window.parent.postMessage({type: 'meiva:html-navigate', path, anchor}, '*');
    } catch (error) {
      if (!(error instanceof URIError)) throw error;
    }
  });

  const type = 'meiva:html-selection';
  const max = 8192;
  let raf = 0, dismissed = false, wasEmpty = true;

  function post(text = '', rect = null) {
    if (!text && wasEmpty) return;
    wasEmpty = !text;
    window.parent.postMessage({type, text: text.slice(0, max), rect}, '*');
  }

  function visible(rect) {
    return (rect.width > 0 || rect.height > 0) && rect.bottom > 0 &&
      rect.top < innerHeight && rect.right > 0 && rect.left < innerWidth;
  }

  function measure() {
    raf = 0;
    const selection = window.getSelection();
    if (dismissed || !selection || !selection.rangeCount || selection.isCollapsed) return post();
    const text = selection.toString().trim();
    if (!text) return post();
    const range = selection.getRangeAt(0);
    const last = Array.from(range.getClientRects()).filter(visible).pop();
    const rect = last || range.getBoundingClientRect();
    if (!visible(rect)) return post();
    const {left, top, right, bottom, width, height} = rect;
    post(text, {left, top, right, bottom, width, height});
  }

  function schedule() {
    if (!raf) raf = requestAnimationFrame(measure);
  }
  function active() {
    dismissed = false;
    schedule();
  }
  function onKey(event) {
    if (event.key === 'Escape') {
      dismissed = true;
      post();
    } else if (event.type === 'keyup') active();
  }
  document.addEventListener('selectionchange', active);
  document.addEventListener('mouseup', active);
  document.addEventListener('keyup', onKey);
  document.addEventListener('keydown', onKey);
  window.addEventListener('scroll', schedule, {capture: true, passive: true});
  window.addEventListener('resize', schedule, {passive: true});
  window.addEventListener('message', event => {
    if (event.source !== window.parent || event.data?.type !== 'meiva:html-selection-clear') return;
    dismissed = false;
    window.getSelection()?.removeAllRanges();
    post();
  });
})();
</script>
"""
