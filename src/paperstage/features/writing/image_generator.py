import base64
import ipaddress
import io
import logging
import os
import socket
import time
from pathlib import Path
from typing import Protocol

import httpx
from PIL import Image

from ...llm.chat import is_retryable_status, retry_wait_seconds
from ...llm.env import model_timeout
from ...workflow.metrics import measure_model

logger = logging.getLogger(__name__)

MAX_IMAGE_DOWNLOAD_BYTES = 10 * 1024 * 1024
_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_ALLOW_HTTP_ENV = "PAPERSTAGE_IMAGE_DOWNLOAD_ALLOW_HTTP"


def _http_download_allowed() -> bool:
    return os.getenv(_ALLOW_HTTP_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _require_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        _require_public_ip(mapped)
    if (
        not ip.is_global
        or ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise ValueError(f"图片下载目标 IP 属于非公网/受限网段，已拒绝：{ip}")


def validate_image_download_url(url: str, *, resolver=socket.getaddrinfo) -> str:
    """校验上游返回的图片 URL：默认仅 https，且解析出的所有 IP 均须为公网地址。"""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("图片下载 URL 为空")
    try:
        parsed = httpx.URL(url.strip())
    except (httpx.InvalidURL, ValueError) as exc:
        raise ValueError(f"图片下载 URL 格式非法：{exc}") from exc

    scheme = parsed.scheme.lower()
    if scheme != "https" and not (scheme == "http" and _http_download_allowed()):
        raise ValueError(
            f"图片下载仅允许 https（收到 {scheme or '无协议'}）；"
            f"本地 http 联调需显式设置 {_ALLOW_HTTP_ENV}=1"
        )
    if parsed.username or parsed.password:
        raise ValueError("图片下载 URL 不允许包含用户名或密码")

    host = parsed.host
    if not host:
        raise ValueError("图片下载 URL 缺少主机名")
    port = parsed.port or (443 if scheme == "https" else 80)

    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        literal = None
    if literal is not None:
        _require_public_ip(literal)
        return str(parsed)

    try:
        infos = resolver(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"图片下载域名解析失败：{host}") from exc
    resolved_ips = {str(info[4][0]).split("%", 1)[0] for info in infos if info[4]}
    if not resolved_ips:
        raise ValueError(f"图片下载域名未解析到任何 IP：{host}")
    # 多 A/AAAA 记录中只要混有一个内网地址就整体拒绝，避免轮询命中内网。
    for ip_text in resolved_ips:
        _require_public_ip(ipaddress.ip_address(ip_text))
    return str(parsed)


def _download_with_client(
    client: httpx.Client,
    url: str,
    *,
    timeout: float,
    max_bytes: int,
    resolver,
) -> bytes:
    current_url = url
    for hop in range(_MAX_REDIRECTS + 1):
        target = validate_image_download_url(current_url, resolver=resolver)
        # 每次请求显式关闭自动重定向，由本循环逐跳做协议与 IP 校验。
        with client.stream("GET", target, follow_redirects=False, timeout=timeout) as response:
            if response.status_code in _REDIRECT_STATUSES:
                if hop >= _MAX_REDIRECTS:
                    raise ValueError(f"图片下载重定向次数超过上限（{_MAX_REDIRECTS} 次）")
                location = response.headers.get("location")
                if not location:
                    raise ValueError("图片下载重定向响应缺少 Location 头")
                try:
                    current_url = str(httpx.URL(target).join(location))
                except (httpx.InvalidURL, ValueError) as exc:
                    raise ValueError(f"图片下载重定向地址非法：{location}") from exc
                continue

            response.raise_for_status()
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if not content_type.startswith("image/") or len(content_type) <= len("image/"):
                raise ValueError(f"图片下载响应 Content-Type 非图片：{content_type or '缺失'}")

            content_length = response.headers.get("content-length")
            if content_length is not None:
                try:
                    declared = int(content_length)
                except ValueError:
                    declared = None
                if declared is not None and (declared < 0 or declared > max_bytes):
                    raise ValueError(f"图片下载声明体积 {declared} 字节超过上限 {max_bytes} 字节")

            buffer = bytearray()
            for chunk in response.iter_bytes():
                buffer.extend(chunk)
                if len(buffer) > max_bytes:
                    raise ValueError(f"图片下载体积超过上限 {max_bytes} 字节，已中止")
            if not buffer:
                raise ValueError("图片下载响应体为空")
            return bytes(buffer)
    raise ValueError("图片下载重定向失败")  # pragma: no cover - 循环边界已覆盖


def download_image_from_url(
    url: str,
    *,
    timeout: float = 30.0,
    max_bytes: int = MAX_IMAGE_DOWNLOAD_BYTES,
    client: httpx.Client | None = None,
    resolver=socket.getaddrinfo,
) -> bytes:
    """带 SSRF 防护、Content-Type 校验与流式体积上限地下载上游图片。"""
    if max_bytes <= 0:
        raise ValueError("max_bytes 必须为正数")
    if client is not None:
        return _download_with_client(client, url, timeout=timeout, max_bytes=max_bytes, resolver=resolver)
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=timeout) as owned_client:
        return _download_with_client(
            owned_client, url, timeout=timeout, max_bytes=max_bytes, resolver=resolver
        )


def compress_diagram_png(image_bytes: bytes, *, colors: int = 256) -> bytes:
    """量化压缩生图接口返回的大体积 PNG（1536x1024 RGBA 常达 6MB+）。

    先铺到白底再量化，避免半透明像素丢色；分辨率保持不变。解码失败或压缩后反而更大时原样返回。
    """
    try:
        with Image.open(io.BytesIO(image_bytes)) as opened:
            width, height = opened.size
            rgba = opened.convert("RGBA")
            base = Image.new("RGBA", (width, height), (255, 255, 255, 255))
            base.alpha_composite(rgba)
            rgb = base.convert("RGB")
            quantized = rgb.quantize(colors=colors, method=Image.Quantize.MEDIANCUT)
            buffer = io.BytesIO()
            quantized.save(buffer, format="PNG", optimize=True)
        compressed = buffer.getvalue()
        if 0 < len(compressed) < len(image_bytes):
            logger.debug("生图压缩：%d -> %d 字节", len(image_bytes), len(compressed))
            return compressed
        return image_bytes
    except Exception:
        return image_bytes


class ImageGenerator(Protocol):
    def generate(self, prompt: str, output_path: Path) -> Path: ...


class OpenAICompatibleImageGenerator:
    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        size: str = "1536x1024",
        max_retries: int = 2,
    ) -> None:
        self.model = model or os.getenv("IMAGE_MODEL") or os.getenv("LLM_IMAGE_MODEL") or ""
        self.api_key = (
            api_key
            or os.getenv("IMAGE_API_KEY")
            or os.getenv("LLM_API_KEY")
            or ""
        )
        self.base_url = (
            base_url
            or os.getenv("IMAGE_BASE_URL")
            or os.getenv("LLM_BASE_URL")
            or "https://api.openai.com/v1"
        ).rstrip("/")
        self.timeout = timeout or model_timeout()
        self.size = size
        self.max_retries = max(0, max_retries)
        if not self.model:
            raise ValueError("缺少 IMAGE_MODEL")

    def generate(self, prompt: str, output_path: Path) -> Path:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        payload = {
            "model": self.model,
            "prompt": prompt,
            "n": 1,
            "size": self.size,
        }
        with measure_model(self.model) as usage:
            response: httpx.Response | None = None
            image_bytes: bytes | None = None
            for attempt in range(self.max_retries + 1):
                try:
                    with httpx.Client(trust_env=False, timeout=self.timeout) as client:
                        response = client.post(
                            f"{self.base_url}/images/generations",
                            headers=headers,
                            json=payload,
                        )
                        if is_retryable_status(response.status_code) and attempt < self.max_retries:
                            wait = retry_wait_seconds(attempt, response)
                            logger.warning(
                                "图片接口返回 %d（第 %d/%d 次重试，%.2fs 后）",
                                response.status_code, attempt + 1, self.max_retries, wait,
                            )
                            time.sleep(wait)
                            continue
                        response.raise_for_status()
                        result = response.json()
                        if isinstance(result, dict) and isinstance(result.get("usage"), dict):
                            usage.update(result["usage"])
                        items = result.get("data") if isinstance(result, dict) else None
                        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
                            raise ValueError("图片接口返回缺少 data")
                        data = items[0]
                        if data.get("b64_json"):
                            image_bytes = base64.b64decode(data["b64_json"])
                        elif data.get("url"):
                            image_bytes = download_image_from_url(
                                data["url"], timeout=self.timeout, client=client
                            )
                        else:
                            raise ValueError("图片接口没有返回 b64_json 或 url")
                        break
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    if attempt >= self.max_retries:
                        raise
                    wait = retry_wait_seconds(attempt)
                    logger.warning("图片请求网络异常（第 %d/%d 次重试，%.2fs 后）：%s", attempt + 1, self.max_retries, wait, exc)
                    time.sleep(wait)
            assert image_bytes is not None
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(compress_diagram_png(image_bytes))
        return output_path


def diagram_prompt(stages: int | None = None) -> str:
    """概念插图提示词：只画无标注的图形骨架，文字由 PPT 文本框叠加。

    图像模型画不出可读的中文标签（实测会输出伪字形），所以提示词刻意不传页面
    标题和描述，并要求画面下方留白，给渲染器的文字叠加层预留位置。
    """
    count = f"{stages} 个" if stages else "2 到 4 个"
    return (
        "纯图标流程图，扁平矢量风格，纯白背景，图形铺满整张画布；"
        "不要画边框、屏幕、显示器或投影幕布。"
        f"{count}圆角方块从左到右一字排开，方块之间用箭头连接；"
        "每个方块里只有一个居中的圆形图标，方块内部和下方都不放任何标签。"
        "所有图形集中在画面上方 60%，画面下方 40% 保持纯白空白，不画任何图形。"
        "整张图只有图形和箭头。"
        "配色用青绿色和米色，线条干净。"
        "icon-only flowchart, flat vector illustration, white background, "
        "no labels, no text, no letters, no numbers, no watermark."
    )


def build_image_generator() -> ImageGenerator | None:
    if not (os.getenv("IMAGE_MODEL") or os.getenv("LLM_IMAGE_MODEL")):
        return None
    return OpenAICompatibleImageGenerator()
