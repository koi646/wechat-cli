"""Explicit operations for authorized plaintext voice messages."""
from pathlib import Path

import click

from ..core.messages import parse_time_range
from ..output.formatter import output_json


@click.command('voice-import')
@click.argument('chat')
@click.argument('message_id')
@click.argument('audio', type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.pass_obj
def voice_import(app, chat, message_id, audio):
    """Associate AUDIO with a voice in CHAT using its displayed MESSAGE_ID."""
    keys = {(app.account, chat, message_id, row['create_time'])
            for row, shard, _, _ in app.rows([chat], None, None, (34,))
            if app.message_id(row, shard) == message_id}
    if len(keys) != 1:
        raise click.ClickException('expected one matching voice message and timestamp')
    try:
        app.cache.import_audio(keys.pop(), audio.read_bytes())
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
    for row, shard, _, _ in app.rows([chat], start, end, (34,)):
        key = (app.account, chat, app.message_id(row, shard), row['create_time'])
        matched += 1
        _, problem = app.transcript(key, row, shard, chat)
        if problem:
            failures.append(f'{key[2]}: {problem}')
    output_json(dict(matched=matched, succeeded=matched - len(failures), failures=failures))
    if failures:
        raise click.ClickException('some transcripts are unavailable; retry after correcting the input')
