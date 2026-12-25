import { describe, expect, it } from "vitest";
import { isFilePath, isSvgPath } from "../file-path-utils";

describe("isFilePath", () => {
  it("extracts line range anchors (#L10, #L10-L20, #L10-20)", () => {
    const res1 = isFilePath("src/foo.py#L42");
    expect(res1.isPath).toBe(true);
    expect(res1.path).toBe("src/foo.py");
    expect(res1.lineRange).toBe("42");

    const res2 = isFilePath("gateway/agents/router.py#L10-L20");
    expect(res2.isPath).toBe(true);
    expect(res2.path).toBe("gateway/agents/router.py");
    expect(res2.lineRange).toBe("10-20");

    const res3 = isFilePath("ui/web/src/index.ts#L10-20");
    expect(res3.isPath).toBe(true);
    expect(res3.lineRange).toBe("10-20");
  });

  it("identifies file:// URLs", () => {
    const res = isFilePath("file:///Users/dev/repo/main.py#L5");
    expect(res.isPath).toBe(true);
    expect(res.path).toBe("file:///Users/dev/repo/main.py");
    expect(res.lineRange).toBe("5");
  });

  it("rejects web URLs, protocol-relative URLs, non-file schemes, and page anchors", () => {
    expect(isFilePath("https://example.com/foo.py").isPath).toBe(false);
    expect(isFilePath("http://localhost:3000/app.ts").isPath).toBe(false);
    expect(isFilePath("//example.com/foo.py").isPath).toBe(false);
    expect(isFilePath("javascript:alert(1)").isPath).toBe(false);
    expect(isFilePath("mailto:test@example.com").isPath).toBe(false);
    expect(isFilePath("ftp://example.com/foo.py").isPath).toBe(false);
    expect(isFilePath("about:blank").isPath).toBe(false);
    expect(isFilePath("#section-one").isPath).toBe(false);
    expect(isFilePath("#foo/bar").isPath).toBe(false);
    expect(isFilePath("#foo.md").isPath).toBe(false);
    expect(isFilePath("#L10").isPath).toBe(false);
  });

  it("rejects plain text and code snippets", () => {
    expect(isFilePath("hello world").isPath).toBe(false);
    expect(isFilePath("const x = 1;").isPath).toBe(false);
    expect(isFilePath("def func():").isPath).toBe(false);
    expect(isFilePath("a + b").isPath).toBe(false);
    expect(isFilePath("").isPath).toBe(false);
    expect(isFilePath("not_a_path").isPath).toBe(false);
  });
});

describe("isSvgPath", () => {
  it("recognizes .svg paths regardless of case, query, fragment, or encoding", () => {
    expect(isSvgPath("chart.svg")).toBe(true);
    expect(isSvgPath("./dir/chart.SVG")).toBe(true);
    expect(isSvgPath("file:///tmp/my%20chart.svg#layer1")).toBe(true);
    expect(isSvgPath("dir/chart.svg?raw=1")).toBe(true);
    expect(isSvgPath("dir/chart%2esvg")).toBe(true);
    expect(isSvgPath("bad%E0%A4%A.svg")).toBe(true);
  });

  it("rejects non-SVG extensions", () => {
    expect(isSvgPath("chart.png")).toBe(false);
    expect(isSvgPath("chart.svg.png")).toBe(false);
    expect(isSvgPath("chart.svgz")).toBe(false);
    expect(isSvgPath("chart")).toBe(false);
  });
});

describe("folder links", () => {
  it("identifies folder links with trailing slashes while filtering invalid schemes and app routes", () => {
    for (const dir of ["./reports/", "../docs/", "~/project/", "/tmp/out/", "file:///Users/demo/dir/", "reports/", "docs/api/", "./", "../"]) {
      const match = isFilePath(dir, { replyReference: true });
      expect(match.isPath, dir).toBe(true);
      expect(match.isDir, dir).toBe(true);
    }
    expect(isFilePath("/").isPath).toBe(false);
    expect(isFilePath("file:///").isPath).toBe(false);
    expect(isFilePath("https://example.com/dir/").isPath).toBe(false);
    expect(isFilePath("//example.com/dir/").isPath).toBe(false);
    expect(isFilePath("mailto:test@example.com/").isPath).toBe(false);
    expect(isFilePath("#section/").isPath).toBe(false);
    expect(isFilePath("/api/", { replyReference: true }).isPath).toBe(false);
    expect(isFilePath("/_next/", { replyReference: true }).isPath).toBe(false);
    expect(isFilePath("/login/", { replyReference: true }).isPath).toBe(false);
  });
});
