// Unit tests for the pure slash-command helpers. Component behavior (dropdown
// open/filter/keyboard/select) is covered through the Composer integration in
// composer.test.tsx, where the two are actually wired together.

import { describe, expect, it } from "vitest";

import { parseSlash } from "./slash-autocomplete";

describe("parseSlash", () => {
  // "|" marks the caret and is stripped before parsing — every case here is
  // about which token the caret is in, so spell it out inline rather than
  // counting offsets.
  const at = (marked: string) => parseSlash(marked.replace("|", ""), marked.indexOf("|"));

  it("returns null when the caret isn't on a slash token", () => {
    expect(at("hello|")).toBeNull();
    expect(at("|")).toBeNull();
    expect(parseSlash("", 0)).toBeNull();
  });

  it("returns null once the caret is past the name, in the instruction", () => {
    expect(at("/recap |")).toBeNull();
    expect(at("/recap just the P|Rs")).toBeNull();
    // Even with a later command on the line: this caret is in command 1's
    // instruction, not on a name.
    expect(at("/recap just| the PRs /compact")).toBeNull();
  });

  // ── First-token rule: only the message's LEADING
  // command triggers — a slash mid-message never opens the dropdown. ──

  it("a slash wedged mid-text does not trigger", () => {
    expect(at("look at /rec|")).toBeNull();
    expect(at("please /rec| now")).toBeNull();
    expect(at("hello /world|")).toBeNull();
  });

  // ── Whole-token matching ──

  it("text glued to the right of the caret belongs to the query (no hidden replace)", () => {
    // A name typed directly in front of existing text with no separator: the
    // query is the whole glued run, which matches nothing upstream, so the
    // dropdown stays shut instead of swallowing "hello" on select.
    expect(at("/rec|hello")).toMatchObject({ start: 0, end: 9, query: "rechello" });
  });
});
