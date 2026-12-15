import { useMemo, useState, type RefObject } from "react";

import type { BackendTimelineItem } from "@/lib/contracts/types";
import type { CompactTransitionBuffer } from "@/lib/layout/compact-transition";
import { TIMELINE_TURN_ROW_GAP_PX } from "@/lib/layout/layout";
import { useUserSettings } from "@/lib/state/use-user-settings";
import { useLiveChatView } from "@/lib/transport/transport-context";

import { messageCardConfig } from "../card";
import { LiveClockGate, parseServerTimestampMs } from "../model/reasoning-clock";
import { classifyItem, inboundKind, type MarkdownMetadataClassifier } from "../model/runs";
import { groupTimelineSegments, isHumanMessageGroup, type RankedTimelineGroup } from "../model/segments";
import { useTimelineWindow, useTimelineWindowLimits } from "../model/use-timeline-window";
import { TimelineRow, cardConfigFor } from "../row";
import { PendingLiveActivityWindow, TurnBlock } from "../run-block";

export interface GroupEntry {
  group: RankedTimelineGroup;
  groupKey: string;
  virtualKey: string;
  isLiveTurn: boolean;
  runExpanded: boolean;
}

interface TurnKeySnapshot {
  threadKey: string | undefined;
  groups: RankedTimelineGroup[];
  bufferEpoch: number | undefined;
  nextSeq: number;
  virtualKeys: readonly string[];
  turnOverrideKeys: readonly string[];
  memberToVirtualKey: ReadonlyMap<string, string>;
  memberToOverrideKey: ReadonlyMap<string, string>;
}

function memberTurnIdentity(
  member: { source: "buffer" | "canonical"; rank: number; item: BackendTimelineItem },
  bufferEpoch: number | undefined,
): string {
  return `${member.source}:${member.source === "buffer" ? (bufferEpoch ?? "") : ""}:${member.rank}:${member.item.item_id}`;
}

// meiva:note
// Preserve TurnBlock React identity (virtualKey) and manual override key across
// front-of-turn mutations (follower 250-item trimming and older-page prepends).
// Walking groups and members from newest to oldest keeps an active trailing
// TurnBlock mounted with its measured inner row heights and scrollport intact
// even when its oldest item is trimmed or an adjacent head run merges in.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
function computeTurnKeySnapshot(
  groups: RankedTimelineGroup[],
  threadKey: string | undefined,
  bufferEpoch: number | undefined,
  prev: TurnKeySnapshot | null,
): TurnKeySnapshot {
  const sameThread = prev !== null && prev.threadKey === threadKey;
  const prevVirtualMap = sameThread ? prev.memberToVirtualKey : null;
  const prevOverrideMap = sameThread ? prev.memberToOverrideKey : null;
  let nextSeq = sameThread ? prev.nextSeq : 0;

  const virtualKeys = new Array<string>(groups.length);
  const turnOverrideKeys = new Array<string>(groups.length);
  const reservedWorkKeys = new Set(groups.flatMap((group) => {
    const owner = group.kind === "turn" ? group.prompt : group.slot;
    return owner ? [memberTurnIdentity(owner, bufferEpoch)] : [];
  }));
  const reservedVirtual = new Set(Array.from(reservedWorkKeys, (key) => `${threadKey ?? ""}:work:${key}`));
  const reservedOverride = new Set(Array.from(reservedWorkKeys, (key) => `work:${key}`));
  const claimedVirtual = new Set<string>();
  const claimedOverride = new Set<string>();
  const nextVirtualMap = new Map<string, string>();
  const nextOverrideMap = new Map<string, string>();

  for (let g = groups.length - 1; g >= 0; g--) {
    const group = groups[g];
    if (group.kind === "single") {
      const m = group.member;
      virtualKeys[g] = group.slot
        ? `${threadKey ?? ""}:work:${memberTurnIdentity(group.slot, bufferEpoch)}`
        : `${threadKey ?? ""}:${memberTurnIdentity(m, bufferEpoch)}`;
      turnOverrideKeys[g] = m.item.item_id;
      continue;
    }

    let resolvedVirtual: string | undefined;
    let resolvedOverride: string | undefined;
    if (prevVirtualMap && prevOverrideMap) {
      for (let i = group.members.length - 1; i >= 0; i--) {
        const memberId = memberTurnIdentity(group.members[i], bufferEpoch);
        const vCandidate = prevVirtualMap.get(memberId);
        const oCandidate = prevOverrideMap.get(memberId);
        if (
          vCandidate !== undefined &&
          oCandidate !== undefined &&
          !claimedVirtual.has(vCandidate) && !reservedVirtual.has(vCandidate) &&
          !claimedOverride.has(oCandidate) && !reservedOverride.has(oCandidate)
        ) {
          resolvedVirtual = vCandidate;
          resolvedOverride = oCandidate;
          break;
        }
      }
    }

    if (group.prompt) {
      const promptKey = memberTurnIdentity(group.prompt, bufferEpoch);
      resolvedVirtual = `${threadKey ?? ""}:work:${promptKey}`;
      resolvedOverride = `work:${promptKey}`;
    } else if (resolvedVirtual === undefined || resolvedOverride === undefined) {
      const first = group.members[0];
      const firstIdentity = memberTurnIdentity(first, bufferEpoch);
      const baseVirtual = `${threadKey ?? ""}:turn:${firstIdentity}`;
      const baseOverride = first.source === "canonical" && first.rank === 0
        ? first.item.item_id
        : `turn:${firstIdentity}`;
      if (claimedVirtual.has(baseVirtual) || claimedOverride.has(baseOverride)) {
        const suffix = nextSeq++;
        resolvedVirtual = `${baseVirtual}:${suffix}`;
        resolvedOverride = `${baseOverride}:${suffix}`;
      } else {
        resolvedVirtual = baseVirtual;
        resolvedOverride = baseOverride;
      }
    }

    claimedVirtual.add(resolvedVirtual);
    claimedOverride.add(resolvedOverride);
    virtualKeys[g] = resolvedVirtual;
    turnOverrideKeys[g] = resolvedOverride;
    for (const m of group.members) {
      const memberId = memberTurnIdentity(m, bufferEpoch);
      nextVirtualMap.set(memberId, resolvedVirtual);
      nextOverrideMap.set(memberId, resolvedOverride);
    }
  }

  return {
    threadKey,
    groups,
    bufferEpoch,
    nextSeq,
    virtualKeys,
    turnOverrideKeys,
    memberToVirtualKey: nextVirtualMap,
    memberToOverrideKey: nextOverrideMap,
  };
}

// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
function trailingMessagesSinceMs(groups: readonly RankedTimelineGroup[]): number | null {
  const last = groups.at(-1);
  let index = last?.kind === "turn" && !last.hasDetails ? groups.length - 2 : groups.length - 1;
  let since: number | null = null;
  while (index >= 0) {
    const group = groups[index];
    if (!isHumanMessageGroup(group)) break;
    since = parseServerTimestampMs(group.member.item.started_at) ?? since;
    index -= 1;
  }
  return since;
}

export function useTimelineGroupWindow({
  canonicalItems,
  compactBuffer,
  currentItems,
  threadKey,
  turnOverrides,
  turnActive,
  viewportRef,
  contentRef,
  isFollowing,
  pin,
  isMetadataOnly,
}: {
  canonicalItems: BackendTimelineItem[];
  compactBuffer: CompactTransitionBuffer | null;
  bufferedItems?: BackendTimelineItem[];
  currentItems: BackendTimelineItem[];
  threadKey: string | undefined;
  turnOverrides: ReadonlyMap<string, boolean>;
  turnActive: boolean;
  viewportRef: RefObject<HTMLElement | null>;
  contentRef: RefObject<HTMLDivElement | null>;
  isFollowing: () => boolean;
  pin: { itemId: string; rank: number } | null;
  isMetadataOnly?: MarkdownMetadataClassifier;
}) {
  const { activationRows, turnRows, measureRows } = useTimelineWindowLimits();
  const { settings } = useUserSettings();
  const expandWorkingBlock = settings["display.expand_working_block"] === true;

  const groups = useMemo(
    () => groupTimelineSegments(canonicalItems, compactBuffer, currentItems, turnActive, isMetadataOnly),
    [canonicalItems, compactBuffer, currentItems, turnActive, isMetadataOnly],
  );

  const bufferEpoch = compactBuffer?.epoch;
  const [turnKeySnapshot, setTurnKeySnapshot] = useState<TurnKeySnapshot>(() =>
    computeTurnKeySnapshot(groups, threadKey, bufferEpoch, null),
  );
  let activeTurnKeys = turnKeySnapshot;
  if (
    turnKeySnapshot.groups !== groups ||
    turnKeySnapshot.threadKey !== threadKey ||
    turnKeySnapshot.bufferEpoch !== bufferEpoch
  ) {
    activeTurnKeys = computeTurnKeySnapshot(groups, threadKey, bufferEpoch, turnKeySnapshot);
    setTurnKeySnapshot(activeTurnKeys);
  }

  const activeGroup = groups.length - 1;
  const hasActiveOwnerWork = groups.some((group) => group.kind === "turn" &&
    group.ownerActive === true);
  const groupEntries = useMemo<GroupEntry[]>(() => groups.map((group, index) => {
    const groupKey = activeTurnKeys.turnOverrideKeys[index];
    const virtualKey = activeTurnKeys.virtualKeys[index];
    // meiva:note
    // Manual toggles take precedence over the live expansion preference,
    // including when the turn settles.
    // meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
    const isLiveTurn = group.kind === "turn" &&
      (group.ownerActive ?? (turnActive && !hasActiveOwnerWork && index === activeGroup));
    const runExpanded = group.kind === "turn" && group.hasDetails && (turnOverrides.has(groupKey)
      ? (turnOverrides.get(groupKey) ?? false)
      : isLiveTurn && expandWorkingBlock);
    return { group, groupKey, virtualKey, isLiveTurn, runExpanded };
  }), [groups, activeTurnKeys, turnOverrides, turnActive, expandWorkingBlock, activeGroup, hasActiveOwnerWork]);

  const renderedRows = groupEntries.reduce(
    (total, { group, runExpanded }) =>
      total + (group.kind === "turn" && runExpanded ? group.members.length : 1),
    0,
  );
  const virtualEnabled = renderedRows > activationRows;
  const virtualGroups = useMemo(() => groupEntries.map(({ group, virtualKey, runExpanded }) => {
    const members = group.kind === "single" ? [group.member] : group.members;
    return {
      key: virtualKey,
      rank: members.at(0)?.rank ?? (group.kind === "turn" ? group.prompt?.rank ?? 0 : 0),
      itemIds: members.map((m) => m.item.item_id),
      memberRankKeys: members.map((m) => `${m.rank}:${m.item.item_id}`),
      estimatedHeight: group.kind === "turn"
        ? (runExpanded ? 60 + members.length * 80 + Math.max(0, members.length - 1) * TIMELINE_TURN_ROW_GAP_PX : 32)
        : 80,
      expandedRows: group.kind === "turn" && runExpanded
        ? members.map((m) => `${virtualKey}:${m.source}:${m.rank}:${m.item.item_id}`)
        : null,
    };
  }), [groupEntries]);

  const { range: virtualRange, rowRange } = useTimelineWindow({
    groups: virtualGroups,
    enabled: virtualEnabled,
    turnRows,
    measureRows,
    viewportRef,
    contentRef,
    isFollowing,
    identity: threadKey ?? null,
    pin,
    tail: isFollowing(),
  });

  return { groups, groupEntries, virtualEnabled, virtualRange, rowRange, turnRows };
}

export function TimelineGroupList({
  items,
  compactBuffer,
  streamingCode,
  turnActive,
  loading = false,
  activeTurnStartedAt = null,
  overrides,
  toggleExpanded,
  toggleTurn,
  groups,
  groupEntries,
  virtualEnabled,
  virtualRange,
  rowRange,
}: {
  items: BackendTimelineItem[];
  compactBuffer: CompactTransitionBuffer | null;
  streamingCode: boolean;
  turnActive: boolean;
  loading?: boolean;
  activeTurnStartedAt?: string | null;
  overrides: ReadonlyMap<string, boolean>;
  toggleExpanded: (id: string, currentlyExpanded: boolean) => void;
  toggleTurn: (id: string, currentlyExpanded: boolean, button: HTMLButtonElement) => void;
  groups: RankedTimelineGroup[];
  groupEntries: GroupEntry[];
  virtualEnabled: boolean;
  virtualRange: { start: number; end: number; before: number; after: number };
  rowRange: (index: number) => { start: number; end: number; before: number; after: number };
}) {
  const roster = useLiveChatView()?.agents;
  const senderRoster = useMemo(() => roster && new Map(roster.map((agent) => [agent.agent, agent])), [roster]);
  const renderRow = (
    item: BackendTimelineItem,
    index: number,
    source: "buffer" | "canonical",
    rank: number,
  ) => {
    const renderKey = source === "buffer"
      ? `buffer:${compactBuffer?.epoch}:${rank}:${item.item_id}`
      : `canonical:${item.item_id}`;
    const config = senderRoster && item.kind === "inbound_chat" && inboundKind(item.source) === "agent"
      ? messageCardConfig(item, senderRoster)
      : cardConfigFor(item);
    const streaming =
      streamingCode && index === items.length - 1 && item.kind === "agent_code" && !item.ownerWorkTurn;

    if (config === null) {
      return (
        <TimelineRow
          key={renderKey}
          timelineSource={source} displayRank={rank}
          item={item}
          config={null}
          streaming={streaming}
          expanded={false}
          copyable={false}
          onToggle={toggleExpanded}
        />
      );
    }

    const isPrimary = classifyItem(item) === "primary";
    const defaultExpanded = isPrimary || config.fixedDefault;
    const expanded = overrides.get(item.item_id) ?? defaultExpanded;
    const copyable = expanded && !item.partial;

    return (
      <TimelineRow
        key={renderKey}
        timelineSource={source} displayRank={rank}
        item={item}
        config={config}
        streaming={streaming}
        expanded={expanded}
        copyable={copyable}
        onToggle={toggleExpanded}
      />
    );
  };

  // meiva:note
  // Initial source reads and reader paging already present a ring. Only a qualified
  // source without a competing reader ring can present the first-step wait inline.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/loading-ring.md
  const lastGroup = groups.length > 0 ? groups[groups.length - 1] : null;
  const hasLiveTurn = groupEntries.some(({ isLiveTurn }) => isLiveTurn);
  const showPendingActivityWindow =
    !loading && turnActive && !hasLiveTurn &&
    (lastGroup === null || isHumanMessageGroup(lastGroup));
  const activeTurnStartedAtMs = parseServerTimestampMs(activeTurnStartedAt);
  const lastItemTimeMs = useMemo(() => {
    for (let i = items.length - 1; i >= 0; i -= 1) {
      const timestamp = parseServerTimestampMs(items[i].ended_at) ?? parseServerTimestampMs(items[i].started_at);
      if (timestamp !== null) return timestamp;
    }
    return null;
  }, [items]);
  const lastKnownMs = trailingMessagesSinceMs(groups) ?? lastItemTimeMs;
  const ownerInput = lastGroup?.kind === "single" && lastGroup.member.item.ownerWorkTurn;
  const emptyBlockStartMs = ownerInput ? activeTurnStartedAtMs :
    activeTurnStartedAtMs === null
      ? lastKnownMs
      : Math.max(activeTurnStartedAtMs, lastKnownMs ?? activeTurnStartedAtMs);

  return (
    <>
      {virtualEnabled && virtualRange.before > 0 ? (
        <div data-timeline-spacer="before" style={{ height: virtualRange.before }} aria-hidden="true" />
      ) : null}
      <LiveClockGate value={turnActive || hasLiveTurn}>
        {groupEntries.slice(virtualRange.start, virtualRange.end).map(({ group, groupKey, virtualKey, isLiveTurn, runExpanded }, offset) => {
          const renderedGroup = (() => {
            if (group.kind === "single") {
              const { item, index, source, rank } = group.member;
              return renderRow(item, index, source, rank);
            }

            const first = group.members.at(0);
            const anchor = first ?? group.prompt;
            if (!anchor) return null;
            const ownerId = group.prompt?.item.ownerWorkTurn?.id ?? anchor.item.ownerWorkTurn?.id;
            const turnId = ownerId ?? first?.item.item_id ?? `_work.${anchor.item.item_id}`;
            const rows = rowRange(virtualRange.start + offset);
            return (
              <TurnBlock
                id={turnId}
                toggleKey={groupKey}
                memberIds={group.members.map((m) => m.item.item_id)}
                memberRanks={group.members.map((m) => `${m.rank}:${m.item.item_id}`)}
                memberSources={group.members.map((m) => `${m.source}:${m.rank}:${m.item.item_id}`)}
                summary={group.summary}
                hasOwnerNote={group.members.some(({ item }) => item.ownerWorkTurn && item.kind === "agent_chat")}
                hasDetails={group.hasDetails}
                expanded={runExpanded}
                onToggle={toggleTurn}
                turnActive={isLiveTurn}
                ownerTurn={group.ownerActive !== null}
                activeTurnStartedAtMs={isLiveTurn && group.ownerActive === null ? emptyBlockStartMs : null}
                liveWindow={isLiveTurn}
                timelineSource={anchor.source}
                displayRank={anchor.rank}
              >
                {runExpanded && rows.before > 0 ? <div data-timeline-spacer="turn-before" style={{ height: rows.before }} aria-hidden="true" /> : null}
                {runExpanded ? (
                  group.members.slice(rows.start, rows.end).map((m) => {
                    const rowKey = `${virtualKey}:${m.source}:${m.rank}:${m.item.item_id}`;
                    return (
                      <div key={rowKey} data-virtual-row={rowKey}>
                        {renderRow(m.item, m.index, m.source, m.rank)}
                      </div>
                    );
                  })
                ) : null}
                {runExpanded && rows.after > 0 ? <div data-timeline-spacer="turn-after" style={{ height: rows.after }} aria-hidden="true" /> : null}
              </TurnBlock>
            );
          })();
          return (
            <div key={virtualKey} data-virtual-group={virtualKey} className="py-1">
              {renderedGroup}
            </div>
          );
        })}
        {showPendingActivityWindow ? (
          <div className="py-1">
            <PendingLiveActivityWindow startedAtMs={emptyBlockStartMs} />
          </div>
        ) : null}
      </LiveClockGate>
      {virtualEnabled && virtualRange.after > 0 ? (
        <div data-timeline-spacer="after" style={{ height: virtualRange.after }} aria-hidden="true" />
      ) : null}
    </>
  );
}
