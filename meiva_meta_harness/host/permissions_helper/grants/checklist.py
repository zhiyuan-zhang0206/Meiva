from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict

from meiva_meta_harness.host.permissions_helper.grants.catalog import (
    Grant,
    RequestMode,
    settings_url,
)
from meiva_meta_harness.host.permissions_helper.grants.gate import GateReport, GateState

_STATE_LABELS: dict[Grant, str] = {
    Grant.GRANTED: "granted",
    Grant.DENIED: "denied -- turn it on in System Settings",
    Grant.NOT_DETERMINED: "not granted yet",
    Grant.STALE: "granted in macOS; the helper has not read it yet",
    Grant.UNKNOWN: "not readable here",
}

_OPTIONAL_LABEL = "not granted -- not requested by Meiva"

_MODE_LABELS: dict[RequestMode, str] = {
    RequestMode.PROMPT: "a dialog can grant it",
    RequestMode.LIVE_EVENT: "granted per app, on first use",
    RequestMode.REPORT_ONLY: "reported, never requested",
}

_HEADLINES: dict[GateState, str] = {
    GateState.COMPLETE: "All desktop permissions are in place.",
    GateState.ACTION_REQUIRED: "Some permissions are still missing.",
    GateState.DEFERRED: "Some permissions are still missing (you chose to do this later).",
    GateState.UNAVAILABLE: "The permissions helper did not answer, so nothing was checked.",
    GateState.NOT_APPLICABLE: "This host needs no macOS permissions.",
}


class ChecklistItemPayload(TypedDict):
    id: str
    title: str
    group: str
    state: str
    state_label: str
    mode: str
    why: str
    jump: str
    verify: str
    restart: str
    required: bool
    blocking: bool
    detail: str


class ChecklistPayload(TypedDict):
    state: str
    headline: str
    checked_at: str
    diagnostic: str
    helper_reachable: bool
    helper_outdated: bool
    installed_source_hash: str | None
    expected_source_hash: str | None
    required_total: int
    required_missing: int
    items: list[ChecklistItemPayload]


@dataclass(frozen=True)
class ChecklistRow:
    id: str
    title: str
    group: str
    state: Grant
    state_label: str
    mode: str
    why: str
    jump: str
    verify: str
    restart: str
    required: bool
    blocking: bool = False
    detail: str = ""

    def to_payload(self) -> ChecklistItemPayload:
        return ChecklistItemPayload(
            id=self.id,
            title=self.title,
            group=self.group,
            state=self.state.value,
            state_label=self.state_label,
            mode=self.mode,
            why=self.why,
            jump=self.jump,
            verify=self.verify,
            restart=self.restart,
            required=self.required,
            blocking=self.blocking,
            detail=self.detail,
        )


RESTART_NOTE = (
    "If the helper build is outdated, run"
    " `meiva permissions update-helper`. A healthy current build stays running. If a new grant still requires a restart,"
    " save your work, log out of macOS and log back in, then run `meiva permissions status`."
)


def rows(report: GateReport) -> tuple[ChecklistRow, ...]:
    return tuple(
        ChecklistRow(
            id=status.item.id,
            title=status.item.title,
            group=status.item.group,
            state=status.grant,
            state_label=(
                _STATE_LABELS[status.grant]
                if status.item.required or status.grant is Grant.GRANTED
                else _OPTIONAL_LABEL
            ),
            mode=_MODE_LABELS[status.item.mode],
            why=status.item.why,
            jump=settings_url(status.item),
            verify=status.item.verify,
            restart=RESTART_NOTE if status.item.helper_restart else "",
            required=status.item.required,
            blocking=status.blocks,
            detail=status.detail,
        )
        for status in report.items
    )


def headline(report: GateReport) -> str:
    return _HEADLINES[report.state]


def _row_lines(row: ChecklistRow) -> list[str]:
    mark = "-" if row.blocking else ("x" if row.state is Grant.GRANTED else " ")
    label = "" if row.required else " (optional)"
    lines = ["", f"[{mark}] {row.title}{label} -- {row.state_label}", f"    why:    {row.why}"]
    lines.append(f"    how:    {row.mode}")
    if row.state is Grant.STALE:
        lines.append(f"    fix:    {row.restart}")
        return lines
    if not row.blocking:
        return lines
    lines.append(f"    open:   {row.jump}")
    lines.append(f"    verify: {row.verify}")
    if row.restart:
        lines.append(f"    after:  {row.restart}")
    return lines


def _count_line(checked: tuple[ChecklistRow, ...]) -> str:
    required = [row for row in checked if row.required]
    missing = [row for row in required if row.blocking]
    if not missing:
        return "Every required authorization is granted."
    return f"{len(missing)} of {len(required)} required authorizations are not granted."


def _recheck_lines() -> list[str]:
    return [
        "",
        "Re-check with `meiva permissions status`; grant what is still missing,",
        "then run `meiva permissions status` again -- nothing is assumed.",
    ]


def render_text(report: GateReport) -> str:
    lines = [headline(report), f"checked at {report.checked_at.isoformat(timespec='seconds')}"]
    if report.helper_outdated:
        installed = (report.installed_source_hash or "unknown")[:12]
        expected = (report.expected_source_hash or "unknown")[:12]
        lines.append(
            f"Permissions helper outdated (installed {installed}, expected {expected})."
            " Run `meiva permissions update-helper` or `meiva start` to update with the same signing certificate."
        )
    if report.diagnostic:
        lines.append(report.diagnostic)
    checked = rows(report)
    if not checked:
        return "\n".join(lines)
    lines.append(_count_line(checked))
    for row in checked:
        lines.extend(_row_lines(row))
    if report.state in (GateState.ACTION_REQUIRED, GateState.DEFERRED):
        lines.extend(_recheck_lines())
    return "\n".join(lines)


def payload(report: GateReport) -> ChecklistPayload:
    checked = rows(report)
    return ChecklistPayload(
        state=report.state.value,
        headline=headline(report),
        checked_at=report.checked_at.isoformat(),
        diagnostic=report.diagnostic,
        helper_reachable=report.helper_reachable,
        helper_outdated=report.helper_outdated,
        installed_source_hash=report.installed_source_hash,
        expected_source_hash=report.expected_source_hash,
        required_total=sum(1 for row in checked if row.required),
        required_missing=sum(1 for row in checked if row.blocking),
        items=[row.to_payload() for row in checked],
    )
