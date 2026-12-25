import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { useRef } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { renderWithBrowser } from "@/test-support/render";
import {
  HTML_SELECTION_CLEAR_TYPE,
  HTML_SELECTION_MESSAGE_TYPE,
  HtmlQuotePopover,
  readHtmlSelectionMessage,
} from "./quote-popover";

afterEach(cleanup);

function makeRect(left: number, top: number, right: number, bottom: number): DOMRect {
  return {
    x: left,
    y: top,
    left,
    top,
    right,
    bottom,
    width: right - left,
    height: bottom - top,
    toJSON: () => ({}),
  };
}

describe("HtmlQuotePopover and message validation", () => {
  it("accepts only well-formed messages from the exact iframe window", () => {
    const own = { postMessage: vi.fn() } as unknown as Window;
    const other = { postMessage: vi.fn() } as unknown as Window;
    const rect = { left: 10, top: 20, right: 110, bottom: 40, width: 100, height: 20 };

    expect(
      readHtmlSelectionMessage(
        new MessageEvent("message", {
          source: other,
          data: { type: HTML_SELECTION_MESSAGE_TYPE, text: "spoofed", rect },
        }),
        own,
      ),
    ).toBeNull();

    expect(
      readHtmlSelectionMessage(
        new MessageEvent("message", {
          source: own,
          data: { type: HTML_SELECTION_MESSAGE_TYPE, text: "x".repeat(8193), rect },
        }),
        own,
      ),
    ).toBeNull();

    expect(
      readHtmlSelectionMessage(
        new MessageEvent("message", {
          source: own,
          data: { type: HTML_SELECTION_MESSAGE_TYPE, text: "ok", rect: { ...rect, left: Number.NaN } },
        }),
        own,
      ),
    ).toBeNull();

    expect(
      readHtmlSelectionMessage(
        new MessageEvent("message", {
          source: own,
          data: { type: HTML_SELECTION_MESSAGE_TYPE, text: "valid quote", rect },
        }),
        own,
      ),
    ).toEqual({ kind: "selection", text: "valid quote", rect });

    expect(
      readHtmlSelectionMessage(
        new MessageEvent("message", {
          source: own,
          data: { type: HTML_SELECTION_MESSAGE_TYPE, text: "", rect: null },
        }),
        own,
      ),
    ).toEqual({ kind: "clear" });
  });

  it("positions popover over translated iframe rect, rejects spoofed sources, and clears on accept/Escape", () => {
    const onSelectText = vi.fn();
    function Harness({ resetKey }: { resetKey: string }) {
      const scopeRef = useRef<HTMLDivElement>(null);
      const iframeRef = useRef<HTMLIFrameElement>(null);
      return (
        <div ref={scopeRef}>
          <iframe ref={iframeRef} title="preview" />
          <HtmlQuotePopover
            scope={scopeRef}
            iframeRef={iframeRef}
            resetKey={resetKey}
            onSelectText={onSelectText}
          />
        </div>
      );
    }
    const view = renderWithBrowser(<Harness resetKey="v1" />);
    const root = view.container.firstElementChild as HTMLDivElement;
    const iframe = view.container.querySelector("iframe")!;
    root.getBoundingClientRect = () => makeRect(100, 50, 700, 550);
    iframe.getBoundingClientRect = () => makeRect(120, 70, 680, 530);

    const postMessage = vi.fn();
    const fakeFrameWin = { postMessage } as unknown as Window;
    Object.defineProperty(iframe, "contentWindow", { value: fakeFrameWin, configurable: true });
    const spoofWin = { postMessage: vi.fn() } as unknown as Window;
    const rect = { left: 10, top: 30, right: 120, bottom: 50, width: 110, height: 20 };

    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          source: spoofWin,
          data: { type: HTML_SELECTION_MESSAGE_TYPE, text: "spoof", rect },
        }),
      );
    });
    expect(screen.queryByTestId("quote-selection-popover")).toBeNull();

    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          source: fakeFrameWin,
          data: { type: HTML_SELECTION_MESSAGE_TYPE, text: "chart takeaway", rect },
        }),
      );
    });
    const popover = screen.getByTestId("quote-selection-popover");
    expect(popover.style.left).toBe("144px");
    expect(popover.style.top).toBe("76px");

    fireEvent.click(screen.getByRole("button", { name: "Quote selection" }));
    expect(onSelectText).toHaveBeenCalledWith("chart takeaway");
    expect(postMessage).toHaveBeenCalledWith({ type: HTML_SELECTION_CLEAR_TYPE }, "*");
    expect(screen.queryByTestId("quote-selection-popover")).toBeNull();

    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          source: fakeFrameWin,
          data: { type: HTML_SELECTION_MESSAGE_TYPE, text: "dismiss me", rect },
        }),
      );
    });
    expect(screen.getByTestId("quote-selection-popover")).toBeTruthy();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByTestId("quote-selection-popover")).toBeNull();

    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          source: fakeFrameWin,
          data: { type: HTML_SELECTION_MESSAGE_TYPE, text: "stale version", rect },
        }),
      );
    });
    view.rerender(<Harness resetKey="v2" />);
    expect(screen.queryByTestId("quote-selection-popover")).toBeNull();
  });
});
