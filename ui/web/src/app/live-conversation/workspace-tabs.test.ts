import { act, renderHook } from "@testing-library/react";
import { expect, it } from "vitest";

import { fakeBrowser, pageWrapper } from "@/lib/browser/testing";
import { useLiveWorkspaceTabs } from "./workspace-tabs";

it("keeps open files across document selection and restores the scoped source and lines from history", () => {
  const start = "https://meiva.test/?agent_id=305";
  const scope = "agent:node:3";
  const source = "host-doc:agent:3:to-user";
  const page = fakeBrowser({ href: start });
  const mount = () => renderHook(() => useLiveWorkspaceTabs(scope), { wrapper: pageWrapper(page) });
  const view = mount();

  act(() => view.result.current.open("readme.md", undefined, source));
  const first = page.href();
  act(() => view.result.current.open("./report.md#L3", "3", source, ["readme.md"]));
  act(() => view.result.current.open("./report.md#L10-20", "10-20", source, ["readme.md"]));
  const second = page.href();
  expect(new URL(second).searchParams.get("lines")).toBe("10-20");
  expect(view.result.current.tabs).toHaveLength(2);
  expect(page.actions.pushed).toHaveLength(2);
  expect(page.actions.replaced).toHaveLength(1);

  act(() => page.traverse(first));
  expect(view.result.current.active?.path).toBe("readme.md");
  act(() => page.traverse(start));
  expect(view.result.current.active).toBeUndefined();
  expect(view.result.current.tabs).toHaveLength(2);
  act(() => page.traverse(second));
  expect(view.result.current.active?.lineRange).toBe("10-20");

  view.unmount();
  const reloaded = mount();
  expect(reloaded.result.current.active).toMatchObject({ sourceItemId: source, via: ["readme.md"], lineRange: "10-20" });
  act(() => reloaded.result.current.close(reloaded.result.current.active!));
  expect(reloaded.result.current.active).toBeUndefined();
  expect(new URL(page.href()).searchParams.has("view")).toBe(false);
});

it("deduplicates synthetic host-doc workspace tabs with file quote and file tree opens while preserving real provenance", () => {
  const start = "https://meiva.test/?agent_id=305";
  const scope = "agent:node:3";
  const hostDoc = "host-doc:agent:3:to-user";
  const page = fakeBrowser({ href: start });
  const view = renderHook(() => useLiveWorkspaceTabs(scope), { wrapper: pageWrapper(page) });

  act(() => view.result.current.open("./src/app.py", undefined, hostDoc));
  expect(view.result.current.tabs).toHaveLength(1);
  expect(page.actions.pushed).toHaveLength(1);

  act(() => view.result.current.open("src/app.py", "8-9", undefined, undefined));
  expect(view.result.current.tabs).toHaveLength(1);
  expect(view.result.current.active).toMatchObject({
    path: "src/app.py",
    lineRange: "8-9",
    sourceItemId: undefined,
  });
  expect(page.actions.pushed).toHaveLength(1);
  expect(page.actions.replaced).toHaveLength(1);

  // Reverse direction (file tree -> to_user.md link) also replaces in place.
  act(() => view.result.current.open("./src/app.py#L12", "12", hostDoc));
  expect(view.result.current.tabs).toHaveLength(1);
  expect(view.result.current.active).toMatchObject({
    path: "./src/app.py#L12",
    lineRange: "12",
    sourceItemId: hostDoc,
  });
  expect(page.actions.pushed).toHaveLength(1);
  expect(page.actions.replaced).toHaveLength(2);

  // Genuine non-workspace message provenance remains distinct from host-doc/plain workspace tabs.
  act(() => view.result.current.open("src/app.py", undefined, "pub:r1"));
  expect(view.result.current.tabs).toHaveLength(2);
  expect(page.actions.pushed).toHaveLength(2);
  act(() => view.result.current.open("/tmp/shared.md", undefined, "pub:r2"));
  act(() => view.result.current.open("/tmp/shared.md", undefined, hostDoc));
  expect(view.result.current.tabs).toHaveLength(4);
});
