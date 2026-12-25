import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { ItemErrorBoundary } from "../item-error-boundary";

afterEach(cleanup);

const silenceCaught = { onCaughtError: () => undefined };

function Boom({ explode }: { explode: boolean }) {
  if (explode) throw new Error("kaboom");
  return <div>safe content</div>;
}

describe("ItemErrorBoundary", () => {

  it("degrades a throwing item to an inline fallback that shows the message", () => {
    render(
      <ItemErrorBoundary resetKey="a">
        <Boom explode={true} />
      </ItemErrorBoundary>,
      silenceCaught,
    );
    expect(screen.getByText(/Failed to render this item: kaboom/)).toBeTruthy();
  });

  it("a throwing item does not take down a sibling item (no whole-timeline blank)", () => {
    render(
      <>
        <ItemErrorBoundary resetKey="a">
          <Boom explode={true} />
        </ItemErrorBoundary>
        <ItemErrorBoundary resetKey="b">
          <Boom explode={false} />
        </ItemErrorBoundary>
      </>,
      silenceCaught,
    );
    expect(screen.getByText(/Failed to render this item: kaboom/)).toBeTruthy();
    expect(screen.getByText("safe content")).toBeTruthy();
  });

  it("recovers when resetKey changes and the new content no longer throws", () => {
    const { rerender } = render(
      <ItemErrorBoundary resetKey="a">
        <Boom explode={true} />
      </ItemErrorBoundary>,
      silenceCaught,
    );
    expect(screen.getByText(/Failed to render/)).toBeTruthy();
    rerender(
      <ItemErrorBoundary resetKey="b">
        <Boom explode={false} />
      </ItemErrorBoundary>,
    );
    expect(screen.getByText("safe content")).toBeTruthy();
  });
});
