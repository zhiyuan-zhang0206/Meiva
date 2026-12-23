import { execFileSync } from "node:child_process";
import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

import { checkBundleIntegrity } from "./check-bundle-integrity.mjs";

const scriptsDir = path.dirname(fileURLToPath(import.meta.url));

describe("checkBundleIntegrity", () => {
  it("scans nested chunk directories", async () => {
    const dir = await mkdtemp(path.join(os.tmpdir(), "meiva-bundle-integrity-"));
    try {
      const chunksDir = path.join(dir, ".next", "static", "chunks");
      const nested = path.join(chunksDir, "app", "control");
      await mkdir(nested, { recursive: true });
      await writeFile(path.join(chunksDir, "a.js"), "var x = 1;");
      await writeFile(path.join(nested, "b.js"), "self.cancelAnimationFrame(0)");
      expect(() => checkBundleIntegrity(chunksDir)).toThrow(
        "contains cancelAnimationFrame(0)",
      );
    } finally {
      await rm(dir, { recursive: true });
    }
  });

  it("throws when the chunk directory has no chunks", async () => {
    const dir = await mkdtemp(path.join(os.tmpdir(), "meiva-bundle-integrity-"));
    try {
      const chunksDir = path.join(dir, ".next", "static", "chunks");
      await mkdir(chunksDir, { recursive: true });
      expect(() => checkBundleIntegrity(chunksDir)).toThrow("no chunks found");
    } finally {
      await rm(dir, { recursive: true });
    }
  });
});

describe("CLI entrypoint", () => {
  it("exits 0 on a healthy directory and 1 on a degraded one", async () => {
    const dir = await mkdtemp(path.join(os.tmpdir(), "meiva-bundle-integrity-"));
    try {
      const chunksDir = path.join(dir, ".next", "static", "chunks");
      await mkdir(chunksDir, { recursive: true });
      const script = path.join(scriptsDir, "check-bundle-integrity.mjs");
      await writeFile(path.join(chunksDir, "a.js"), "var x = 1;");
      expect(() => execFileSync(process.execPath, [script], { cwd: dir, stdio: "pipe" })).not.toThrow();
      await writeFile(path.join(chunksDir, "a.js"), "window.cancelAnimationFrame(0)");
      expect(() => execFileSync(process.execPath, [script], { cwd: dir, stdio: "pipe" })).toThrow();
    } finally {
      await rm(dir, { recursive: true });
    }
  });
});
