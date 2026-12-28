# GitHub 仓库与代理节点爬虫

- `main.py`：通过 GitHub REST API 搜索/抓取仓库元数据（JSON/CSV）。
- `fetch_nodes.py`：从 GitHub 公开节点仓库与订阅地址拉取代理节点，解析去重并维护节点池。
- `speedtest.py`：使用 sing-box 内核全量测速，校验后原子发布 **Top 50 可用节点**。

## 目录结构

```
github_crawler/
├── main.py               # 仓库爬虫 CLI
├── fetch_nodes.py        # 节点拉取 CLI
├── speedtest.py          # 全量测速与 Top50 发布 CLI
├── config.yaml           # 配置覆盖项（默认值在 crawler/config.py）
├── requirements.txt
├── crawler/
│   ├── config.py         # 配置加载与校验（未知配置项报错）
│   ├── client.py         # API/公开下载通道分离、线程安全限速、raw/Blob 下载
│   ├── crawler.py        # 仓库搜索与翻页
│   ├── nodes.py          # 链接解析、Clash YAML、去重键与节点 ID
│   ├── node_fetcher.py   # 仓库/订阅拉取、文件筛选、节点池合并
│   ├── outbound.py       # 节点链接 -> sing-box 出站配置
│   ├── speedtest.py      # 批量共享内核测速、校验与原子发布
│   └── logger.py         # 控制台 + 滚动文件日志
├── nodes/                # 节点池与 Top50 发布结果
├── data/                 # 仓库爬虫输出
└── logs/
```

## 安装

```bash
pip install -r requirements.txt
```

## 拉取代理节点

```bash
export GITHUB_TOKEN=ghp_xxxxxxxx   # 建议设置

python fetch_nodes.py
# 指定仓库 / 订阅地址
python fetch_nodes.py --repo freefq/free --repo aiboboxx/v2rayfree
python fetch_nodes.py --dynamic --dynamic-max-repos 10 --dynamic-query "free clash nodes"
python fetch_nodes.py --no-dynamic
```

特征：
- 支持协议：ss（含 plugin）、ssr、vmess、vless、trojan、hysteria、hysteria2/hy2、tuic；支持明文链接、base64 订阅、Clash YAML `proxies`。
- 文件筛选：相关性优先 + 大文件优先（完整订阅），排除 health/status/example/unreachable 等；单文件上限 5MiB，单仓库总预算 12MiB。
- 文件优先走 `raw.githubusercontent.com`，连续失败 3 次后熔断并回退 Git Blob API。
- 逐仓库异常隔离、并发拉取；GitHub API 与公开下载通道分离，订阅请求不携带 Token。
- 节点池与旧 `nodes.json` 合并：保留 `first_seen`/`last_seen`，超过 `node_retention_days` 淘汰，受 `node_pool_max` 上限约束。
- 去重键包含传输方式、路径、Host、SNI、TLS/REALITY、plugin 等参数。

输出：`nodes/nodes.json`、`nodes/nodes.txt`、`nodes/nodes_sub.txt`。

## 全量测速与 Top50 发布

```bash
python speedtest.py
# 调试
python speedtest.py --test-url http://... --skip-url-check --kernel /path/to/mock --no-kernel-download --limit 10 --top 3 --min-usable 3 --no-confirm
```

特征：
- **全量测速**：所有协议受支持的节点都测（不抽样）；excluded（SSR、未知 transport/plugin 等）单独计数。
- **批量共享内核**：每批 32 个节点共用一个 sing-box 进程（独立端口 + 显式路由规则，默认出口阻断），批次启动失败时二分拆批定位非法出站；连续单节点失败判定内核基础设施错误并中止。
- **可用标准**：HTTP 200 且收到至少 `speedtest_probe_bytes`（32KiB）正文；后续下载超时不反转为不可用，仅标记 `speed_complete=false`。
- **指标**：`ttfb_ms`、`download_ms`、`speed_kbps`（正文字节 / 正文传输时间）、`error_code`、`tls_insecure` 等。
- **复测**：第一轮全量后对前 100 个候选以 8 并发复测，Top50 从复测可用者按速度降序选取；不足 50 视为失败。
- **校验与原子发布**：先写暂存目录，校验 Top50 恰好 50 个唯一可用节点后逐文件原子替换，meta 最后写入；任何失败保留旧文件且不提交。
- **内核**：固定版本（`speedtest_kernel_version`），按版本 URL 下载并校验可执行，临时文件自动清理；Actions 中缓存 `bin/sing-box`。

输出文件：

| 文件 | 说明 |
| --- | --- |
| `nodes/nodes_top50.json/.txt/_sub.txt` | 固定 Top50 发布集合（速度降序、可直接导入） |
| `nodes/nodes_usable.*` | 兼容旧订阅地址，内容与 Top50 相同 |
| `nodes/nodes_meta.json` | run_id、生成时间、完整状态、内核版本、计数与平均速度 |
| `nodes/nodes_speed.json` | 全部节点明细，作为 artifact 上传，不每日提交进 Git |

## 订阅地址

仓库为 public，以下地址可直接填入 v2rayN / xray 等客户端（内容为整体 Base64，Top50 按速度降序）：

| 类型 | URL | 说明 |
| --- | --- | --- |
| Raw 主订阅 | `https://raw.githubusercontent.com/Evan-Devcode/github_crawler/main/nodes/nodes_top50_sub.txt` | 立即可用，约 5 分钟缓存 |
| Pages 主订阅 | `https://evan-devcode.github.io/github_crawler/nodes_top50_sub.txt` | 约 10 分钟缓存 |
| Pages 短链接 | `https://evan-devcode.github.io/github_crawler/sub.txt` | 与主订阅同内容 |
| 兼容别名（Raw） | `https://raw.githubusercontent.com/Evan-Devcode/github_crawler/main/nodes/nodes_usable_sub.txt` | 兼容旧地址 |
| 兼容别名（Pages） | `https://evan-devcode.github.io/github_crawler/nodes_usable_sub.txt` | 同内容 |
| 明文/查看 | `.../nodes_top50.txt`、`.../nodes_top50.json`、`.../nodes_meta.json` | 人工查看与调试 |
| 备用 CDN（jsDelivr） | `https://cdn.jsdelivr.net/gh/Evan-Devcode/github_crawler@main/nodes/nodes_top50_sub.txt` | 缓存可能长达 12h，仅备用 |

订阅页（GitHub Pages）：`https://evan-devcode.github.io/github_crawler/`

说明：
- 每日 UTC 20:00（北京时间 04:00）自动更新；也可在 Actions 页手动触发。
- Raw 约 5 分钟生效、Pages 约 10 分钟生效；刚更新后若客户端读到旧内容，等待缓存过期或临时在 URL 后加 `?v=<generated_at 时间戳>` 刷新（部分客户端会校验 URL）。
- 仓库必须保持 public，否则 raw/Pages 订阅无法匿名访问。

## GitHub Actions 每日自动运行

工作流：`.github/workflows/fetch_nodes.yml`，拆分为 `generate` 与 `publish` 两个作业。

- 定时：每天 UTC 20:00（北京时间次日 04:00）自动运行
- 手动：`workflow_dispatch` 可填仓库列表、订阅地址，以及 `publish=false`（只测速不提交，用于验证）
- 流程：
  1. `generate`：拉取节点 → 缓存/下载 sing-box → 全量测速（限时 15 分钟）→ 校验 Top50 → 上传诊断 artifact（含全量结果）与待发布文件
  2. `publish`：仅在 `generate` 成功且 `publish != false` 时运行；检出最新 main，比较 `generated_at` 防止旧覆盖新，只提交 Top50/usable/meta 文件，推送冲突自动重试
  3. `pages`：仅当 publish 判定需要发布且提交成功/已一致时运行；`scripts/build_site.py` 把 Top50 订阅文件组装为静态站点并部署到 GitHub Pages（需仓库已开启 Pages，Source 为 GitHub Actions）
- 失败或不足 50 个可用节点时工作流失败，远端旧发布文件保持不变
- 建议在首次启用前先用 `workflow_dispatch` + `publish=false` 跑一次全量确认耗时与结果

注意：GitHub 会在仓库 60 天无活动时暂停定时工作流，手动触发一次或推送代码即可恢复。
