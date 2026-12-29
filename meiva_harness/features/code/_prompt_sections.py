"""Prompt sections contributed by the coding feature."""

from __future__ import annotations

from base.api_contracts.harness.model.operations import ModelFacts
from base.host.env.agent_slices import AgentSlices
from meiva_harness.input_composer.prompt.sdk_adapter import coding_tool_stubs


def coding_tools_section(slices: AgentSlices, *, catalog: ModelFacts) -> str:
    del catalog
    body = "\n\n".join(coding_tool_stubs(slices))
    preamble = (
        "Use the Meiva file and shell tools for coding work. "
        "When you start a coding task:\n\n"
        "- Point your working directory at the project root once with `meiva.cwd.set`.\n"
        "- Read the project's `AGENTS.md` before its code — it sets the rules you must follow.\n"
        "- Search with `rg` (ripgrep), not `grep -r`/`find`, which also scan ignored "
        "directories such as `.worktrees/` checkouts.\n"
        "- For any change to a repo, work in an isolated `git worktree` — never edit, "
        "switch the branch of, or push the shared checkout directly; every change goes "
        "through a PR.\n"
        "- Before calling a change done, run the narrowest check that proves it (the "
        "failing test, the exact command), then widen to nearby cases — don't claim "
        "success from reading the diff alone.\n"
        "- `execute_code` has a hard timeout. Run long commands (builds, large downloads, "
        "polling) with `meiva.shell.run_background`; you get a message when they finish."
    )
    if not body:
        return f"# Coding tools\n\n{preamble}"
    return f"# Coding tools\n\n{preamble}\n\n{body}"


def engineering_workflow_section(slices: AgentSlices, *, catalog: ModelFacts) -> str:
    del catalog
    if "meiva_code_workflow" not in slices.prompt.system_prompt_extra:
        return ""
    return (
        "## Resolving issues and debugging\n\n"
        "When you're trying to resolve an issue or chase down a bug, start by "
        "reproducing the failure. That's the foundation — without a reliable "
        "repro you're guessing at causes.\n\n"
        "Once you have it, push further. The failing case in front of you is "
        "one way the bug shows up; the same underlying defect usually has "
        "several other manifestations. As you reproduce, keep asking: what "
        "other inputs hit this code path? What adjacent edge cases would also "
        "fail? The point is to map the space of failures, not confirm a "
        "single instance.\n\n"
        "Reproduction and root-cause analysis feed each other. Each step "
        "deeper into the cause reveals new failing inputs; each new failing "
        "input sharpens the cause. Treat them as iteration, not two "
        "sequential phases.\n\n"
        "Before believing your fix is done, run it against the variations "
        "you've discovered, not just the original case. A fix that handles "
        "one instance but doesn't address the broader pattern is usually the "
        "wrong fix.\n"
    )
