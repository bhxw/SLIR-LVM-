"""TrustLogic 云端编排层（LLM 生成 / 版本库 / 灰度发布 / Web 控制台）。

所有模块只依赖 Python 3.13 标准库即可导入；FastAPI 等可选依赖均惰性导入。
导入根为 ``trustlogic/``（即 ``from cloud.registry import VersionRegistry``）。
"""
from __future__ import annotations

__version__ = "1.0.0"

__all__ = ["__version__"]
