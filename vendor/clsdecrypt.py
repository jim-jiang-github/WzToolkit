"""兼容旧调用点的 bundle 读取入口。

实际格式识别和解密由 ``plugins/cls-bundle-*`` 提供。
"""
from __future__ import annotations

from vendor.cls_adapter import BundleFormatError, load_bundle

__all__ = ["BundleFormatError", "load_bundle"]
