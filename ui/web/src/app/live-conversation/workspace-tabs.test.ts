import { act, renderHook } from "@testing-library/react";
import { expect, it } from "vitest";

import { fakeBrowser, pageWrapper } from "@/lib/browser/testing";
import { useLiveWorkspaceTabs } from "./workspace-tabs";

it("keeps open files across document selection and restores the scoped source and lines from history", () => {
  const start = "https://meiva.test/?agent_id=405";
  const scope = "agent:node:3";
  const source = "owner-doc:agent:3:to-user";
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
