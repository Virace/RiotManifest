# 边缘 IP 优选

`riotmanifest.edge` 为批量下载和增量更新提供可选的 aiohttp 解析器。遇到质量不稳定的 CDN 节点或短时 DNS 异常时，按实测首字节延迟选取一小组节点，新连接依次轮转。探测本身需要流量和时间，尤其是只取几个小文件时，建议先比较默认路径和优选路径的总耗时。

```bash
uv sync --locked --extra edge
```

从 RiotManifest 3.1.0 起，`edge` 要求 dnspython 2.9.2 或更高版本。基础安装不引入它，只有进入 `async with EdgeSelector(...)` 时才加载。缺少依赖会抛出 `RuntimeError` 并提示安装方法。

## 批量下载

```python
import asyncio

from riotmanifest import Manifest
from riotmanifest.edge import EdgeSelector


async def download(manifest_path: str) -> None:
    with Manifest(manifest_path) as manifest:
        async with EdgeSelector.for_manifest(manifest) as selector:
            manifest.resolver = selector.resolver
            files = manifest.filter_files(flag="zh_CN", pattern=r"\.wad\.client$")
            await manifest.download(files, ".temp/edge-example")


asyncio.run(download("game.manifest"))
```

`EdgeSelector.for_manifest` 从 `manifest.bundle_urls` 提取受管域名，从清单中挑选压缩区大小至少 1 MiB 的最小 Bundle。所有 Bundle 都更小时选择其中最大的，并把探测区间限制在包内。也可以自行传入 `hostnames` 和 `probe_url` 构造选择器，在创建 `Manifest` 时使用 `resolver=selector.resolver`。

解析器在选择器的上下文内有效。批次运行时请保持配置不变。镜像地址控制请求域名和重试切换，解析器控制新连接使用的 IP。注入解析器时禁用 aiohttp 自带 DNS 缓存。多清单共享并发上限，同一解析器复用连接，不同解析器分别建立会话。清单本身的加载、版本发现和 `read_at` 使用独立路径。

## 探测配置

| 参数 | 默认值 | 含义 |
| --- | --- | --- |
| `winners` | `3` | 按首字节延迟从低到高保留的节点数 |
| `refresh_interval` | `60.0` | 刷新间隔，单位为秒 |
| `probe_range_bytes` | `1024 * 1024` | 单个候选 IP 的探测字节数 |
| `dns_servers` | `("223.5.5.5", "119.29.29.29", "1.1.1.1")` | 直接发出 UDP DNS 查询的服务器 |
| `doh_url` | `"https://223.5.5.5/dns-query"` | DoH 服务端点 |
| `probe_timeout` | `10.0` | 单个 IP 的探测超时，单位为秒 |

1. 合并系统 DNS、UDP 直查和 DoH 返回的 IPv4。选择器还通过 `1.1.1.1` 查询出口公网地址，向 DoH 服务提交 /24 网段提示。出口地址不可用时省略该提示。
2. 对候选 IP 发出单段 Range 请求，用原域名完成 TLS 验证。只采纳 206 且响应范围、长度均符合请求的结果。服务器忽略 Range 时拒绝接收整包正文。
3. 连接受管域名时轮转已选节点。非受管域名、无可用节点或其他地址族交给默认解析器。
4. 定期刷新整个节点池。刷新异常时保留原池，刷新成功但没有可用候选时回退到系统 DNS。退出上下文时等待正在执行的探测收尾，再关闭解析器。

通过标准库 `logging.getLogger("riotmanifest.edge")` 订阅事件。INFO 记录节点池和探测时间，WARNING 标识发现失败和回退，DEBUG 可定位探测失败的 IP 及异常类别。同轮事件共享 `operation_id`。排错资料对外提供前请检查域名和 IP 是否需要进一步脱敏。
