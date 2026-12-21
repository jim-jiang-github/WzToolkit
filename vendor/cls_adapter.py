"""WzToolkit Classic client compatibility facade.

业务模块只依赖本文件。客户端格式变化时，在 ``plugins`` 中替换驱动即可。
"""
from __future__ import annotations

from pathlib import Path

from vendor.cls_plugin_api import BundleFormatError, PluginError
from vendor.cls_plugin_host import (
    adapter_fingerprint,
    decode_document,
    decode_sprite,
    open_bundle,
    plugin_state,
    reload_plugins,
)


def load_bundle(path: str | Path, *, source_dir: str | Path | None = None):
    """打开明文或加密 bundle，返回 UnityPy Environment。"""
    return open_bundle(path, source_dir=source_dir)


def parse_wzjs(raw: bytes) -> dict:
    """把任意受支持版本的 WZJS MonoBehaviour 解析成统一 MapDocument。"""
    return decode_document(raw, output="wzjs_map")


def parse_sprite_descriptor(raw: bytes) -> dict:
    """把 spritesheet MonoBehaviour 解析成统一 SpriteDescriptor。"""
    return decode_sprite(raw, output="sprite_descriptor")


__all__ = [
    "BundleFormatError",
    "PluginError",
    "adapter_fingerprint",
    "load_bundle",
    "parse_wzjs",
    "parse_sprite_descriptor",
    "plugin_state",
    "reload_plugins",
]
