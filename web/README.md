# RiotManifest

在浏览器中打开 Riot RMAN 2.0 / 2.1 清单，按需读取文件区间并校验分片。应用提供清单字节和 Bundle 来源。文件偏移与长度使用 `bigint`。

```sh
npm install riotmanifest
```

```js
import { Manifest, fetchBundles } from "riotmanifest";

async function readHeader(rawManifest, bundlesUrl, path) {
  const manifest = await Manifest.open(rawManifest, { source: fetchBundles(bundlesUrl) });
  try {
    const file = manifest.openFile(path);
    try {
      return await file.readAt(0n, 12n);
    } finally {
      file.close();
    }
  } finally {
    manifest.close();
  }
}
```

使用打包器时保留动态导入及相对 `import.meta.url` 的 Wasm 和 Worker 资源。Worker 入口为 `riotmanifest/worker`，Wasm 可通过 `riotmanifest/rman.wasm` 单独引用。

从 3.2.0 起，可用 `file.planBatches(ranges, { maxExpandedBytes: 8n << 20n })` [按预算分批](https://github.com/Virace/RiotManifest/blob/main/docs/web.md#按预算分批)。按每批的 `start`、`end` 切片并调用 `readMany`，消费完再取下一批。跨文件请求可用 `manifest.planBatches` 或 `await worker.planBatches`。需要将邻近的压缩分片合并为一次请求时，打开清单时可指定 `readGapBytes`，默认 0。

默认每个 Bundle 区间只请求一次。临时网络故障需要自动恢复时，可将示例中的打开调用改为下列写法。`ManifestWorker.open` 也接受相同的 `retry` 配置。调用 `file.readAt(0n, 12n, { signal })` 时可以通过 `AbortController` 取消自己的等待。

```js
const manifest = await Manifest.open(rawManifest, {
  source: fetchBundles(bundlesUrl),
  timeoutMs: 8000,
  retry: { attempts: 3, baseDelayMs: 250, budgetMs: 20000 },
});
```

同一在途区间共用最多三次请求和 20 秒传输预算，包含退避。最后一个读者退出时中止请求和退避。不要同时指定顶层 `attempts` 或在应用层重复重试同一段。通过 `error.retryStop` 区分分类排除、次数用尽和预算不足。

[完整示例、跨域要求和 Worker 用法](https://github.com/Virace/RiotManifest/blob/main/docs/web.md)
