"""发布日期提取工具。

大多数搜索 API 只对部分来源返回发布时间（方案 B），其余需要从页面自身推断（方案 A）。
这里集中实现页面级解析，解析结果统一规范为 YYYY-MM-DD，拿不到则返回空串，
绝不猜测日期——宁可为空，也不能让推断出的假日期影响记忆时效判断。
"""

import json
import re

import requests
from datetime import date, datetime
from typing import Optional

_DATE_PATTERNS = (
    re.compile(r'"datePublished"\s*:\s*"([^"]+)"'),
    re.compile(r'"dateModified"\s*:\s*"([^"]+)"'),
    re.compile(r'"publish[_-]?date"\s*:\s*"([^"]+)"'),
)

_META_PATTERNS = (
    re.compile(
        r'<meta[^>]+(?:property|name)=["\'](?:article:published_time|og:published_time|'
        r'published_time|publish_date|pubdate|datePublished|article:published)["\'][^>]*>',
        re.IGNORECASE,
    ),
    re.compile(
        r'<meta[^>]+name=["\'](?:date|DC\.date|dc\.date|sailthru\.date|parsely-pub-date)["\'][^>]*>',
        re.IGNORECASE,
    ),
)

_CONTENT_ATTR = re.compile(r'content=["\']([^"\']+)["\']', re.IGNORECASE)
_TIME_TAG = re.compile(r'<time[^>]*datetime=["\']([^"\']+)["\']', re.IGNORECASE)


def _normalise(raw: str) -> str:
    """把各种常见日期写法规范成 YYYY-MM-DD，无法识别时返回空串。"""
    if not raw:
        return ""
    text = str(raw).strip()
    if not text:
        return ""

    text = text.split("T", 1)[0].split(" ", 1)[0]

    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue

    match = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", str(raw))
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
        except ValueError:
            return ""

    match = re.search(r"\d{4}-\d{1,2}-\d{1,2}", str(raw))
    if match:
        try:
            parts = match.group(0).split("-")
            return date(int(parts[0]), int(parts[1]), int(parts[2])).isoformat()
        except ValueError:
            return ""

    return ""


def extract_from_html(html: str) -> str:
    """从 HTML 中依次尝试 JSON-LD、meta 标签、<time> 标签，返回第一个可用日期。"""
    if not html:
        return ""

    head = html[:200_000]

    for pattern in _DATE_PATTERNS:
        for match in pattern.findall(head):
            value = _normalise(match)
            if value:
                return value

    for meta_pattern in _META_PATTERNS:
        for tag in meta_pattern.findall(head):
            content = _CONTENT_ATTR.search(tag)
            if content:
                value = _normalise(content.group(1))
                if value:
                    return value

    for match in _TIME_TAG.findall(head):
        value = _normalise(match)
        if value:
            return value

    return ""


_URL_DATE_SLASH = re.compile(r"/(\d{4})-(\d{1,2})-(\d{1,2})(?:[/?#]|$)")
_URL_DATE_PARTS = re.compile(r"/(\d{4})/(\d{1,2})/(\d{1,2})(?:/|$)")
_URL_DATE_COMPACT = re.compile(r"(?:^|/)(\d{4})(\d{2})(\d{2})")


def _date_from_url(url: str) -> str:
    """从 URL 路径推断发布日期：新闻站点常把日期编码进路径。

    支持 /YYYY-MM-DD/、/YYYY/MM/DD/、/YYYYMMDD… 三种形态；
    仅当能构造出合法日期时才返回，避免把随机数字段误判为日期。
    """
    if not url:
        return ""
    for pattern in (_URL_DATE_SLASH, _URL_DATE_PARTS, _URL_DATE_COMPACT):
        m = pattern.search(url)
        if m:
            try:
                return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
            except ValueError:
                continue
    return ""


def fetch_published_at(url: str, session=None, timeout: int = 10) -> str:
    """抓取页面并解析发布日期。

    先读页面头部元数据（HTML 元数据几乎都在 head 内），拿不到再从 URL 路径
    推断；抓取失败也走 URL 兜底，保证尽可能有日期可供时效判断。
    """
    if not url:
        return ""

    try:
        getter = session.get if session is not None else requests.get
        response = getter(url, timeout=timeout)
        if getattr(response, "status_code", 0) == 200:
            html = getattr(response, "text", "") or ""
            content_type = str(response.headers.get("Content-Type", "")).lower() if hasattr(response, "headers") else ""
            if "application/pdf" not in content_type:
                value = extract_from_html(html)
                if value:
                    return value
    except Exception:
        pass

    return _date_from_url(url)


def first_valid(*values: Optional[str]) -> str:
    """返回第一个能规范化的日期，用于合并多个来源（搜索 API / 页面解析）。"""
    for value in values:
        normalised = _normalise(value or "")
        if normalised:
            return normalised
    return ""