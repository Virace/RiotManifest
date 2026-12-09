# 边缘 IP 优选（可选）

`riotmanifest.edge` 是可选的网络稳定性兜底层：通过多源 DNS 发现 riotcdn 候选 IP，经真实 Range 探测打分后维护优选 IP 池，将下载连接轮转分摊到 2~3 个优质边缘节点并周期刷新。完整签名见 [API.md](./API.md#6-边缘-ip-优选可选)。

## 定位：稳定兜底，而非提速

riotcdn 域名背后由多家 CDN 加权轮换（CNAME TTL 为秒至分钟级），正常情况下各节点吞吐接近。本层的主要作用是**避开劣质节点和 DNS 解析异常时段**，而不是提高峰值带宽；在请求延迟主导的稀疏下载场景（如只下载单个 WAD）可能附带一定提速效果。

除缺少依赖外，任意发现或探测环节失败都会静默回退到系统 DNS，启用后的表现不会差于默认路径。

## 安装

```bash
pip install riotmanifest[edge]
```

未安装 `dnspython` 时，导入 `riotmanifest.edge` 不会报错，仅在进入 `async with EdgeSelector(...)` 时抛出 `RuntimeError` 并提示安装命令。

## 用法

```python
import asyncio
from riotmanifest import PatcherManifest
from riotmanifest.edge import EdgeSelector


async def main() -> None:
    manifest = PatcherManifest(manifest_url, path="./out")

    async with EdgeSelector.for_manifest(manifest) as selector:
        manifest.resolver = selector.resolver
        files = list(manifest.filter_files(pattern="wad.client"))
        await manifest.download_files_concurrently(files)


asyncio.run(main())
```

也可以在构造 `PatcherManifest` 时直接传入 `resolver=selector.resolver`。

`EdgeSelector.for_manifest(manifest)` 会自动完成两件事：
- 从 `bundle_urls`（或 `bundle_url`）提取受管域名；
- 优先选取总大小 ≥ 1MB 中最小的 bundle 作为探测样本（若全部不足 1MB 则取最大者）。

不依赖 `PatcherManifest` 时也可直接构造：

```python
selector = EdgeSelector(
    hostnames=["lol.dyn.riotcdn.net", "lol.secure.dyn.riotcdn.net"],
    probe_url="https://lol.dyn.riotcdn.net/channels/public/bundles/<BUNDLE_ID>.bundle",
)
```

## 构造参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `winners` | `3` | 优选 IP 池容量，按探测 TTFB 升序取前 N 个 |
| `refresh_interval` | `60.0` | 优选 IP 池刷新间隔（秒） |
| `probe_range_bytes` | `1024 * 1024` | 单次探测的 Range 下载字节数 |
| `dns_servers` | `("223.5.5.5", "119.29.29.29", "1.1.1.1")` | UDP 直查 DNS 服务器列表 |
| `doh_url` | `"https://223.5.5.5/dns-query"` | DoH 端点（RFC 8484） |
| `probe_timeout` | `10.0` | 单个候选 IP 的探测超时（秒） |

## 工作机制

1. **多源候选发现**：对每个受管域名合并系统 DNS、UDP 直查与带 ECS 的 DoH 结果（单源失败跳过；出口 IP 探测失败时自动降级为不带 ECS）。
2. **真实探测打分**：向各候选 IP 固定发起真实 Range 下载（SNI 与证书校验仍按原域名），按 TTFB 排序；探测失败的 IP 不入池。
3. **连接轮转分摊**：每次解析受管域名时轮转起始节点，使新建连接均匀落到优选池中的各个 IP；非受管域名或池为空时自动回退系统 DNS。
4. **周期刷新与清理**：上下文存续期间每隔 `refresh_interval` 秒重新发现并探测，整池替换（单轮失败保留旧池）；退出 `async with` 即停止后台任务并释放资源。

## 与多域名镜像配合

注入 `PatcherManifest(resolver=...)` 后，下载批次的连接解析交由该 resolver，并自动禁用 aiohttp 内建 DNS 缓存以保证节点轮转生效。可与 `bundle_urls` 叠加使用：域名层切换 CDN 供应商，IP 层切换边缘节点，互不冲突。
