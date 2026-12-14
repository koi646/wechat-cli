"""Read frozen, explicitly supplied plaintext SQLite exports in a private workspace."""
import re
import shutil
import sqlite3
import struct
from pathlib import Path

import click


def validate_wal(path, db_header):
    """SQLite silently drops checksum failures. Reject corrupt complete records on import."""
    def checksum(data, state):
        a, b = state
        for x, y in words.iter_unpack(data):
            a = (a + x + b) & 0xffffffff
            b = (b + y + a) & 0xffffffff
        return a, b

    with path.open('rb') as stream:
        header = stream.read(32)
        if not header:
            return
        db_size = int.from_bytes(db_header[16:18], 'big')
        size = 65536 if db_size == 1 else db_size
        prefixes = [struct.pack('>3I', magic, 3007000, size) for magic in (0x377f0682, 0x377f0683)]
        if db_header[18:20] != b'\2\2' or not any(p.startswith(header[:12]) for p in prefixes):
            raise ValueError('WAL format does not match database')
        if len(header) < 32:
            return
        magic, _, _, _, salt1, salt2, a, b = struct.unpack('>8I', header)
        if not 512 <= size <= 65536 or size & (size - 1):
            raise ValueError('invalid WAL page size')
        words = struct.Struct('>II' if magic & 1 else '<II')
        state = checksum(header[:24], (0, 0))
        if state != (a, b):
            raise ValueError('invalid WAL header checksum')
        while frame := stream.read(24 + size):
            if len(frame) < 24 + size:
                break  # A torn tail cannot commit a transaction.
            page, _, s1, s2, a, b = struct.unpack_from('>6I', frame)
            state = checksum(frame[24:], checksum(frame[:8], state))
            age = (salt1 - s1) & 0xffffffff
            if 0 < age < 0x80000000 and s2 != salt2 and state != (a, b):
                # RESTART can leave trailing frames from several previous cycles.
                # A frame of the current generation after this gap means corruption.
                for tail in iter(lambda: stream.read(24 + size), b''):
                    if len(tail) == 24 + size and tail[8:16] == header[16:24]:
                        raise ValueError('interrupted WAL frame sequence')
                break
            if not page or (s1, s2) != (salt1, salt2) or state != (a, b):
                raise ValueError('invalid WAL frame or checksum')


class Snapshots:
    def __init__(self, root, scratch):
        self.root = Path(root).resolve(strict=True)
        self.scratch = Path(scratch)
        self.opened = {}
        self.paths = {}
        for folder in (self.root, self.root / 'message', self.root / 'media'):
            if folder.is_symlink():
                raise ValueError('symlinked export directory')
            if folder.is_dir():
                for path in folder.iterdir():
                    if not re.fullmatch(r'(message|media)_\d+\.db', path.name):
                        continue
                    if path.name in self.paths:
                        raise ValueError(f'ambiguous export shard: {path.name}')
                    self.paths[path.name] = path
        if not any(n.startswith('message_') for n in self.paths):
            raise ValueError('No message_N.db in plaintext export')

    def shards(self, prefix):
        return sorted(n for n in self.paths if n.startswith(prefix + '_'))

    def open(self, name):
        if name in self.opened:
            return self.opened[name]
        source = self.paths[name]
        dest = self.scratch / name
        wal = Path(str(source) + '-wal')
        journal = Path(str(source) + '-journal')

        def stamp(path):
            if path.is_symlink():
                raise ValueError(f'symlinked export file: {path.name}')
            if not path.exists():
                return None
            if not path.is_file():
                raise ValueError(f'not a regular file: {path.name}')
            stat = path.stat()
            return stat.st_ino, stat.st_size, stat.st_mtime_ns

        try:
            before = (stamp(source), stamp(wal), stamp(journal))
            if before[2]:
                with journal.open('rb') as rollback:
                    if any(rollback.read(28)):
                        raise ValueError('export has a pending rollback journal')
            with source.open('rb') as f:
                header = f.read(100)
                if not header.startswith(b'SQLite format 3\0'):
                    raise ValueError('expected plaintext SQLite')
            shutil.copyfile(source, dest)
            if before[1]:
                wal_copy = Path(str(dest) + '-wal')
                shutil.copyfile(wal, wal_copy)
                validate_wal(wal_copy, header)
            if before != (stamp(source), stamp(wal), stamp(journal)):
                raise ValueError('export changed while reading')
            conn = sqlite3.connect(dest.as_uri() + '?mode=ro', uri=True)
            try:
                conn.execute('PRAGMA trusted_schema=OFF')
                if conn.execute('PRAGMA integrity_check').fetchone() != ('ok',):
                    raise ValueError('SQLite integrity check failed')
                conn.row_factory = sqlite3.Row
            except BaseException:
                conn.close()
                raise
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise click.ClickException(f'{name}: {exc}') from exc
        self.opened[name] = conn
        return conn

    def close(self):
        for conn in self.opened.values():
            conn.close()
