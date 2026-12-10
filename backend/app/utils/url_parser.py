import logging
import os
import re
from typing import Optional
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

B23_HOST = "b23.tv"
# 短链解析是同步外呼，必须设超时，否则单个请求能把线程池 worker 挂死
SHORT_URL_TIMEOUT = float(os.getenv("SHORT_URL_TIMEOUT_SECONDS", "5"))


def _is_b23_short_url(url: str) -> bool:
    """只认 b23.tv 这个主机，避免 `https://evil.tld/?b23.tv` 之类的子串绕过。"""
    try:
        return (urlparse(str(url)).hostname or "").lower() == B23_HOST
    except ValueError:
        return False


def extract_video_id(url: str, platform: str) -> Optional[str]:
    """
    从视频链接中提取视频 ID

    :param url: 视频链接
    :param platform: 平台名（bilibili / youtube / douyin）
    :return: 提取到的视频 ID 或 None
    """
    if platform == "bilibili":
        # 如果是短链接，则解析真实链接
        if _is_b23_short_url(url):
            resolved_url = resolve_bilibili_short_url(url)
            if resolved_url:
                url = resolved_url

        # 匹配 BV号（如 BV1vc411b7Wa）
        match = re.search(r"BV([0-9A-Za-z]+)", url)
        return f"BV{match.group(1)}" if match else None

    elif platform == "youtube":
        # 匹配 v=xxxxx、youtu.be/xxxxx 或 shorts/xxxxx，ID 长度通常为 11
        match = re.search(r"(?:v=|youtu\.be/|shorts/)([0-9A-Za-z_-]{11})", url)
        return match.group(1) if match else None

    elif platform == "douyin":
        # 匹配 douyin.com/video/1234567890123456789
        match = re.search(r"/video/(\d+)", url)
        return match.group(1) if match else None

    return None


def normalize_video_url(url: str) -> str:
    """
    将任意包含 BV 号的 B 站链接规范化为标准视频链接。

    支持稍后再看（/list/watchlater/?bvid=BV...）、收藏夹播放页（/list/mlXXX?bvid=BV...）、
    带追踪参数的分享链接等。保留分 P 参数，丢弃其余查询参数。

    b23.tv 短链与无 BV 号的链接原样返回（后者交由校验器拒绝）。
    """
    if _is_b23_short_url(url):
        return url

    match = re.search(r"BV([0-9A-Za-z]+)", url)
    if not match:
        return url

    normalized = f"https://www.bilibili.com/video/BV{match.group(1)}"
    p = extract_bilibili_p_number(url)
    if p:
        normalized += f"?p={p}"
    return normalized


def resolve_bilibili_short_url(short_url: str) -> Optional[str]:
    """
    解析哔哩哔哩短链接以获取真实视频链接

    :param short_url: Bilibili短链接（如"https://b23.tv/xxxxxx"）
    :return: 真实的视频链接或None
    """
    # 只解析 b23.tv，且带超时/跳转上限，避免被当成通用 URL 抓取器
    if not _is_b23_short_url(short_url):
        return None
    try:
        response = requests.head(
            short_url,
            allow_redirects=True,
            timeout=SHORT_URL_TIMEOUT,
            stream=True,
        )
        final_url = response.url
        response.close()

        final_host = (urlparse(final_url).hostname or "").lower()
        if final_host != "bilibili.com" and not final_host.endswith(".bilibili.com"):
            logger.warning("短链跳转到了非 B 站域名，已忽略: %s", final_host)
            return None
        return final_url
    except requests.RequestException as e:
        logger.warning("短链解析失败: %s", e)
        return None


def extract_bilibili_p_number(url: str) -> Optional[int]:
    """
    从 B 站分 P 视频 URL 中提取 p 参数（分 P 序号）。

    支持格式：
      - https://www.bilibili.com/video/BVxxx/?p=36
      - https://www.bilibili.com/video/BVxxx?p=5
      - https://b23.tv/xxxxx?p=10
      - https://www.bilibili.com/video/BVxxx/pN (尾缀形式)

    :param url: B 站视频链接
    :return: 分 P 序号（从 1 开始），非分 P 视频返回 None
    """
    if _is_b23_short_url(url):
        url = resolve_bilibili_short_url(url) or url

    # 匹配 ?p=NNN 或 &p=NNN
    match = re.search(r'[?&]p=(\d+)', url)
    if match:
        p = int(match.group(1))
        if p >= 1:
            return p

    # 匹配 /pN 尾缀形式（较少见）
    match = re.search(r'/p(\d+)(?:/?$|\?|&)', url)
    if match:
        p_val = int(match.group(1))
        if p_val >= 1:
            return p_val

    return None
