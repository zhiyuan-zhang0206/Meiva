import { HARNESSES, type Harness } from "../contracts/models";

export { HARNESSES, type Harness };

export { formatHarnessDisplayName as harnessDisplayName } from "../format/config/config-display";

// meiva:note
// Display name: the wire value is snake_case, the UI shows the CLI's own name.
// meiva:link ui/web/src/docs/frontend-components/model-presentation.md
export function harnessLabel(harness: Harness): string {
  switch (harness) {
    case "meiva":
      return "Meiva";
    case "claude_code":
      return "Claude Code";
    case "codex":
      return "Codex";
    case "antigravity":
      return "Antigravity";
  }
}
