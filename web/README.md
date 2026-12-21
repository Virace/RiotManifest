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

[完整示例、跨域要求和 Worker 用法](https://github.com/Virace/RiotManifest/blob/main/docs/web.md)
