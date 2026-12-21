import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { fetchBundles, Manifest, ManifestError } from "../dist/index.js";
import { ManifestWorker, serve } from "../dist/worker.js";

const wasm = await WebAssembly.compile(await readFile(new URL("../dist/rman.wasm", import.meta.url)));
const short = new TextEncoder().encode("RMAN");

test("截断头部在关闭诊断和监听者失败时都保留预期及实际长度", async () => {
  for (const onDiagnostic of [undefined, () => { throw new Error(); }]) {
    await assert.rejects(Manifest.open(short, { wasm, onDiagnostic }), {
      name: "ManifestError", code: "truncated", stage: "header", expected: 28n, actual: 4n,
    });
  }
});

test("Worker 切换版本会作废先前请求，并能跨消息边界还原新请求的错误", async () => {
  const { port1, port2 } = new MessageChannel();
  serve(port2);
  const client = new ManifestWorker({}, port1);
  try {
    const old = client.open(short, { wasm });
    const current = client.open(short, { wasm });
    await assert.rejects(old, { code: "version_mismatch" });
    await assert.rejects(current, (error) => {
      assert.ok(error instanceof ManifestError);
      assert.equal(error.code, "truncated");
      assert.equal(error.expected, 28n);
      assert.equal(error.actual, 4n);
      return true;
    });
  } finally {
    client.close();
    port2.close();
  }
});

const request = {
  manifestId: 1n, bundleId: 0xffff_ffff_ffff_ffffn,
  offset: 9007199254740993n, length: 2n, requestId: 1, attempt: 1,
  signal: new AbortController().signal,
};
const base = "https://cdn.example/bundles/";
const contentRange = "bytes 9007199254740993-9007199254740994/*";

test("单段 Range 在 2^53 以上仍使用正确的闭区间和十六进制标识", async () => {
  let sent;
  const source = fetchBundles(base, {
    fetch(url, options) {
      sent = { url: url.href, range: options.headers.Range };
      return new Response(new Uint8Array([7, 8]), {
        status: 206, headers: { "Content-Range": contentRange },
      });
    },
  });
  assert.deepEqual(await source(request), new Uint8Array([7, 8]));
  assert.deepEqual(sent, {
    url: base + "FFFFFFFFFFFFFFFF.bundle", range: "bytes=9007199254740993-9007199254740994",
  });
});

test("收到 200 响应头立即取消正文，不下载整个 Bundle", async () => {
  let cancelled = false;
  let pulls = 0;
  const source = fetchBundles(base, {
    fetch: () => new Response(new ReadableStream({
      pull(controller) { ++pulls; controller.close(); },
      cancel() { cancelled = true; },
    }, { highWaterMark: 0 })),
  });
  await assert.rejects(source(request), { code: "range_ignored", actual: 200n });
  assert.equal(cancelled, true);
  assert.equal(pulls, 0);
});

test("严格模式拒绝隐藏响应头，内容模式仍拒绝已知错位和长短读", async () => {
  const mock = (rangeCheck, range, size) => fetchBundles(base, {
    rangeCheck,
    fetch: () => new Response(new Uint8Array(size), {
      status: 206, headers: range ? { "Content-Range": range } : {},
    }),
  })(request);
  await assert.rejects(mock("strict", null, 2), { code: "range_unavailable" });
  assert.equal((await mock("content", null, 2)).byteLength, 2);
  await assert.rejects(mock("content", "bytes 0-1/*", 2), { code: "range_mismatch" });
  for (const size of [1, 3]) {
    await assert.rejects(mock("content", null, size), {
      code: "short_read", expected: 2n, actual: BigInt(size),
    });
  }
});
