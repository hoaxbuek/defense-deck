# PaperStage 跨平台渲染与 Web 服务镜像（Linux 下 auto 后端走 LibreOffice + pdftoppm）
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# libreoffice-impress：PPTX -> PDF；poppler-utils：PDF -> 单页 PNG；
# fonts-noto-cjk / fonts-liberation：中文与西文字体，避免幻灯片乱码方框。
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        libreoffice-impress \
        poppler-utils \
        fonts-noto-cjk \
        fonts-liberation \
        fontconfig \
    && rm -rf /var/lib/apt/lists/*

# 将常见商业中文字体族名映射到 Noto Sans CJK SC，让 LibreOffice 与字体 QA 探测命中可读字体。
RUN printf '%s\n' \
    '<?xml version="1.0"?>' \
    '<!DOCTYPE fontconfig SYSTEM "fonts.dtd">' \
    '<fontconfig>' \
    '  <alias binding="strong"><family>Microsoft YaHei</family><prefer><family>Noto Sans CJK SC</family></prefer></alias>' \
    '  <alias binding="strong"><family>微软雅黑</family><prefer><family>Noto Sans CJK SC</family></prefer></alias>' \
    '  <alias binding="strong"><family>SimHei</family><prefer><family>Noto Sans CJK SC</family></prefer></alias>' \
    '  <alias binding="strong"><family>SimSun</family><prefer><family>Noto Sans CJK SC</family></prefer></alias>' \
    '  <alias binding="strong"><family>PingFang SC</family><prefer><family>Noto Sans CJK SC</family></prefer></alias>' \
    '</fontconfig>' \
    > /etc/fonts/conf.d/99-paperstage-cjk-alias.conf \
    && fc-cache -f

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir .

RUN useradd --create-home --uid 10001 paperstage \
    && mkdir -p /app/var/web-projects \
    && chown -R paperstage:paperstage /app
USER paperstage

ENV PAPERSTAGE_WEB_PROJECTS=/app/var/web-projects \
    PAPERSTAGE_PDF_BACKEND=auto \
    PAPERSTAGE_SCREENSHOT_BACKEND=auto

VOLUME ["/app/var"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/health', timeout=3)" || exit 1

# 若映射端口给非本机访问，请通过 -e PAPERSTAGE_AUTH=1 -e PAPERSTAGE_USERS=... -e PAPERSTAGE_SECRET=... 开启认证。
CMD ["uvicorn", "paperstage.app.web:app", "--host", "0.0.0.0", "--port", "8765"]
