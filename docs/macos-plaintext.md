# macOS 微信 4.x 明文导出与离线语音

输入是一份已获授权、停止写入的明文 SQLite 导出。准备一份只含该账号的目录。消息分片名为 `message_N.db`，可选媒体分片为 `media_N.db`。分片可放在目录根部或其 `message/`、`media/` 子目录。已有同名 `-wal` 须与主文件一起保留。程序在私有临时目录验证副本并交给 SQLite 打开，源目录保持只读。短 WAL 头使用主库，尾帧截断时保留此前的完整提交。校验失败、待回滚日志或复制期间发生修改时会报错。各分片应来自同一静态导出。

## 安装与升级

需要 Python 3.10+。在个人 fork 的克隆中安装到独立环境。已有克隆可在干净的 `main` 上先运行 `git pull --ff-only origin main`，再运行安装命令。

```sh
git clone https://github.com/koi646/wechat-cli.git
cd wechat-cli
python3 -m venv .venv
.venv/bin/python -m pip install .
```

下表列出识别时才需要的依赖。已有转文字、持久化缓存和文本检索可以独立运行。

| 输入或操作 | 本机依赖 |
| --- | --- |
| WAV、AIFF、Ogg、FLAC、MP3 | `ffmpeg`，输出 16 kHz 单声道 PCM |
| `#!OPUS_RAW_V1` | libopus 动态库，按 16 字节头及 uint16 小端长度逐帧解码 |
| `0x02 + #!SILK_V3` | 在同一虚拟环境执行 `.venv/bin/python -m pip install pilk` |
| 离线识别 | whisper.cpp 的 `whisper-cli` 在 PATH 中，可读取的本地 GGML `.bin` 模型 |

Homebrew 对应的软件包为 `ffmpeg`、`opus`、`whisper-cpp`。需要时手动安装。SILK Python 扩展从源码安装时需要 C 编译工具。此 fork 的功能通过上述源码安装提供。

## 准备模型

中文或中英混合语音请选择多语言模型，例如 `ggml-base.bin`。普通话合成样本使用多语言 `ggml-small.bin` 验收。英文样本使用 `ggml-tiny.en.bin`。下载是独立的手动准备步骤。先核对发布方的文件名与 SHA-256，再将模型绝对路径传给 CLI。GGUF 文件不能用于这个接口。

例如，以下命令下载并校验用于**英文测试**的小模型。请在自己的模型目录中运行。[模型与校验值](https://huggingface.co/ggerganov/whisper.cpp/blob/main/ggml-tiny.en.bin) · [多语言模型](https://huggingface.co/ggerganov/whisper.cpp/blob/main/ggml-base.bin)

```sh
curl -fL https://huggingface.co/ggerganov/whisper.cpp/resolve/80da2d8/ggml-tiny.en.bin -o ggml-tiny.en.bin
echo '921e4cf8686fdd993dcd081a5da5b6c365bfde1162e72b08d75ac75289920b1f  ggml-tiny.en.bin' | shasum -a 256 -c -
```

## 查询、导入与回填

`--plaintext-dir` 与 `--account` 也可通过下面的环境变量设置。账号标识由使用者指定。同一账号的不同导出沿用同一标识，不同账号指定不同值。会话参数使用导出内的 `user_name`。时间为本机时区，日期形式的结束时间包含当天。

```sh
export WECHAT_CLI_PLAINTEXT_DIR="/path/to/static-export"
export WECHAT_CLI_ACCOUNT="demo-account"
export WECHAT_CLI_MODEL="/path/to/ggml-base.bin"

.venv/bin/wechat-cli history demo-room --type voice --limit 3 --offset 0
.venv/bin/wechat-cli search "公园" --chat demo-room --type voice --limit 20
.venv/bin/wechat-cli export demo-room --start-time 2026-01-01 --end-time 2026-01-31 --output january.md

.venv/bin/wechat-cli voice-import demo-room s:101 /path/to/voice.wav
.venv/bin/wechat-cli voice-backfill demo-room --start-time 2026-01-01 --end-time 2026-01-02
```

- `history`、`export` 和 `search` 仅对**本页实际返回**的语音按需识别。先检查导出内 protobuf `packed_info_data` 的字段 5 → 2（UTF-8），再复用持久化文本。两者均缺失时才取本地音频并调用 `whisper-cli`。识别成功后缓存。启动、导入、分页跳过和关键词未命中均不运行 ASR。
- `search` 检索消息正文、现成转文字和已缓存转写。首次遇到无文字的语音，仅凭其语音内容无法命中关键词。可先查看该条历史，或显式回填目标会话和时间段，再检索。结果在去重和筛选后分页。跨分片重复消息只计一次。
- 语音转写支持常见简繁体双向检索。例如“公园”“公園”均可找到“在公園见面”，“雨伞”“雨傘”均可找到“带好雨伞”。源码安装包含 OpenCC 及本地词典。匹配时会比较原文和简体化后的转写，输出保留原字形。已有转写缓存可直接复用，无需重建。此功能不纠正同音字。
- `voice-import` 使用输出中的稳定标识，如 `s:101` 或 `l:message_0.db:5`，只关联本地音频副本。编号对应多条不同时间的语音时拒绝关联。显式导入的音频优先于媒体分片。更换音频会使对应的旧 ASR 文本失效。
- 媒体匹配要求同一媒体分片内的 `VoiceInfo.chat_name_id` 与 `Name2Id.rowid` 对应，并校验会话、服务端消息 ID 和消息时间。只有同编号分片且存在明确的 `msg_local_id` 时才可用本地消息 ID 匹配。相互冲突的候选会报错。
- 模型缺失、音频冲突或识别失败时保留原始消息，错误见 JSON 的 `failures` 或导出的标准错误。补齐输入后可重试。已有文本在没有模型时仍可查询。`voice-backfill` 同时要求会话与起止时间，部分失败返回非零状态。普通查询不会在后台遍历识别。

## 缓存管理

缓存位于 `~/.cache/wechat-cli/plaintext/voice.sqlite3`。在 macOS 上目录权限为 `0700`，数据库为 `0600`。缓存中包含账号、会话、稳定消息标识、消息时间、转写、来源、模型文件名、更新时间和显式导入的音频副本。请按聊天内容的敏感程度保管。并发查询会等待正在写入的识别，随后复用结果。

可用下面的只读查询查看各账号的来源和数量。需要清空时，退出使用该缓存的 CLI 进程，再删除上述专用 `plaintext` 缓存目录。清空会同时移除其中所有账号的转写和导入音频，下次查询时可重新生成或重新关联。

```sh
sqlite3 -readonly "$HOME/.cache/wechat-cli/plaintext/voice.sqlite3" \
  'SELECT account, source, model, count(*) FROM voices GROUP BY account, source, model'
```

本机验证使用合成的 SQLite、WAL、Opus、SILK 以及英文和普通话语音。微信 4.2.1 真实导出及其原始报错尚未验收。
