"""Classic client plugin discovery, format matching and execution.

插件目录结构：::

    plugins/<plugin-name>/manifest.json
    plugins/<plugin-name>/driver.py

清单 ``schema=1``，支持两类引擎：

* ``pipeline``：按清单中的步骤读取、校验、解密和拼装，适合格式包装层；
* ``python``：加载目录中的 Python 驱动，适合 WZJS、spritesheet 等复杂结构。

外部插件目录优先于程序内置插件。放入 ``wztool.exe`` 旁边的 ``plugins`` 后，
重启程序即可生效，无需重新打包 exe。
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import sys
import types
from pathlib import Path
from typing import Any

from vendor.cls_plugin_api import (
    PLUGIN_SCHEMA,
    BundleFormatError,
    BundleTransform,
    PluginContext,
    PluginError,
)


_CACHE: dict[str, Any] | None = None


def reload_plugins() -> None:
    """清空发现缓存，主要供测试和热重载工具调用。"""
    global _CACHE
    _CACHE = None
    for name in list(sys.modules):
        if name.startswith("_wztool_plugin_"):
            sys.modules.pop(name, None)


def _default_plugin_dirs() -> list[Path]:
    dirs: list[Path] = []
    env = os.environ.get("WZTOOL_PLUGIN_DIR", "")
    for item in env.split(os.pathsep):
        if item.strip():
            dirs.append(Path(item).expanduser())

    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).resolve().parent / "plugins")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs.append(Path(meipass) / "plugins")
    else:
        dirs.append(Path(__file__).resolve().parent.parent / "plugins")

    out: list[Path] = []
    seen: set[str] = set()
    for path in dirs:
        try:
            key = str(path.resolve()).lower()
        except OSError:
            key = str(path).lower()
        if key not in seen:
            seen.add(key)
            out.append(path)
    return out


def _manifest_paths(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    paths = list(root.glob("*/manifest.json"))
    paths.extend(root.glob("*.json"))
    return sorted(paths, key=lambda p: str(p).lower())


def _digest_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _digest_plugin(record: dict[str, Any]) -> str:
    h = hashlib.sha256()
    manifest_path: Path = record["manifest_path"]
    plugin_dir: Path = record["plugin_dir"]
    h.update(manifest_path.read_bytes())
    if manifest_path.name == "manifest.json" and plugin_dir.is_dir():
        for path in sorted(plugin_dir.rglob("*"), key=lambda p: str(p).lower()):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            h.update(path.relative_to(plugin_dir).as_posix().encode("utf-8"))
            h.update(path.read_bytes())
    return h.hexdigest()


def _normalize_record(manifest_path: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    if manifest.get("schema") != PLUGIN_SCHEMA:
        raise PluginError(f"schema 必须为 {PLUGIN_SCHEMA}")
    plugin_id = str(manifest.get("id") or "").strip()
    version = str(manifest.get("version") or "").strip()
    kind = str(manifest.get("kind") or "").strip()
    engine = str(manifest.get("engine") or "").strip()
    if not plugin_id or not version:
        raise PluginError("缺少 id 或 version")
    if kind not in ("bundle", "document", "sprite"):
        raise PluginError(f"未知 kind: {kind}")
    if engine not in ("pipeline", "python"):
        raise PluginError(f"未知 engine: {engine}")

    plugin_dir = manifest_path.resolve().parent
    entry_path: Path | None = None
    if engine == "python":
        entry_rel = str(manifest.get("entry") or "").strip()
        factory = str(manifest.get("factory") or "").strip()
        if not entry_rel or not factory:
            raise PluginError("Python 插件缺少 entry 或 factory")
        entry_path = (plugin_dir / entry_rel).resolve()
        try:
            entry_path.relative_to(plugin_dir)
        except ValueError as exc:
            raise PluginError("entry 必须位于插件目录内") from exc
        if not entry_path.is_file():
            raise PluginError(f"入口不存在: {entry_rel}")
    else:
        steps = manifest.get("steps")
        if not isinstance(steps, list) or not steps:
            raise PluginError("pipeline 插件缺少 steps")

    record = {
        "id": plugin_id,
        "version": version,
        "kind": kind,
        "engine": engine,
        "output": str(manifest.get("output") or "").strip(),
        "priority": int(manifest.get("priority") or 0),
        "manifest": manifest,
        "manifest_path": manifest_path.resolve(),
        "plugin_dir": plugin_dir,
        "entry_path": entry_path,
        "module": None,
        "driver": None,
    }
    record["digest"] = _digest_plugin(record)
    return record


def _load_registry() -> dict[str, Any]:
    global _CACHE
    if _CACHE is not None:
        return _CACHE

    records: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for root in _default_plugin_dirs():
        for manifest_path in _manifest_paths(root):
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
                if not isinstance(manifest, dict):
                    raise PluginError("清单根节点必须是对象")
                record = _normalize_record(manifest_path, manifest)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{manifest_path}: {exc}")
                continue
            records.setdefault(record["id"], record)

    _CACHE = {"records": records, "errors": errors}
    return _CACHE


def plugin_diagnostics() -> list[str]:
    return list(_load_registry()["errors"])


def adapter_fingerprint() -> str:
    """插件清单、驱动和宿主实现的联合指纹，用于缓存失效。"""
    registry = _load_registry()
    cached = registry.get("fingerprint")
    if cached:
        return cached
    h = hashlib.sha256()
    for name in ("cls_plugin_api.py", "cls_plugin_host.py", "cls_adapter.py"):
        path = Path(__file__).resolve().parent / name
        if path.is_file():
            h.update(name.encode("ascii"))
            h.update(path.read_bytes())
    for plugin_id in sorted(registry["records"]):
        rec = registry["records"][plugin_id]
        h.update(plugin_id.encode("utf-8"))
        h.update(rec["version"].encode("utf-8"))
        h.update(rec["digest"].encode("ascii"))
    fingerprint = "classic-adapter:1:" + h.hexdigest()[:32]
    registry["fingerprint"] = fingerprint
    return fingerprint


def _check_match(match: Any, head: bytes, size: int) -> int | None:
    if match is None:
        return 1
    if not isinstance(match, dict):
        raise PluginError("match 必须是对象")
    count = 0

    if "magic_hex" in match:
        if not head.startswith(bytes.fromhex(str(match["magic_hex"]))):
            return None
        count += 1
    if "magic_ascii" in match:
        if not head.startswith(str(match["magic_ascii"]).encode("ascii")):
            return None
        count += 1
    if "min_size" in match and size < int(match["min_size"]):
        return None
    if "max_size" in match and size > int(match["max_size"]):
        return None

    def check_rules(key: str, expected_type: str) -> int | None:
        nonlocal count
        rules = match.get(key)
        if rules is None:
            return 1
        if isinstance(rules, dict):
            rules = [rules]
        if not isinstance(rules, list):
            raise PluginError(f"match.{key} 必须是对象或数组")
        for rule in rules:
            if not isinstance(rule, dict):
                raise PluginError(f"match.{key} 项必须是对象")
            offset = int(rule.get("offset") or 0)
            if expected_type == "bytes_hex":
                want = bytes.fromhex(str(rule.get("value") or ""))
            elif expected_type == "bytes_ascii":
                want = str(rule.get("value") or "").encode("ascii")
            else:
                want = int(rule.get("value")).to_bytes(4, "little", signed=False)
            if offset < 0 or head[offset:offset + len(want)] != want:
                return None
            count += 1
        return 1

    for key, expected in (
        ("bytes_hex", "bytes_hex"),
        ("bytes_ascii", "bytes_ascii"),
        ("u32_le", "u32_le"),
    ):
        if check_rules(key, expected) is None:
            return None

    if "all" in match:
        sub = match["all"]
        if not isinstance(sub, list):
            raise PluginError("match.all 必须是数组")
        for item in sub:
            score = _check_match(item, head, size)
            if score is None:
                return None
            count += score
    return count


def _load_python_plugin(record: dict[str, Any]) -> tuple[types.ModuleType, Any]:
    if record.get("module") is not None:
        return record["module"], record["driver"]

    plugin_dir: Path = record["plugin_dir"]
    entry_path: Path = record["entry_path"]
    token = hashlib.sha1(
        (record["id"] + "@" + record["digest"]).encode("utf-8")
    ).hexdigest()[:16]
    package_name = f"_wztool_plugin_{token}"
    package = sys.modules.get(package_name)
    if package is None:
        package = types.ModuleType(package_name)
        package.__path__ = [str(plugin_dir)]  # type: ignore[attr-defined]
        package.__package__ = package_name
        package.__file__ = str(entry_path)
        sys.modules[package_name] = package
    if str(plugin_dir) not in sys.path:
        sys.path.append(str(plugin_dir))

    module_name = f"{package_name}.{entry_path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, entry_path)
    if spec is None or spec.loader is None:
        raise PluginError(f"无法加载插件模块: {entry_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001
        sys.modules.pop(module_name, None)
        raise PluginError(f"插件 {record['id']} 加载失败: {exc}") from exc

    factory_name = str(record["manifest"].get("factory") or "")
    factory = getattr(module, factory_name, None)
    if not callable(factory):
        raise PluginError(f"插件 {record['id']} 缺少工厂 {factory_name}")
    context = PluginContext(
        plugin_id=record["id"],
        version=record["version"],
        plugin_dir=plugin_dir,
        manifest=record["manifest"],
    )
    try:
        driver = factory(context)
    except Exception as exc:  # noqa: BLE001
        raise PluginError(f"插件 {record['id']} 初始化失败: {exc}") from exc
    record["module"] = module
    record["driver"] = driver
    return module, driver


def _select_plugin(
    kind: str,
    *,
    head: bytes,
    size: int,
    output: str = "",
    probe_payload: Any = None,
) -> dict[str, Any]:
    registry = _load_registry()
    candidates: list[tuple[int, dict[str, Any]]] = []
    errors = list(registry["errors"])
    for record in registry["records"].values():
        if record["kind"] != kind:
            continue
        if output and record["output"] != output:
            continue
        manifest = record["manifest"]
        try:
            match_count = _check_match(manifest.get("match"), head, size)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{record['id']}: {exc}")
            continue
        if match_count is None:
            continue

        score = record["priority"] * 100000 + match_count * 100
        probe_name = manifest.get("probe")
        if probe_name:
            try:
                module, _driver = _load_python_plugin(record)
                probe = getattr(module, str(probe_name), None)
                if not callable(probe):
                    raise PluginError(f"缺少探测函数 {probe_name}")
                context = PluginContext(
                    plugin_id=record["id"],
                    version=record["version"],
                    plugin_dir=record["plugin_dir"],
                    manifest=manifest,
                )
                result = probe(probe_payload, context)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{record['id']}: probe 失败: {exc}")
                continue
            if not result:
                continue
            try:
                score += int(result)
            except (TypeError, ValueError):
                score += 100
        candidates.append((score, record))

    if not candidates:
        detail = ("；" + "；".join(errors[:3])) if errors else ""
        raise PluginError(f"没有匹配的 {kind} 插件{detail}")
    candidates.sort(key=lambda item: (item[0], item[1]["id"]), reverse=True)
    return candidates[0][1]


def _resolve(value: Any, env: dict[str, Any]) -> Any:
    if isinstance(value, str) and value.startswith("$"):
        key = value[1:]
        if key not in env:
            raise PluginError(f"未定义变量 {value}")
        return env[key]
    if isinstance(value, list):
        return [_resolve(item, env) for item in value]
    if isinstance(value, dict) and len(value) == 1:
        op, arg = next(iter(value.items()))
        if op == "len":
            return len(_resolve(arg, env))
        if op in ("add", "sub", "mul", "div", "mod", "min", "max"):
            items = arg if isinstance(arg, list) else [arg]
            nums = [_as_int(_resolve(item, env), op) for item in items]
            if not nums:
                raise PluginError(f"表达式 {op} 缺少参数")
            if op == "add":
                return sum(nums)
            if op == "sub":
                if len(nums) == 1:
                    return -nums[0]
                value = nums[0]
                for num in nums[1:]:
                    value -= num
                return value
            if op == "mul":
                value = 1
                for num in nums:
                    value *= num
                return value
            if op == "div":
                value = nums[0]
                for num in nums[1:]:
                    value //= num
                return value
            if op == "mod":
                return nums[0] % nums[1]
            if op == "min":
                return min(nums)
            return max(nums)
    return value


def _as_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PluginError(f"{label} 需要整数，得到 {type(value).__name__}")
    return value


def _read_exact(base, offset: int, length: int) -> bytes:
    if offset < 0 or length < 0:
        raise PluginError("文件切片越界")
    base.seek(offset)
    data = base.read(length)
    if len(data) != length:
        raise PluginError("文件被截断")
    return data


def _hash_file(base, offset: int, length: int) -> bytes:
    if offset < 0 or length < 0:
        raise PluginError("哈希范围无效")
    base.seek(offset)
    h = hashlib.sha256()
    remaining = length
    while remaining:
        chunk = base.read(min(1024 * 1024, remaining))
        if not chunk:
            raise PluginError("哈希范围超出文件末尾")
        h.update(chunk)
        remaining -= len(chunk)
    return h.digest()


def _unpad_pkcs7(data: bytes) -> bytes:
    if not data:
        raise BundleFormatError("AES 解密结果为空")
    pad = data[-1]
    if not 1 <= pad <= 16 or data[-pad:] != bytes([pad]) * pad:
        raise BundleFormatError("AES PKCS#7 填充无效")
    return data[:-pad]


def _run_bundle_pipeline(record: dict[str, Any], base, file_size: int) -> BundleTransform:
    env: dict[str, Any] = {"file_size": file_size}
    for index, raw_step in enumerate(record["manifest"]["steps"]):
        if not isinstance(raw_step, dict):
            raise PluginError(f"{record['id']} steps[{index}] 必须是对象")
        step = raw_step
        op = str(step.get("op") or "")
        try:
            if op == "output_original":
                return BundleTransform(original=True)
            if op == "output_bundle":
                prefix = _resolve(step.get("prefix"), env)
                suffix_offset = _as_int(_resolve(step.get("suffix_offset"), env), "suffix_offset")
                if not isinstance(prefix, (bytes, bytearray)):
                    raise PluginError("prefix 必须是字节串")
                if not 0 <= suffix_offset <= file_size:
                    raise PluginError("suffix_offset 超出文件范围")
                return BundleTransform(bytes(prefix), suffix_offset, False)

            if op in ("read_uint32", "read_uint64"):
                offset = _as_int(_resolve(step.get("offset"), env), "offset")
                width = 4 if op == "read_uint32" else 8
                data = _read_exact(base, offset, width)
                env[str(step["out"])] = int.from_bytes(data, str(step.get("endian") or "little"))
                continue
            if op == "slice":
                offset = _as_int(_resolve(step.get("offset"), env), "offset")
                length = _as_int(_resolve(step.get("length"), env), "length")
                env[str(step["out"])] = _read_exact(base, offset, length)
                continue
            if op == "sha256":
                if "data" in step:
                    data = _resolve(step["data"], env)
                    if not isinstance(data, (bytes, bytearray)):
                        raise PluginError("sha256.data 必须是字节串")
                    digest = hashlib.sha256(bytes(data)).digest()
                else:
                    offset = _as_int(_resolve(step.get("offset"), env), "offset")
                    length = _as_int(_resolve(step.get("length"), env), "length")
                    digest = _hash_file(base, offset, length)
                env[str(step["out"])] = digest
                continue
            if op == "copy":
                env[str(step["out"])] = _resolve(step.get("value"), env)
                continue
            if op == "concat":
                parts = _resolve(step.get("parts"), env)
                if not isinstance(parts, list) or not all(isinstance(x, (bytes, bytearray)) for x in parts):
                    raise PluginError("concat.parts 必须是字节串数组")
                env[str(step["out"])] = b"".join(bytes(x) for x in parts)
                continue
            if op == "aes_cbc_pkcs7_decrypt":
                data = _resolve(step.get("data"), env)
                key = _resolve(step.get("key"), env)
                iv = _resolve(step.get("iv"), env)
                if not isinstance(data, (bytes, bytearray)) or not isinstance(key, (bytes, bytearray)) or not isinstance(iv, (bytes, bytearray)):
                    raise PluginError("AES 参数必须是字节串")
                if len(key) != 32 or len(iv) != 16 or len(data) % 16:
                    raise PluginError("AES-256-CBC 需要 32B key、16B IV 和 16B 对齐密文")
                try:
                    from Crypto.Cipher import AES
                except ImportError as exc:
                    raise PluginError("缺少 pycryptodome") from exc
                env[str(step["out"])] = _unpad_pkcs7(
                    AES.new(bytes(key), AES.MODE_CBC, bytes(iv)).decrypt(bytes(data))
                )
                continue
            if op in ("gzip_decompress", "zlib_decompress"):
                data = _resolve(step.get("data"), env)
                if not isinstance(data, (bytes, bytearray)):
                    raise PluginError(f"{op}.data 必须是字节串")
                import gzip
                import zlib
                env[str(step["out"])] = (
                    gzip.decompress(bytes(data)) if op == "gzip_decompress"
                    else zlib.decompress(bytes(data))
                )
                continue
            if op == "assert_equal":
                left = _resolve(step.get("left"), env)
                right = _resolve(step.get("right"), env)
                if left != right:
                    raise BundleFormatError(str(step.get("message") or f"{left!r} != {right!r}"))
                continue
            if op == "assert_prefix":
                value = _resolve(step.get("value"), env)
                prefix = bytes.fromhex(str(step.get("prefix_hex") or ""))
                if not isinstance(value, (bytes, bytearray)) or not value.startswith(prefix):
                    raise BundleFormatError(str(step.get("message") or "前缀不匹配"))
                continue
            raise PluginError(f"未知操作 {op}")
        except PluginError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise PluginError(f"{record['id']} steps[{index}] {op} 失败: {exc}") from exc
    raise PluginError(f"{record['id']} steps 没有产生 output")


class _JoinedBundleStream(io.RawIOBase):
    """解密前缀 + 原文件尾部组成的可寻址只读流。"""

    def __init__(self, prefix: bytes, base, base_offset: int, base_size: int, name: str):
        super().__init__()
        self._prefix = prefix
        self._base = base
        self._base_offset = base_offset
        self._base_size = base_size
        self._pos = 0
        self._total = len(prefix) + base_size
        self.name = name

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            pos = offset
        elif whence == io.SEEK_CUR:
            pos = self._pos + offset
        elif whence == io.SEEK_END:
            pos = self._total + offset
        else:
            raise ValueError("invalid whence")
        if pos < 0:
            raise ValueError("negative seek position")
        self._pos = pos
        return pos

    def readinto(self, buffer) -> int:
        view = memoryview(buffer).cast("B")
        want = len(view)
        if want == 0 or self._pos >= self._total:
            return 0
        written = 0
        prefix_left = max(0, len(self._prefix) - self._pos)
        if prefix_left:
            take = min(want, prefix_left)
            start = self._pos
            view[:take] = self._prefix[start:start + take]
            self._pos += take
            written += take
        if written < want:
            rel = self._pos - len(self._prefix)
            self._base.seek(self._base_offset + rel)
            chunk = self._base.read(want - written)
            if chunk:
                view[written:written + len(chunk)] = chunk
                self._pos += len(chunk)
                written += len(chunk)
        return written


def _load_unity(transform: BundleTransform, path: Path, source_dir: Path | None, base, size: int):
    import UnityPy

    if transform.original:
        return UnityPy.load(str(path))
    if not 0 <= transform.suffix_offset <= size:
        raise BundleFormatError("驱动返回的 suffix_offset 超出文件范围")
    stream = _JoinedBundleStream(
        transform.prefix,
        base,
        transform.suffix_offset,
        size - transform.suffix_offset,
        str(path),
    )
    return UnityPy.load(stream, path=str(source_dir if source_dir is not None else path.parent))


def open_bundle(path: str | Path, *, source_dir: str | Path | None = None):
    """按清单匹配并打开 bundle，返回 UnityPy Environment。"""
    path = Path(path)
    if not path.is_file():
        raise BundleFormatError(f"bundle 不存在: {path}")
    size = path.stat().st_size
    with path.open("rb") as base:
        head = base.read(256)
        record = _select_plugin("bundle", head=head, size=size)
        if record["engine"] == "pipeline":
            transform = _run_bundle_pipeline(record, base, size)
            return _load_unity(transform, path, Path(source_dir) if source_dir else None, base, size)

        _module, driver = _load_python_plugin(record)
        context = PluginContext(
            plugin_id=record["id"],
            version=record["version"],
            plugin_dir=record["plugin_dir"],
            manifest=record["manifest"],
        )
        result = driver.open(path, context)
        if isinstance(result, BundleTransform):
            return _load_unity(result, path, Path(source_dir) if source_dir else None, base, size)
        if isinstance(result, (bytes, bytearray)):
            import UnityPy
            return UnityPy.load(bytes(result))
        if result is not None and hasattr(result, "objects"):
            return result
        import UnityPy
        return UnityPy.load(result)


def _decode_with_plugin(kind: str, raw: bytes, *, output: str):
    registry = _load_registry()
    record = _select_plugin(
        kind,
        head=raw[:256],
        size=len(raw),
        output=output,
        probe_payload=raw,
    )
    if record["engine"] != "python":
        raise PluginError(f"{kind} 插件目前需要 Python 驱动")
    _module, driver = _load_python_plugin(record)
    context = PluginContext(
        plugin_id=record["id"],
        version=record["version"],
        plugin_dir=record["plugin_dir"],
        manifest=record["manifest"],
    )
    return driver.decode(raw, context), record


def decode_document(raw: bytes, *, output: str) -> dict[str, Any]:
    """解析 WZJS 等文档，返回统一 MapDocument。"""
    result, _record = _decode_with_plugin("document", raw, output=output)
    if not isinstance(result, dict) or not all(k in result for k in ("root_path", "nodes", "extra_paths")):
        raise PluginError("文档驱动返回值不符合 MapDocument 结构")
    return result


def decode_sprite(raw: bytes, *, output: str = "sprite_descriptor") -> dict[str, Any]:
    """解析 spritesheet 描述符，返回统一 SpriteDescriptor。"""
    result, _record = _decode_with_plugin("sprite", raw, output=output)
    if not isinstance(result, dict) or not all(k in result for k in ("name", "wzpath", "frames", "inlinks")):
        raise PluginError("Sprite 驱动返回值不符合 SpriteDescriptor 结构")
    return result


def plugin_state() -> dict[str, Any]:
    registry = _load_registry()
    return {
        "fingerprint": adapter_fingerprint(),
        "plugins": [
            {
                "id": rec["id"],
                "version": rec["version"],
                "kind": rec["kind"],
                "engine": rec["engine"],
                "output": rec["output"],
                "path": str(rec["manifest_path"]),
            }
            for rec in sorted(registry["records"].values(), key=lambda x: x["id"])
        ],
        "errors": list(registry["errors"]),
    }


__all__ = [
    "adapter_fingerprint",
    "open_bundle",
    "decode_document",
    "decode_sprite",
    "plugin_state",
    "plugin_diagnostics",
    "reload_plugins",
]
