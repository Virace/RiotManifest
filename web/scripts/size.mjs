import { readFileSync } from "node:fs";
import { brotliCompressSync, gzipSync } from "node:zlib";

const sizes = {};
for (const name of ["rman.wasm", "index.js", "zstd.js", "blake3.js", "worker.js", "worker-entry.js"]) {
  const data = readFileSync("dist/" + name);
  sizes[name] = {
    raw: data.length,
    gzip: gzipSync(data, { level: 9 }).length,
    br: brotliCompressSync(data).length,
  };
}
function total(...names) {
  return Object.fromEntries(["raw", "gzip", "br"].map((key) =>
    [key, names.reduce((sum, name) => sum + sizes[name][key], 0)]));
}

const base = ["rman.wasm", "index.js"];
sizes["HKDF + host Zstd"] = total(...base);
sizes["HKDF + JS Zstd"] = total(...base, "zstd.js");
sizes["BLAKE3 + host Zstd"] = total(...base, "blake3.js");
sizes["BLAKE3 + JS Zstd"] = total(...base, "blake3.js", "zstd.js");
sizes["Worker extra"] = total("worker.js", "worker-entry.js");
console.table(sizes);
