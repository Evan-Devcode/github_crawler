# GitHub 仓库爬虫

通过 GitHub REST API（`/search/repositories`）按条件抓取仓库数据，支持自动翻页、限速与重试、JSON/CSV 落盘。

## 目录结构

```
github_crawler/
├── main.py               # 命令行入口
├── config.yaml           # 示例配置文件（命令行参数可覆盖）
├── requirements.txt
├── crawler/
│   ├── config.py         # 配置加载（默认值 < YAML < 环境变量 < 命令行）
│   ├── client.py         # HTTP 客户端：限速、指数退避重试、rate limit 处理
│   ├── crawler.py        # 查询语法拼接与翻页抓取
│   ├── storage.py        # 字段提取、JSON/CSV 保存、增量合并去重
│   └── logger.py         # 控制台 + 滚动文件日志
├── data/                 # 输出目录
└── logs/                 # 日志目录
```

## 安装

```bash
pip install -r requirements.txt
```

## 使用

推荐先设置 Token（未认证时 Search API 仅约 10 次/分钟）：

```bash
export GITHUB_TOKEN=ghp_xxxxxxxx
```

运行：

```bash
# 使用 config.yaml 中的配置
python main.py

# 按关键词 + 语言 + star 数过滤
python main.py --query spark --language scala --min-stars 100 --max-repos 50

# 按 topic 过滤（可重复指定）
python main.py --query "big data" --topic bigdata --topic spark --sort stars

# 企业代理环境 SSL 校验失败时，指定系统 CA 证书包
python main.py --query spark --ca-bundle /etc/ssl/certs/ca-certificates.crt

# 自定义输出
python main.py --query hadoop --output-dir out --output-name hadoop_repos
```

## 参数说明

| 参数 | 说明 |
| --- | --- |
| `--query` | 搜索关键词 |
| `--language` | 按编程语言过滤 |
| `--min-stars` | 最低 star 数 |
| `--topic` | 按 topic 过滤，可重复指定 |
| `--sort` | 排序字段：`stars` / `forks` / `updated` |
| `--order` | 排序方向：`asc` / `desc` |
| `--max-repos` | 最多抓取条数（Search API 单次查询上限 1000） |
| `--per-page` | 每页条数（1-100，默认 100） |
| `--output-dir` / `--output-name` | 输出目录与文件名（生成 `.json` 和 `.csv`） |
| `--token` | GitHub Token（建议用环境变量 `GITHUB_TOKEN`） |
| `--ca-bundle` | 自定义 CA 证书包路径（企业代理环境 SSL 校验失败时使用） |
| `--no-incremental` | 关闭增量合并，覆盖已有结果 |
| `--config` | 配置文件路径，默认 `config.yaml` |

## 输出字段

`id`、`full_name`、`name`、`owner`、`html_url`、`homepage`、`description`、`language`、`stargazers_count`、`forks_count`、`watchers_count`、`open_issues_count`、`size_kb`、`default_branch`、`topics`、`license`、`archived`、`fork`、`created_at`、`updated_at`、`pushed_at`

## 拉取代理节点（ss / ssr / xray 等）

`fetch_nodes.py` 可从 GitHub 公开节点仓库或订阅地址拉取节点，支持：
`ss`、`ssr`、`vmess`、`vless`、`trojan`、`hysteria`、`hysteria2/hy2`、`tuic`。

```bash
# 使用 config.yaml 中的 node_sources 配置
python fetch_nodes.py --ca-bundle /etc/ssl/certs/ca-certificates.crt

# 指定仓库（可重复），每个仓库最多取 8 个文件
python fetch_nodes.py --repo freefq/free --repo aiboboxx/v2rayfree \
  --max-files-per-repo 8 --ca-bundle /etc/ssl/certs/ca-certificates.crt

# 直接拉取订阅地址（明文链接或 base64 订阅均可）
python fetch_nodes.py --sub-url https://example.com/sub
```

输出目录默认 `nodes/`：

| 文件 | 说明 |
| --- | --- |
| `nodes.json` | 节点明细：`protocol`、`name`、`server`、`port`、`raw` 等 |
| `nodes.txt` | 纯链接列表，每行一个 |
| `nodes_sub.txt` | 整体 Base64 的订阅内容，可直接导入 v2rayN / xray 等客户端 |

配置项（`config.yaml`）：

```yaml
node_sources:            # 固定 GitHub 公开节点仓库（owner/repo），可与动态发现共存
  - freefq/free
node_sub_urls: []        # 订阅地址
node_max_files_per_repo: 8
node_output_dir: "nodes"
node_output_name: "nodes"

# 动态发现：按关键词搜索近期活跃的公开仓库
node_dynamic_enabled: true
node_dynamic_queries: []      # 留空使用内置默认搜索词
node_dynamic_min_stars: 50
node_dynamic_days: 30
node_dynamic_max_repos: 8
```

### 动态发现仓库

默认开启动态发现（`node_dynamic_enabled: true`）：通过 GitHub Search API 用关键词搜索近期活跃的公开节点仓库，与 `node_sources` 固定列表合并去重后抓取。

- 内置默认搜索词：`free v2ray nodes`、`free ssr nodes`、`free shadowsocks nodes`、`free vless nodes`、`free proxy nodes`、`topic:free-nodes`
- 过滤条件：`archived:false fork:false stars:>=50 pushed:>最近30天`
- 排序：命中关键词次数优先，其次 star 数

命令行控制：

```bash
# 强制动态发现（即使同时指定了 --repo 也会额外动态发现）
python fetch_nodes.py --dynamic --dynamic-max-repos 10 --dynamic-min-stars 50

# 禁用动态发现，仅使用固定来源
python fetch_nodes.py --no-dynamic

# 自定义动态搜索词（可重复指定，覆盖默认词）
python fetch_nodes.py --dynamic-query "free clash nodes" --dynamic-query "v2ray subscription"
```

说明：显式传入 `--repo` 且未加 `--dynamic` 时，默认只抓取指定仓库，不触发动态发现；`node_dynamic_queries` 配置为非空列表时也会覆盖内置默认搜索词。

说明：
- 通过 GitHub Contents API 读取文件（raw.githubusercontent.com 被代理拦截时也可用），未认证 API 限 60 次/小时，建议设置 `GITHUB_TOKEN`。
- 自动识别明文链接与整体 base64 订阅，按 `协议+服务器+端口+凭据` 去重。
- 仅解析链接文本，不解析 Clash YAML 配置格式；也不探测节点连通性。
- 请遵守当地法律法规及所在网络的使用政策。

## 节点可用性与测速（speedtest.py）

基于 **sing-box 内核**做真实可用性 + 下载测速：

- 为每个节点生成独立 sing-box 配置（本地随机端口 mixed 代理），启动临时进程
- 通过代理请求测速 URL（默认 `https://speed.cloudflare.com/__down?bytes=1048576`），统计下载是否成功与速率
- 测完立即终止进程；支持并发（默认 8），节点数超过 `top_n` 时按天随机轮测
- 支持协议：`ss`、`vmess`、`vless`（含 reality）、`trojan`、`hysteria`、`hysteria2`、`tuic`；`ssr` 无 sing-box 原生支持，结果标记为 `unsupported protocol`
- 内核不存在时自动从 GitHub Releases 下载到 `bin/sing-box`（约 30MB）

```bash
# 默认读取 nodes/nodes.json，测 100 个节点，并发 8
python speedtest.py

# 指定数量、超时、测速地址
python speedtest.py --top 20 --concurrency 4 --timeout 6 \
  --test-url "https://speed.cloudflare.com/__down?bytes=1048576"

# 本地企业代理环境
python speedtest.py --top 20 --ca-bundle /etc/ssl/certs/ca-certificates.crt
```

输出（前缀为 `output_name`，默认 `nodes`）：

| 文件 | 说明 |
| --- | --- |
| `nodes_speed.json` | 全部被测节点结果：`usable`、`speed_kbps`、`downloaded_bytes`、`elapsed_ms`、`error`、`test_url`、`tested_at` |
| `nodes_usable.json` | 可用节点，按速度降序 |
| `nodes_usable.txt` | 可用节点链接（每行一个） |
| `nodes_usable_sub.txt` | 可用节点 Base64 订阅（精简订阅，可直接导入客户端） |

配置项（`config.yaml`）：

```yaml
speedtest_top_n: 100
speedtest_concurrency: 8
speedtest_timeout: 8
speedtest_max_bytes: 1048576
speedtest_test_url: "https://speed.cloudflare.com/__down?bytes=1048576"
speedtest_kernel_path: "bin/sing-box"
speedtest_random_sample: true
```

说明：700+ 节点全量测速耗时较长，建议每天测 Top N（如 100）或分批轮测；GitHub Actions 中已默认对 100 个节点测速（约 2~5 分钟）。

## GitHub Actions 每日自动运行

工作流文件：`.github/workflows/fetch_nodes.yml`

- 定时：每天 UTC 20:00（北京时间次日 04:00）自动运行
- 手动：仓库 Actions 页面 → `Daily Fetch Proxy Nodes` → Run workflow，可临时输入仓库列表/订阅地址/测速节点数
- 流程：拉取解析节点 → 可用性测速（默认 100 个节点）→ 提交结果
- 结果：提交 `nodes/` 下的 `nodes.json`/`nodes.txt`/`nodes_sub.txt` 以及 `nodes_speed.json`/`nodes_usable.json`/`nodes_usable.txt`/`nodes_usable_sub.txt`，并上传 artifact（保留 90 天）

启用步骤：
1. 将本项目作为仓库根目录推送到 GitHub（确保 `main.py`、`fetch_nodes.py`、`requirements.txt` 在仓库根目录）。
2. 仓库 Settings → Actions → General → Workflow permissions 选择 `Read and write permissions`（工作流已声明 `contents: write`，仍需仓库开关允许）。
3. 默认使用内置 `GITHUB_TOKEN`（Actions 限速 1000 次/小时）；如需更高配额，在 Settings → Secrets 添加 `GH_TOKEN`，并把工作流中的 `secrets.GITHUB_TOKEN` 改为 `secrets.GH_TOKEN`。
4. 修改 `config.yaml` 中的 `node_sources` 调整要拉取的仓库。

注意：GitHub 会在仓库 60 天无活动时自动暂停定时工作流，手动触发一次或推送代码即可恢复。

## 注意事项

- Search API 单次查询最多返回 1000 条结果；需要更多时请拆分查询条件（例如按语言、star 区间）。
- 默认开启增量合并：按 `full_name` 去重，新数据覆盖旧数据。如需完全覆盖请加 `--no-incremental`。
- 遇到限速会自动等待配额重置（主限速按 `X-RateLimit-Reset`，次级限速按 `Retry-After`）。
