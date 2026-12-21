"""Stable contracts shared by WzToolkit and Classic client plugins.

插件接口只暴露这里定义的模型。客户端格式更新时，新增或替换插件即可，
业务层继续使用 ``MapDocument``、``SpriteDescriptor`` 和 ``BundleTransform``。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


PLUGIN_SCHEMA = 1


class PluginError(ValueError):
    """插件加载、匹配或执行失败。"""


class BundleFormatError(PluginError):
    """Bundle 不符合当前插件支持的格式。"""


@dataclass(frozen=True)
class BundleTransform:
    """解密后的 bundle 视图。

    ``prefix`` 是替换文件开头的明文字节，``suffix_offset`` 之后保留原文件内容。
    ``original=True`` 表示直接读取原文件。
    """

    prefix: bytes = b""
    suffix_offset: int = 0
    original: bool = False


@dataclass
class PluginContext:
    """宿主传给插件的只读上下文。"""

    plugin_id: str
    version: str
    plugin_dir: Path
    manifest: dict[str, Any]


class BundleDriver(Protocol):
    """Python bundle 插件接口。

    返回值可以是 ``BundleTransform``、已加载的 UnityPy Environment，
    或 UnityPy 可读取的 bytes / file-like 对象。
    """

    def open(self, path: Path, context: PluginContext) -> Any: ...


class DocumentDriver(Protocol):
    """WZJS 等文档插件接口。"""

    def decode(self, raw: bytes, context: PluginContext) -> dict[str, Any]: ...


class SpriteDriver(Protocol):
    """spritesheet 描述符插件接口。"""

    def decode(self, raw: bytes, context: PluginContext) -> dict[str, Any]: ...


# WZJS 统一节点模型（当前 v5 / v6 与以后版本都转换到这个结构）
TYPE_SUB = 2
TYPE_INT = 6
TYPE_FLOAT = 8
TYPE_STR = 11
TYPE_VEC = 14
TYPE_CANVAS = 18


class WzjsError(PluginError):
    pass


@dataclass
class Node:
    idx: int
    type: int
    name: str
    path: str
    value: object
    parent: int
    first_child: int
    child_count: int

    @property
    def is_dir(self) -> bool:
        return self.type == TYPE_SUB

    @property
    def children(self) -> range:
        return range(self.first_child, self.first_child + self.child_count)

    @property
    def sprite_path(self) -> str | None:
        return self.path + "/$spritesheetitem" if self.type == TYPE_CANVAS else None


__all__ = [
    "PLUGIN_SCHEMA",
    "PluginError",
    "BundleFormatError",
    "BundleTransform",
    "PluginContext",
    "BundleDriver",
    "DocumentDriver",
    "SpriteDriver",
    "TYPE_SUB",
    "TYPE_INT",
    "TYPE_FLOAT",
    "TYPE_STR",
    "TYPE_VEC",
    "TYPE_CANVAS",
    "WzjsError",
    "Node",
]
