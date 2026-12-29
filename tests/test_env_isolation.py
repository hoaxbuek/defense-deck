import os

from paperstage.app import web


def test_local_env_credentials_are_isolated():
    """本机 .env 的模型凭据不会漏进测试进程。"""
    assert not os.getenv("LLM_API_KEY")
    assert not os.getenv("LLM_MODEL")
    assert not os.getenv("IMAGE_MODEL")
    assert web._model_configured() is False
