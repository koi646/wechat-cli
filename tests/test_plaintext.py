"""Public CLI regression tests. All databases, chats and recordings are synthetic."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


CHAT = 'fixture-room'
TABLE = 'Msg_' + hashlib.md5(CHAT.encode()).hexdigest()
STAMP = 1700000000


@pytest.fixture
def export(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    for key in ('WECHAT_CLI_CONFIG', 'WECHAT_CLI_MODEL', 'WECHAT_CLI_PLAINTEXT_DIR', 'WECHAT_CLI_ACCOUNT'):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / '明文 导出 #1'
    root.mkdir()
    return root


def command(root, *args, account='account-a', model=None, check=True):
    opts = ['--plaintext-dir', str(root), '--account', account]
    if model is not None:
        opts += ['--model', str(model)]
    result = subprocess.run([sys.executable, '-m', 'wechat_cli.main', *opts, *args],
                            text=True, capture_output=True, timeout=30)
    if check:
        assert result.returncode == 0, result.stderr
    return result


def create_shard(path, chat=CHAT):
    conn = sqlite3.connect(path)
    table = 'Msg_' + hashlib.md5(chat.encode()).hexdigest()
    conn.execute('CREATE TABLE Name2Id(user_name TEXT)')
    conn.execute('INSERT INTO Name2Id VALUES(?)', (chat,))
    conn.execute(f'CREATE TABLE {table}(local_id INTEGER PRIMARY KEY, server_id INTEGER, '
                 'local_type INTEGER, create_time INTEGER, message_content TEXT, packed_info_data BLOB)')
    conn.commit()
    return conn


def add(conn, i, text, kind=1, packed=None, server=None, table=TABLE):
    conn.execute(f'INSERT INTO {table} VALUES(?,?,?,?,?,?)',
                 (i, server if server is not None else i + 100, kind, STAMP+i, text, packed))
    conn.commit()


def state(root):
    return {p.name: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest())
            for p in root.iterdir() if p.is_file()}


@pytest.mark.parametrize(('tail', 'expected'), [('complete', 3), ('short-frame', 2), ('short-header', 1)])
def test_wal_snapshot(export, tmp_path, tail, expected):
    db = tmp_path / 'writer.db'
    conn = create_shard(db)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA wal_autocheckpoint=0')
    add(conn, 1, 'base')
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    (export / 'message_0.db').write_bytes(db.read_bytes())
    add(conn, 2, 'committed')
    add(conn, 3, 'large transaction ' * 800)
    wal = Path(str(db)+'-wal').read_bytes()
    conn.close()
    if tail == 'short-frame':
        wal = wal[:-19]
    if tail == 'short-header':
        wal = wal[:17]
    (export / 'message_0.db-wal').write_bytes(wal)
    before = state(export)
    result = json.loads(command(export, 'history', CHAT).stdout)
    assert result['count'] == expected
    assert 'base' in result['messages'][0]
    if expected >= 2:
        assert 'committed' in result['messages'][1]
    assert state(export) == before


@pytest.mark.parametrize('damage', ['header', 'frame', 'not-sqlite'])
def test_rejects_corrupt_export_without_changing_it(export, tmp_path, damage):
    db = tmp_path / 'writer.db'
    conn = create_shard(db)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    add(conn, 1, 'visible')
    wal = bytearray(Path(str(db)+'-wal').read_bytes())
    wal[24 if damage == 'header' else -1] ^= 1
    (export / 'message_0.db').write_bytes(b'not a database' if damage == 'not-sqlite' else db.read_bytes())
    (export / 'message_0.db-wal').write_bytes(wal)
    conn.close()
    before = state(export)
    result = command(export, 'history', CHAT, check=False)
    assert result.returncode != 0
    assert 'WAL' in result.stderr or 'plaintext SQLite' in result.stderr
    assert state(export) == before


def packed(text):
    raw = text.encode()
    return bytes([42, 2 + len(raw), 18, len(raw)]) + raw


def test_embedded_search_persists_for_history_and_export(export):
    path = export / 'message_0.db'
    conn = create_shard(path)
    add(conn, 1, 'voice', 34, packed('合成蓝色自行车'))
    add(conn, 2, 'voice', 34, b'\x2a\x01\xff')
    conn.close()
    result = json.loads(command(export, 'search', '自行车', '--type', 'voice').stdout)
    assert result['count'] == 1 and '合成蓝色自行车' in result['results'][0]
    conn = sqlite3.connect(path)
    conn.execute(f'UPDATE {TABLE} SET packed_info_data=NULL')
    conn.commit()
    conn.close()
    assert '合成蓝色自行车' in command(export, 'history', CHAT).stdout
    assert '合成蓝色自行车' in command(export, 'export', CHAT).stdout
    assert '自行车' not in command(export, 'history', CHAT, account='account-b').stdout
    caches = list(Path(os.environ['HOME']).rglob('*.sqlite3'))
    assert len(caches) == 1 and caches[0].stat().st_mode & 0o077 == 0
    assert caches[0].parent.stat().st_mode & 0o077 == 0


@pytest.fixture
def recognizer(tmp_path, monkeypatch):
    """An external CLI double counts calls; real model acceptance runs separately."""
    import wave
    wav = tmp_path / 'speech.wav'
    with wave.open(str(wav), 'wb') as out:
        out.setparams((1, 2, 16000, 0, 'NONE', ''))
        out.writeframes(bytes(3200))
    model = tmp_path / 'ggml-test.bin'
    model.write_bytes(b'lmgg' + bytes(32))
    calls = tmp_path / 'calls'
    mock = tmp_path / 'whisper-cli'
    mock.write_text('#!' + sys.executable + '\n' + """
import os, sys, time, wave
from pathlib import Path
with wave.open(sys.argv[sys.argv.index('-f')+1], 'rb') as wav:
    assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (16000, 1, 2)
    assert wav.getnframes() > 0
with Path(os.environ['CALLS']).open('a') as f:
    print('call', file=f)
time.sleep(0.1)
if os.getenv('FAIL_ASR'):
    sys.exit(1)
Path(sys.argv[sys.argv.index('-of')+1] + '.txt').write_text(os.getenv('FIXTURE_TRANSCRIPT', 'synthetic bicycle'))
""")
    mock.chmod(0o700)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    monkeypatch.setenv('CALLS', str(calls))
    return wav, model, calls


def test_import_only_associates_unambiguous_voice(export, recognizer):
    wav, model, calls = recognizer
    conn = create_shard(export / 'message_0.db')
    add(conn, 1, 'visible', 34)
    add(conn, 2, 'text')
    conn.close()
    command(export, 'voice-import', CHAT, 's:101', str(wav), model=model)
    assert not calls.exists()
    assert command(export, 'voice-import', CHAT, 's:102', str(wav), check=False).returncode
    assert command(export, 'voice-import', CHAT, 's:999', str(wav), check=False).returncode

@pytest.mark.parametrize('entry', ['history', 'export', 'search'])
def test_lazy_only_selected_and_durable_across_processes(export, recognizer, entry):
    wav, model, calls = recognizer
    conn = create_shard(export / 'message_0.db')
    for i in (1, 2, 3):
        add(conn, i, 'original label', 34)
    conn.close()
    for i in (1, 2, 3):
        command(export, 'voice-import', CHAT, f's:{100+i}', str(wav))
    result = command(export, 'search', 'missing needle', model=model)
    assert json.loads(result.stdout)['count'] == 0
    assert not calls.exists()
    args = {'history': ['history', CHAT, '--offset', '1'],
            'export': ['export', CHAT],
            'search': ['search', 'original label', '--offset', '1']}[entry]
    result = command(export, *args, '--limit', '1', model=model)
    expected_id = 's:103' if entry == 'export' else 's:102'
    assert expected_id in result.stdout and 'synthetic bicycle' in result.stdout
    assert len(calls.read_text().splitlines()) == 1
    hit = json.loads(command(export, 'search', 'bicycle', '--type', 'voice').stdout)
    assert hit['count'] == 1 and expected_id in hit['results'][0]
    assert 'bicycle' in command(export, 'export', CHAT).stdout
    assert len(calls.read_text().splitlines()) == 1

def media_shard(export, i, names, voices):
    db = sqlite3.connect(export / f'media_{i}.db')
    db.execute('CREATE TABLE Name2Id(user_name TEXT)')
    db.executemany('INSERT INTO Name2Id VALUES(?)', [(name,) for name in names])
    db.execute('CREATE TABLE VoiceInfo(chat_name_id INTEGER, svr_id INTEGER, create_time INTEGER, voice_data BLOB)')
    db.executemany('INSERT INTO VoiceInfo VALUES(?,?,?,?)', voices)
    db.commit()
    db.close()


@pytest.mark.parametrize('scenario', ['matched', 'wrong-chat', 'wrong-time', 'wrong-id', 'conflict'])
def test_media_requires_shard_local_chat_server_id_and_time(export, recognizer, scenario):
    wav, model, calls = recognizer
    conn = create_shard(export / 'message_0.db')
    add(conn, 1, 'audio', 34)
    conn.close()
    data = wav.read_bytes()
    media_shard(export, 0, [CHAT, 'other'], [(2, 101, STAMP+1, b'wrong shard local chat')])
    row = {'wrong-chat': (1, 101, STAMP+1, data), 'wrong-time': (2, 101, STAMP, data),
           'wrong-id': (2, 102, STAMP+1, data)}.get(scenario, (2, 101, STAMP+1, data))
    voices = [row, (2, 101, STAMP+1, b'conflict')] if scenario == 'conflict' else [row]
    media_shard(export, 1, ['other', CHAT], voices)
    if scenario == 'matched':
        prior = state(export)
        assert 'synthetic bicycle' in command(export, 'history', CHAT, model=model).stdout
        assert state(export) == prior and calls.exists()
    else:
        result = json.loads(command(export, 'history', CHAT, model=model).stdout)
        assert result['failures'] and not calls.exists()

@pytest.mark.parametrize('codec', ['opus-raw', 'silk'])
def test_framed_recordings_converted_to_mono_pcm(export, tmp_path, recognizer, codec):
    import struct
    _, model, _ = recognizer
    path = tmp_path / 'recording'
    if codec == 'opus-raw':
        from wechat_cli.core.voice_audio import _find_libopus
        if not _find_libopus():
            pytest.skip('needs local libopus')
        packet = bytes.fromhex('f8 ff fe')
        path.write_bytes(b'#!OPUS_RAW_V1'.ljust(16, b'\0') + (struct.pack('<H', 3)+packet)*10)
    else:
        pilk = pytest.importorskip('pilk')
        pcm = tmp_path / 'silence.pcm'
        pcm.write_bytes(bytes(6400))
        pilk.encode(str(pcm), str(path), pcm_rate=16000, tencent=True)
    conn = create_shard(export / 'message_0.db')
    add(conn, 1, '', 34)
    conn.close()
    command(export, 'voice-import', CHAT, 's:101', str(path))
    assert 'synthetic bicycle' in command(export, 'history', CHAT, model=model).stdout

def test_backfill_explicit_range_and_retry(export, recognizer, monkeypatch):
    from datetime import datetime
    wav, model, calls = recognizer
    conn = create_shard(export / 'message_0.db')
    add(conn, 1, 'first', 34)
    add(conn, 2, 'second', 34)
    conn.close()
    for i in (1, 2):
        command(export, 'voice-import', CHAT, f's:{100+i}', str(wav))
    assert command(export, 'voice-backfill', CHAT, model=model, check=False).returncode
    assert not calls.exists()
    ts = datetime.fromtimestamp(STAMP+1).strftime('%Y-%m-%d %H:%M:%S')
    args = ('voice-backfill', CHAT, '--start-time', ts, '--end-time', ts)
    monkeypatch.setenv('FAIL_ASR', 'yes')
    fail = command(export, *args, model=model, check=False)
    assert fail.returncode and 'whisper-cli' in fail.stdout + fail.stderr
    monkeypatch.delenv('FAIL_ASR')
    assert json.loads(command(export, *args, model=model).stdout)['succeeded'] == 1
    assert json.loads(command(export, *args).stdout)['succeeded'] == 1
    assert len(calls.read_text().splitlines()) == 2
    assert json.loads(command(export, 'search', 'bicycle').stdout)['count'] == 1

def test_duplicate_prefers_existing_transcript_and_filters_before_paging(export, recognizer):
    from datetime import datetime
    _, model, calls = recognizer
    for shard in (0, 1):
        conn = create_shard(export / f'message_{shard}.db')
        add(conn, 1, 'dup', 34, packed('needle duplicate') if shard else None)
        add(conn, 2+shard, 'separate', 34, packed('needle distinct'))
        conn.close()
    assert 'needle duplicate' in command(export, 'history', CHAT, '--offset', '2', '--limit', '1', model=model).stdout
    for i, expected in enumerate(('s:103', 's:102', 's:101')):
        result = json.loads(command(export, 'search', 'needle', '--chat', CHAT, '--chat', CHAT,
                                    '--type', 'voice', '--limit', '1', '--offset', str(i)).stdout)
        assert result['count'] == 1 and expected in result['results'][0]
    ts = datetime.fromtimestamp(STAMP+2).strftime('%Y-%m-%d %H:%M:%S')
    result = json.loads(command(export, 'search', 'needle', '--start-time', ts, '--end-time', ts).stdout)
    assert result['count'] == 1 and 's:102' in result['results'][0]
    assert json.loads(command(export, 'search', 'needle', '--type', 'text').stdout)['count'] == 0
    assert not calls.exists()

@pytest.mark.parametrize('entry', ['history', 'search', 'export'])
def test_text_output_reports_missing_model_and_keeps_message(export, entry):
    conn = create_shard(export / 'message_0.db')
    add(conn, 1, 'audio title', 34)
    conn.close()
    args = ['search', 'title', '--format', 'text'] if entry == 'search' else [entry, CHAT]
    if entry == 'history':
        args += ['--format', 'text']
    result = command(export, *args)
    assert 's:101' in result.stdout
    assert '--model' in result.stderr + result.stdout

def test_concurrent_workers_recognize_once_and_restart_reuses_without_model(export, recognizer):
    from concurrent.futures import ThreadPoolExecutor
    wav, model, calls = recognizer
    conn = create_shard(export / 'message_0.db')
    add(conn, 1, 'voice', 34)
    conn.close()
    media_shard(export, 0, [CHAT], [(1, 101, STAMP+1, wav.read_bytes())])
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(command, export, 'history', CHAT, model=model) for _ in range(4)]
        assert all('synthetic bicycle' in job.result().stdout for job in jobs)
    assert 'synthetic bicycle' in command(export, 'history', CHAT).stdout
    assert len(calls.read_text().splitlines()) == 1


@pytest.mark.parametrize('bad', ['gguf', 'short-opus', 'short-silk', 'no-whisper'])
def test_bad_models_audio_and_missing_tool_retry(export, tmp_path, recognizer, monkeypatch, bad):
    wav, model, calls = recognizer
    conn = create_shard(export / 'message_0.db')
    add(conn, 1, 'label', 34)
    conn.close()
    data = wav.read_bytes()
    path = tmp_path / 'data'
    if bad == 'short-opus':
        data = b'#!OPUS_RAW_V1'.ljust(16, b'\0') + b'\x08\0a'
    if bad == 'short-silk':
        data = b'\x02#!SILK_V3\xff'
    path.write_bytes(data)
    command(export, 'voice-import', CHAT, 's:101', str(path))
    supplied = model
    if bad == 'gguf':
        supplied = tmp_path / 'mistaken.bin'
        supplied.write_bytes(b'GGUF')
    oldpath = os.environ['PATH']
    if bad == 'no-whisper':
        import shutil
        bin_dir = tmp_path / 'only-ffmpeg'
        bin_dir.mkdir()
        (bin_dir / 'ffmpeg').symlink_to(shutil.which('ffmpeg'))
        monkeypatch.setenv('PATH', str(bin_dir))
    failed = json.loads(command(export, 'history', CHAT, model=supplied).stdout)
    assert failed['failures'] and not calls.exists()
    if bad == 'gguf':
        assert 'GGUF' in failed['failures'][0]
    if bad == 'no-whisper':
        assert 'missing local dependency: whisper-cli' in failed['failures'][0]
    monkeypatch.setenv('PATH', oldpath)
    command(export, 'voice-import', CHAT, 's:101', str(wav))
    assert 'synthetic bicycle' in command(export, 'history', CHAT, model=model).stdout


def test_same_server_id_isolated_by_chat_and_time(export, recognizer):
    wav, model, calls = recognizer
    db = create_shard(export / 'message_0.db')
    add(db, 1, 'mine', 34)
    add(db, 2, 'future', 34, server=101)
    db.close()
    other = 'another-room'
    db = create_shard(export / 'message_1.db', other)
    add(db, 1, 'other', 34, table='Msg_'+hashlib.md5(other.encode()).hexdigest())
    db.close()
    assert command(export, 'voice-import', CHAT, 's:101', str(wav), check=False).returncode
    media_shard(export, 0, [CHAT], [(1, 101, STAMP+1, wav.read_bytes())])
    assert 'synthetic bicycle' in command(export, 'history', CHAT, '--offset', '1', model=model).stdout
    assert 'synthetic bicycle' not in command(export, 'history', CHAT, '--limit', '1').stdout
    assert 'synthetic bicycle' not in command(export, 'history', other).stdout
    assert len(calls.read_text().splitlines()) == 1

def test_media_directory_and_alternate_server_column(export, recognizer):
    wav, model, _ = recognizer
    conn = create_shard(export / 'message_0.db')
    add(conn, 1, 'voice', 34)
    conn.execute(f'ALTER TABLE {TABLE} RENAME COLUMN server_id TO svr_id')
    conn.close()
    media_shard(export, 1, [CHAT], [(1, 101, STAMP+1, wav.read_bytes())])
    (export / 'media').mkdir()
    (export / 'media_1.db').rename(export / 'media' / 'media_1.db')
    result = command(export, 'history', CHAT, model=model)
    assert 's:101' in result.stdout and 'synthetic bicycle' in result.stdout

def test_backfill_refreshes_from_newly_supplied_embedded_text(export, recognizer):
    from datetime import datetime
    wav, model, calls = recognizer
    conn = create_shard(export / 'message_0.db')
    add(conn, 1, 'title', 34)
    command(export, 'voice-import', CHAT, 's:101', str(wav))
    assert 'synthetic bicycle' in command(export, 'history', CHAT, model=model).stdout
    conn.execute(f'UPDATE {TABLE} SET packed_info_data=?', (packed('corrected phrase'),))
    conn.commit()
    conn.close()
    date = datetime.fromtimestamp(STAMP+1).strftime('%Y-%m-%d')
    command(export, 'voice-backfill', CHAT, '--start-time', date, '--end-time', date)
    assert 'corrected phrase' in command(export, 'history', CHAT).stdout
    assert len(calls.read_text().splitlines()) == 1

def test_export_writes_only_outside_source(export, tmp_path):
    conn = create_shard(export / 'message_0.db')
    add(conn, 1, 'test line')
    conn.close()
    forbidden = export / 'media_5.db'
    assert command(export, 'export', CHAT, '--output', str(forbidden), check=False).returncode
    assert not forbidden.exists()
    new = tmp_path / 'output.md'
    command(export, 'export', CHAT, '--output', str(new))
    assert 'test line' in new.read_text()
    new.write_text('previous export')
    command(export, 'export', CHAT, '--output', str(new))
    assert 'test line' in new.read_text()

@pytest.mark.parametrize('sidecar', ['journal', 'bad-partial-header'])
def test_refuses_unsafe_or_inconsistent_sidecars(export, sidecar):
    db = export / 'message_0.db'
    conn = create_shard(db)
    add(conn, 1, 'base')
    conn.close()
    if sidecar == 'journal':
        Path(str(db)+'-journal').write_bytes(b'pending rollback data')
    else:
        Path(str(db)+'-wal').write_bytes(bytes.fromhex('377f0682ffffffff'))
    before = state(export)
    assert command(export, 'history', CHAT, check=False).returncode
    assert state(export) == before

def test_recycled_wal_keeps_commits_across_generations(export, tmp_path):
    db = tmp_path / 'writer.db'
    conn = create_shard(db)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA wal_autocheckpoint=0')
    add(conn, 1, 'first' * 4000)
    for i in (2, 3):
        conn.execute('PRAGMA wal_checkpoint(RESTART)')
        add(conn, i, 'small')
    (export / 'message_0.db').write_bytes(db.read_bytes())
    (export / 'message_0.db-wal').write_bytes(Path(str(db)+'-wal').read_bytes())
    conn.close()
    assert json.loads(command(export, 'history', CHAT).stdout)['count'] == 3


def test_plain_mode_rejects_unscoped_or_linked_inputs(export, tmp_path):
    db = tmp_path / 'external.db'
    conn = create_shard(db)
    conn.close()
    (export / 'message_0.db').symlink_to(db)
    assert 'symlink' in command(export, 'history', CHAT, check=False).stderr
    assert '--account' in command(export, 'history', CHAT, account='', check=False).stderr
    assert command(export, 'sessions', check=False).returncode
    assert not Path(os.environ['HOME']).exists()

def test_search_voice_with_null_original_body(export):
    conn = create_shard(export / 'message_0.db')
    add(conn, 1, None, 34, packed('needle in transcript'))
    conn.close()
    result = json.loads(command(export, 'search', 'needle').stdout)
    assert result['count'] == 1 and 'needle in transcript' in result['results'][0]

@pytest.mark.parametrize('media_number,media_local,has_server,expect_text',
                         [(0, 1, False, True), (1, 1, False, False), (0, 2, True, False)])
def test_explicit_media_local_id_respects_shard_and_conflicts(export, recognizer, media_number,
                                                            media_local, has_server, expect_text):
    wav, model, calls = recognizer
    db = create_shard(export / 'message_0.db')
    add(db, 1, 'audio', 34, server=101 if has_server else 0)
    db.close()
    media_shard(export, media_number, [CHAT], [(1, 101, STAMP+1, wav.read_bytes())])
    media = sqlite3.connect(export / f'media_{media_number}.db')
    media.execute('ALTER TABLE VoiceInfo ADD COLUMN msg_local_id INTEGER')
    media.execute('UPDATE VoiceInfo SET msg_local_id=?', (media_local,))
    media.commit()
    media.close()
    result = json.loads(command(export, 'history', CHAT, model=model).stdout)
    assert ('synthetic bicycle' in result['messages'][0]) == expect_text
    assert calls.exists() == expect_text


@pytest.mark.parametrize(('original', 'query'), [
    ('我們在公園帶雨傘', '公园带雨伞'), ('我们在公园带雨伞', '公園帶雨傘'),
])
def test_voice_search_matches_scripts_without_rewriting(export, original, query):
    for shard in (0, 1):
        db = create_shard(export / f'message_{shard}.db')
        add(db, 1, None, 34, packed(original))
        add(db, 2 + shard, 'separate', 34, packed(original))
        db.close()
    for offset, expected in enumerate(('s:103', 's:102', 's:101')):
        hits = json.loads(command(export, 'search', query, '--chat', CHAT, '--type', 'voice',
                                  '--limit', '1', '--offset', str(offset)).stdout)
        assert hits['count'] == 1 and expected in hits['results'][0]
        assert original in hits['results'][0]
    assert json.loads(command(export, 'search', query, '--offset', '3').stdout)['count'] == 0
    assert json.loads(command(export, 'search', original).stdout)['count'] == 3


def test_nonvoice_search_retains_literal_casefold_matching(export):
    db = create_shard(export / 'message_0.db')
    add(db, 1, 'Park 公園')
    db.close()
    assert json.loads(command(export, 'search', 'pArK 公園').stdout)['count'] == 1
    assert json.loads(command(export, 'search', '公园').stdout)['count'] == 0


def test_search_chinese_asr_cache_without_recognizing_candidates(export, recognizer, monkeypatch):
    wav, model, calls = recognizer
    monkeypatch.setenv('FIXTURE_TRANSCRIPT', '下午去公園買雨傘')
    db = create_shard(export / 'message_0.db')
    for i in (1, 2):
        add(db, i, None, 34)
    db.close()
    for ident in ('s:101', 's:102'):
        command(export, 'voice-import', CHAT, ident, str(wav))
    assert '下午去公園買雨傘' in command(export, 'history', CHAT, '--limit', '1', model=model).stdout
    assert calls.read_text().splitlines() == ['call']
    cache = next(Path(os.environ['HOME']).rglob('voice.sqlite3'))
    before = hashlib.sha256(cache.read_bytes()).digest()
    for query in ('公园', '雨伞', '雨傘'):
        result = json.loads(command(export, 'search', query, '--type', 'voice').stdout)
        assert result['count'] == 1 and '下午去公園買雨傘' in result['results'][0]
    miss = command(export, 'search', '不相干的詞', model=model)
    assert json.loads(miss.stdout)['count'] == 0 and calls.read_text().splitlines() == ['call']
    assert hashlib.sha256(cache.read_bytes()).digest() == before


@pytest.mark.parametrize('entry', ['history', 'search', 'export'])
def test_empty_voice_body_and_real_decode_failure(export, entry):
    db = create_shard(export / 'message_0.db')
    add(db, 1, None, 34, packed('中文短句'))
    add(db, 2, b'invalid compressed payload', 34, packed('中文短句'))
    add(db, 3, None, 1)
    db.execute(f'ALTER TABLE {TABLE} ADD COLUMN WCDB_CT_message_content INTEGER')
    db.execute(f'UPDATE {TABLE} SET WCDB_CT_message_content=4 WHERE local_id=2')
    db.commit()
    db.close()
    result = command(export, entry, '中文' if entry == 'search' else CHAT)
    if entry == 'export':
        lines = result.stdout.splitlines()
    else:
        lines = json.loads(result.stdout)['results' if entry == 'search' else 'messages']
    clean = next(line for line in lines if 's:101' in line)
    corrupt = next(line for line in lines if 's:102' in line)
    assert '中文短句' in clean and '无法解压' not in clean
    assert '中文短句' in corrupt and '无法解压' in corrupt
    if entry != 'search':
        assert any('无法解压' in line and '中文短句' not in line for line in lines)
