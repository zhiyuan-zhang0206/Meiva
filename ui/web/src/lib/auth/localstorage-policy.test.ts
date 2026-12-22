// Guards the state policy: localStorage is only for a small, fixed set of
// EPHEMERAL, per-device selections (plus library-managed panel split ratios); a
// durable preference belongs to the host, never to one browser. This test scans
// the frontend source so a regression — a new preference persisted to
// localStorage — fails here instead of silently shipping an un-synced island.
//
// If you are INTENTIONALLY adding an ephemeral per-device localStorage key,
// update the allowlists below AND annotate the call site with why it is exempt.

import { readdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

const SRC_DIR = join(dirname(fileURLToPath(import.meta.url)), "..", "..");

// Files permitted to call localStorage.setItem directly. Each is an EPHEMERAL,
// per-device selection deliberately kept on this device.
const SETITEM_ALLOWLIST = new Set<string>([
  // meiva:note
  // meiva.home.showHiddenAgents: whether this device lists hidden conversations.
  // meiva:link ui/web/src/docs/frontend-state/frontend-state.md
  "lib/agents/show-hidden.ts",
  "lib/agents/use-conversation-selection.ts", // meiva.active.agent_id — last-viewed agent
  // meiva:note
  // meiva.home.contextPanelOpen: shared-context panel open/closed on this device.
  // meiva:link ui/web/src/docs/frontend-state/frontend-state.md
  "lib/context/context-panel-open.ts",
  // meiva:note
  // meiva.home.fileTreeWidth: workspace file tree width on this device.
  // meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
  "lib/context/file-tree-width.ts",
  // meiva:note
  // meiva.home.sidebarOpen: left sidebar open/closed on this device.
  // meiva:link ui/web/src/docs/frontend-state/frontend-state.md
  "lib/layout/sidebar-open.ts",
]);

// Files permitted to configure a react-resizable-panels split layout through
// useDefaultLayout (a per-viewport ratio persisted by the library itself).
const AUTOSAVE_ALLOWLIST = new Set<string>([
  "components/shell/home-layout.tsx", // home Agent Tree + Inspector panel split ratios
]);

// The complete set of meiva-namespaced storage keys allowed in source.
const ALLOWED_KEYS = new Set<string>([
  "meiva.active.agent_id",
  "meiva.home.contextPanelOpen",
  "meiva.home.fileTreeWidth",
  "meiva.home.sidebarOpen",
  "meiva.home.showHiddenAgents",
  "meiva.memory.graph.split",
  "meiva.home.columns.context",
  "meiva.home.columns.mobile",
  "meiva.home.context.desktop",
]);

function sourceFiles(): { rel: string; src: string }[] {
  return readdirSync(SRC_DIR, { recursive: true })
    .map((p) => String(p).split("\\").join("/"))
    .filter((rel) => rel.endsWith(".ts") || rel.endsWith(".tsx"))
    .filter((rel) => !rel.endsWith(".test.ts") && !rel.endsWith(".test.tsx"))
    .filter((rel) => !rel.startsWith("test-support/"))
    .map((rel) => ({ rel, src: readFileSync(join(SRC_DIR, rel), "utf8") }));
}

const SOURCE_FILES = sourceFiles();

describe("localStorage state policy", () => {
  it("only allowlisted files call localStorage.setItem", () => {
    const offenders = SOURCE_FILES
      .filter(({ src }) => /localStorage\.setItem\s*\(/.test(src))
      .map(({ rel }) => rel)
      .filter((rel) => !SETITEM_ALLOWLIST.has(rel));
    expect(offenders, "new localStorage.setItem writer — only ephemeral per-device selections may use localStorage").toEqual([]);
  });

  it("only allowlisted files configure react-resizable-panels layouts", () => {
    const offenders = SOURCE_FILES
      .filter(({ src }) => src.includes("useDefaultLayout("))
      .map(({ rel }) => rel)
      .filter((rel) => !AUTOSAVE_ALLOWLIST.has(rel));
    expect(offenders).toEqual([]);
  });

  it("every meiva-namespaced storage key in the allowed files is on the allowlist", () => {
    const files = new Set([...SETITEM_ALLOWLIST, ...AUTOSAVE_ALLOWLIST]);
    const byRel = new Map(SOURCE_FILES.map(({ rel, src }) => [rel, src]));
    const found = new Set<string>();
    for (const f of files) {
      const src = byRel.get(f);
      if (!src) throw new Error(`allowlisted file not found in source scan: ${f}`);
      for (const m of src.matchAll(/["'](meiva[.:-][A-Za-z0-9_.:-]*)["']/g)) {
        found.add(m[1]);
      }
    }
    const unexpected = [...found].filter((k) => !ALLOWED_KEYS.has(k));
    expect(unexpected, "unexpected localStorage key — is it an ephemeral selection? a durable preference belongs to the host").toEqual([]);
  });
});
