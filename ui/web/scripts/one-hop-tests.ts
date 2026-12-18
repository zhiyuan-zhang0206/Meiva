import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";

const root = fileURLToPath(new URL("../", import.meta.url));
const tracked = execFileSync("git", ["ls-files", "-z"], { cwd: root, encoding: "utf8" })
  .split("\0").filter(Boolean);
const changed = readFileSync(0, "utf8").split("\0").filter(Boolean);
const edits = new Set(changed);
const directories = new Set(changed.flatMap((file) => {
  const dir = path.posix.dirname(file);
  return [dir, path.posix.join(dir, "tests"), path.posix.join(dir, "__tests__")];
}));
const editedModules = new Set(changed.map((file) => path.resolve(root, file)));
const config = ts.getParsedCommandLineOfConfigFile(path.join(root, "tsconfig.json"), {}, {
  ...ts.sys,
  onUnRecoverableConfigFileDiagnostic: (error) => {
    throw new Error(ts.flattenDiagnosticMessageText(error.messageText, "\n"));
  },
});
if (config === undefined) {
  throw new Error("Cannot read the frontend TypeScript configuration");
}
if (config.errors.length) {
  throw new Error(ts.flattenDiagnosticMessageText(config.errors[0].messageText, "\n"));
}
const { options } = config;
// A deleted or renamed module still identifies its direct test importers.
const host = {
  ...ts.sys,
  fileExists: (file: string) => editedModules.has(path.resolve(root, file)) || ts.sys.fileExists(file),
  directoryExists: (dir: string) => ts.sys.directoryExists(dir) ||
    changed.some((file) => path.resolve(root, file).startsWith(path.resolve(root, dir) + path.sep)),
};
const resolution = ts.createModuleResolutionCache(root, (file) => file, options);

function importsEdit(file: string): boolean {
  const imports = ts.preProcessFile(readFileSync(path.resolve(root, file), "utf8"), true, true).importedFiles;
  return imports.some(({ fileName }) => {
    if (!fileName.startsWith("@/") && !fileName.startsWith(".")) return false;
    const { resolvedModule } = ts.resolveModuleName(
      fileName, path.resolve(root, file), options, host, resolution,
    );
    return resolvedModule !== undefined && editedModules.has(path.resolve(root, resolvedModule.resolvedFileName));
  });
}

const tests = tracked
  .filter((file) => /\.(?:test|spec)\.[cm]?[jt]sx?$/.test(file))
  .filter((file) => edits.has(file) || directories.has(path.posix.dirname(file)) || importsEdit(file));
process.stdout.write(tests.map((file) => `${file}\0`).join(""));
