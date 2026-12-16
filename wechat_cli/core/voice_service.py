"""Encrypted-mode lazy voice transcription, caching, and media audio lookup."""

from contextlib import closing
import os
from pathlib import Path
import re
import sqlite3

from opencc import OpenCC

from .voice_audio import AudioError, check_model, recognize
from .voice_cache import VoiceCache, embedded_text


def _shard_number(rel_key):
    match = re.search(r'(\d+)\.db$', rel_key.replace('\\', '/'))
    return int(match.group(1)) if match else -1


def build_voice_matcher(keyword):
    """Build casefold + optional OpenCC t2s matcher for voice transcript search."""
    needle = keyword.casefold()
    converter = OpenCC('t2s') if needle and not needle.isascii() else None
    simplified = converter.convert(needle) if converter else None

    def matches(text):
        if not text:
            return False
        folded = text.casefold()
        if needle in folded:
            return True
        if converter is not None and simplified in converter.convert(folded):
            return True
        return False

    return matches


class EncryptedVoiceService:
    """Lazy offline voice recognition & local cache for encrypted WeChat DBs."""

    def __init__(self, db_cache, media_db_keys, account, cache_dir,
                 model=None, whisper_cli=None, language=None):
        self._db_cache = db_cache
        self._media_db_keys = list(media_db_keys or [])
        self.account = account
        self._cache_dir = Path(cache_dir)
        self.model = model
        self.whisper_cli = whisper_cli or 'whisper-cli'
        self.language = language or 'auto'
        self._cache = None

    @property
    def cache(self):
        if self._cache is None:
            self._cache = VoiceCache(self._cache_dir)
        return self._cache

    def close(self):
        if self._cache is not None:
            self._cache.close()
            self._cache = None

    @staticmethod
    def message_id(row, shard):
        server_id = row.get('server_id')
        if server_id:
            return f"s:{server_id}"
        return f"l:{shard}:{row['local_id']}"

    def key_for(self, chat, row, shard):
        return (self.account, chat, self.message_id(row, shard), row['create_time'])

    def cached_text(self, key):
        return self.cache.text(key)

    def matching_cache(self, keyword, chats=None, start_ts=None, end_ts=None):
        """Return cached transcripts matching keyword (casefold + OpenCC t2s)."""
        matcher = build_voice_matcher(keyword)
        all_cached = self.cache.cached_transcripts(
            self.account, chats=chats, start_ts=start_ts, end_ts=end_ts
        )
        matched = {}
        times_by_chat = {}
        for entry_key, transcript in all_cached.items():
            if matcher(transcript):
                matched[entry_key] = transcript
                chat, _, message_time = entry_key
                times_by_chat.setdefault(chat, set()).add(message_time)
        return matched, times_by_chat

    def transcript(self, key, row, shard, chat):
        embedded = embedded_text(row.get('packed_info_data'))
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
                text = recognize(
                    data, model,
                    whisper_cli=self.whisper_cli,
                    language=self.language,
                )
            except (AudioError, OSError, UnicodeError, sqlite3.Error, ValueError) as exc:
                return '', str(exc)
            self.cache.save(key, text, 'whisper-cli', model.name)
            return text, None

    def _ordered_media_keys(self, shard, has_server_id=True):
        expected_media = shard.replace('message_', 'media_') if shard else ''
        cached_keys = getattr(self._db_cache, '_cache', {})

        def sort_key(rel_key):
            base = os.path.basename(rel_key.replace('\\', '/'))
            same = 0 if (not has_server_id and expected_media and base == expected_media) else 1
            return (
                same,
                0 if rel_key in cached_keys else 1,
                -_shard_number(rel_key),
                rel_key,
            )

        return sorted(self._media_db_keys, key=sort_key)

    def media_audio(self, row, shard, chat):
        for rel_key in self._ordered_media_keys(shard, has_server_id=bool(row.get('server_id'))):
            path = self._db_cache.get(rel_key)
            if not path:
                continue
            media_base = os.path.basename(rel_key.replace('\\', '/'))
            same_shard = bool(shard) and media_base == shard.replace('message_', 'media_')
            with closing(sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True)) as conn:
                conn.execute('PRAGMA trusted_schema=OFF')
                columns = {c[1].lower() for c in conn.execute('PRAGMA table_info(VoiceInfo)')}
                if not {'chat_name_id', 'create_time'} <= columns:
                    continue
                data_col = next((col for col in ('voice_data', 'voice_buf', 'buf') if col in columns), None)
                server_col = next((col for col in ('svr_id', 'server_id', 'msg_svr_id') if col in columns), None)
                local_col = next((col for col in ('msg_local_id', 'local_id') if col in columns), None)
                if not data_col:
                    continue
                if row.get('server_id') and server_col:
                    field, value = server_col, row['server_id']
                elif same_shard and local_col:
                    field, value = local_col, row['local_id']
                else:
                    continue
                if not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='Name2Id'"
                ).fetchone():
                    continue
                sql = (
                    f'SELECT v.[{data_col}] FROM VoiceInfo AS v '
                    f'JOIN Name2Id AS n ON n.rowid=v.chat_name_id '
                    f'WHERE n.user_name=? AND v.[{field}]=? AND v.create_time=?'
                )
                params = [chat, value, row['create_time']]
                if same_shard and field == server_col and 'msg_local_id' in columns:
                    sql += ' AND (v.msg_local_id IS NULL OR v.msg_local_id=0 OR v.msg_local_id=?)'
                    params.append(row['local_id'])
                match = None
                for (blob,) in conn.execute(sql, params):
                    if not isinstance(blob, bytes) or not blob:
                        continue
                    if match is not None and blob != match:
                        raise AudioError('ambiguous audio in media database')
                    match = blob
                if match is not None:
                    return match
        raise AudioError('no matching local audio')
