# macOS 微信 4.x 自动解密、明文导出与离线语音

本指南涵盖两种只读查询模式下的离线语音懒识别、持久化缓存与 OpenCC 简繁检索：

1. **常规加密库模式（推荐）**：读取 `~/.wechat-cli/config.json` 与 `~/.wechat-cli/all_keys.json`，按需只读解密微信 4.x（含 macOS 微信 4.2.1 的 4 MiB WAL 与旧 checkpoint 尾帧）数据库副本到 `~/.cache/wechat-cli/<namespace>/`，绝不修改微信原库、`-wal` 或微信 App。
2. **静态明文导出模式（`--plaintext-dir`）**：读取已获授权、停止写入的明文 SQLite 导出目录。消息分片名为 `message_N.db`，可选媒体分片为 `media_N.db`（可放在目录根部或 `message/`、`media/` 子目录），已有同名 `-wal` 须与主文件一起保留。程序在私有临时目录验证副本并交给 SQLite 只读打开，源目录保持只读。

## 安装与升级

需要 Python 3.10+。在个人 fork 的克隆中安装到独立虚拟环境，不影响已安装的全局 npm 版 `wechat-cli`。已有克隆可在干净的 `main` 上先运行 `git pull --ff-only origin main`，再重新安装。

```sh
git clone https://github.com/koi646/wechat-cli.git
cd wechat-cli
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[voice]'
.venv/bin/wechat-cli --version
```

下表列出识别时才需要的依赖。已有转文字、持久化缓存和文本检索可以独立运行。

| 输入或操作 | 本机依赖 |
| --- | --- |
| WAV、AIFF、Ogg、FLAC、MP3 | `ffmpeg`，输出 16 kHz 单声道 PCM |
| `#!OPUS_RAW_V1` | `libopus` 动态库（macOS 自动检测 Homebrew `/opt/homebrew/lib` 与 `/usr/local/lib`） |
| `0x02 + #!SILK_V3` | Python 扩展 `pilk`（安装 `.[voice]` 或 `.venv/bin/python -m pip install pilk`） |
| 离线识别 | whisper.cpp 的 `whisper-cli`（在 PATH 中或显式配置路径）与本地 GGML `.bin` 模型 |

Homebrew 对应的软件包为 `ffmpeg`、`opus`、`whisper-cpp`。SILK Python 扩展从源码安装时需要 C 编译工具。

## 准备模型与配置

默认推荐统一使用多语言量化 GGML `.bin` 模型 `ggml-large-v3-turbo-q5_0.bin`，兼顾中文及中英混合语音的识别准确率与本地推理速度。下载是独立的手动准备步骤，请先核对发布方的文件名与 SHA-256。GGUF 文件不兼容 `whisper-cli`。

[ggml-large-v3-turbo-q5_0.bin（默认推荐模型页面）](https://huggingface.co/ggerganov/whisper.cpp/blob/main/ggml-large-v3-turbo-q5_0.bin)

```sh
mkdir -p ~/.cache/whisper
curl -fL https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin -o ~/.cache/whisper/ggml-large-v3-turbo-q5_0.bin
echo '394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2  ggml-large-v3-turbo-q5_0.bin' | (cd ~/.cache/whisper && shasum -a 256 -c -)
```

模型、工具路径和识别语言按 **CLI 参数 > 环境变量 > `config.json` > 默认值** 生效：

| 配置项 | CLI 全局选项 | 环境变量 | `config.json` 字段 | 默认值 |
| --- | --- | --- | --- | --- |
| GGML `.bin` 模型路径 | `--model` | `WECHAT_CLI_MODEL` | `voice_model` | 无（优雅降级） |
| `whisper-cli` 路径 | `--whisper-cli` | `WECHAT_CLI_WHISPER_CLI` | `whisper_cli` | `whisper-cli` |
| 识别语言 | `--voice-lang` | `WECHAT_CLI_VOICE_LANG` | `voice_language` | `auto`（中文场景推荐 `zh`） |

中文场景建议显式配置 `"voice_language": "zh"`（或 `WECHAT_CLI_VOICE_LANG="zh"` / `--voice-lang zh`），以提升中文短语音的识别稳定性；未指定时 CLI 仍以 `auto` 作为回退默认值。

`~/.wechat-cli/config.json` 示例（仅展示新增的可选语音字段）：

```json
{
  "db_dir": "/path/to/db_storage",
  "keys_file": "/path/to/all_keys.json",
  "voice_model": "~/.cache/whisper/ggml-large-v3-turbo-q5_0.bin",
  "whisper_cli": "whisper-cli",
  "voice_language": "zh"
}
```

## 常规加密库模式：查询、回填与导入

确保 `~/.wechat-cli/config.json` 与 `~/.wechat-cli/all_keys.json` 已就绪（可通过 `.venv/bin/wechat-cli keys check` 只读验证覆盖率）：

```sh
export WECHAT_CLI_MODEL="$HOME/.cache/whisper/ggml-large-v3-turbo-q5_0.bin"
export WECHAT_CLI_VOICE_LANG="zh"

# 常规会话、联系人与历史查询（兼容微信 4.2.1 WAL）
.venv/bin/wechat-cli sessions --limit 10
.venv/bin/wechat-cli contacts --query "张三"
.venv/bin/wechat-cli history "张三" --type voice --limit 5

# 检索正文、微信已有转文字与本地已缓存语音（OpenCC 简繁双向匹配，不触发全量 ASR）
.venv/bin/wechat-cli search "公园" --chat "张三" --type voice
.venv/bin/wechat-cli search "公園" --type voice --limit 20

# 导出聊天记录（自动附带已有/按需识别的语音转写）
.venv/bin/wechat-cli export "张三" --start-time 2026-12-01 --end-time 2026-12-31 --output chat.md

# 显式按会话与时间段回填语音转写，或手动关联本地音频
.venv/bin/wechat-cli voice-backfill "张三" --start-time 2026-12-14 --end-time 2026-12-14
.venv/bin/wechat-cli voice-import "张三" s:101 /path/to/voice.wav
```

## 明文导出模式（向下兼容）

`--plaintext-dir` 与 `--account` 也可通过环境变量设置。账号标识由使用者指定；同一账号的不同导出沿用同一标识，不同账号指定不同值。会话参数使用导出内的 `user_name`。

```sh
export WECHAT_CLI_PLAINTEXT_DIR="/path/to/static-export"
export WECHAT_CLI_ACCOUNT="demo-account"
export WECHAT_CLI_MODEL="$HOME/.cache/whisper/ggml-large-v3-turbo-q5_0.bin"
export WECHAT_CLI_VOICE_LANG="zh"

.venv/bin/wechat-cli history demo-room --type voice --limit 3 --offset 0
.venv/bin/wechat-cli search "公园" --chat demo-room --type voice --limit 20
.venv/bin/wechat-cli export demo-room --start-time 2026-01-01 --end-time 2026-01-31 --output january.md

.venv/bin/wechat-cli voice-import demo-room s:101 /path/to/voice.wav
.venv/bin/wechat-cli voice-backfill demo-room --start-time 2026-01-01 --end-time 2026-01-02
```

## 懒识别策略与检索规则

- `history`、`export` 和 `search` 仅对**本次实际返回**的语音消息按需触发识别，绝不对整库或分页跳过的消息做后台全量识别。
- 识别优先级：
  1. 消息表 `packed_info_data` 中的微信已有转文字缓存（Protobuf `field 5 -> field 2` UTF-8 文本）；
  2. 本地持久化语音缓存（`voice.sqlite3`）；
  3. 上述两者均无时，才按需从解密后的 `media_*.db`（`VoiceInfo` + `Name2Id`）或 `voice-import` 导入的本地音频提取原始语音，解码为 16 kHz 单声道 WAV，调用本机 `whisper-cli` 识别并写入缓存。
- `search` 同时检索正文、微信已有转文字和本地已缓存的语音转写（支持 OpenCC 简繁双向匹配，例如搜索“公园”或“公園”均可命中“在公園见面”，输出保留原字形），但不会为了关键词扫描而对未缓存语音触发 ASR。
- 未配置模型、模型格式不符、音频缺失或识别失败时优雅降级：已有转文字和本地缓存仍可正常显示和检索，未转写语音保留原样（含稳定标识 `s:<server_id>` 或 `l:<shard>:<local_id>`），并在 JSON `failures`、文本模式或 `export` 的 `stderr` 给出明确提示。

## 缓存管理

- 常规加密库模式语音缓存：`~/.cache/wechat-cli/voice/voice.sqlite3`（按 `db_dir` 摘要隔离账号，密钥轮换后缓存仍可复用）。
- 明文导出模式语音缓存：`~/.cache/wechat-cli/plaintext/voice.sqlite3`。
- 解密数据库只读副本缓存：`~/.cache/wechat-cli/<namespace>/`。
- 目录权限固定为 `0700`，缓存文件权限固定为 `0600`，拒绝符号链接并校验属主。并发查询通过 SQLite 事务锁串行去重。

查看本地语音缓存统计（只读）：

```sh
sqlite3 -readonly "$HOME/.cache/wechat-cli/voice/voice.sqlite3" \
  'SELECT account, source, model, count(*) FROM voices GROUP BY account, source, model'
```

需要清空时，退出正在运行的 CLI 进程，直接删除对应的 `~/.cache/wechat-cli/voice/` 或 `~/.cache/wechat-cli/plaintext/` 目录即可，下次查询将按需重建。
