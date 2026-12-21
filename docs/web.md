# 在浏览器按区间读取 RMAN 文件

Web 包接收一份原始 RMAN，按路径、语言或正则表达式查文件，并按需取回校验过的原始字节。Rust 和 [Python 读取器](reader.md) 共用格式、索引、区间规划与校验规则。TypeScript 负责解压、摘要计算、缓存、传输和 Worker 调度。版本选择由应用负责。Web 包不安装文件，也不解析 WAD、BNK 或音频。

## 构建和验证

在仓库根目录使用 Node.js 24 和支持 Rust 2024 的稳定工具链。

```powershell
rustup target add wasm32-unknown-unknown
npm --prefix web ci --ignore-scripts
npm --prefix web run build
npm --prefix web test
npm --prefix web run size
npm pack ./web --dry-run --ignore-scripts
```

`npm test` 使用本地受控响应，无需 Riot CDN。需要联网验证时单独运行 `npm --prefix web run smoke`。它读取 [固定样本](../scripts/manifest_samples.json) 的四份清单，核对 SHA-256、结构计数、缺省参数和五段实际字节。两条解码路径复用同一批响应，Bundle 合计 13,443 字节，获取清单的流量另计。

`web/dist/` 产出 ES2022 模块、声明、Wasm、项目许可证与第三方声明。包名为 `riotmanifest`，目前设为私有开发包。静态站点把整个 `dist` 放在同一版本目录，通过 HTTPS 或 localhost 引入 `./index.js` 和 `./worker.js`。使用本地 npm 包时对应入口为 `riotmanifest`、`riotmanifest/worker` 和 `riotmanifest/rman.wasm`。打包器需保留动态导入和相对 `import.meta.url` 的 Wasm、Worker 资源。不要混用不同构建的文件。

## 从原始清单开始

以下代码在静态页面的模块脚本中打开 GAME 16.24。示例适用于浏览器无法查看 CDN 的 `Content-Range`、但能读取 206 响应正文的情况。可见该响应头时优先使用默认的严格检查。

```js
import { Manifest, fetchBundles } from "./index.js";

const base = "https://lol.secure.dyn.riotcdn.net/channels/public/";
const response = await fetch(base + "releases/71598DE0893FA296.manifest");
if (!response.ok) throw new Error("RMAN HTTP " + response.status);
const raw = new Uint8Array(await response.arrayBuffer());
const path = "DATA/FINAL/Champions/Yasuo.zh_CN.wad.client";
const ranges = [{ offset: 1038n, length: 4n }, { offset: 1039n, length: 1n }];
const manifest = await Manifest.open(raw, {
  expectedId: 0x71598DE0893FA296n,
  source: fetchBundles(base + "bundles/", { rangeCheck: "content" }),
});

try {
  const matches = manifest.files({ language: "zh_CN", pattern: /Yasuo/i });
  console.log(manifest.summary, manifest.find(path), [...matches]);
  const file = manifest.openFile(path);
  try {
    console.log(file.size, file.plan(ranges).compressedBytes);
    const [crossing, overlap] = await file.readMany(ranges, { operationId: "voice-1" });
    const cached = await file.readAt(1038n, 4n);
    console.log(crossing, overlap, cached, manifest.stats);
  } finally {
    file.close();
  }
} finally {
  manifest.close();
}
```

这个文件长 46,827,562 字节。第一个分片在 1,040 处结束。读取 `[1038, 1042)` 得到 `09 ab 28 b5`，重叠的一字节是 `ab`。冷缓存下两个分片合并为一次 3,456 字节的请求。再次读取无需网络。

- `Manifest.open(raw, options)` 接收 `Uint8Array`。`expectedId` 可防止拿错清单。应用如需验证清单来源或固定完整内容，应自行检查可信摘要。默认按需编译同目录 `rman.wasm`，也可传入 `wasm: Uint8Array | WebAssembly.Module`。同一模块可多次实例化，每份清单有独立索引、来源和缓存。
- `summary` 提供清单 ID、版本、原始字节数及文件、Bundle、物理分片、唯一分片和逻辑引用数。`find(path)` 精确查找，未命中返回 `undefined`。`files({ language, pattern })` 按清单顺序惰性枚举，语言标记忽略大小写，正则匹配完整路径。文件元数据包含 `name`、`id`、`size`、`link`、`flags`、`parameterIndex`、`hashType` 和 `chunkCount`。缺省的参数索引保留为 `undefined`，实际算法由共享核心按第 0 项解析。
- ID、逻辑偏移、Bundle 偏移、区间和分片长度都用 `bigint`。所有区间表示 `[offset, offset + length)`。`plan` 返回每次请求的写入位置 `parts`、冷缓存压缩区间 `transfers`、去重后压缩字节数 `compressedBytes` 和 `hashType`。查询与规划不需要 `source`，不会读取 Bundle。
- `readAt`、`readMany` 先检查整组区间，再按请求顺序交付独立的 `Uint8Array`。负数、溢出、越界分别报 `invalid_range`、`overflow` 和 `out_of_bounds`。文件尾允许零长度，空读不请求数据。单次交付总长度上限为 256 MiB，更大文件请分批读取。`prefetch(ranges, options)` 仅填充缓存，尚未启动的预取排在交互读取之后。
- 通过 `{ signal: controller.signal }` 取消打开、读取或预取。关闭文件只影响这个句柄，关闭清单会作废所有句柄。取消一个等待者不会中断其他读者，最后一个等待者退出时撤销排队任务并通知来源中止。在同步解压或 Wasm 计算期间，取消要等控制权回到事件循环才会生效。

## 在网页中发现 GAME 版本

网页可以从同源地址读取一份版本记录，再按清单 ID 直连 Riot CDN。只需由应用提供版本号和清单 ID，RMAN 与 Bundle 仍由浏览器按需获取。已有确定版本时，直接使用[原始清单](#从原始清单开始)即可。

### 为什么直接查询会失败

2026-12-21 从本地页面对照测试，LCU 的 `clientconfig` 允许跨域读取。GAME 的 Sieve 接口在浏览器外返回 200 和有效 JSON，但响应缺少 `Access-Control-Allow-Origin`。Chromium 对 EUW1、PBE1 均报告 `MissingAllowOriginHeader`，页面只看到 `TypeError: Failed to fetch`。EUW1 增减 `q[published]=true` 的结果相同。

- [CORS 拦截](https://developer.mozilla.org/en-US/docs/Web/HTTP/Guides/CORS/Errors/CORSMissingAllowOrigin)发生在页面取得版本 JSON 之前。实测 `mode: "no-cors"` 只得到 `opaque` 响应，状态 0，正文不可读。`rangeCheck: "content"` 只适用于可读的 Bundle 响应。
- 配置中的 `patch_artifacts` 提供 GAME 的查询参数。不要把 `secondary_patchlines` 中的 `game_patch` 当作当前清单。实测 Windows 正式服和 PBE 都指向同一份 `A7C273F1209CB831`，其 HTTP `Last-Modified` 为 2020-05-08。

### 由应用提供同源版本记录

例如在静态站点构建时，用 Python 的[版本解析器](game.md#按区域发现清单)生成 `euw.json` 并与网页放在一起。每次更新版本时重新生成，失败时保留上次成功的完整配对。需要实时查询时，可让应用后端按区域返回同样的 JSON。读取期间固定这份记录，避免混用不同版本。

```python
import json
from pathlib import Path

from riotmanifest.game import LeagueManifestResolver

pair = LeagueManifestResolver().resolve_manifest_pair("EUW")
record = {
    "region": pair.region,
    "lcu": pair.lcu.manifest_id,
    "game": pair.game.manifest_id,
    "version": pair.version.game.normalized_build,
}
Path("euw.json").write_text(json.dumps(record), encoding="utf-8")
```

浏览器从这份记录取得 GAME ID，打开清单时核对 `expectedId`。下面沿用 Riot CDN 隐藏范围头时的显式内容校验。

```js
import { Manifest, fetchBundles } from "./index.js";

const response = await fetch("./euw.json", { cache: "no-cache" });
if (!response.ok) throw new Error("版本查询失败 " + response.status);
const { region, game, version } = await response.json();
if (region !== "EUW" || typeof game !== "string" || !/^[0-9a-f]{16}$/i.test(game)) {
  throw new Error("清单标识无效");
}

const base = "https://lol.secure.dyn.riotcdn.net/channels/public/";
const raw = await fetch(base + "releases/" + game + ".manifest");
if (!raw.ok) throw new Error("RMAN HTTP " + raw.status);
const manifest = await Manifest.open(new Uint8Array(await raw.arrayBuffer()), {
  expectedId: BigInt("0x" + game),
  source: fetchBundles(base + "bundles/", { rangeCheck: "content" }),
});
try {
  console.log(region, version, manifest.summary);
} finally {
  manifest.close();
}
```

同次实测中，网页从 100 字节的 EUW 记录打开 `71598DE0893FA296`，查到 4,057 个文件。包内 `compat-version-metadata.json` 的版本主段为 `16.24.8469498`，与记录一致。版本记录的大小不含 RMAN 和 Bundle。

## 数据源和校验

`fetchBundles(base, options)` 在目录后拼接十六位大写十六进制 ID 和 `.bundle`，发单段 HTTP Range。仅合并同一 Bundle 中命中且连续的分片，不额外跨越空隙。合并后最多 1 MiB 压缩数据、4 MiB 展开数据，超过合并预算的单片单独取回。

- 默认 `rangeCheck: "strict"` 要求 206、匹配的 [Content-Range](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Range)、精确压缩长度和未再编码的正文。收到 200 时立即取消正文并报 `range_ignored`。缺少可见范围头报 `range_unavailable`，范围错误报 `range_mismatch`。可配置的跨域服务器应通过 `Access-Control-Expose-Headers: Content-Range` 公开范围。
- 显式 `rangeCheck: "content"` 只放宽不可见的范围头。此时无法直接核对响应起点，已知错位、200、短读或多读仍被拒绝。两种模式都要核对展开长度和每个分片的内容 ID。优先使用可公开范围头的源。CORS 拒绝整个请求时，这个选项无效。
- 本地文件可用 `localBundles((bundleId, manifestId) => files.get(bundleId))`，返回 `File`、`Blob`、`Uint8Array` 或相应 Promise。自定义 `source` 接收 `{ manifestId, bundleId, offset, length, requestId, attempt, signal }`，返回精确压缩字节。应用应处理 `signal`，并在同一清单生命周期内保持数据源与版本一致。
- `Manifest.open` 默认 `concurrency: 6`、`timeoutMs: 15000`、`attempts: 1`、`cacheBytes: 16777216`。超时按单次来源读取计算。传入 `fetchBundles([primary, secondary])` 并设置 `attempts: 2` 可在重试时换镜像。每次实际请求内的全部分片通过校验后才加入按展开字节淘汰的 LRU。`cacheBytes: 0` 禁用驻留缓存，同一算法和内容 ID 的在途请求仍可共享。
- `stats` 区分逻辑字节、来源调用次数、来源交付的压缩字节、成功展开字节、缓存命中次数、缓存占用和共享次数。`wasmMemoryBytes` 是当前实例的线性内存容量。它不包含 JS 对象、传输缓冲或宿主解压器占用。

默认 `zstd: "auto"` 在运行时探测 [DecompressionStream](https://developer.mozilla.org/en-US/docs/Web/API/DecompressionStream/DecompressionStream) 的 `zstd` 支持，不可用时才加载 `zstd.js`。`"fallback"` 强制使用 JS。宿主已有解码器时，可传入 `zstd(frame, expected)`，返回 `Uint8Array` 或 Promise。宿主逐帧收到标准 Zstd 数据，跳过帧由绑定按 [RFC 8878](https://www.rfc-editor.org/rfc/rfc8878.html) 处理。`expected` 是该帧声明的长度，未知时是剩余输出上限。自定义解码器也应限制分配。

清单最多展开 256 MiB，单个分片最多压缩 65 MiB、展开 64 MiB。JS 回退使用 `fzstd`，最多支持 32 MiB 的回溯距离，且不单独核对 Zstd 的可选帧校验和。有更大回溯窗口或依赖帧校验和的来源请使用具备相应能力的宿主解码器。分片始终按清单指定算法验证。SHA-512、SHA-256 和 RMAN 2.0 的 HKDF 使用 Web Crypto，需要安全上下文。RMAN 2.1 的 BLAKE3 在首次相关读取时才加载 `blake3.js`。

## Worker 与异步续读

`ManifestWorker` 在专用模块 Worker 中持有清单，适合避免大清单解析占用页面主线程。下面沿用前例的 `raw`、`path` 和 `base`，由上层解析器提供请求标识及区间。`readRequests` 原样保留每个标识，返回结果可按上层格式库的续读协议交回。它只处理区间，不依赖 league-tools 的具体版本。

```js
import { readRequests } from "./index.js";
import { ManifestWorker } from "./worker.js";

const worker = new ManifestWorker({
  onDiagnostic(event) {
    if (event.component === "transport") console.log(event);
  },
  onProgress({ operationId, stage, completed, total }) {
    console.log(operationId, stage, completed, total);
  },
});

const controller = new AbortController();
try {
  await worker.open(raw, {
    expectedId: 0x71598DE0893FA296n,
    source: { urls: base + "bundles/", rangeCheck: "content" },
    diagnosticLevel: "debug",
  });
  const requests = [
    { id: "table", offset: 1038n, length: 4n },
    { id: "tag", offset: 1039n, length: 1n },
  ];
  const file = { readMany: (ranges, options) => worker.readMany(path, ranges, options) };
  const parts = await readRequests(file, requests, {
    operationId: "voice-table",
    signal: controller.signal,
  });
  console.log(parts);
} finally {
  worker.close();
}
```

`worker.files(query)` 返回筛选后的数组，`plan`、`readAt`、`readMany`、`prefetch` 把路径放在第一个参数，均返回 Promise。调用方可以通过 `controller.abort()` 放弃等待。在同一客户端再次 `open` 时，旧调用以 `version_mismatch` 结束，旧索引、缓存、结果和迟到事件都不会进入新版本。需要同时保留两份清单时请创建两个客户端。

Worker 的 `source` 可传 URL 配置或 `Map<bigint, Blob | Uint8Array>`，`zstd` 只接受 `"auto"` 或 `"fallback"`。函数不能通过结构化克隆发送。自定义来源或解码器可在应用自己的 Worker 内直接调用 `Manifest.open`。`serve(port)` 可把默认协议接到专用 `MessagePort`，客户端用 `new ManifestWorker(listeners, otherPort)`。输入清单经结构化克隆，结果缓冲通过转移交付。未订阅诊断或进度时只传递请求和终态，不逐片发消息。

## 排查失败

`ManifestError` 即使在没有监听者时也保留 `code`、`stage`、`retryable` 和相关定位字段。优先按这几个字段判断，避免解析错误文本。`operationId` 可由应用指定为 1 至 96 个字母、数字、下划线、点或连字符。不要在标识里放凭证和隐私信息。

- `onDiagnostic` 默认关闭。开启后可用 `diagnosticLevel` 设最低级别，依次为 `debug`、`info`、`warning`、`error`。未指定时接收全部级别。`info` 保留打开和每次读取的摘要，`debug` 可追踪计划、缓存命中、请求、响应和校验。`component` 可选 `core`、`transport`、`codec`、`cache`、`reader`，由应用过滤。监听者抛错不改变读取结果。
- `onProgress` 单独订阅。`completed`、`total` 是逻辑字节，`transferred`、`expanded` 分别记录压缩及展开字节，`reused` 记录缓存或共享请求满足的逻辑字节。共享传输只给其中一位等待者计入物理流量。统计实际来源请求应看清单 `stats`，避免把不同订阅者的同一请求重复相加。
- 通过 `operationId` 定位一次调用，再用 `requestId` 关联实际请求。`attempt` 从 1 开始。`fileId`、`rangeIndex`、`fileOffset`、`fileLength` 指向逻辑读取，`bundleId`、`bundleOffset`、`bundleLength` 描述压缩范围。`response.elapsedMs` 包含等待来源和取回正文的耗时，`verified.elapsedMs` 包含展开与校验。导出为 JSON 时把 `bigint` 转为十进制字符串，避免丢失精度。
- 例如请求超时后换镜像，第二次响应长度正确但分片损坏，`retry` 事件会标记 `timeout`，最终错误为 `stage: "verify"`、`code: "hash_mismatch"`。用 `chunkId`、`hashType`、`expected` 和 `actual` 复核。无效压缩流对应 `decompression_failed`，展开长度错误对应 `size_mismatch`。库不输出原始 URL、响应正文或外部异常文本。

### 定位 Wasm trap

普通坏数据返回结构化错误。引擎报告 `WebAssembly.RuntimeError` 时检查 `wasm_trap`，以及引擎能提供的 `wasmFrames` 函数序号和偏移。Worker 通信失败对应 `worker_message_failed`，运行异常可见 `worker_failed`。进程或 Worker 异常终止时，最后的诊断未必能送达，调用前应保存最后一个 `operationId`。

```powershell
npm --prefix web run build:debug
Get-FileHash -Algorithm SHA256 -LiteralPath web/build/debug/rman.wasm
llvm-objdump -d --source --line-numbers --demangle --disassemble-symbols=header web/build/debug/rman.wasm
```

`build:debug` 把开发版、DWARF、函数名和 JS 映射放在 `web/build/debug/`，不会进入默认发行包。`llvm-objdump` 仅用于可选的本地定位，示例反汇编导出函数 `header`。从 `index.js` 导出的 `build` 含包版本、构建配置和随包 `wasmSha256`。若传入自己的 Wasm，另存实际字节的摘要。只对照完全相同的构建查偏移，发行版需在开发构建重现后重新取栈。开发映射可能含源码路径，不应公开分发。

## 首次加载与实测范围

构建使用 `wasm32-unknown-unknown`、工作区 `wasm-release` 配置和链接器 `--compress-relocations`。每个 Worker 使用独立实例，仅在未启用 Wasm atomics 时使用单线程 Talc 分配器。以下是一轮 `npm --prefix web run size` 的输出，单位为字节，gzip 级别 9，Brotli 使用 Node 默认参数。每个资源按首次加载一次计，未计清单、Bundle、HTTP 头和应用代码。

| 资源或首次读取组合 | 原始 | gzip | Brotli |
| --- | ---: | ---: | ---: |
| `rman.wasm` | 46,850 | 18,717 | 16,109 |
| `index.js` 含绑定、调度与诊断 | 20,901 | 7,663 | 6,996 |
| `zstd.js` | 7,784 | 3,598 | 3,231 |
| `blake3.js` | 12,157 | 4,664 | 4,166 |
| HKDF、宿主 Zstd | 67,751 | 26,380 | 23,105 |
| HKDF、JS Zstd | 75,535 | 29,978 | 26,336 |
| BLAKE3、宿主 Zstd | 79,908 | 31,044 | 27,271 |
| BLAKE3、JS Zstd | 87,692 | 34,642 | 30,502 |
| Worker 额外两个模块 | 4,595 | 1,830 | 1,664 |

最后一行只统计 `worker.js` 与 `worker-entry.js` 的文件体积。主线程和 Worker 分别加载模块图。当测试服务器使用 `Cache-Control: no-store` 时，浏览器对 `index.js` 和 `worker.js` 各发起了两次请求。估算实际冷启动流量时还需计入重复传输。

Windows x64、Ryzen 9 3950X、Node 24.22.2，五轮独立进程交错测量。清单和命中分片提前读入内存，首次读取为冷缓存跨片 4 字节。下表为中位数，打开从模块编译完成算起，首次读取包括按需加载校验器。RSS 为首次读取结束时的进程历史峰值，包含运行时及输入。宿主路径使用 Node `zstdDecompressSync`，不代表浏览器原生路径的性能。

| 样本与解码 | 打开 ms | 首次查询 ms | 首次读取 ms | Wasm 容量 MiB | 峰值 RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| LCU 16.24 宿主 | 42 | 0.32 | 4.46 | 11.7 | 75.8 |
| LCU 16.24 JS | 125 | 0.32 | 4.50 | 11.7 | 84.2 |
| GAME 16.24 宿主 | 368 | 0.33 | 5.86 | 81.6 | 176.7 |
| GAME 16.24 JS | 963 | 0.33 | 5.72 | 81.6 | 190.8 |

2026-12-21 的内置浏览器实测中，`DecompressionStream("zstd")` 探测未通过，按需加载的 JS 回退成功读取全部五个样本。LCU 16.24 跨片得到 `1d 79 28 b5`，GAME 16.3 的 HKDF 和 16.4 的 BLAKE3 均得到 `8f 8e 28 b5`，GAME 16.24 的 Worker 得到 `09 ab 28 b5`。

同次跨域测试中，`lol.secure.dyn.riotcdn.net` 和 `lol.dyn.riotcdn.net` 均能读取原始清单，LCU 请求返回 206 和 514 字节，脚本读取 `Content-Range` 得到 `null`。默认模式报 `range_unavailable`，显式内容模式读取成功。版本查询的单独限制见[在网页中发现 GAME 版本](#在网页中发现-game-版本)。
