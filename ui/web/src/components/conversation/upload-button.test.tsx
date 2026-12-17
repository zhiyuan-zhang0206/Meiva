// UploadButton component test — locks rendering + interaction (click triggers file input ->
// onChange calls onUpload with the selected files) + edge cases
// (multi-select, enabled=false disables it).
//
// happy-dom + RTL — vitest globals=false explicit cleanup, mirrors composer.test.

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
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

describe("UploadButton rendering", () => {
  it("default state — renders Paperclip button + hidden file input", () => {
    render(<UploadButton {...baseProps} />);

    // Paperclip button visible
    const btn = screen.getByRole("button", { name: "Upload file" });
    expect(btn).toBeDefined();
    expect((btn as HTMLButtonElement).disabled).toBe(false);

    // hidden file input present (type=file)
    const input = document.querySelector('input[type="file"]');
    expect(input).not.toBeNull();
    expect((input as HTMLInputElement).disabled).toBe(false);
  });

  it("file input has the multiple attribute (multi-select enabled)", () => {
    render(<UploadButton {...baseProps} />);
    const input = document.querySelector<HTMLInputElement>('input[type="file"]')!;
    expect(input.multiple).toBe(true);
  });
});

describe("UploadButton interaction", () => {
  it("click button → triggers click on hidden file input", () => {
    const onUpload = vi.fn(() => Promise.resolve());
    render(<UploadButton {...baseProps} onUpload={onUpload} />);

    const input = document.querySelector<HTMLInputElement>('input[type="file"]')!;
    let opened = 0;
    input.addEventListener("click", () => {
      opened += 1;
    });

    fireEvent.click(screen.getByRole("button", { name: "Upload file" }));
    expect(opened).toBe(1);
  });

  it("after selecting one file → calls onUpload([file]) and clears input.value", () => {
    const onUpload = vi.fn(() => Promise.resolve());
    render(<UploadButton {...baseProps} onUpload={onUpload} />);

    const file = makeFile("photo.png", "image/png", 2048);
    const input = document.querySelector<HTMLInputElement>('input[type="file"]')!;

    // Trigger onChange via fireEvent.change
    fireEvent.change(input, { target: { files: [file] } });

    expect(onUpload).toHaveBeenCalledTimes(1);
    expect(onUpload).toHaveBeenCalledWith([file]);

    // input.value should be cleared (allows re-uploading the same file)
    expect(input.value).toBe("");
  });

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

  it("no file selected (files empty) → does not call onUpload", () => {
    const onUpload = vi.fn(() => Promise.resolve());
    render(<UploadButton {...baseProps} onUpload={onUpload} />);

    const input = document.querySelector<HTMLInputElement>('input[type="file"]')!;
    fireEvent.change(input, { target: { files: [] } });

    expect(onUpload).not.toHaveBeenCalled();
  });
});

describe("UploadButton disabled states", () => {
  it("when disabled, button and input both have disabled attribute", () => {
    render(<UploadButton {...baseProps} enabled={false} />);

    // eslint-disable-next-line @typescript-eslint/no-unnecessary-type-assertion -- narrow getByRole result to HTMLButtonElement to access .disabled
    expect((screen.getByRole("button") as HTMLButtonElement).disabled).toBe(true);
    expect(document.querySelector<HTMLInputElement>('input[type="file"]')!.disabled).toBe(true);
  });
});
