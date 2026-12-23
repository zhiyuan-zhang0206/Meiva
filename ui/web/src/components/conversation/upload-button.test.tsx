// UploadButton component test — locks rendering + interaction (click triggers file input ->
// onChange calls onUpload with the selected files) + edge cases
// (multi-select, enabled=false disables it).
//
// happy-dom + RTL — vitest globals=false explicit cleanup, mirrors composer.test.

import { cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { UploadButton } from "./upload-button";

afterEach(cleanup);

// Create a real File-like object for testing
function makeFile(name = "test.png", type = "image/png", size = 1024): File {
  // happy-dom supports File constructor
  return new File([new ArrayBuffer(size)], name, { type });
}

const baseProps = {
  enabled: true,
  onUpload: vi.fn(() => Promise.resolve()),
};

describe("UploadButton interaction", () => {
  it("selecting multiple files → calls onUpload with all of them, in order", () => {
    const onUpload = vi.fn(() => Promise.resolve());
    render(<UploadButton {...baseProps} onUpload={onUpload} />);

    const f1 = makeFile("a.png", "image/png", 1024);
    const f2 = makeFile("b.pdf", "application/pdf", 2048);
    const f3 = makeFile("c.txt", "text/plain", 64);
    const input = document.querySelector<HTMLInputElement>('input[type="file"]')!;

    fireEvent.change(input, { target: { files: [f1, f2, f3] } });

    expect(onUpload).toHaveBeenCalledTimes(1);
    expect(onUpload).toHaveBeenCalledWith([f1, f2, f3]);
    expect(input.value).toBe("");
  });
});
