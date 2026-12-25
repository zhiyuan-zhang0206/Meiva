"use client";

import { useEffect, useState } from "react";

import { useBrowser } from "@/lib/browser/browser-provider";
import {
  readWorkspaceFileHistoryState,
  withWorkspaceFileHistoryState,
  workspaceTabKey,
  type WorkspaceFileHistoryState,
} from "@/lib/context/live-workspace-tab";
import type { LiveWorkspaceFile } from "@/lib/transport/transport-context";

function selection(
  path: string,
  lineRange?: string,
  sourceItemId?: string,
  via?: readonly string[],
  kind?: "dir",
): LiveWorkspaceFile {
  const fragment = path.includes("#") ? path.slice(path.indexOf("#") + 1) : "";
  let anchor: string | undefined;
  if (fragment && !lineRange) {
    try {
      anchor = decodeURIComponent(fragment);
    } catch {
      anchor = fragment;
    }
  }
  const bare = path.split("#", 1)[0].trim();
  const resolvedKind = kind === "dir" || (lineRange === undefined && bare.length > 0 && bare.endsWith("/"))
    ? "dir"
    : undefined;
  return {
    path,
    lineRange,
    sourceItemId,
    anchor,
    via,
    ...(resolvedKind === "dir" ? { kind: "dir" as const } : {}),
  };
}

function historyEntry(scope: string, file: LiveWorkspaceFile | undefined): WorkspaceFileHistoryState | undefined {
  if (!file) return undefined;
  return {
    scope,
    path: file.path,
    ...(file.lineRange !== undefined ? { lineRange: file.lineRange } : {}),
    ...(file.sourceItemId !== undefined ? { sourceItemId: file.sourceItemId } : {}),
    ...(file.via !== undefined && file.via.length > 0 ? { via: file.via } : {}),
    ...(file.kind === "dir" ? { kind: "dir" as const } : {}),
  };
}

function sameHistoryEntry(
  a: WorkspaceFileHistoryState | undefined,
  b: WorkspaceFileHistoryState | undefined,
): boolean {
  if (a === undefined || b === undefined) return a === b;
  if (
    a.scope !== b.scope ||
    a.path !== b.path ||
    a.lineRange !== b.lineRange ||
    a.sourceItemId !== b.sourceItemId ||
    a.kind !== b.kind
  ) {
    return false;
  }
  const viaA = a.via ?? [];
  const viaB = b.via ?? [];
  return viaA.length === viaB.length && viaA.every((step, index) => step === viaB[index]);
}

export function useLiveWorkspaceTabs(scope: string | undefined) {
  const navigation = useBrowser().navigation;
  const [state, setState] = useState<ReadonlyMap<string, {
    active?: LiveWorkspaceFile;
    tabs: readonly LiveWorkspaceFile[];
  }>>(() => new Map());
  const current = scope ? state.get(scope) : undefined;

  function select(file: LiveWorkspaceFile | undefined, close?: LiveWorkspaceFile) {
    if (!scope) return;
    setState((all) => {
      const previous = all.get(scope);
      let tabs = previous?.tabs ?? [];
      if (close) tabs = tabs.filter((tab) => workspaceTabKey(tab) !== workspaceTabKey(close));
      if (file) {
        const key = workspaceTabKey(file);
        tabs = tabs.some((tab) => workspaceTabKey(tab) === key)
          ? tabs.map((tab) => workspaceTabKey(tab) === key ? file : tab)
          : [...tabs, file];
      }
      return new Map(all).set(scope, { active: file, tabs });
    });
  }

  useEffect(() => {
    if (!scope) return;
    const restore = () => {
      const where = navigation.location();
      if (!where) return;
      const entry = readWorkspaceFileHistoryState(navigation.state());
      if (entry === undefined) {
        setState((all) => {
          const previous = all.get(scope);
          return previous?.active ? new Map(all).set(scope, { ...previous, active: undefined }) : all;
        });
        return;
      }
      if (entry.scope !== scope) return;
      const file = selection(entry.path, entry.lineRange, entry.sourceItemId, entry.via, entry.kind);
      setState((all) => {
        const tabs = all.get(scope)?.tabs ?? [];
        const key = workspaceTabKey(file);
        return new Map(all).set(scope, { active: file, tabs: tabs.some((tab) => workspaceTabKey(tab) === key)
          ? tabs.map((tab) => workspaceTabKey(tab) === key ? file : tab) : [...tabs, file] });
      });
    };
    restore();
    return navigation.onTraverse(restore);
  }, [navigation, scope]);

  function navigate(file: LiveWorkspaceFile | undefined, close?: LiveWorkspaceFile) {
    select(file, close);
    const where = navigation.location();
    if (!where || !scope) return;
    const rawState: unknown = navigation.state();
    const currentEntry = readWorkspaceFileHistoryState(rawState);
    const nextEntry = historyEntry(scope, file);
    if (sameHistoryEntry(currentEntry, nextEntry)) return;
    const nextState = withWorkspaceFileHistoryState(rawState, nextEntry);
    const sameTab = file && current?.active && workspaceTabKey(file) === workspaceTabKey(current.active);
    if (close || sameTab) navigation.replace(where.href, nextState);
    else navigation.push(where.href, nextState);
  }

  return {
    active: current?.active,
    tabs: current?.tabs,
    open: (path: string | undefined, lineRange?: string, sourceItemId?: string, via?: readonly string[], kind?: "dir") =>
      navigate(path === undefined ? undefined : selection(path, lineRange, sourceItemId, via, kind)),
    close: (file: LiveWorkspaceFile) => {
      const active = current?.active;
      if (active && workspaceTabKey(active) === workspaceTabKey(file)) {
        navigate(current.tabs.filter((tab) => workspaceTabKey(tab) !== workspaceTabKey(file)).at(-1), file);
      } else {
        select(active, file);
      }
    },
  };
}
