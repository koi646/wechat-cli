"""Encrypted-mode lazy offline voice recognition, cache, OpenCC search & WeChat 4.2.1 WAL tests.

All databases, chats, keys, and recordings are 100% synthetic.
"""

import hashlib
import hmac
import json
import os
from pathlib import Path
import sqlite3
import stat
import struct
import subprocess
import sys
import wave

from Crypto.Cipher import AES
import pytest
import zstandard as zstd

from wechat_cli.core import crypto

CHAT_ID = "wxid_synth_friend"
CHAT_NAME = "合成测试好友"
OTHER_ID = "wxid_synth_other"
OTHER_NAME = "合成测试群友"
STAMP = 1765700000  # 2025-12-14 synthetic timestamp
KEY = bytes(range(32))
SALT = bytes(range(16))


def encrypt_sqlite_file(plain_path: Path, enc_path: Path, key: bytes = KEY, salt: bytes = SALT):
    """Encrypt a 4096-byte-page SQLite DB into SQLCipher 4 format."""
    raw = plain_path.read_bytes()
    assert raw.startswith(crypto.SQLITE_HDR)
    assert len(raw) % crypto.PAGE_SZ == 0
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", key, mac_salt, 2, dklen=32)
    out = bytearray()
    for pgno in range(1, len(raw) // crypto.PAGE_SZ + 1):
        page = raw[(pgno - 1) * crypto.PAGE_SZ : pgno * crypto.PAGE_SZ]
        start = crypto.SALT_SZ if pgno == 1 else 0
        # Real SQLite leaves reserve bytes at end of page; zero-fill reserve area for test fixture.
        body = page[start : crypto.PAGE_SZ - crypto.RESERVE_SZ]
        iv = bytes([pgno % 251 + 1]) * 16
        ct = AES.new(key, AES.MODE_CBC, iv).encrypt(body)
        mac = hmac.new(mac_key, ct + iv + struct.pack("<I", pgno), hashlib.sha512).digest()
        out.extend((salt if pgno == 1 else b"") + ct + iv + mac)
    enc_path.parent.mkdir(parents=True, exist_ok=True)
    enc_path.write_bytes(bytes(out))


def make_stale_421_wal(salt1: int = 100, salt2: int = 200, trailing: int = 112) -> bytes:
    """Build a WAL mimicking WeChat 4.2.1 checkpointed WAL with stale frames + 112-byte tail."""
    header = struct.pack(">6I", 0x377F0682, 3007000, crypto.PAGE_SZ, 10, salt1, salt2)
    s1, s2 = crypto._wal_checksum(header, "<")
    data = bytearray(header + struct.pack(">II", s1, s2))
    # Frame 0 from previous checkpoint cycle (salt1 - 1)
    stale_frame = struct.pack(">6I", 1, 0, salt1 - 1, salt2 ^ 0xFF, 0, 0) + b"\x00" * crypto.PAGE_SZ
    data.extend(stale_frame)
    data.extend(b"\x00" * trailing)
    return bytes(data)


def packed_transcript(text: str) -> bytes:
    raw = text.encode("utf-8")
    return bytes([42, 2 + len(raw), 18, len(raw)]) + raw


def init_plain_db(path: Path) -> sqlite3.Connection:
    """Create a 4096-byte page SQLite DB with 80-byte per-page reserve space (SQLCipher 4 layout)."""
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA page_size = 4096")
    conn.execute("CREATE TABLE _init(id INTEGER)")
    conn.execute("DROP TABLE _init")
    conn.commit()
    conn.close()
    raw = bytearray(path.read_bytes())
    raw[20] = crypto.RESERVE_SZ
    path.write_bytes(raw)
    conn = sqlite3.connect(path)
    conn.execute("VACUUM")
    return conn


def create_contact_db(path: Path):
    conn = init_plain_db(path)
    conn.execute("CREATE TABLE contact(username TEXT, nick_name TEXT, remark TEXT)")
    conn.execute("INSERT INTO contact VALUES(?, ?, ?)", (CHAT_ID, "昵称好友", CHAT_NAME))
    conn.execute("INSERT INTO contact VALUES(?, ?, ?)", (OTHER_ID, OTHER_NAME, ""))
    conn.commit()
    conn.close()


def create_session_db(path: Path):
    conn = init_plain_db(path)
    conn.execute(
        "CREATE TABLE SessionTable("
        "username TEXT, unread_count INTEGER, summary TEXT, last_timestamp INTEGER, "
        "last_msg_type INTEGER, last_msg_sender TEXT, last_sender_display_name TEXT)"
    )
    conn.execute(
        "INSERT INTO SessionTable VALUES(?, 0, ?, ?, 34, ?, ?)",
        (CHAT_ID, "[语音]", STAMP + 10, CHAT_ID, CHAT_NAME),
    )
    conn.commit()
    conn.close()


def create_message_db(path: Path, rows_by_chat: dict):
    conn = init_plain_db(path)
    conn.execute("CREATE TABLE Name2Id(user_name TEXT)")
    chat_to_id = {}
    for idx, chat in enumerate(rows_by_chat.keys(), start=1):
        conn.execute("INSERT INTO Name2Id VALUES(?)", (chat,))
        chat_to_id[chat] = idx
    for chat, rows in rows_by_chat.items():
        table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
        conn.execute(
            f"CREATE TABLE [{table}]("
            "local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, "
            "real_sender_id INTEGER, create_time INTEGER, message_content BLOB, "
            "WCDB_CT_message_content INTEGER, packed_info_data BLOB)"
        )
        for row in rows:
            conn.execute(
                f"INSERT INTO [{table}] VALUES(?,?,?,?,?,?,?,?)",
                (
                    row["local_id"],
                    row.get("server_id", 1000 + row["local_id"]),
                    row.get("local_type", 1),
                    row.get("real_sender_id", chat_to_id[chat]),
                    row["create_time"],
                    row.get("message_content"),
                    row.get("ct"),
                    row.get("packed"),
                ),
            )
    conn.commit()
    conn.close()


def create_media_db(path: Path, names: list, voices: list):
    conn = init_plain_db(path)
    conn.execute("CREATE TABLE Name2Id(user_name TEXT)")
    for name in names:
        conn.execute("INSERT INTO Name2Id VALUES(?)", (name,))
    conn.execute(
        "CREATE TABLE VoiceInfo("
        "chat_name_id INTEGER, create_time INTEGER, local_id INTEGER, "
        "svr_id INTEGER, voice_data BLOB)"
    )
    conn.executemany("INSERT INTO VoiceInfo VALUES(?,?,?,?,?)", voices)
    conn.commit()
    conn.close()


def make_wav_bytes(tmp_path: Path) -> bytes:
    wav = tmp_path / "synth.wav"
    with wave.open(str(wav), "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", ""))
        out.writeframes(bytes(3200))
    return wav.read_bytes()


def make_opus_raw_bytes() -> bytes:
    packet = bytes.fromhex("f8fffe")
    return b"#!OPUS_RAW_V1".ljust(16, b"\x00") + (struct.pack("<H", len(packet)) + packet) * 10


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in (
        "WECHAT_CLI_CONFIG",
        "WECHAT_CLI_MODEL",
        "WECHAT_CLI_WHISPER_CLI",
        "WECHAT_CLI_VOICE_LANG",
        "WECHAT_CLI_PLAINTEXT_DIR",
        "WECHAT_CLI_ACCOUNT",
    ):
        monkeypatch.delenv(var, raising=False)

    model = tmp_path / "ggml-synth.bin"
    model.write_bytes(b"lmgg" + bytes(32))
    calls_log = tmp_path / "whisper_calls.jsonl"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    mock_whisper = bin_dir / "whisper-cli"
    mock_whisper.write_text(
        "#!" + sys.executable + "\n"
        "import json, os, sys, wave\n"
        "from pathlib import Path\n"
        "wav_path = sys.argv[sys.argv.index('-f') + 1]\n"
        "lang = sys.argv[sys.argv.index('-l') + 1]\n"
        "with wave.open(wav_path, 'rb') as w:\n"
        "    assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)\n"
        "    assert w.getnframes() > 0\n"
        "with Path(os.environ['CALLS_LOG']).open('a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'argv0': sys.argv[0], 'lang': lang}) + '\\n')\n"
        "if os.getenv('FAIL_ASR'):\n"
        "    sys.exit(1)\n"
        "out_prefix = sys.argv[sys.argv.index('-of') + 1]\n"
        "Path(out_prefix + '.txt').write_text(os.getenv('SYNTH_TRANSCRIPT', '合成语音识别文本'), encoding='utf-8')\n"
    )
    mock_whisper.chmod(0o700)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CALLS_LOG", str(calls_log))

    def build_workspace(
        msg_rows=None,
        media_voices=None,
        extra_msg_rows=None,
        config_extra=None,
        add_421_wal=True,
    ):
        plain_dir = tmp_path / "plain_src"
        plain_dir.mkdir(exist_ok=True)
        db_dir = tmp_path / "xwechat_files" / "account_synth" / "db_storage"
        state_dir = tmp_path / "state"
        state_dir.mkdir(exist_ok=True)

        create_contact_db(plain_dir / "contact.db")
        create_session_db(plain_dir / "session.db")
        create_message_db(plain_dir / "message_0.db", msg_rows or {CHAT_ID: []})
        create_media_db(
            plain_dir / "media_1.db",
            [CHAT_ID, OTHER_ID],
            media_voices or [],
        )

        rel_map = {
            "contact/contact.db": plain_dir / "contact.db",
            "session/session.db": plain_dir / "session.db",
            "message/message_0.db": plain_dir / "message_0.db",
            "message/media_1.db": plain_dir / "media_1.db",
        }
        if extra_msg_rows is not None:
            create_message_db(plain_dir / "message_1.db", extra_msg_rows)
            rel_map["message/message_1.db"] = plain_dir / "message_1.db"

        all_keys = {}
        for rel, src in rel_map.items():
            dst = db_dir / rel
            encrypt_sqlite_file(src, dst)
            if add_421_wal:
                Path(str(dst) + "-wal").write_bytes(make_stale_421_wal())
            all_keys[rel] = {"enc_key": KEY.hex(), "salt": SALT.hex()}

        keys_path = state_dir / "all_keys.json"
        keys_path.write_text(json.dumps(all_keys), encoding="utf-8")
        keys_path.chmod(0o600)
        cfg = {"db_dir": str(db_dir), "keys_file": str(keys_path)}
        if config_extra:
            cfg.update(config_extra)
        cfg_path = state_dir / "config.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        cfg_path.chmod(0o600)
        return cfg_path, db_dir

    def run_cli(cfg_path, *args, check=True, env_extra=None):
        run_env = os.environ.copy()
        if env_extra:
            run_env.update(env_extra)
        res = subprocess.run(
            [sys.executable, "-m", "wechat_cli.main", "--config", str(cfg_path), *args],
            text=True,
            capture_output=True,
            timeout=30,
            env=run_env,
        )
        if check:
            assert res.returncode == 0, f"stderr={res.stderr}\nstdout={res.stdout}"
        return res

    def snapshot_dir(directory: Path):
        return {
            str(p.relative_to(directory)): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest())
            for p in sorted(directory.rglob("*"))
            if p.is_file()
        }

    return {
        "tmp_path": tmp_path,
        "home": home,
        "model": model,
        "calls_log": calls_log,
        "mock_whisper": mock_whisper,
        "build": build_workspace,
        "run": run_cli,
        "snapshot": snapshot_dir,
    }


def test_encrypted_421_wal_and_lazy_transcription_cache_and_readonly(env):
    wav_bytes = make_wav_bytes(env["tmp_path"])
    zctx = zstd.ZstdCompressor()
    voice_xml = zctx.compress(b'<msg><voicemsg voicelength="5200" clientmsgid="abc" /></msg>')

    cfg_path, db_dir = env["build"](
        msg_rows={
            CHAT_ID: [
                {"local_id": 1, "server_id": 1001, "local_type": 34, "create_time": STAMP + 1, "message_content": voice_xml, "ct": 4},
                {"local_id": 2, "server_id": 1002, "local_type": 34, "create_time": STAMP + 2, "message_content": voice_xml, "ct": 4},
                {"local_id": 3, "server_id": 1003, "local_type": 34, "create_time": STAMP + 3, "message_content": voice_xml, "ct": 4},
            ]
        },
        media_voices=[
            (1, STAMP + 1, 1, 1001, wav_bytes),
            (1, STAMP + 2, 2, 1002, wav_bytes),
            (1, STAMP + 3, 3, 1003, wav_bytes),
        ],
    )
    before = env["snapshot"](db_dir)

    # 1. sessions & contacts work cleanly despite 4.2.1 stale-salt + 112-byte tail WAL
    sessions = json.loads(env["run"](cfg_path, "sessions").stdout)
    assert isinstance(sessions, list) and len(sessions) == 1
    contacts = json.loads(env["run"](cfg_path, "contacts").stdout)
    assert isinstance(contacts, list) and len(contacts) == 2

    # 2. history with offset=1, limit=1 ONLY transcribes s:1002 (NOT s:1001 or s:1003)
    res = json.loads(
        env["run"](cfg_path, "--model", str(env["model"]), "history", CHAT_NAME, "--offset", "1", "--limit", "1").stdout
    )
    assert res["count"] == 1
    assert "[语音 5s] (s:1002) 合成语音识别文本" in res["messages"][0]
    assert "<voicemsg" not in res["messages"][0]
    assert res["failures"] is None
    calls = env["calls_log"].read_text(encoding="utf-8").splitlines()
    assert len(calls) == 1

    # 3. Re-reading without --model hits local voice.sqlite3 cache (still 1 whisper call)
    res2 = json.loads(env["run"](cfg_path, "history", CHAT_NAME, "--offset", "1", "--limit", "1").stdout)
    assert "[语音 5s] (s:1002) 合成语音识别文本" in res2["messages"][0]
    assert len(env["calls_log"].read_text(encoding="utf-8").splitlines()) == 1

    # 4. Verify cache file permissions (dir 0700, file 0600) & WeChat DB strictly untouched
    caches = list(env["home"].rglob("voice.sqlite3"))
    assert len(caches) == 1
    assert stat.S_IMODE(caches[0].stat().st_mode) == 0o600
    assert stat.S_IMODE(caches[0].parent.stat().st_mode) == 0o700
    assert env["snapshot"](db_dir) == before


def test_encrypted_priority_embedded_and_search_opencc_no_background_asr(env):
    wav_bytes = make_wav_bytes(env["tmp_path"])
    zctx = zstd.ZstdCompressor()
    voice_xml = zctx.compress(b'<msg><voicemsg voicelength="3000" /></msg>')

    cfg_path, _ = env["build"](
        msg_rows={
            CHAT_ID: [
                {
                    "local_id": 1,
                    "server_id": 2001,
                    "local_type": 34,
                    "create_time": STAMP + 1,
                    "message_content": voice_xml,
                    "ct": 4,
                    "packed": packed_transcript("我們在公園帶雨傘"),
                },
                {
                    "local_id": 2,
                    "server_id": 2002,
                    "local_type": 34,
                    "create_time": STAMP + 2,
                    "message_content": voice_xml,
                    "ct": 4,
                },
                {
                    "local_id": 3,
                    "server_id": 2003,
                    "local_type": 34,
                    "create_time": STAMP + 3,
                    "message_content": voice_xml,
                    "ct": 4,
                },
                {
                    "local_id": 4,
                    "server_id": 2004,
                    "local_type": 1,
                    "create_time": STAMP + 4,
                    "message_content": "普通文本消息",
                },
            ]
        },
        media_voices=[
            (1, STAMP + 1, 1, 2001, wav_bytes),
            (1, STAMP + 2, 2, 2002, wav_bytes),
            (1, STAMP + 3, 3, 2003, wav_bytes),
        ],
    )

    # 1. Search Simplified matches Traditional embedded transcript WITHOUT calling whisper
    hit_emb = json.loads(env["run"](cfg_path, "search", "公园带雨伞", "--type", "voice").stdout)
    assert hit_emb["count"] == 1
    assert "s:2001" in hit_emb["results"][0] and "我們在公園帶雨傘" in hit_emb["results"][0]
    assert not env["calls_log"].exists()

    # 2. Search "voicemsg" does NOT produce XML false positives
    xml_miss = json.loads(env["run"](cfg_path, "search", "voicemsg").stdout)
    assert xml_miss["count"] == 0

    # 3. Lazily recognize ONLY s:2002 (offset=2 skips s:2004 and s:2003)
    env["run"](
        cfg_path,
        "--model",
        str(env["model"]),
        "history",
        CHAT_NAME,
        "--offset",
        "2",
        "--limit",
        "1",
        env_extra={"SYNTH_TRANSCRIPT": "明天去圖書館開會"},
    )
    assert len(env["calls_log"].read_text(encoding="utf-8").splitlines()) == 1

    # 4. Global & chat search find cached Traditional transcript with Simplified query (and vice versa)
    for query in ("图书馆", "圖書館", "开会"):
        hit = json.loads(env["run"](cfg_path, "search", query).stdout)
        assert hit["count"] == 1 and "s:2002" in hit["results"][0] and "明天去圖書館開會" in hit["results"][0]
        hit_chat = json.loads(env["run"](cfg_path, "search", query, "--chat", CHAT_NAME).stdout)
        assert hit_chat["count"] == 1 and "s:2002" in hit_chat["results"][0]

    # 5. Searching an unrelated keyword even with --model NEVER triggers ASR on uncached s:2003
    miss = json.loads(env["run"](cfg_path, "--model", str(env["model"]), "search", "完全不存在的关键词").stdout)
    assert miss["count"] == 0
    assert len(env["calls_log"].read_text(encoding="utf-8").splitlines()) == 1


def test_encrypted_config_json_options_and_graceful_degradation(env):
    wav_bytes = make_wav_bytes(env["tmp_path"])
    cfg_no_model, _ = env["build"](
        msg_rows={
            CHAT_ID: [
                {"local_id": 1, "server_id": 3001, "local_type": 34, "create_time": STAMP + 1, "message_content": None, "packed": packed_transcript("已有微信转文字")},
                {"local_id": 2, "server_id": 3002, "local_type": 34, "create_time": STAMP + 2, "message_content": None},
            ]
        },
        media_voices=[(1, STAMP + 2, 2, 3002, wav_bytes)],
    )

    # Without model: embedded still shows, uncached voice preserved + clear hint in failures / stderr
    hist = json.loads(env["run"](cfg_no_model, "history", CHAT_NAME).stdout)
    assert hist["count"] == 2
    assert any("s:3001" in m and "已有微信转文字" in m for m in hist["messages"])
    assert any("s:3002" in m for m in hist["messages"])
    assert hist["failures"] and "--model" in hist["failures"][0]

    exp = env["run"](cfg_no_model, "export", CHAT_NAME)
    assert "已有微信转文字" in exp.stdout and "s:3002" in exp.stdout
    assert "--model" in exp.stderr

    # With config.json voice_model + whisper_cli + voice_language (transcribing uncached s:3002)
    custom_cli = env["tmp_path"] / "custom-whisper"
    custom_cli.write_text(env["mock_whisper"].read_text(encoding="utf-8"), encoding="utf-8")
    custom_cli.chmod(0o700)
    cfg_with_model, _ = env["build"](
        msg_rows={
            CHAT_ID: [
                {"local_id": 1, "server_id": 3001, "local_type": 34, "create_time": STAMP + 1, "message_content": None},
                {"local_id": 2, "server_id": 3002, "local_type": 34, "create_time": STAMP + 2, "message_content": None},
                {"local_id": 3, "server_id": 3003, "local_type": 34, "create_time": STAMP + 3, "message_content": None},
            ]
        },
        media_voices=[
            (1, STAMP + 2, 2, 3002, wav_bytes),
            (1, STAMP + 3, 3, 3003, wav_bytes),
        ],
        config_extra={
            "voice_model": str(env["model"]),
            "whisper_cli": str(custom_cli),
            "voice_language": "zh",
        },
    )
    # s:3001 still hits persistent cache; s:3002 uses config.json custom whisper_cli + lang=zh
    hist_ok = json.loads(env["run"](cfg_with_model, "history", CHAT_NAME, "--offset", "1", "--limit", "2").stdout)
    assert hist_ok["failures"] is None
    assert any("s:3001" in m and "已有微信转文字" in m for m in hist_ok["messages"])
    assert any("s:3002" in m and "合成语音识别文本" in m for m in hist_ok["messages"])
    call_info = json.loads(env["calls_log"].read_text(encoding="utf-8").splitlines()[-1])
    assert call_info["argv0"] == str(custom_cli)
    assert call_info["lang"] == "zh"

    # CLI --voice-lang overrides config.json voice_language for s:3003
    hist_override = json.loads(
        env["run"](cfg_with_model, "--voice-lang", "en", "history", CHAT_NAME, "--limit", "1").stdout
    )
    assert hist_override["failures"] is None and "s:3003" in hist_override["messages"][0]
    call_info2 = json.loads(env["calls_log"].read_text(encoding="utf-8").splitlines()[-1])
    assert call_info2["lang"] == "en"


def test_encrypted_opus_and_silk_decode_and_backfill_and_import(env):
    from datetime import datetime

    opus_bytes = make_opus_raw_bytes()
    wav_bytes = make_wav_bytes(env["tmp_path"])
    wav_file = env["tmp_path"] / "imported.wav"
    wav_file.write_bytes(wav_bytes)

    voices = [(1, STAMP + 1, 1, 4001, opus_bytes)]
    msg_rows = [
        {"local_id": 1, "server_id": 4001, "local_type": 34, "create_time": STAMP + 1, "message_content": ""},
        {"local_id": 2, "server_id": 4002, "local_type": 34, "create_time": STAMP + 100, "message_content": ""},
    ]
    has_pilk = False
    try:
        import pilk

        pcm = env["tmp_path"] / "silence.pcm"
        silk_file = env["tmp_path"] / "sample.silk"
        pcm.write_bytes(bytes(6400))
        pilk.encode(str(pcm), str(silk_file), pcm_rate=16000, tencent=True)
        voices.append((1, STAMP + 2, 3, 4003, silk_file.read_bytes()))
        msg_rows.append({"local_id": 3, "server_id": 4003, "local_type": 34, "create_time": STAMP + 2, "message_content": ""})
        has_pilk = True
    except ImportError:
        pass

    cfg_path, _ = env["build"](
        msg_rows={CHAT_ID: msg_rows},
        media_voices=voices,
    )

    # voice-backfill range covering s:4001 (OPUS_RAW_V1 via libopus) and optional s:4003 (SILK_V3 via pilk)
    ts1 = datetime.fromtimestamp(STAMP + 1).strftime("%Y-%m-%d %H:%M:%S")
    ts2 = datetime.fromtimestamp(STAMP + 2).strftime("%Y-%m-%d %H:%M:%S")
    bf = json.loads(
        env["run"](
            cfg_path,
            "--model",
            str(env["model"]),
            "voice-backfill",
            CHAT_NAME,
            "--start-time",
            ts1,
            "--end-time",
            ts2,
            env_extra={"SYNTH_TRANSCRIPT": "回填的OPUS语音"},
        ).stdout
    )
    expected_count = 2 if has_pilk else 1
    assert bf == {"matched": expected_count, "succeeded": expected_count, "failures": []}

    # Search immediately finds backfilled transcript without model
    hit = json.loads(env["run"](cfg_path, "search", "OPUS").stdout)
    assert hit["count"] == expected_count and any("s:4001" in r for r in hit["results"])

    # voice-import for s:4002 (no media_1.db entry) then lazy history recognizes it
    imp = env["run"](cfg_path, "voice-import", CHAT_NAME, "s:4002", str(wav_file))
    assert "Audio associated" in imp.stdout
    res = json.loads(
        env["run"](
            cfg_path,
            "history",
            CHAT_NAME,
            "--limit",
            "1",
            env_extra={"WECHAT_CLI_MODEL": str(env["model"]), "SYNTH_TRANSCRIPT": "手动导入语音"},
        ).stdout
    )
    assert res["count"] == 1 and "s:4002" in res["messages"][0] and "手动导入语音" in res["messages"][0]
