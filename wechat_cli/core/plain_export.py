"""Query the message shards of a plaintext export using the existing CLI formats."""
import hashlib
import heapq
import sqlite3
from itertools import groupby
from tempfile import TemporaryDirectory

import click
from opencc import OpenCC

from .messages import (
    _build_history_line, _build_message_filters, _build_search_entry,
    _load_name2id_maps, decompress_content,
)
from .plain_snapshot import Snapshots
from .voice_audio import AudioError, check_model, recognize
from .voice_cache import VoiceCache, embedded_text


class PlainExport:
    def __init__(self, directory, account, model, whisper_cli=None, language=None):
        self.account = account
        self.model = model
        self.whisper_cli = whisper_cli or 'whisper-cli'
        self.language = language or 'auto'
        self._cache = None
        self.tmp = TemporaryDirectory(prefix='wechat-plain-')
        try:
            self.db = Snapshots(directory, self.tmp.name)
        except BaseException:
            self.tmp.cleanup()
            raise

    @property
    def cache(self):
        if self._cache is None:
            self._cache = VoiceCache()
        return self._cache

    def close(self):
        if self._cache:
            self._cache.conn.close()
        self.db.close()
        self.tmp.cleanup()

    def _table_rows(self, conn, table, start, end, types):
        columns = {r[1] for r in conn.execute(f'PRAGMA table_info([{table}])')}
        required = {'local_id', 'local_type', 'create_time', 'message_content'}
        if not required <= columns:
            raise click.ClickException(f'{table}: missing message columns')
        server = next((k for k in ('server_id', 'svr_id', 'msg_svr_id') if k in columns), 'NULL')
        optional = ['real_sender_id', 'WCDB_CT_message_content', 'packed_info_data']
        fields = ', '.join(k if k in columns else f'NULL AS {k}' for k in optional)
        terms, params = _build_message_filters(start, end, msg_type_filter=types)
        where = ' WHERE ' + ' AND '.join(terms) if terms else ''
        yield from conn.execute(
            f'SELECT local_id, local_type, create_time, message_content, {server} AS server_id, {fields} '
            f'FROM [{table}]{where} ORDER BY create_time DESC, local_id DESC', params)

    def rows(self, chats, start, end, types):
        def records(conn, shard, chat, table, names):
            for row in self._table_rows(conn, table, start, end, types):
                yield row, shard, chat, names

        streams = []
        found = set()
        for shard in self.db.shards('message'):
            conn = self.db.open(shard)
            names = _load_name2id_maps(conn)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            for chat in sorted(set(chats or names.values())):
                table = 'Msg_' + hashlib.md5(chat.encode()).hexdigest()
                if table in tables:
                    found.add(chat)
                    streams.append(records(conn, shard, chat, table, names))
        if chats and set(chats) - found:
            raise click.ClickException('unknown chat: ' + ', '.join(sorted(set(chats) - found)))
        ordered = heapq.merge(*streams, key=lambda r: (r[0]['create_time'], r[0]['local_id']), reverse=True)
        # Duplicate copies may carry different metadata. Examine only one timestamp
        # at a time so a last-page request doesn't materialize the entire history.
        for _, group in groupby(ordered, key=lambda r: r[0]['create_time']):
            unique = {}
            for record in group:
                row, shard, chat, _ = record
                identity = chat, self.message_id(row, shard)
                if identity not in unique or embedded_text(row['packed_info_data']):
                    unique[identity] = record
            yield from unique.values()

    def page(self, chats, start, end, types, limit, offset=0, keyword=None):
        selected = []
        failures = []
        skipped = 0
        needle = keyword.casefold() if keyword is not None else None
        converter = OpenCC('t2s') if needle and not needle.isascii() else None
        simplified = converter.convert(needle) if converter else None
        for row, shard, chat, names in self.rows(chats, start, end, types):
            voice = (row['local_type'] & 0xffffffff) == 34
            key = (self.account, chat, self.message_id(row, shard), row['create_time'])
            if keyword is not None:
                content = decompress_content(row['message_content'], row['WCDB_CT_message_content'])
                transcript = ''
                if voice:
                    transcript = (embedded_text(row['packed_info_data']) or self.cache.text(key)).casefold()
                if needle not in (content or '').casefold() and needle not in transcript:
                    if not (converter and transcript and simplified in converter.convert(transcript)):
                        continue
            if skipped < offset:
                skipped += 1
                continue
            ctx = dict(username=chat, display_name=chat, is_group='@chatroom' in chat)
            body, encoding = row['message_content'], row['WCDB_CT_message_content']
            if voice and body in (None, '', b''):
                body, encoding = '', None
            elif voice and keyword is not None:
                body, encoding = content if content is not None else '(无法解压)', None
            parts = (row['local_id'], row['local_type'], row['create_time'], row['real_sender_id'],
                     body, encoding)
            formatter = _build_history_line if keyword is None else _build_search_entry
            entry = formatter(parts, ctx, {}, names, lambda name, _: name)
            if entry:
                line = entry[1]
                if voice:
                    transcript, problem = self.transcript(key, row, shard, chat)
                    line += f' ({key[2]})'
                    if transcript:
                        line += ' ' + transcript
                    if problem:
                        failures.append(f'{chat} {key[2]}: {problem}')
                selected.append(line)
            if len(selected) == limit:
                break
        return list(reversed(selected)), failures

    def transcript(self, key, row, shard, chat):
        embedded = embedded_text(row['packed_info_data'])
        text = self.cache.text(key)
        if text and (not embedded or text == embedded):
            return text, None
        with self.cache.writing():
            text = self.cache.text(key)
            if embedded and text != embedded:
                self.cache.save(key, embedded, 'packed_info_data')
                return embedded, None
            if text:
                return text, None
            try:
                model = check_model(self.model)
                data = self.cache.audio(key)
                if data is None:
                    data = self.media_audio(row, shard, chat)
                text = recognize(data, model, whisper_cli=self.whisper_cli, language=self.language)
            except (AudioError, OSError, UnicodeError, sqlite3.Error) as exc:
                return '', str(exc)
            self.cache.save(key, text, 'whisper-cli', model.name)
            return text, None

    def media_audio(self, row, shard, chat):
        match = None
        for name in self.db.shards('media'):
            conn = self.db.open(name)
            columns = {c[1].lower() for c in conn.execute('PRAGMA table_info(VoiceInfo)')}
            if not {'chat_name_id', 'create_time'} <= columns:
                continue
            data = next((col for col in ('voice_data', 'voice_buf', 'buf') if col in columns), None)
            server = next((col for col in ('svr_id', 'server_id', 'msg_svr_id') if col in columns), None)
            same_shard = name == shard.replace('message_', 'media_')
            if row['server_id'] and server:
                field, value = server, row['server_id']
            elif same_shard and 'msg_local_id' in columns:
                field, value = 'msg_local_id', row['local_id']
            else:
                continue
            if not data:
                continue
            if not conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='Name2Id'").fetchone():
                continue
            sql = (f'SELECT v.[{data}] FROM VoiceInfo AS v JOIN Name2Id AS n ON n.rowid=v.chat_name_id '
                   f'WHERE n.user_name=? AND v.[{field}]=? AND v.create_time=?')
            params = [chat, value, row['create_time']]
            if same_shard and field == server and 'msg_local_id' in columns:
                sql += ' AND (v.msg_local_id IS NULL OR v.msg_local_id=0 OR v.msg_local_id=?)'
                params.append(row['local_id'])
            for (blob,) in conn.execute(sql, params):
                if not isinstance(blob, bytes) or not blob:
                    continue
                if match is not None and blob != match:
                    raise AudioError('ambiguous audio in media export')
                match = blob
        if match is None:
            raise AudioError('no matching local audio')
        return match

    @staticmethod
    def message_id(row, shard):
        if row['server_id']:
            return f"s:{row['server_id']}"
        return f"l:{shard}:{row['local_id']}"
