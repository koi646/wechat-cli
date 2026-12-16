"""Offline transcript storage and the documented packed_info_data field path."""
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path


def length_fields(data, number):
    pos = 0

    def varint():
        nonlocal pos
        value = 0
        for shift in range(0, 70, 7):
            byte = data[pos]
            pos += 1
            value |= (byte & 127) << shift
            if not byte & 128:
                return value
        raise ValueError('invalid protobuf varint')

    matches = []
    while pos < len(data):
        tag = varint()
        wire = tag & 7
        if tag >> 3 == 0:
            raise ValueError('invalid protobuf tag')
        if wire == 0:
            varint()
            continue
        if wire == 2:
            size = varint()
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
        else:
            raise ValueError('unsupported protobuf wire type')
        if pos + size > len(data):
            raise ValueError('truncated protobuf')
        if wire == 2 and (tag >> 3) == number:
            matches.append(data[pos:pos + size])
        pos += size
    return matches


def embedded_text(data):
    if not isinstance(data, bytes):
        return ''
    try:
        for nested in length_fields(data, 5):
            for value in length_fields(nested, 2):
                text = value.decode('utf-8').strip()
                if text and '\0' not in text:
                    return text
    except (IndexError, ValueError):
        pass
    return ''


class VoiceCache:
    def __init__(self, cache_dir=None):
        root = Path(cache_dir) if cache_dir is not None else (Path.home() / '.cache' / 'wechat-cli' / 'plaintext')
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink():
            raise ValueError('symlinked voice cache directory')
        st = os.lstat(root)
        if hasattr(os, 'getuid') and st.st_uid != os.getuid():
            raise ValueError('voice cache directory is not owned by current user')
        root.chmod(0o700)
        self.path = root / 'voice.sqlite3'
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self.conn = sqlite3.connect(self.path, timeout=300, isolation_level=None)
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS voices (
                account TEXT NOT NULL, chat TEXT NOT NULL, message_id TEXT NOT NULL,
                message_time INTEGER NOT NULL, transcript TEXT, source TEXT, model TEXT,
                updated_at INTEGER, audio BLOB,
                PRIMARY KEY(account, chat, message_id, message_time)
            );
        """)

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def cached_transcripts(self, account, chats=None, start_ts=None, end_ts=None):
        clauses = ['account=?', "transcript IS NOT NULL AND transcript != ''"]
        params = [account]
        if chats:
            chat_list = sorted(set(chats))
            placeholders = ','.join('?' for _ in chat_list)
            clauses.append(f'chat IN ({placeholders})')
            params.extend(chat_list)
        if start_ts is not None:
            clauses.append('message_time >= ?')
            params.append(start_ts)
        if end_ts is not None:
            clauses.append('message_time <= ?')
            params.append(end_ts)
        sql = (
            'SELECT chat, message_id, message_time, transcript FROM voices '
            f'WHERE {" AND ".join(clauses)}'
        )
        return {
            (chat, message_id, message_time): transcript
            for chat, message_id, message_time, transcript in self.conn.execute(sql, params)
        }

    def text(self, key):
        row = self.conn.execute(
            'SELECT transcript FROM voices WHERE (account,chat,message_id,message_time)=(?,?,?,?)', key
        ).fetchone()
        return row[0] if row and row[0] else ''

    def save(self, key, text, source, model=None):
        self.conn.execute("""
            INSERT INTO voices(account,chat,message_id,message_time,transcript,source,model,updated_at)
            VALUES(?,?,?,?,?,?,?,CAST(strftime('%s','now') AS INTEGER))
            ON CONFLICT(account,chat,message_id,message_time) DO UPDATE SET
            transcript=excluded.transcript, source=excluded.source, model=excluded.model,
            updated_at=excluded.updated_at
        """, (*key, text, source, model))

    def import_audio(self, key, data):
        if not data:
            raise ValueError('empty audio')
        with self.writing():
            self.conn.execute("""
                INSERT INTO voices(account,chat,message_id,message_time,audio) VALUES(?,?,?,?,?)
                ON CONFLICT(account,chat,message_id,message_time) DO UPDATE SET audio=excluded.audio,
                transcript=CASE WHEN source='packed_info_data' THEN transcript END,
                model=NULL, updated_at=CASE WHEN source='packed_info_data' THEN updated_at END,
                source=CASE WHEN source='packed_info_data' THEN source END
                WHERE voices.audio IS NOT excluded.audio
            """, (*key, data))

    def audio(self, key):
        row = self.conn.execute(
            'SELECT audio FROM voices WHERE (account,chat,message_id,message_time)=(?,?,?,?)', key
        ).fetchone()
        return row[0] if row else None

    @contextmanager
    def writing(self):
        self.conn.execute('BEGIN IMMEDIATE')
        try:
            yield
        except BaseException:
            self.conn.rollback()
            raise
        else:
            self.conn.commit()
