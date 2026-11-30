"""数据源公共工具。"""

import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "spm", "from", "share_source", "share_medium", "ref", "refer",
}


class SourceError(RuntimeError):
    """数据源不可用，message 直接展示给用户。"""


def domain_of(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def dedupe_key(url: str) -> str:
    """去掉 utm 等追踪参数、锚点和末尾斜杠，用于跨引擎去重。"""
    try:
        parsed = urlparse(url)
    except ValueError:
        return url
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    query = urlencode(
        [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
         if k.lower() not in _TRACKING_PARAMS]
    )
    path = re.sub(r"/+$", "", parsed.path) or "/"
    return urlunparse(("", netloc, path, "", query, ""))