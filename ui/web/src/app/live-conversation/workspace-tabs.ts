"use client";

import { useEffect, useState } from "react";

import { useBrowser } from "@/lib/browser/browser-provider";
import { workspaceTabKey } from "@/lib/context/live-workspace-tab";
import { VIEW_LINES_PARAM, VIEW_PARAM } from "@/lib/context/reference-url";
import type { LiveWorkspaceFile } from "@/lib/transport/transport-context";

const SCOPE = "view_scope";
const SOURCE = "view_source";
const VIA = "view_via";
const PARAMS = [VIEW_PARAM, VIEW_LINES_PARAM, SCOPE, SOURCE, VIA, "view_agent"];

function selection(path: string, lineRange?: string, sourceItemId?: string, via?: readonly string[]): LiveWorkspaceFile {
  const fragment = path.includes("#") ? path.slice(path.indexOf("#") + 1) : "";
  let anchor: string | undefined;
  if (fragment && !lineRange) {
    try {
      anchor = decodeURIComponent(fragment);
    } catch {
      anchor = fragment;
    }
  }
  return { path, lineRange, sourceItemId, anchor, via };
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
      const { searchParams } = new URL(where.href);
      const namedScope = searchParams.get(SCOPE);
      const path = searchParams.get(VIEW_PARAM);
      if (namedScope !== scope) {
        if (namedScope === null && path === null) {
          setState((all) => {
            const previous = all.get(scope);
            return previous?.active ? new Map(all).set(scope, { ...previous, active: undefined }) : all;
          });
        }
        return;
      }
      if (!path) return;
      const via = searchParams.getAll(VIA);
      const file = selection(path, searchParams.get(VIEW_LINES_PARAM) ?? undefined,
        searchParams.get(SOURCE) ?? undefined, via.length ? via : undefined);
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
    const url = new URL(where.href);
    for (const key of PARAMS) url.searchParams.delete(key);
    if (file) {
      url.searchParams.set(SCOPE, scope);
      url.searchParams.set(VIEW_PARAM, file.path);
      if (file.lineRange) url.searchParams.set(VIEW_LINES_PARAM, file.lineRange);
      if (file.sourceItemId) url.searchParams.set(SOURCE, file.sourceItemId);
      file.via?.forEach((step) => url.searchParams.append(VIA, step));
    }
    if (url.href === where.href) return;
    const sameTab = file && current?.active && workspaceTabKey(file) === workspaceTabKey(current.active);
    if (close || sameTab) navigation.replace(url.href, navigation.state());
    else navigation.push(url.href, navigation.state());
  }

  return {
    active: current?.active,
    tabs: current?.tabs,
    open: (path: string | undefined, lineRange?: string, sourceItemId?: string, via?: readonly string[]) =>
      navigate(path === undefined ? undefined : selection(path, lineRange, sourceItemId, via)),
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
