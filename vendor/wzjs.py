"""WZJS 兼容入口。

真正的版本识别和解析位于 ``plugins/cls-wzjs-*``。这里保留原有常量和辅助
函数，避免调用方随插件结构一起改动。
"""
from __future__ import annotations

from vendor.cls_adapter import parse_wzjs
from vendor.cls_plugin_api import (
    Node,
    TYPE_CANVAS,
    TYPE_FLOAT,
    TYPE_INT,
    TYPE_STR,
    TYPE_SUB,
    TYPE_VEC,
    WzjsError,
)


MAGIC = b"WZJS"
VERSION = 6
SUPPORTED_VERSIONS = (5, 6)


def parse_blob(raw: bytes) -> dict:
    return parse_wzjs(raw)


def find(root: dict, path: str) -> Node | None:
    """按相对路径查节点，支持 a/b/c 与数字段。"""
    parts = path.strip("/").split("/")
    node = None
    for nd in root["nodes"]:
        if nd.parent < 0:
            node = nd
            break
    if node is None:
        return None
    for part in parts:
        nxt = None
        for ci in node.children:
            child = root["nodes"][ci]
            if child.name == part:
                nxt = child
                break
        if nxt is None:
            return None
        node = nxt
    return node


def get(root: dict, path: str, default=None):
    nd = find(root, path)
    if nd is None:
        return default
    return nd.value if nd.value is not None and nd.type != TYPE_SUB else default


__all__ = [
    "MAGIC",
    "VERSION",
    "SUPPORTED_VERSIONS",
    "TYPE_SUB",
    "TYPE_INT",
    "TYPE_FLOAT",
    "TYPE_STR",
    "TYPE_VEC",
    "TYPE_CANVAS",
    "WzjsError",
    "Node",
    "parse_blob",
    "find",
    "get",
]
