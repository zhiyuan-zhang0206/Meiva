import { useCallback, useEffect, useState } from "react";

import { readingExpansions, type ReloadRestoreConfig } from "../model/reading-position";

type Choices = ReadonlyMap<string, boolean>;

interface Expansion {
  threadKey: string | undefined;
  items: Choices;
  turns: Choices;
}

function keptExpansion(threadKey: string | undefined, restore: ReloadRestoreConfig): Expansion {
  const kept = threadKey !== undefined && restore.state === "enabled"
    ? readingExpansions.read(restore.session, threadKey, restore.now())
    : null;
  return { threadKey, items: new Map(kept?.items), turns: new Map(kept?.turns) };
}

// meiva:note
// The newest choice goes last, so the stored bound drops the oldest.
function toggled(choices: Choices, id: string, currentlyExpanded: boolean): Choices {
  const next = new Map(choices);
  next.delete(id);
  return next.set(id, !currentlyExpanded);
}

// meiva:note
// What the reader opened or closed by hand, kept per conversation in the tab's session.
// meiva:link ui/web/src/docs/frontend-state/scroll-memory.md
export function useTimelineExpansion({
  threadKey,
  reloadRestore,
}: {
  threadKey: string | undefined;
  reloadRestore: ReloadRestoreConfig;
}) {
  const [stored, setExpansion] = useState(() => keptExpansion(threadKey, reloadRestore));
  let expansion = stored;
  if (stored.threadKey !== threadKey) {
    expansion = keptExpansion(threadKey, reloadRestore);
    setExpansion(expansion);
  }

  const toggleTurn = useCallback((id: string, currentlyExpanded: boolean) => {
    setExpansion((prev) => ({ ...prev, turns: toggled(prev.turns, id, currentlyExpanded) }));
  }, []);
  const toggleExpanded = useCallback((id: string, currentlyExpanded: boolean) => {
    setExpansion((prev) => ({ ...prev, items: toggled(prev.items, id, currentlyExpanded) }));
  }, []);

  const { items, turns } = expansion;
  useEffect(() => {
    if (threadKey === undefined || reloadRestore.state !== "enabled" || items.size + turns.size === 0) return;
    readingExpansions.save(reloadRestore.session, threadKey, {
      items: [...items], turns: [...turns], savedAt: reloadRestore.now(),
    });
  }, [threadKey, reloadRestore, items, turns]);

  return { turnOverrides: turns, toggleTurn, overrides: items, toggleExpanded };
}
