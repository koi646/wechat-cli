"""wechat-cli 入口"""

import sys

import click

from .core.context import AppContext

_VERSION = "0.3.0"


@click.group()
@click.version_option(version=_VERSION, prog_name="wechat-cli")
@click.option("--config", "config_path", default=None, envvar="WECHAT_CLI_CONFIG",
              help="config.json 路径（默认自动查找）")
@click.option('--plaintext-dir', envvar='WECHAT_CLI_PLAINTEXT_DIR', type=click.Path(file_okay=False, exists=True), help='授权的静态明文导出目录')
@click.option('--account', envvar='WECHAT_CLI_ACCOUNT', help='明文导出的账号标识')
@click.option('--model', envvar='WECHAT_CLI_MODEL', type=click.Path(dir_okay=False), help='本地 whisper.cpp ggml .bin 模型（推荐 ggml-large-v3-turbo-q5_0.bin）')
@click.option('--whisper-cli', 'whisper_cli', envvar='WECHAT_CLI_WHISPER_CLI', default=None, help='本地 whisper-cli 可执行文件路径')
@click.option('--voice-lang', 'voice_lang', envvar='WECHAT_CLI_VOICE_LANG', default=None, help='离线语音识别语言（默认 auto，中文场景推荐 zh）')
@click.pass_context
def cli(ctx, config_path, plaintext_dir, account, model, whisper_cli, voice_lang):
    """WeChat CLI — 查询微信消息、联系人等数据

    \b
    使用示例:
      wechat-cli init --keys ~/.wx-cli/all_keys.json   # 导入已有有效密钥
      wechat-cli sessions                            # 最近会话列表
      wechat-cli sessions --limit 10                 # 最近 10 个会话
      wechat-cli history "张三" --limit 20          # 查看张三的最近 20 条消息
      wechat-cli history "AI交流群" --start-time "2026-04-01"  # 指定时间范围
      wechat-cli search "Claude" --chat "AI交流群"   # 在指定群里搜索关键词
      wechat-cli search "你好" --limit 50           # 全局搜索
      wechat-cli contacts --query "李"              # 搜索联系人
      wechat-cli new-messages                       # 获取增量新消息
    """
    if plaintext_dir is not None:
        from .core.plain_export import PlainExport
        if not account or not account.strip() or config_path:
            raise click.UsageError('明文模式需要 --account，不能同时指定 --config')
        if ctx.invoked_subcommand not in ('history', 'search', 'export', 'voice-backfill', 'voice-import'):
            raise click.UsageError('此命令不支持明文导出')
        try:
            ctx.obj = PlainExport(plaintext_dir, account, model, whisper_cli=whisper_cli, language=voice_lang)
        except (OSError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        ctx.call_on_close(ctx.obj.close)
        return
    if account is not None:
        raise click.UsageError('使用 --account 时请同时指定 --plaintext-dir')
    # init/keys/version 命令不需要 AppContext
    if ctx.invoked_subcommand in ("init", "keys", "version") or ctx.invoked_subcommand is None:
        return

    try:
        ctx.obj = AppContext(config_path, model=model, whisper_cli=whisper_cli, voice_lang=voice_lang)
        ctx.call_on_close(ctx.obj.close)
    except FileNotFoundError as e:
        click.echo(str(e), err=True)
        sys.exit(1)
    except Exception as e:
        click.echo(f"初始化失败: {e}", err=True)
        sys.exit(1)


# 注册子命令
from .commands.init import init
from .commands.keys import keys
from .commands.sessions import sessions
from .commands.history import history
from .commands.search import search
from .commands.contacts import contacts
from .commands.new_messages import new_messages
from .commands.members import members
from .commands.export import export
from .commands.stats import stats
from .commands.unread import unread
from .commands.favorites import favorites
from .commands.voice import voice_backfill, voice_import

cli.add_command(init)
cli.add_command(keys)
cli.add_command(sessions)
cli.add_command(voice_import)
cli.add_command(voice_backfill)
cli.add_command(history)
cli.add_command(search)
cli.add_command(contacts)
cli.add_command(new_messages)
cli.add_command(members)
cli.add_command(export)
cli.add_command(stats)
cli.add_command(unread)
cli.add_command(favorites)


if __name__ == "__main__":
    cli()
