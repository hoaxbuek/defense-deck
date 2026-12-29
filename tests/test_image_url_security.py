"""上游图片 URL 下载的 SSRF 防护、重定向校验与流式体积上限离线测试。"""

import io
import socket

import httpx
import pytest
from PIL import Image

from paperstage.features.writing.image_generator import (
    OpenAICompatibleImageGenerator,
    download_image_from_url,
    validate_image_download_url,
)

PUBLIC_IP = "93.184.216.34"


def _make_png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (16, 16), "#0f766e").save(buffer, format="PNG")
    return buffer.getvalue()


PNG_BYTES = _make_png()


def _resolver(mapping: dict[str, list[str]]):
    def resolve(host, port, **kwargs):
        if host not in mapping:
            raise socket.gaierror(f"offline test: no DNS record for {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in mapping[host]]

    return resolve


PUBLIC_RESOLVER = _resolver({"example.com": [PUBLIC_IP], "cdn.example.com": [PUBLIC_IP]})


@pytest.fixture(autouse=True)
def _clear_http_switch(monkeypatch):
    monkeypatch.delenv("PAPERSTAGE_IMAGE_DOWNLOAD_ALLOW_HTTP", raising=False)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/a.png",
        "file:///etc/passwd",
        "ftp://example.com/a.png",
        "gopher://example.com/_ping",
        "data:image/png;base64,AAAA",
        "https://user:pass@example.com/a.png",
        "https://",
        "",
    ],
)
def test_non_https_and_dangerous_urls_rejected(url):
    with pytest.raises(ValueError):
        validate_image_download_url(url, resolver=PUBLIC_RESOLVER)


def test_http_allowed_only_with_explicit_env_switch(monkeypatch):
    monkeypatch.setenv("PAPERSTAGE_IMAGE_DOWNLOAD_ALLOW_HTTP", "1")
    assert validate_image_download_url("http://example.com/a.png", resolver=PUBLIC_RESOLVER).startswith(
        "http://example.com"
    )


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "127.1.2.3",
        "10.0.0.1",
        "172.16.5.4",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.1.1",
        "224.0.0.1",
        "240.0.0.1",
        "0.0.0.0",
        "[::1]",
        "[fc00::1]",
        "[fd12:3456::1]",
        "[fe80::1]",
        "[ff02::1]",
        "[::]",
        "[::ffff:127.0.0.1]",
        "[::ffff:10.0.0.1]",
    ],
)
def test_private_loopback_linklocal_reserved_ips_rejected(host):
    with pytest.raises(ValueError, match="非公网|受限"):
        validate_image_download_url(f"https://{host}/x.png")


def test_domain_resolving_to_private_or_mixed_ips_rejected():
    private_resolver = _resolver({"internal.example": ["10.1.2.3"]})
    with pytest.raises(ValueError):
        validate_image_download_url("https://internal.example/a.png", resolver=private_resolver)

    mixed_resolver = _resolver({"mixed.example": [PUBLIC_IP, "192.168.0.9"]})
    with pytest.raises(ValueError):
        validate_image_download_url("https://mixed.example/a.png", resolver=mixed_resolver)


def test_numeric_obfuscated_ip_resolved_and_blocked():
    def resolve(host, port, **kwargs):
        # 模拟操作系统解析十进制整数 IP 2130706433 -> 127.0.0.1
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    with pytest.raises(ValueError):
        validate_image_download_url("https://2130706433/a.png", resolver=resolve)


def _client(handler, *, follow_redirects: bool = False) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=follow_redirects, trust_env=False
    )


@pytest.mark.parametrize(
    "location",
    [
        "http://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/admin",
        "https://10.0.0.5/internal.png",
        "http://example.com/downgrade.png",
        "file:///etc/passwd",
    ],
)
def test_redirect_to_blocked_target_is_not_followed(location):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(302, headers={"Location": location})

    with _client(handler, follow_redirects=True) as client:
        with pytest.raises(ValueError):
            download_image_from_url(
                "https://cdn.example.com/start.png", client=client, resolver=PUBLIC_RESOLVER
            )
    # 即使传入的 client 开了 follow_redirects=True，也不能对第二跳发起请求。
    assert calls == ["https://cdn.example.com/start.png"]


def test_relative_redirect_on_public_https_followed():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if str(request.url).endswith("/start.png"):
            return httpx.Response(302, headers={"Location": "/images/final.png"})
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=PNG_BYTES)

    with _client(handler) as client:
        data = download_image_from_url(
            "https://cdn.example.com/start.png", client=client, resolver=PUBLIC_RESOLVER
        )
    assert data == PNG_BYTES
    assert calls == [
        "https://cdn.example.com/start.png",
        "https://cdn.example.com/images/final.png",
    ]


def test_redirect_loop_capped():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(302, headers={"Location": f"/hop-{len(calls)}.png"})

    with _client(handler) as client:
        with pytest.raises(ValueError, match="重定向次数超过上限"):
            download_image_from_url(
                "https://cdn.example.com/0.png", client=client, resolver=PUBLIC_RESOLVER
            )
    assert len(calls) == 6


@pytest.mark.parametrize("content_type", ["text/html", "application/octet-stream", "", "image/"])
def test_non_image_content_type_rejected(content_type):
    headers = {"Content-Type": content_type} if content_type else {}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=headers, content=b"<html>not an image</html>")

    with _client(handler) as client:
        with pytest.raises(ValueError, match="Content-Type"):
            download_image_from_url(
                "https://cdn.example.com/x.png", client=client, resolver=PUBLIC_RESOLVER
            )


def test_content_type_with_charset_accepted():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Type": "Image/PNG; charset=binary"}, content=PNG_BYTES
        )

    with _client(handler) as client:
        assert download_image_from_url(
            "https://cdn.example.com/x.png", client=client, resolver=PUBLIC_RESOLVER
        ) == PNG_BYTES


def test_oversize_content_length_aborts_before_reading_body():
    iterated = []

    def body_stream():
        iterated.append(True)
        yield b"x" * 100

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "image/png", "Content-Length": str(11 * 1024 * 1024)},
            content=body_stream(),
        )

    with _client(handler) as client:
        with pytest.raises(ValueError, match="超过上限"):
            download_image_from_url(
                "https://cdn.example.com/huge.png",
                client=client,
                max_bytes=1024,
                resolver=PUBLIC_RESOLVER,
            )
    assert iterated == []


def test_streaming_body_over_limit_aborts_early():
    chunks_yielded = []

    def body_stream():
        for _ in range(20):
            chunks_yielded.append(1)
            yield b"x" * 200

    def handler(request: httpx.Request) -> httpx.Response:
        # httpx 对生成器不自动写 Content-Length，等价于分块流式响应
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=body_stream())

    with _client(handler) as client:
        with pytest.raises(ValueError, match="超过上限"):
            download_image_from_url(
                "https://cdn.example.com/stream.png",
                client=client,
                max_bytes=1000,
                resolver=PUBLIC_RESOLVER,
            )
    assert 0 < len(chunks_yielded) < 20


def test_exact_limit_and_empty_body():
    def handler(request: httpx.Request) -> httpx.Response:
        if "empty" in request.url.path:
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=b"")
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=PNG_BYTES)

    with _client(handler) as client:
        assert download_image_from_url(
            "https://cdn.example.com/ok.png",
            client=client,
            max_bytes=len(PNG_BYTES),
            resolver=PUBLIC_RESOLVER,
        ) == PNG_BYTES
        with pytest.raises(ValueError, match="为空"):
            download_image_from_url(
                "https://cdn.example.com/empty.png",
                client=client,
                max_bytes=len(PNG_BYTES),
                resolver=PUBLIC_RESOLVER,
            )


def test_generate_url_download_blocks_loopback_without_fetching(tmp_path, monkeypatch):
    requested: list[str] = []
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if request.method == "POST":
            return httpx.Response(200, json={"data": [{"url": "https://127.0.0.1/steal.png"}]})
        raise AssertionError(f"不应请求内网地址：{request.url}")

    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs)
    )
    gen = OpenAICompatibleImageGenerator(model="img-1", api_key="k", base_url="https://api.example/v1")
    with pytest.raises(ValueError):
        gen.generate("diagram", tmp_path / "out.png")
    assert requested == ["https://api.example/v1/images/generations"]


def test_generate_url_download_public_image_writes_png(tmp_path, monkeypatch):
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200, json={"data": [{"url": f"https://{PUBLIC_IP}/diagram.png"}]}
            )
        assert str(request.url) == f"https://{PUBLIC_IP}/diagram.png"
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=PNG_BYTES)

    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs)
    )
    gen = OpenAICompatibleImageGenerator(model="img-1", api_key="k", base_url="https://api.example/v1")
    out = gen.generate("diagram", tmp_path / "sub" / "diagram.png")
    assert out.is_file()
    with Image.open(out) as image:
        assert image.size == (16, 16)
