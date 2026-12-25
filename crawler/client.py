"""GitHub REST API 客户端：封装限速、重试与错误处理。"""

import time
from typing import Optional

import requests

from .logger import setup_logger


class GitHubAPIError(Exception):
    """GitHub API 调用失败异常。"""


class GitHubClient:
    """带限速与重试的 GitHub REST API 客户端。"""

    BASE_URL = "https://api.github.com"
    API_VERSION = "2022-11-28"

    def __init__(self, token: str = "", timeout: int = 15, max_retries: int = 5,
                 backoff_base: float = 2.0, min_interval: float = 2.0,
                 ca_bundle: str = "",
                 logger_name: str = "github_crawler", log_file: str = "logs/crawler.log",
                 log_level: str = "INFO"):
        self.timeout = timeout
        # 指定了 ca_bundle 则使用自定义证书包，否则沿用 requests 默认（certifi / 环境变量）
        self.verify = ca_bundle if ca_bundle else True
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.min_interval = min_interval
        self._last_request_ts = 0.0
        self.logger = setup_logger(logger_name, log_file, level=log_level)

        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": self.API_VERSION,
            "User-Agent": "github-repo-crawler/1.0",
        })
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"

    # ------------------------------------------------------------------ 公共方法
    def get(self, path: str, params: Optional[dict] = None) -> dict:
        """发送 GET 请求并返回 JSON 数据。

        :param path: 接口路径，如 /search/repositories
        :param params: 查询参数
        :return: 解析后的 JSON 字典
        :raises GitHubAPIError: 重试耗尽或不可重试的错误
        """
        url = f"{self.BASE_URL}{path}"
        last_err = ""

        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout, verify=self.verify)
            except requests.exceptions.SSLError as e:
                # SSL 证书校验失败属于环境问题，重试无意义，直接给出解决提示
                raise GitHubAPIError(
                    f"SSL 证书校验失败: {e}。若处于企业代理环境，请通过 --ca-bundle "
                    f"或配置项 ca_bundle 指定系统 CA 证书包（如 /etc/ssl/certs/ca-certificates.crt）"
                )
            except requests.RequestException as e:
                last_err = f"网络异常: {e}"
                self.logger.warning("请求异常（第 %d/%d 次）: %s", attempt, self.max_retries, e)
                self._backoff(attempt)
                continue

            status = resp.status_code

            if status == 200:
                return resp.json()

            # 限速 / 次级限速
            if status in (403, 429):
                if self._handle_rate_limit(resp, attempt):
                    continue
                raise GitHubAPIError(
                    f"HTTP {status}: {self._brief(resp)}（可能是 Token 权限不足或触发了次级限速）"
                )

            # 服务端错误可重试
            if 500 <= status < 600:
                last_err = f"HTTP {status}: {self._brief(resp)}"
                self.logger.warning("服务端错误（第 %d/%d 次）: %s", attempt, self.max_retries, last_err)
                self._backoff(attempt)
                continue

            # 其它 4xx 直接失败
            raise GitHubAPIError(f"HTTP {status}: {self._brief(resp)}")

        raise GitHubAPIError(f"重试 {self.max_retries} 次后仍失败: {last_err}")

    def fetch_text(self, url: str) -> str:
        """下载任意 URL 的文本内容（用于订阅地址），带重试。"""
        last_err = ""
        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            try:
                resp = self.session.get(url, timeout=self.timeout, verify=self.verify)
            except requests.exceptions.SSLError as e:
                raise GitHubAPIError(f"SSL 证书校验失败: {e}")
            except requests.RequestException as e:
                last_err = f"网络异常: {e}"
                self.logger.warning("下载异常（第 %d/%d 次）: %s", attempt, self.max_retries, e)
                self._backoff(attempt)
                continue

            if resp.status_code == 200:
                return resp.text
            if resp.status_code in (403, 429) and self._handle_rate_limit(resp, attempt):
                continue
            if 500 <= resp.status_code < 600:
                last_err = f"HTTP {resp.status_code}"
                self._backoff(attempt)
                continue
            raise GitHubAPIError(f"下载失败 HTTP {resp.status_code}: {self._brief(resp)}")
        raise GitHubAPIError(f"重试 {self.max_retries} 次后仍失败: {last_err}")

    # ------------------------------------------------------------------ 内部方法
    def _throttle(self) -> None:
        """保证两次请求之间的最小间隔，降低触发次级限速的概率。"""
        elapsed = time.time() - self._last_request_ts
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_request_ts = time.time()

    def _backoff(self, attempt: int) -> None:
        """指数退避等待。"""
        wait = self.backoff_base ** attempt
        self.logger.info("等待 %.1f 秒后重试...", wait)
        time.sleep(wait)

    def _handle_rate_limit(self, resp: requests.Response, attempt: int) -> bool:
        """处理限速响应。返回 True 表示已等待并应重试。"""
        remaining = resp.headers.get("X-RateLimit-Remaining")
        reset = resp.headers.get("X-RateLimit-Reset")
        retry_after = resp.headers.get("Retry-After")

        if remaining == "0" and reset:
            # 主限速：等待到重置时间
            wait = max(1.0, int(reset) - time.time() + 1)
            if wait > 3600:  # 异常情况，避免长时间挂起
                self.logger.error("限速重置时间超过 1 小时（%.0f 秒），中止", wait)
                return False
            self.logger.warning("触发 API 限速，等待 %.0f 秒至配额重置（第 %d 次）", wait, attempt)
            time.sleep(wait)
            return True

        if retry_after:
            # 次级限速：按 Retry-After 等待
            wait = max(1.0, float(retry_after))
            self.logger.warning("触发次级限速，按 Retry-After 等待 %.0f 秒（第 %d 次）", wait, attempt)
            time.sleep(wait)
            return True

        # 其它 403（如权限不足），退避一次后重试
        if attempt < self.max_retries:
            self.logger.warning("HTTP 403（第 %d/%d 次），退避后重试", attempt, self.max_retries)
            self._backoff(attempt)
            return True
        return False

    @staticmethod
    def _brief(resp: requests.Response) -> str:
        """提取响应中的简短错误信息。"""
        try:
            data = resp.json()
            if isinstance(data, dict):
                return str(data.get("message", resp.text[:200]))
        except ValueError:
            pass
        return resp.text[:200]
