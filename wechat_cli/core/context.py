"""应用上下文 — 单例持有配置、缓存、密钥等共享状态"""

import atexit
import hashlib
import os
from pathlib import Path

from .config import load_config, STATE_DIR
from .db_cache import DBCache
from .key_utils import load_keys
from .messages import find_media_db_keys, find_msg_db_keys
from .voice_service import EncryptedVoiceService


class AppContext:
    """每次 CLI 调用初始化一次，被所有命令共享。"""

    def __init__(self, config_path=None, model=None, whisper_cli=None, voice_lang=None):
        self.cfg = load_config(config_path)
        self.db_dir = self.cfg["db_dir"]
        self.decrypted_dir = self.cfg["decrypted_dir"]
        self.keys_file = self.cfg["keys_file"]

        if not os.path.exists(self.keys_file):
            raise FileNotFoundError(
                f"密钥文件不存在: {self.keys_file}\n"
                "请运行: wechat-cli init --keys ~/.wx-cli/all_keys.json，或 keys extract --allow-memory-read --save"
            )

        self.all_keys = load_keys(self.keys_file)

        self.cache = DBCache(self.all_keys, self.db_dir)
        atexit.register(self.cache.cleanup)

        self.msg_db_keys = find_msg_db_keys(self.all_keys)
        self.media_db_keys = find_media_db_keys(self.all_keys)

        self.voice_model = model or self.cfg.get("voice_model")
        self.whisper_cli = whisper_cli or self.cfg.get("whisper_cli") or "whisper-cli"
        self.voice_language = voice_lang or self.cfg.get("voice_language") or "auto"
        self.voice_account = "enc:" + hashlib.sha256(
            os.path.realpath(self.db_dir).encode("utf-8")
        ).hexdigest()[:32]
        self.voice = EncryptedVoiceService(
            self.cache,
            self.media_db_keys,
            self.voice_account,
            Path(self.cache._cache_root) / "voice",
            model=self.voice_model,
            whisper_cli=self.whisper_cli,
            language=self.voice_language,
        )
        atexit.register(self.voice.close)

        # 确保状态目录存在
        os.makedirs(STATE_DIR, exist_ok=True)

    def close(self):
        self.voice.close()
        self.cache.cleanup()

    def display_name_fn(self, username, names):
        from .contacts import display_name_for_username
        return display_name_for_username(username, names, self.db_dir, self.cache, self.decrypted_dir)
