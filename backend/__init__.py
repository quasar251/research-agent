"""researcher 核心包：能力（检索/抓取/写作）+ 编排（四级流水线）+ 存储 + HTTP 层。

包级导入保持懒加载（PEP 562）：`import backend.api.app` 不会连带加载
agent.py 及其 langchain / browser 等重依赖，避免拖慢 HTTP 服务启动；
`from backend import Researcher` 仍在首次访问时才真正导入。
"""
from typing import TYPE_CHECKING

__all__ = ["Researcher"]

if TYPE_CHECKING:
    from .agent import Researcher


def __getattr__(name):
    if name == "Researcher":
        from .agent import Researcher

        return Researcher
    raise AttributeError("module " + __name__ + " has no attribute " + name)