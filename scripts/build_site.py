#!/usr/bin/env python3
"""组装 GitHub Pages 静态订阅站点。

用法：
    python scripts/build_site.py <输入目录> <输出目录>

从输入目录（artifact 解压目录，可能带嵌套层级）查找发布文件，复制为站点文件并
生成 index.html。数据全部在构建时静态写入，不依赖浏览器 fetch。
"""

import html
import json
import os
import shutil
import sys
from datetime import datetime, timezone

PAGES_BASE = "https://evan-devcode.github.io/github_crawler"
RAW_BASE = "https://raw.githubusercontent.com/Evan-Devcode/github_crawler/main/nodes"

REQUIRED_FILES = [
    "nodes_top50_sub.txt",
    "nodes_usable_sub.txt",
    "nodes_top50.txt",
    "nodes_top50.json",
    "nodes_shadowrocket.json",
    "nodes_shadowrocket.txt",
    "nodes_shadowrocket_sub.txt",
    "nodes_meta.json",
]


def find_source_dir(input_dir: str) -> str:
    """在输入目录（可能嵌套）中定位 nodes_meta.json 所在目录。"""
    for root, _dirs, files in os.walk(input_dir):
        if "nodes_meta.json" in files:
            return root
    raise FileNotFoundError(f"在 {input_dir} 中未找到 nodes_meta.json")


def format_speed(kbps: float) -> str:
    """将 KB/s 转为易读形式。"""
    try:
        kbps = float(kbps)
    except (TypeError, ValueError):
        return "-"
    if kbps >= 1024:
        return f"{kbps / 1024:.1f} MB/s"
    return f"{kbps:.1f} KB/s"


def render_index(meta: dict) -> str:
    """根据 meta 生成静态订阅页 HTML。"""
    generated_at = html.escape(str(meta.get("generated_at", "-")))
    run_id = html.escape(str(meta.get("run_id", "-")))
    published = html.escape(str(meta.get("published_count", "-")))
    pool_count = html.escape(str(meta.get("pool_count", "-")))
    usable_count = html.escape(str(meta.get("usable_count", "-")))
    avg_speed = html.escape(format_speed(meta.get("top_avg_speed_kbps", 0)))
    elapsed = html.escape(str(meta.get("elapsed_seconds", "-")))
    unique_servers = html.escape(str(meta.get("top_unique_servers", "-")))
    unique_creds = html.escape(str(meta.get("top_unique_credentials", "-")))

    by_proto = meta.get("top_by_protocol") or {}
    proto_rows = "\n".join(
        f'<tr><td>{html.escape(str(k))}</td><td>{html.escape(str(v))}</td></tr>'
        for k, v in sorted(by_proto.items(), key=lambda x: -int(x[1]))
    ) or '<tr><td colspan="2">-</td></tr>'

    pages_sub = f"{PAGES_BASE}/nodes_top50_sub.txt"
    pages_short = f"{PAGES_BASE}/sub.txt"
    pages_usable = f"{PAGES_BASE}/nodes_usable_sub.txt"
    raw_sub = f"{RAW_BASE}/nodes_top50_sub.txt"
    raw_usable = f"{RAW_BASE}/nodes_usable_sub.txt"
    pages_sr = f"{PAGES_BASE}/nodes_shadowrocket_sub.txt"
    raw_sr = f"{RAW_BASE}/nodes_shadowrocket_sub.txt"
    jsdelivr = ("https://cdn.jsdelivr.net/gh/Evan-Devcode/github_crawler@main/"
                "nodes/nodes_top50_sub.txt")

    def copy_row(label: str, url: str, note: str) -> str:
        safe_url = html.escape(url, quote=True)
        return (
            f'<tr><td>{html.escape(label)}</td>'
            f'<td><code class="url">{html.escape(url)}</code>'
            f'<button class="copy" data-url="{safe_url}">复制</button></td>'
            f'<td>{html.escape(note)}</td></tr>'
        )

    rows = "\n".join([
        copy_row("Pages 主订阅（推荐）", pages_sub, "约 10 分钟缓存，客户端可直接填入"),
        copy_row("Pages 短链接", pages_short, "内容与主订阅相同"),
        copy_row("Shadowrocket 专用（Pages）", pages_sr, "规范化字段，修正 net=raw 等问题"),
        copy_row("Shadowrocket 专用（Raw）", raw_sr, "同内容，约 5 分钟缓存"),
        copy_row("Raw 主订阅", raw_sub, "约 5 分钟缓存，立即可用"),
        copy_row("兼容别名（Pages）", pages_usable, "兼容旧订阅地址"),
        copy_row("兼容别名（Raw）", raw_usable, "兼容旧订阅地址"),
        copy_row("备用 CDN（jsDelivr）", jsdelivr, "缓存可能长达 12 小时，仅备用"),
    ])

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Top50 可用节点订阅</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font-family: -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
         max-width: 960px; margin: 0 auto; padding: 24px; line-height: 1.6; }}
  h1 {{ font-size: 1.6rem; margin-bottom: .25rem; }}
  .sub {{ color: #888; margin-top: 0; }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
           gap: 12px; margin: 20px 0; }}
  .card {{ border: 1px solid #8884; border-radius: 10px; padding: 12px 14px; }}
  .card .k {{ font-size: .8rem; color: #888; }}
  .card .v {{ font-size: 1.15rem; font-weight: 600; margin-top: 2px; }}
  table {{ border-collapse: collapse; width: 100%; margin: 12px 0 20px; }}
  th, td {{ border: 1px solid #8884; padding: 8px 10px; text-align: left; vertical-align: middle; }}
  code.url {{ word-break: break-all; font-size: .9em; }}
  button.copy {{ margin-left: 8px; padding: 3px 10px; cursor: pointer; }}
  .note {{ font-size: .9rem; color: #888; }}
  @media (prefers-color-scheme: dark) {{ body {{ background: #111; color: #eee; }} }}
</style>
</head>
<body>
<h1>Top50 可用节点订阅</h1>
<p class="sub">每日自动测速并发布，格式为整体 Base64（v2rayN / xray 等通用）。</p>

<div class="cards">
  <div class="card"><div class="k">生成时间（UTC）</div><div class="v">{generated_at}</div></div>
  <div class="card"><div class="k">发布节点数</div><div class="v">{published}</div></div>
  <div class="card"><div class="k">Top50 平均速度</div><div class="v">{avg_speed}</div></div>
  <div class="card"><div class="k">节点池 / 可用</div><div class="v">{pool_count} / {usable_count}</div></div>
  <div class="card"><div class="k">唯一服务器 / 凭据</div><div class="v">{unique_servers} / {unique_creds}</div></div>
</div>

<h2>订阅地址</h2>
<table>
  <tr><th>类型</th><th>URL</th><th>说明</th></tr>
  {rows}
</table>

<h2>Top50 协议分布</h2>
<table>
  <tr><th>协议</th><th>数量</th></tr>
  {proto_rows}
</table>

<h2>更新与缓存说明</h2>
<ul class="note">
  <li>工作流每日 UTC 20:00（北京时间 04:00）自动更新；也可在 Actions 页手动触发。</li>
  <li>Raw 链接约 5 分钟生效，Pages 约 10 分钟生效；刚更新后客户端若读到旧内容，可稍等或临时在 URL 后加 <code>?v=时间戳</code> 刷新（部分客户端会校验 URL）。</li>
  <li>查看原始明文/统计：<a href="nodes_top50.txt">nodes_top50.txt</a> ·
      <a href="nodes_top50.json">nodes_top50.json</a> ·
      <a href="nodes_shadowrocket.txt">nodes_shadowrocket.txt</a> ·
      <a href="nodes_meta.json">nodes_meta.json</a></li>
  <li>本次运行：run_id={run_id}，全量测速耗时 {elapsed}s，节点池 {pool_count} 个。</li>
  <li>订阅内容为公开收集的可用节点，请自行评估使用风险并遵守当地法律法规与网络使用政策。</li>
</ul>

<script>
document.querySelectorAll('button.copy').forEach(function (btn) {{
  btn.addEventListener('click', function () {{
    var text = btn.getAttribute('data-url');
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      navigator.clipboard.writeText(text).then(function () {{
        var old = btn.textContent; btn.textContent = '已复制';
        setTimeout(function () {{ btn.textContent = old; }}, 1200);
      }});
    }} else {{
      var ta = document.createElement('textarea');
      ta.value = text; document.body.appendChild(ta); ta.select();
      try {{ document.execCommand('copy'); }} catch (e) {{}}
      document.body.removeChild(ta);
    }}
  }});
}});
</script>
</body>
</html>
"""


def build(input_dir: str, output_dir: str) -> None:
    src = find_source_dir(input_dir)
    missing = [name for name in REQUIRED_FILES if not os.path.isfile(os.path.join(src, name))]
    if missing:
        raise FileNotFoundError(f"缺少发布文件: {', '.join(missing)}（目录 {src}）")

    os.makedirs(output_dir, exist_ok=True)
    for name in REQUIRED_FILES:
        shutil.copyfile(os.path.join(src, name), os.path.join(output_dir, name))
    # 短别名与主订阅内容完全一致
    shutil.copyfile(
        os.path.join(src, "nodes_top50_sub.txt"), os.path.join(output_dir, "sub.txt")
    )
    open(os.path.join(output_dir, ".nojekyll"), "w", encoding="utf-8").close()

    with open(os.path.join(src, "nodes_meta.json"), "r", encoding="utf-8") as f:
        meta = json.load(f)
    with open(os.path.join(output_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(render_index(meta))

    print(f"站点已生成: {output_dir}")
    print(f"  来源目录: {src}")
    print(f"  生成时间: {meta.get('generated_at', '-')}，发布 {meta.get('published_count', '-')} 个节点")


def main() -> int:
    if len(sys.argv) != 3:
        print("用法: python scripts/build_site.py <输入目录> <输出目录>", file=sys.stderr)
        return 2
    try:
        build(sys.argv[1], sys.argv[2])
    except Exception as e:
        print(f"构建站点失败: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
