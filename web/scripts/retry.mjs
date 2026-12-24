// 手动回放固定 LCU 末片。只注入 HTTP 响应，规划、调度、解压和校验走公开入口。
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { pathToFileURL } from "node:url";
import { zstdDecompressSync } from "node:zlib";

const [, , manifestPath, fragmentPath, ...args] = process.argv;
const root = args.find((arg) => arg !== "--online");
const dist = root ? pathToFileURL(resolve(root, "dist") + "/") : new URL("../dist/", import.meta.url);
const { Manifest, fetchBundles, localBundles } = await import(new URL("index.js", dist));
const wasm = await WebAssembly.compile(await readFile(new URL("rman.wasm", dist)));
const raw = await readFile(manifestPath);
const fragment = await readFile(fragmentPath);
const sha256 = (bytes) => createHash("sha256").update(bytes).digest("hex");
const samples = JSON.parse(await readFile(new URL("../../scripts/manifest_samples.json", import.meta.url)));
const id = "02E01938AE89B069";
assert.equal(sha256(raw), samples.find((row) => row.manifest === id).manifestSha256);
assert.equal(sha256(fragment), "18be273c7deda37d2aa8884e2c9630d6adac1a44f5a17408c8fad32c45bef9f3");
const expected = new Uint8Array(zstdDecompressSync(fragment));
assert.equal(expected.length, 10680);
const path = "LeagueClient.exe";
const offset = 30938112n;
const length = 10680n;
const options = { wasm, expectedId: BigInt("0x" + id) };
const url = "https://cdn.example/bundles/";
const range = "8789855-8797598";
const retry = { baseDelayMs: 10 };
const ok = (data = fragment, span = range) => new Response(data, {
  status: 206, headers: { "Content-Range": "bytes " + span + "/*" },
});
const short = () => ok(fragment.subarray(0, 161));
const status = (code, after) => new Response(null, {
  status: code, headers: after ? { "Retry-After": after } : {},
});

async function replay(send, settings = { retry }) {
  const events = [];
  const requests = [];
  const source = fetchBundles(url, {
    fetch(target, init) {
      requests.push({ url: target.href, range: init.headers.Range, signal: init.signal });
      return send(requests.length, init.signal);
    },
  });
  const m = await Manifest.open(raw, { ...options, source, onDiagnostic: (e) => events.push(e), ...settings });
  return {
    m, events, requests,
    read: (signal) => m.openFile(path).readAt(offset, length, { signal }),
    check(count) {
      assert.equal(m.stats.bundleRequests, count);
      assert.equal(requests.length, count);
      for (const request of requests) {
        assert.equal(request.url, url + "4149FE4D28F76484.bundle");
        assert.equal(request.range, "bytes=" + range);
      }
      m.close();
    },
  };
}

// 首次响应截短，两个逻辑读者已加入同一请求。等到退避开始才取消其中一个。
{
  const a = new AbortController();
  const shared = await replay((n) => n === 1 ? short() : ok(), {
    retry, onDiagnostic(event) {
      if (event.event === "retry") {
        shared.events.push(event);
        if (shared.events.length === 2) a.abort();
      }
    },
  });
  const first = shared.read(a.signal);
  const second = shared.read();
  await assert.rejects(first, { code: "cancelled" });
  assert.deepEqual(await second, expected);
  assert.equal(shared.m.stats.sharedRequests, 1);
  assert.equal(shared.events.length, 2);
  const [left, right] = shared.events;
  assert.equal(left.requestId, right.requestId);
  assert.equal(right.attempt, 1);
  assert.equal(right.expected, 7744n);
  assert.equal(right.actual, 161n);
  assert.deepEqual(await shared.read(), expected);
  assert.equal(shared.m.stats.cacheHits, 1);
  shared.check(2);
}

const corrupt = Buffer.from(fragment);
corrupt[100] ^= 1;
assert.equal(zstdDecompressSync(corrupt).length, expected.length);
for (const [send, code, count, stop] of [
  [short, "short_read", 3, "attempts"],
  [() => status(429, "60"), "http_status", 1, "budget"],
  [() => status(503, new Date(Date.now() + 60000).toUTCString()), "http_status", 1, "budget"],
  ...[401, 403, 404, 410, 416, 501].map((s) => [() => status(s), "http_status", 1, "excluded"]),
  [() => status(200), "range_ignored", 1, "excluded"],
  [() => ok(fragment, "8789856-8797599"), "range_mismatch", 1, "excluded"],
  [() => ok(Buffer.concat([fragment, Buffer.alloc(1)])), "short_read", 1, "excluded"],
  [() => ok(Buffer.alloc(7744)), "decompression_failed", 1, "excluded"],
  [() => ok(corrupt), "hash_mismatch", 1, "excluded"],
]) {
  const run = await replay((n) => n <= count ? send() : ok());
  await assert.rejects(run.read(), { code, attempt: count, retryStop: stop, retryable: stop !== "excluded" });
  assert.equal(run.m.stats.cacheBytes, 0);
  assert.deepEqual(await run.read(), expected);
  run.check(count + 1);
}
for (const send of [() => status(429, "1"), () => status(503), () => { throw new TypeError(); }]) {
  const run = await replay((n) => n === 1 ? send() : ok());
  const start = performance.now();
  assert.deepEqual(await run.read(), expected);
  const event = run.events.find((e) => e.event === "retry");
  if (event.actual === 429n) {
    assert.equal(event.delayMs, 1000);
    assert.ok(performance.now() - start >= 999);
  }
  run.check(2);
}

// 读取总时限短于单次超时，忽略 signal 的来源也不能占住队列。
{
  const run = await replay(() => new Promise(() => {}), { timeoutMs: 5000, retry: { budgetMs: 80 } });
  const start = performance.now();
  await assert.rejects(run.read(), { code: "timeout", retryStop: "budget" });
  const elapsed = performance.now() - start;
  assert.ok(elapsed >= 75 && elapsed < 1000, String(elapsed));
  assert.ok(run.requests[0].signal.aborted);
  run.check(1);
}
{
  const run = await replay((n) => n === 1 ? new Promise(() => {}) : ok(), { timeoutMs: 50, retry });
  assert.deepEqual(await run.read(), expected);
  assert.ok(run.requests[0].signal.aborted);
  run.check(2);
}
{
  const last = new AbortController();
  const waiting = Promise.withResolvers();
  const run = await replay((n) => n === 1 ? short() : ok(), {
    retry: { baseDelayMs: 80 }, onDiagnostic(e) { if (e.event === "retry") waiting.resolve(); },
  });
  const pending = run.read(last.signal);
  await waiting.promise;
  last.abort();
  await assert.rejects(pending, { code: "cancelled" });
  await sleep(100);
  assert.equal(run.requests.length, 1);
  assert.deepEqual(await run.read(), expected);
  run.check(2);
}
{
  const late = Promise.withResolvers();
  const last = new AbortController();
  const run = await replay((n) => n === 1 ? late.promise : ok(), { concurrency: 1, retry });
  const pending = run.read(last.signal);
  last.abort();
  await assert.rejects(pending, { code: "cancelled" });
  assert.ok(run.requests[0].signal.aborted);
  assert.deepEqual(await run.read(), expected);
  late.resolve(ok());
  await sleep(0);
  assert.equal(run.m.stats.cacheBytes, expected.length);
  run.check(2);
}

for (const [settings, count] of [[{}, 1], [{ attempts: 2 }, 2]]) {
  const run = await replay(() => status(404), settings);
  await assert.rejects(run.read(), { actual: 404n, attempt: count });
  run.check(count);
}
const filtered = await replay(short, { retry: { retryOn: ["timeout"] } });
await assert.rejects(filtered.read(), { code: "short_read", retryStop: "excluded" });
filtered.check(1);
const local = await Manifest.open(raw, { ...options, retry, source: localBundles(() => fragment) });
await assert.rejects(local.openFile(path).readAt(offset, length), { code: "short_read", attempt: 1 });
assert.equal(local.stats.bundleRequests, 1);
local.close();
console.log("离线回放通过", id, path, range, sha256(expected));

if (args.includes("--online")) {
  const base = "https://lol.secure.dyn.riotcdn.net/channels/public/bundles/";
  const remote = await Manifest.open(raw, { ...options, source: fetchBundles(base), timeoutMs: 8000, retry });
  try {
    assert.deepEqual(await remote.openFile(path).readAt(offset, length), expected);
    console.log("实网区间通过", remote.stats);
  } finally {
    remote.close();
  }
}
