"""Explicit operations for voice messages (encrypted and plaintext modes)."""
from pathlib import Path

import click

from ..core.messages import iter_chat_voice_rows, parse_time_range, resolve_chat_context
from ..core.plain_export import PlainExport
from ..output.formatter import output_json


@click.command('voice-import')
@click.argument('chat')
@click.argument('message_id')
@click.argument('audio', type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.pass_obj
def voice_import(app, chat, message_id, audio):
    """Associate AUDIO with a voice in CHAT using its displayed MESSAGE_ID."""
    if isinstance(app, PlainExport):
        keys = {(app.account, chat, message_id, row['create_time'])
                for row, shard, _, _ in app.rows([chat], None, None, (34,))
                if app.message_id(row, shard) == message_id}
        target_cache = app.cache
    else:
        chat_ctx = resolve_chat_context(chat, app.msg_db_keys, app.cache, app.decrypted_dir)
        if not chat_ctx:
            raise click.ClickException(f'找不到聊天对象: {chat}')
        if not chat_ctx['db_path']:
            raise click.ClickException(f"找不到 {chat_ctx['display_name']} 的消息记录")
        keys = {app.voice.key_for(username, row, shard)
                for row, shard, username in iter_chat_voice_rows(chat_ctx)
                if app.voice.message_id(row, shard) == message_id}
        target_cache = app.voice.cache
    if len(keys) != 1:
        raise click.ClickException('expected one matching voice message and timestamp')
    try:
        target_cache.import_audio(keys.pop(), audio.read_bytes())
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo('Audio associated')


@click.command('voice-backfill')
@click.argument('chat')
@click.option('--start-time', required=True)
@click.option('--end-time', required=True)
@click.pass_obj
def voice_backfill(app, chat, start_time, end_time):
    """Backfill voice transcripts only for CHAT and the inclusive time interval."""
    try:
        start, end = parse_time_range(start_time, end_time)
        if start is None or end is None:
            raise ValueError('both time bounds are required')
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    matched = 0
    failures = []
    if isinstance(app, PlainExport):
        for row, shard, _, _ in app.rows([chat], start, end, (34,)):
            key = (app.account, chat, app.message_id(row, shard), row['create_time'])
            matched += 1
            _, problem = app.transcript(key, row, shard, chat)
            if problem:
                failures.append(f'{key[2]}: {problem}')
    else:
        chat_ctx = resolve_chat_context(chat, app.msg_db_keys, app.cache, app.decrypted_dir)
        if not chat_ctx:
            raise click.ClickException(f'找不到聊天对象: {chat}')
        if not chat_ctx['db_path']:
            raise click.ClickException(f"找不到 {chat_ctx['display_name']} 的消息记录")
        for row, shard, username in iter_chat_voice_rows(chat_ctx, start_ts=start, end_ts=end):
            key = app.voice.key_for(username, row, shard)
            matched += 1
            _, problem = app.voice.transcript(key, row, shard, username)
            if problem:
                failures.append(f'{key[2]}: {problem}')
    output_json(dict(matched=matched, succeeded=matched - len(failures), failures=failures))
    if failures:
        raise click.ClickException('some transcripts are unavailable; retry after correcting the input')
