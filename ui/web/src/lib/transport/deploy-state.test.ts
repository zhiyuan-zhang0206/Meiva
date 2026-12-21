import { describe, expect, it } from "vitest";

import {
  createDeployState,
  DEPLOY_RELOAD_KEY_PREFIX,
  deployReloadKey,
  RELEASE_HEADER,
} from "./deploy-state";

function makeHttp(release: string | null) {
  return {
    fetch: () =>
      Promise.resolve(
        new Response(null, {
          headers: release === null ? {} : { [RELEASE_HEADER]: release },
        }),
      ),
  };
}

describe("deploy-state", () => {
  it("tracks targetRelease on release changes without clobbering it on asset failure", async () => {
    const state = createDeployState("rel-1");
    await state.observe(makeHttp("rel-2")).fetch("/api/a", {});
    expect(state.getSnapshot()).toEqual({
      refreshAvailable: true,
      draft: "empty",
      targetRelease: "rel-2",
      loadedRelease: "rel-1",
    });
    expect(deployReloadKey(state.getSnapshot())).toBe(`${DEPLOY_RELOAD_KEY_PREFIX}rel-2`);

    state.failedAsset();
    expect(state.getSnapshot().targetRelease).toBe("rel-2");

    await state.observe(makeHttp("rel-3")).fetch("/api/b", {});
    expect(state.getSnapshot().targetRelease).toBe("rel-3");
    expect(deployReloadKey(state.getSnapshot())).toBe(`${DEPLOY_RELOAD_KEY_PREFIX}rel-3`);
  });

  it("populates loadedRelease from the first API response when initialRelease is null", async () => {
    const state = createDeployState(null);
    await state.observe(makeHttp("rel-1")).fetch("/api/a", {});
    expect(state.getSnapshot().refreshAvailable).toBe(false);

    state.failedAsset();
    expect(state.getSnapshot()).toEqual({
      refreshAvailable: true,
      draft: "empty",
      targetRelease: null,
      loadedRelease: "rel-1",
    });
    expect(deployReloadKey(state.getSnapshot())).toBe(`${DEPLOY_RELOAD_KEY_PREFIX}asset:rel-1`);
  });

  it("falls back to unknown when asset fails with no known release", () => {
    const state = createDeployState(null);
    state.failedAsset();
    expect(deployReloadKey(state.getSnapshot())).toBe(`${DEPLOY_RELOAD_KEY_PREFIX}asset:unknown`);
  });
});
