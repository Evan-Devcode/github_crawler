"""GitHub REST API 客户端：封装限速、重试与错误处理。

通道分离：
- GitHub REST API：带 Token 的线程局部 session，线程安全预约式限速；
- 公开下载（raw.githubusercontent.com、订阅 URL）：无 Authorization 的 session。
"""

import base64
import threading
import time
import urllib.parse
from typing import Optional

import requests

from .logger import setup_logger


class GitHubAPIError(Exception):
    """GitHub API / 下载调用失败异常。"""


class GitHubClient:
    """带限速与重试的 GitHub REST API 客户端。"""

    BASE_URL = "https://api.github.com"
    RAW_BASE = "https://raw.githubusercontent.com"
    API_VERSION = "2022-11-28"

    def __init__(self, token: str = "", timeout: int = 15, max_retries: int = 5,
                 backoff_base: float = 2.0, min_interval: float = 2.0,
                 request_interval: float = 0.2,
                 ca_bundle: str = "",
                 logger_name: str = "github_crawler", log_file: str = "logs/crawler.log",
                 log_level: str = "INFO"):
        self.timeout = timeout
        self.verify = ca_bundle if ca_bundle else True
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.min_interval = min_interval            # Search API 间隔
        self.request_interval = request_interval    # 普通 REST API 间隔
        self.logger = setup_logger(logger_name, log_file, level=log_level)

        self._token = token
        self._thread_local = threading.local()
        self._throttle_lock = threading.Lock()
        self._next_send = {}
        self.session = self._get_api_session()  # 兼容旧代码引用

    # ------------------------------------------------------------------ 会话
    def _new_api_session(self) -> requests.Session:
        sess = requests.Session()
        sess.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": self.API_VERSION,
            "User-Agent": "github-repo-crawler/1.0",
        })
        if self._token:
            sess.headers["Authorization"] = f"Bearer {self._token}"
        return sess

    def _new_public_session(self) -> requests.Session:
        sess = requests.Session()
        # 不携带任何 GitHub 凭据，避免泄露给第三方订阅地址
        sess.headers.update({"User-Agent": "github-repo-crawler/1.0"})
        return sess

    def _get_api_session(self) -> requests.Session:
        sess = getattr(self._thread_local, "api_session", None)
        if sess is None:
            sess = self._new_api_session()
            self._thread_local.api_session = sess
        return sess

    def _get_public_session(self) -> requests.Session:
        sess = getattr(self._thread_local, "public_session", None)
        if sess is None:
            sess = self._new_public_session()
            self._thread_local.public_session = sess
        return sess

    # ------------------------------------------------------------------ 公共方法
    def get(self, path: str, params: Optional[dict] = None) -> dict:
        """发送 GitHub REST GET 请求并返回 JSON 数据。"""
        url = f"{self.BASE_URL}{path}"
        is_search = path.startswith("/search/")
        bucket = "search" if is_search else "api"
        interval = self.min_interval if is_search else self.request_interval
        last_err = ""

        for attempt in range(1, self.max_retries + 1):
            self._throttle(bucket, interval)
            try:
                resp = self._get_api_session().get(
                    url, params=params, timeout=self.timeout, verify=self.verify
                )
            except requests.exceptions.SSLError as e:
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

            if status in (403, 429):
                if self._handle_rate_limit(resp, attempt, bucket, interval):
                    continue
                raise GitHubAPIError(
                    f"HTTP {status}: {self._brief(resp)}（可能是 Token 权限不足或触发了次级限速）"
                )
            if 500 <= status < 600:
                last_err = f"HTTP {status}: {self._brief(resp)}"
                self.logger.warning("服务端错误（第 %d/%d 次）: %s", attempt, self.max_retries, last_err)
                self._backoff(attempt)
                continue
            raise GitHubAPIError(f"HTTP {status}: {self._brief(resp)}")

        raise GitHubAPIError(f"重试 {self.max_retries} 次后仍失败: {last_err}")

    def fetch_text(self, url: str, max_bytes: Optional[int] = None) -> str:
        """下载任意公开 URL 的文本内容（订阅地址），不带 GitHub Token。"""
        last_err = ""
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self._get_public_session().get(
                    url, timeout=(self.timeout, self.timeout),
                    verify=self.verify, stream=True, allow_redirects=True,
                )
                try:
                    if resp.status_code == 200:
                        return self._read_text(resp, max_bytes)
                    if resp.status_code in (403, 429):
                        retry_after = resp.headers.get("Retry-After")
                        if retry_after and attempt < self.max_retries:
                            wait = max(1.0, float(retry_after))
                            self.logger.warning("订阅请求限速，等待 %.0f 秒", wait)
                            time.sleep(wait)
                            continue
                    if 500 <= resp.status_code < 600:
                        last_err = f"HTTP {resp.status_code}"
                        self._backoff(attempt)
                        continue
                    raise GitHubAPIError(
                        f"下载失败 HTTP {resp.status_code}: {self._brief(resp)}"
                    )
                finally:
                    resp.close()
            except requests.exceptions.SSLError as e:
                raise GitHubAPIError(f"SSL 证书校验失败: {e}")
            except requests.RequestException as e:
                last_err = f"网络异常: {e}"
                self.logger.warning("下载异常（第 %d/%d 次）: %s", attempt, self.max_retries, e)
                self._backoff(attempt)
                continue
        raise GitHubAPIError(f"重试 {self.max_retries} 次后仍失败: {last_err}")

    def fetch_raw(self, repo: str, branch: str, path: str,
                  max_bytes: Optional[int] = None) -> Optional[str]:
        """从 raw.githubusercontent.com 下载文件文本。

        返回 None 表示文件不存在（404/410）；网络/服务端错误抛 GitHubAPIError，
        供调用方触发熔断并回退 Git Blob API。
        """
        quoted = urllib.parse.quote(path, safe="/")
        url = f"{self.RAW_BASE}/{repo}/{branch}/{quoted}"
        try:
            resp = self._get_public_session().get(
                url, timeout=(self.timeout, self.timeout),
                verify=self.verify, stream=True,
            )
            try:
                if resp.status_code == 200:
                    return self._read_text(resp, max_bytes)
                if resp.status_code in (404, 410):
                    return None
                if 500 <= resp.status_code < 600:
                    raise GitHubAPIError(f"raw HTTP {resp.status_code}")
                # 其它 4xx 也视作不可用（非网络故障）
                return None
            finally:
                resp.close()
        except requests.exceptions.SSLError as e:
            raise GitHubAPIError(f"raw SSL 证书校验失败: {e}")
        except requests.RequestException as e:
            raise GitHubAPIError(f"raw 网络异常: {e}")

    def get_blob_text(self, repo: str, sha: str, max_bytes: Optional[int] = None) -> Optional[str]:
        """通过 Git Blob API 获取文件文本（raw 不可用时的回退）。"""
        data = self.get(f"/repos/{repo}/git/blobs/{sha}")
        if not isinstance(data, dict):
            return None
        encoding = data.get("encoding")
        content = data.get("content")
        if not content:
            return None
        if encoding == "base64":
            try:
                raw = base64.b64decode(content)
            except Exception:
                return None
        else:
            raw = str(content).encode("utf-8", errors="ignore")
        if max_bytes is not None:
            raw = raw[:max_bytes]
        return raw.decode("utf-8", errors="ignore")

    # ------------------------------------------------------------------ 内部方法
    def _read_text(self, resp: requests.Response, max_bytes: Optional[int]) -> str:
        chunks = []
        total = 0
        for chunk in resp.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            if max_bytes is not None and total + len(chunk) > max_bytes:
                chunks.append(chunk[: max_bytes - total])
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks).decode("utf-8", errors="ignore")

    def _throttle(self, bucket: str, interval: float) -> None:
        """预约式线程安全限速：锁内分配发送时刻，锁外等待。"""
        if interval <= 0:
            return
        with self._throttle_lock:
            now = time.monotonic()
            slot = max(now, self._next_send.get(bucket, now))
            self._next_send[bucket] = slot + interval
        wait = slot - time.monotonic()
        if wait > 0:
            time.sleep(wait)

    def _backoff(self, attempt: int) -> None:
        wait = self.backoff_base ** attempt
        self.logger.info("等待 %.1f 秒后重试...", wait)
        time.sleep(wait)

    def _handle_rate_limit(self, resp: requests.Response, attempt: int,
                           bucket: str = "api", interval: float = 1.0) -> bool:
        remaining = resp.headers.get("X-RateLimit-Remaining")
        reset = resp.headers.get("X-RateLimit-Reset")
        retry_after = resp.headers.get("Retry-After")

        if remaining == "0" and reset:
            wait = max(1.0, int(reset) - time.time() + 1)
            if wait > 3600:
                self.logger.error("限速重置时间超过 1 小时（%.0f 秒），中止", wait)
                return False
            self.logger.warning("触发 API 限速，等待 %.0f 秒至配额重置（第 %d 次）", wait, attempt)
            time.sleep(wait)
            return True

        if retry_after:
            wait = max(1.0, float(retry_after))
            self.logger.warning("触发次级限速，按 Retry-After 等待 %.0f 秒（第 %d 次）", wait, attempt)
            time.sleep(wait)
            return True

        if attempt < self.max_retries:
            self.logger.warning("HTTP 403（第 %d/%d 次），退避后重试", attempt, self.max_retries)
            self._backoff(attempt)
            return True
        return False

    @staticmethod
    def _brief(resp: requests.Response) -> str:
        try:
            data = resp.json()
            if isinstance(data, dict):
                return str(data.get("message", resp.text[:200]))
        except ValueError:
            pass
        return resp.text[:200]
