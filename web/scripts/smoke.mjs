// 仅手动联网运行。复用 Python 的独立基准和首次收到的压缩数据，两条解码路径只取一次远端区间。
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { zstdDecompressSync } from "node:zlib";
import { fetchBundles, Manifest, readRequests } from "../dist/index.js";

const samples = JSON.parse(await readFile("../scripts/manifest_samples.json", "utf8"));
const wasm = await WebAssembly.compile(await readFile("dist/rman.wasm"));
const base = "https://lol.secure.dyn.riotcdn.net/channels/public/";
const remote = fetchBundles(base + "bundles/");
const host = (frame, expected) => zstdDecompressSync(frame, { maxOutputLength: expected });
let bytes = 0;

for (const [id, rows] of Object.entries(Object.groupBy(samples, (row) => row.manifest))) {
  const response = await fetch(base + "releases/" + id + ".manifest", { signal: AbortSignal.timeout(60000) });
  assert.equal(response.status, 200, id);
  const raw = new Uint8Array(await response.arrayBuffer());
  const { manifestSha256, index } = rows[0];
  assert.equal(createHash("sha256").update(raw).digest("hex"), manifestSha256, id);

  const captured = new Map();
  for (const zstd of ["fallback", host]) {
    const source = async (request) => {
      const key = [request.bundleId, request.offset, request.length].join("/");
      if (zstd === host) {
        assert.ok(captured.has(key), key);
        return captured.get(key);
      }
      const block = await remote(request);
      bytes += block.length;
      captured.set(key, block);
      return block;
    };
    const manifest = await Manifest.open(raw, { wasm, zstd, source, expectedId: BigInt("0x" + id) });
    try {
      for (const name of ["fileCount", "chunkCount", "referenceCount"]) {
        assert.equal(manifest.summary[name], index[name], id + "/" + name);
      }
      const omitted = [...manifest.files()].filter((f) => f.parameterIndex === undefined);
      assert.equal(omitted.length, index.omitted, id);
      for (const row of rows) {
        const file = manifest.openFile(row.path);
        const offset = BigInt(row.start);
        const length = BigInt(row.length);
        const requests = [{ id: 1, offset, length }, { id: 2, offset: offset + 1n, length: 1n }];
        const plan = file.plan(requests);
        assert.equal(file.size, BigInt(row.size));
        assert.equal(plan.hashType, row.hashType);
        assert.equal(plan.compressedBytes, BigInt(row.compressedBytes));
        // 第二段完全落在第一段内，逻辑长度增加一个字节，传输量仍等于固定样本。
        const spans = requests.map((span) => ({ ...span, path: row.path }));
        const batches = manifest.planBatches(spans, { maxCompressedBytes: BigInt(row.compressedBytes) });
        assert.equal(batches.length, 1);
        assert.equal(batches[0].logicalBytes, length + 1n);
        assert.equal(batches[0].transferBytes, BigInt(row.compressedBytes));
        const split = file.planBatches(requests, { maxLogicalBytes: 1n });
        assert.deepEqual(split.map(({ start, end, oversized }) => [start, end, oversized]), [[0, 1, true], [1, 2, false]]);
        const [full, overlap] = await readRequests(file, requests);
        assert.equal(Buffer.from(full.bytes).toString("hex"), row.hex);
        assert.equal(overlap.id, 2);
        assert.equal(overlap.bytes[0], full.bytes[1]);
        const count = manifest.stats.bundleRequests;
        assert.deepEqual(await file.readAt(offset, length), full.bytes);
        assert.equal(manifest.stats.bundleRequests, count);
        file.close();
      }
    } finally {
      manifest.close();
    }
  }
  console.log(id, rows.length, "个区间通过 JS 与宿主 Zstd 校验");
}
assert.equal(bytes, samples.reduce((sum, row) => sum + row.compressedBytes, 0));
console.log("Bundle 传输字节", bytes);
