export const quoteExcluded = "input,textarea,button,[role=button],[contenteditable],[data-quote-exclude]";

export function parentElement(node: Node): Element | null {
  return node instanceof Element ? node : node.parentElement;
}


const textEscapes = /[\\`*_{}[\]<>|~$]/g;

function escapeText(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(textEscapes, "\\$&")
    .replace(/^( {0,3})(#+|=+|-+|\+|\d+[.)])(?=\s|$)/gm, (_, space: string, marker: string) =>
      space + marker.slice(0, -1) + "\\" + marker.slice(-1));
}

function delimit(text: string, mark: string): string {
  return text.replace(/\S(?:[\s\S]*\S)?/, (value) => mark + value + mark);
}

export function codeFence(text: string, min: number): string {
  return "`".repeat(Math.max(min, ...(text.match(/`+/g) ?? []).map((run) => run.length + 1)));
}

function block(text: string): string {
  return text ? `\n\n${text}\n\n` : "";
}

function prefixLines(text: string, first: string, rest: string): string {
  const [line, ...lines] = text.split("\n");
  return first + line + lines.map((next) => `\n${next ? rest + next : ""}`).join("");
}

function codeText(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) return node.textContent ?? "";
  if (!(node instanceof Element) || node.matches(quoteExcluded)) return "";
  if (node.tagName === "BR") return "\n";
  return Array.from(node.childNodes, codeText).join("");
}

function codeBlock(pre: Element): string {
  const language = pre.getAttribute("data-code-language")
    ?? pre.querySelector("code")?.className.match(/(?:^|\s)language-([\w+#.-]+)/)?.[1] ?? "";
  const lines = Array.from(pre.children).filter((child) => child.tagName === "DIV");
  const text = lines.length ? lines.map(codeText).join("\n") : codeText(pre);
  if (!text.trim()) return "";
  const mark = codeFence(text, 3);
  return block(`${mark}${language}\n${text}\n${mark}`);
}

function inlineCode(text: string): string {
  if (!text.trim()) return text;
  const mark = codeFence(text, 1);
  const pad = /^[ `]|[ `]$/.test(text) ? " " : "";
  return mark + pad + text + pad + mark;
}

function joinMarkdown(parts: string[]): string {
  return parts.reduce((text, next) => {
    if (text.endsWith("\n\n") || next.startsWith("\n\n")) {
      return text.trimEnd() + "\n\n" + next.trimStart();
    }
    return text + next;
  }, "");
}

type SourceOf = (node: Element) => Element;

function tableMarkdown(table: Element, sourceOf: SourceOf, render: (node: Node) => string): string {
  const rows = Array.from(table.querySelectorAll<HTMLTableRowElement>("tr"), (row) => {
    const cells = new Map(Array.from(row.cells, (cell) => {
      const origin = sourceOf(cell);
      const column = origin instanceof HTMLTableCellElement ? origin.cellIndex : cell.cellIndex;
      return [column, render(cell).trim().replace(/(?<!\\)\|/g, "\\|").replace(/\n+/g, "<br>")];
    }));
    return { header: row.parentElement?.tagName === "THEAD", cells };
  }).filter(({ cells }) => cells.size > 0);
  if (!rows.some(({ cells }) => Array.from(cells.values()).some(Boolean))) return "";
  const columns = Array.from(new Set(rows.flatMap(({ cells }) => Array.from(cells.keys())))).sort((a, b) => a - b);
  const header = rows[0]?.header ? rows.shift() : undefined;
  const format = (cells: string[]) => `| ${cells.join(" | ")} |`;
  return block([
    format(columns.map((column) => header?.cells.get(column) ?? "")),
    format(columns.map(() => "---")),
    ...rows.map(({ cells }) => format(columns.map((column) => cells.get(column) ?? ""))),
  ].join("\n"));
}

function serializer(sourceOf: SourceOf): (node: Node) => string {
  function children(node: Node): string {
    return joinMarkdown(Array.from(node.childNodes, render));
  }

  function render(node: Node): string {
    if (node.nodeType === Node.TEXT_NODE) return escapeText(node.textContent ?? "");
    if (!(node instanceof Element) || node.matches(quoteExcluded)) return "";

    const tag = node.tagName;
    if (node.matches(".katex, .katex-display")) {
      const latex = sourceOf(node).querySelector('annotation[encoding="application/x-tex"]')?.textContent;
      if (latex) return node.matches(".katex-display") ? block(`$$\n${latex}\n$$`) : `\\(${latex}\\)`;
    }
    if (node.localName === "svg" || node.matches(".katex-html, .katex-mathml")) return "";
    if (tag === "PRE") return codeBlock(node);
    if (tag === "CODE") return inlineCode(codeText(node).replace(/\n/g, " "));
    if (tag === "TABLE") return tableMarkdown(node, sourceOf, render);
    if (tag === "BR") return "\n";
    if (tag === "HR") return block("---");

    const content = children(node);
    if (/^H[1-6]$/.test(tag) && content.trim()) return block(`${"#".repeat(Number(tag[1]))} ${content.trim()}`);
    switch (tag) {
      case "EM": case "I": return delimit(content, "*");
      case "STRONG": case "B": return delimit(content, "**");
      case "DEL": case "S": return delimit(content, "~~");
      case "SUB": case "SUP": case "MARK":
        return content.trim() ? `<${node.localName}>${content}</${node.localName}>` : content;
      case "A": {
        const href = node.getAttribute("href");
        return href && content.trim()
          ? `[${content}](<${href.replace(/&/g, "&amp;").replace(/[<>\\\r\n]/g, encodeURIComponent)}>)`
          : content;
      }
      case "BLOCKQUOTE": return content.trim() ? block(prefixLines(content.trim(), "> ", "> ")) : "";
      case "UL": case "OL": {
        const source = sourceOf(node);
        const first = source instanceof HTMLOListElement ? source.start : 1;
        const items = Array.from(node.children).filter((item) => item.tagName === "LI");
        return block(items.map((item) => {
          const text = children(item).trim();
          if (!text) return "";
          const index = Array.from(source.children).indexOf(sourceOf(item));
          const marker = tag === "OL" ? `${first + index}. ` : "- ";
          const task = sourceOf(item).querySelector(':scope > input[type="checkbox"], :scope > p > input[type="checkbox"]');
          const check = task instanceof HTMLInputElement ? (task.checked ? "[x] " : "[ ] ") : "";
          return prefixLines(check + text, marker, " ".repeat(marker.length));
        }).filter(Boolean).join("\n"));
      }
      case "DIV": case "P": case "SECTION": case "FIGURE": case "FIGCAPTION":
        return block(content.trim());
      default: return content;
    }
  }

  return render;
}

const LIST_ITEM_TAGS = new Set(["LI"]);
const TABLE_INNER_TAGS = new Set(["TD", "TH", "TR", "THEAD", "TBODY", "TFOOT"]);

function hasVisibleContent(node: Node): boolean {
  if (node.nodeType === Node.TEXT_NODE) return /\S/.test(node.textContent ?? "");
  if (node.nodeType === Node.DOCUMENT_FRAGMENT_NODE) {
    return Array.from(node.childNodes).some(hasVisibleContent);
  }
  if (
    !(node instanceof Element)
    || node.matches(quoteExcluded)
    || node.localName === "svg"
    || node.matches(".katex-mathml")
  ) {
    return false;
  }
  if (node.tagName === "HR") return true;
  return Array.from(node.childNodes).some(hasVisibleContent);
}

function coversElement(range: Range, element: Element): boolean {
  const before = element.ownerDocument.createRange();
  before.setStart(element, 0);
  before.setEnd(range.startContainer, range.startOffset);
  if (hasVisibleContent(before.cloneContents())) return false;

  const after = element.ownerDocument.createRange();
  after.setStart(range.endContainer, range.endOffset);
  after.setEnd(element, element.childNodes.length);
  return !hasVisibleContent(after.cloneContents());
}

function hasDirectChildTag(fragment: DocumentFragment, tags: ReadonlySet<string>): boolean {
  return Array.from(fragment.childNodes).some(
    (child) => child instanceof Element && tags.has(child.tagName),
  );
}

function shouldWrapAncestor(source: Element, range: Range, fragment: DocumentFragment): boolean {
  const tag = source.tagName;
  if (tag === "TD" || tag === "TH") return false;
  if (tag === "TR" || tag === "THEAD" || tag === "TBODY" || tag === "TFOOT" || tag === "TABLE") {
    return hasDirectChildTag(fragment, TABLE_INNER_TAGS);
  }
  if (tag === "UL" || tag === "OL") {
    return hasDirectChildTag(fragment, LIST_ITEM_TAGS);
  }
  if (tag === "LI" || tag === "BLOCKQUOTE" || /^H[1-6]$/.test(tag)) {
    return coversElement(range, source);
  }
  return true;
}

export function selectionMarkdown(range: Range, body: Element): string {
  if (range.collapsed) return "";
  const fragment = range.cloneContents();
  const sources = new WeakMap<Element, Element>();
  const common = range.commonAncestorContainer;

  const firstClonedChild = new Map<Node, number>([[range.startContainer, range.startOffset]]);
  for (let node = range.startContainer; node !== common && node.parentNode; node = node.parentNode) {
    firstClonedChild.set(node.parentNode, Array.from<Node>(node.parentNode.childNodes).indexOf(node));
  }
  function matchChildren(clone: Node, source: Node): void {
    const offset = firstClonedChild.get(source) ?? 0;
    Array.from(clone.childNodes).forEach((child, index) => {
      const original = source.childNodes[offset + index];
      if (child instanceof Element && original instanceof Element) {
        sources.set(child, original);
        matchChildren(child, original);
      }
    });
  }
  if (common instanceof Element) matchChildren(fragment, common);
  for (let source = common instanceof Element ? common : common.parentElement; source; source = source.parentElement) {
    if (shouldWrapAncestor(source, range, fragment)) {
      const wrapper = source.cloneNode(false);
      if (wrapper instanceof Element) {
        sources.set(wrapper, source);
        wrapper.append(fragment);
        fragment.append(wrapper);
      }
    }
    if (source === body) break;
  }
  return Array.from(fragment.childNodes, serializer((node) => sources.get(node) ?? node))
    .join("").trim();
}
