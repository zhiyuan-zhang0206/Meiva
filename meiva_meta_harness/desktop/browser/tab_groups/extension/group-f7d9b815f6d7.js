// meiva:link meiva_meta_harness/desktop/browser/docs/tab-groups.md
function meivaAgentTitle(title) {
  const match = /^Meiva #([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/.exec(title);
  return match ? `Meiva #${match[1]}` : null;
}

async function meivaTabOf(targetId) {
  const target = (await chrome.debugger.getTargets()).find((t) => t.id === targetId);
  if (!target || target.tabId === undefined) {
    throw new Error(`no tab for target ${targetId}`);
  }
  return chrome.tabs.get(target.tabId);
}

async function meivaGroupIntoKeeper(groupId, windowId, tabIds) {
  await chrome.tabs.group({ groupId, tabIds });
  const current = await chrome.tabGroups.get(groupId).catch(() => null);
  if (current && current.windowId !== windowId) {
    await chrome.tabGroups.move(groupId, { windowId, index: -1 }).catch(() => {});
  }
}

async function meivaConvergeTitle(title) {
  const groups = (await chrome.tabGroups.query({}))
    .filter((group) => meivaAgentTitle(group.title) === title)
    .sort((a, b) => a.id - b.id);
  if (groups.length === 0) {
    return { title, windowId: null, kept: null, groups: [], merged: 0, moved: 0 };
  }
  const sized = [];
  for (const group of groups) {
    const members = await chrome.tabs.query({ groupId: group.id });
    sized.push({ ...group, size: members.length });
  }
  const keeper = [...sized].sort((a, b) => b.size - a.size || a.id - b.id)[0];
  let moved = 0;
  for (const group of sized) {
    if (group.id === keeper.id) {
      continue;
    }
    const members = await chrome.tabs.query({ groupId: group.id });
    const tabIds = members.map((t) => t.id).filter((id) => id !== undefined);
    if (tabIds.length > 0) {
      await meivaGroupIntoKeeper(keeper.id, keeper.windowId, tabIds);
      moved += tabIds.length;
    }
  }
  if (keeper.title !== title) {
    await chrome.tabGroups.update(keeper.id, { title });
  }
  const settled = await chrome.tabGroups.get(keeper.id).catch(() => null);
  return {
    title,
    windowId: settled ? settled.windowId : keeper.windowId,
    kept: keeper.id,
    groups: sized.map((g) => g.id),
    merged: sized.length - 1,
    moved,
  };
}

self.meivaGroup = async (targetId, title) => {
  const tab = await meivaTabOf(targetId);
  if (tab.groupId !== chrome.tabGroups.TAB_GROUP_ID_NONE) {
    const owner = await chrome.tabGroups.get(tab.groupId).catch(() => null);
    if (!owner || !meivaAgentTitle(owner.title)) {
      return {
        title,
        windowId: tab.windowId,
        kept: tab.groupId,
        groups: [tab.groupId],
        merged: 0,
        moved: 0,
        skipped: true,
      };
    }
  }
  let report = await meivaConvergeTitle(title);
  if (report.kept === null) {
    const groupId = await chrome.tabs.group({ tabIds: [tab.id] });
    await chrome.tabGroups.update(groupId, { title });
    report = await meivaConvergeTitle(title);
    if (report.kept === null) {
      return {
        title,
        windowId: tab.windowId,
        kept: groupId,
        groups: [groupId],
        merged: 0,
        moved: 0,
        created: true,
      };
    }
    return { ...report, created: true };
  }
  if (tab.groupId !== report.kept) {
    await meivaGroupIntoKeeper(report.kept, report.windowId, [tab.id]);
    const settled = await chrome.tabGroups.get(report.kept).catch(() => null);
    if (settled) {
      report = { ...report, windowId: settled.windowId };
    }
  }
  return { ...report, created: false };
};

self.meivaConvergeAll = async () => {
  const groups = await chrome.tabGroups.query({});
  const titles = new Set();
  for (const group of groups) {
    const title = meivaAgentTitle(group.title);
    if (title) {
      titles.add(title);
    }
  }
  const reports = [];
  for (const title of titles) {
    const report = await meivaConvergeTitle(title);
    if (report.kept !== null) {
      reports.push(report);
    }
  }
  return reports;
};

self.meivaUngroupLast = async (targetId) => {
  const target = (await chrome.debugger.getTargets()).find((t) => t.id === targetId);
  if (!target || target.tabId === undefined) {
    return false;
  }
  let group;
  try {
    const tab = await chrome.tabs.get(target.tabId);
    if (tab.groupId === chrome.tabGroups.TAB_GROUP_ID_NONE) {
      return false;
    }
    group = await chrome.tabGroups.get(tab.groupId);
  } catch (error) {
    return false;
  }
  if (!group || meivaAgentTitle(group.title) === null) {
    return false;
  }
  const members = await chrome.tabs.query({ groupId: group.id });
  if (members.length !== 1) {
    return false;
  }
  await chrome.tabs.ungroup([target.tabId]);
  return true;
};

self.meivaGroupedTargets = async () => {
  const targets = await chrome.debugger.getTargets();
  const tabs = await chrome.tabs.query({});
  const groupOf = new Map(tabs.map((t) => [t.id, t.groupId]));
  const groups = await chrome.tabGroups.query({});
  const titles = new Map(groups.map((g) => [g.id, g.title]));
  const grouped = [];
  for (const target of targets) {
    if (target.type !== "page" || target.tabId === undefined) {
      continue;
    }
    const groupId = groupOf.get(target.tabId);
    if (groupId === undefined || groupId === chrome.tabGroups.TAB_GROUP_ID_NONE) {
      continue;
    }
    grouped.push({ targetId: target.id, title: titles.get(groupId) ?? null });
  }
  return grouped;
};

const meivaSelfConverge = () => {
  self.meivaConvergeAll().catch(() => {});
};
chrome.runtime.onStartup.addListener(meivaSelfConverge);
chrome.runtime.onInstalled.addListener(meivaSelfConverge);
