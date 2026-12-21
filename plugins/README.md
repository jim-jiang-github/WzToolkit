# WzToolkit Classic 客户端插件

每个插件是 `plugins` 下的一个目录，至少包含 `manifest.json`。

```text
plugins/
  my-plugin/
    manifest.json
    driver.py       # engine=python 时需要
```

外部插件放在 `wztool.exe` 同级的 `plugins` 目录，优先于程序内置插件。
也可以把目录路径写进环境变量 `WZTOOL_PLUGIN_DIR`，多个路径用系统路径分隔符连接。
替换或新增插件后重启程序即可生效。

## 通用清单字段

```json
{
  "schema": 1,
  "id": "vendor.format.v1",
  "version": "1.0.0",
  "kind": "bundle",
  "priority": 100,
  "engine": "pipeline"
}
```

- `kind`：`bundle`、`document` 或 `sprite`
- `output`：文档和描述符插件使用，例如 `wzjs_map`、`sprite_descriptor`
- `priority`：同世代格式的优先级，高者优先
- `engine`：`pipeline` 或 `python`

## pipeline 插件

`pipeline` 适合文件头、哈希、AES、压缩和拼接等固定操作。
内置的 GUPS AES 解密清单见 `cls-bundle-gups-aes-v1/manifest.json`。

当前支持的操作：

- `read_uint32`、`read_uint64`
- `slice`、`concat`、`copy`
- `sha256`
- `aes_cbc_pkcs7_decrypt`
- `gzip_decompress`、`zlib_decompress`
- `assert_equal`、`assert_prefix`
- `output_bundle`、`output_original`

表达式支持 `$变量`、`add`、`sub`、`mul`、`div`、`mod`、`min`、`max`、`len`。
内置变量 `$file_size` 表示原始文件大小。

## Python 插件

```json
{
  "schema": 1,
  "id": "vendor.wzjs.v7",
  "version": "1.0.0",
  "kind": "document",
  "output": "wzjs_map",
  "priority": 110,
  "engine": "python",
  "entry": "driver.py",
  "factory": "create_driver",
  "probe": "probe"
}
```

`factory(context)` 返回驱动器对象：

- `bundle`：`open(path, context)`
- `document`：`decode(raw, context)`，返回统一 `MapDocument`
- `sprite`：`decode(raw, context)`，返回统一 `SpriteDescriptor`

清单声明了 `probe` 时，模块中的 `probe(payload, context)` 返回正整数表示匹配，返回 `None` 或 `False` 表示不匹配。

公共数据模型和协议定义在 `vendor/cls_plugin_api.py`。
