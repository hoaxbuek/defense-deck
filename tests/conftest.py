"""测试隔离：屏蔽本机 .env 里的模型凭据和运行配置。

开发机的 .env 可能有真实模型凭据，而 web.py 在导入时、cli.py 在 main() 里都会
调用 load_dotenv()，会把凭据注入进程环境。测试必须不花钱、不依赖开发机配置，
所以每个用例开头清空这些键，并把两个模块里的 load_dotenv 换成空函数。
需要模型的用例自己用 monkeypatch 或注入 stub 显式提供。
"""

import importlib

import pytest

ISOLATED_ENV = (
    # 模型与生图凭据
    "LLM_API_KEY",
    "LLM_MODEL",
    "LLM_BASE_URL",
    "LLM_TIMEOUT",
    "LLM_VISION_MODEL",
    "LLM_IMAGE_MODEL",
    "IMAGE_MODEL",
    "IMAGE_API_KEY",
    "IMAGE_BASE_URL",
    "PAPERSTAGE_IMAGE_DOWNLOAD_ALLOW_HTTP",
    # 渲染后端选择
    "PAPERSTAGE_PDF_BACKEND",
    "PAPERSTAGE_SCREENSHOT_BACKEND",
    "PAPERSTAGE_SOFFICE_PATH",
    "PAPERSTAGE_PDFTOPPM_PATH",
    # 认证
    "PAPERSTAGE_AUTH",
    "PAPERSTAGE_USERS",
    "PAPERSTAGE_SECRET",
    "PAPERSTAGE_COOKIE_SECURE",
    # 渲染与模板
    "PAPERSTAGE_TEMPLATE",
    "PAPERSTAGE_TEMPLATES_DIR",
    "PAPERSTAGE_AVAILABLE_FONTS",
    # 评审与审计
    "PAPERSTAGE_SLIDE_JUDGE",
    "PAPERSTAGE_JUDGE_THRESHOLD",
    "PAPERSTAGE_CLAIM_STRICT",
    # 队列与计量
    "PAPERSTAGE_WEB_WORKERS",
    "PAPERSTAGE_WEB_SHARED_QUEUE",
    "PAPERSTAGE_JOB_LEASE_SECONDS",
    "PAPERSTAGE_JOB_POLL_SECONDS",
    "PAPERSTAGE_MODEL_PRICES",
    "PAPERSTAGE_KEEP_RENDERS",
)

DOTENV_MODULES = ("paperstage.app.cli", "paperstage.app.web", "evals.run", "evals.real")


@pytest.fixture(autouse=True)
def isolate_local_env(monkeypatch):
    for name in ISOLATED_ENV:
        monkeypatch.delenv(name, raising=False)
    for module_name in DOTENV_MODULES:
        module = importlib.import_module(module_name)
        if hasattr(module, "load_dotenv"):
            monkeypatch.setattr(module, "load_dotenv", lambda *args, **kwargs: None)
