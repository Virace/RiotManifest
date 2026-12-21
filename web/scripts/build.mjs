import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync } from "node:fs";
import { copyFile, readFile, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import { basename, dirname, join } from "node:path";
import { build } from "esbuild";

const debug = process.argv.includes("--debug");
const profile = debug ? "dev" : "wasm-release";
const outdir = debug ? "build/debug" : "dist";
const home = process.env.CARGO_HOME || join(homedir(), ".cargo");
const flags = ["--remap-path-prefix=" + home + "=cargo"];
const output = execFileSync("cargo", [
  "rustc", "--lib", "--locked", "-p", "rman-wasm", "--target", "wasm32-unknown-unknown",
  "--profile", profile, "--message-format=json-render-diagnostics",
  // 压缩重定位会改变指令偏移，只在不包含调试符号的构建中使用。
  ...(debug ? [] : ["--config", "target.wasm32-unknown-unknown.rustflags=" + JSON.stringify(flags),
    "--", "-C", "link-arg=--compress-relocations"]),
], { encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] });

// 读取 Cargo 的实际输出路径，兼容共享 target 目录和自定义配置。
const artifacts = output.trim().split("\n").map((line) => JSON.parse(line))
  .filter(({ reason }) => reason === "compiler-artifact");
const wasm = artifacts.flatMap(({ filenames }) => filenames)
  .find((file) => file.endsWith("rman_wasm.wasm"));
if (!wasm) throw new Error("找不到 rman_wasm.wasm");
const version = JSON.parse(await readFile("package.json", "utf8")).version;
const wasmSha256 = createHash("sha256").update(await readFile(wasm)).digest("hex");

await build({
  entryPoints: ["index", "worker", "worker-entry", "blake3", "zstd"].map((s) => `src/${s}.ts`),
  outdir,
  bundle: true,
  format: "esm",
  target: "es2022",
  minify: !debug,
  sourcemap: debug ? "external" : false,
  define: { __RMAN_BUILD__: JSON.stringify({ version, wasmSha256, profile }) },
  // 保持固定资产名，解码器和校验器只在动态 import 时下载。
  external: ["./index.js", "./worker.js", "./blake3.js", "./zstd.js"],
});
await copyFile(wasm, join(outdir, "rman.wasm"));
await copyFile("../LICENSE", join(outdir, "LICENSE"));
const dependencies = artifacts.filter(({ package_id }) => package_id.startsWith("registry+"))
  .map(({ manifest_path }) => dirname(manifest_path));
dependencies.push("node_modules/@noble/hashes", "node_modules/fzstd");
const notices = await Promise.all(dependencies.sort().map(async (dir) => {
  const license = ["LICENSE-MIT", "LICENSE", "LICENSE.md"].find((name) => existsSync(join(dir, name)));
  if (!license) throw new Error("缺少许可证文件 " + basename(dir));
  const name = dir.startsWith("node_modules/") ? dir.slice("node_modules/".length) : basename(dir);
  return name + "\n\n" + await readFile(join(dir, license), "utf8");
}));
await writeFile(join(outdir, "THIRD_PARTY_NOTICES.txt"), notices.join("\n\n"));
