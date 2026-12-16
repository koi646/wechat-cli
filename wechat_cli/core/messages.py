"""消息查询 — 分表查找、分页、格式化"""

import hashlib
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
from contextlib import closing
from datetime import datetime

import zstandard as zstd

from .key_utils import key_path_variants
from .voice_cache import embedded_text
from .voice_service import build_voice_matcher

_zstd_dctx = zstd.ZstdDecompressor()
_XML_UNSAFE_RE = re.compile(r'<!DOCTYPE|<!ENTITY', re.IGNORECASE)
_XML_PARSE_MAX_LEN = 20000
_QUERY_LIMIT_MAX = 500
_HISTORY_QUERY_BATCH_SIZE = 500

# 消息类型过滤映射: 名称 -> (base_type,) 或 (base_type, sub_type)
MSG_TYPE_FILTERS = {
    'text': (1,),
    'image': (3,),
    'voice': (34,),
    'video': (43,),
    'sticker': (47,),
    'location': (48,),
    'link': (49,),
    'file': (49, 6),
    'call': (50,),
    'system': (10000,),
}
MSG_TYPE_NAMES = list(MSG_TYPE_FILTERS.keys())


# ---- 消息 DB 发现 ----

def find_msg_db_keys(all_keys):
    return sorted([
        k for k in all_keys
        if any(v.startswith("message/") for v in key_path_variants(k))
        and any(re.search(r"message_\d+\.db$", v) for v in key_path_variants(k))
    ])


def find_media_db_keys(all_keys):
    return sorted([
        k for k in all_keys
        if any(v.startswith("message/") or v.startswith("media/") for v in key_path_variants(k))
        and any(re.search(r"media_\d+\.db$", v) for v in key_path_variants(k))
    ])


def _is_safe_msg_table_name(table_name):
    return bool(re.fullmatch(r'Msg_[0-9a-f]{32}', table_name))


def _find_msg_tables_for_user(username, msg_db_keys, cache):
    table_hash = hashlib.md5(username.encode()).hexdigest()
    table_name = f"Msg_{table_hash}"
    if not _is_safe_msg_table_name(table_name):
        return []
    matches = []
    for rel_key in msg_db_keys:
        path = cache.get(rel_key)
        if not path:
            continue
        conn = sqlite3.connect(path)
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,)
            ).fetchone()
            if not exists:
                continue
            max_ct = conn.execute(f"SELECT MAX(create_time) FROM [{table_name}]").fetchone()[0] or 0
            shard = os.path.basename(rel_key.replace('\\', '/'))
            matches.append({
                'db_path': path, 'table_name': table_name, 'max_create_time': max_ct,
                'rel_key': rel_key, 'shard': shard,
            })
        except Exception:
            pass
        finally:
            conn.close()
    matches.sort(key=lambda x: x['max_create_time'], reverse=True)
    return matches


# ---- 消息类型 ----

def _split_msg_type(t):
    try:
        t = int(t)
    except (TypeError, ValueError):
        return 0, 0
    if t > 0xFFFFFFFF:
        return t & 0xFFFFFFFF, t >> 32
    return t, 0


def format_msg_type(t):
    base_type, _ = _split_msg_type(t)
    return {
        1: '文本', 3: '图片', 34: '语音', 42: '名片',
        43: '视频', 47: '表情', 48: '位置', 49: '链接/文件',
        50: '通话', 10000: '系统', 10002: '撤回',
    }.get(base_type, f'type={t}')


# ---- 内容解压 ----

def decompress_content(content, ct):
    if ct and ct == 4 and isinstance(content, bytes):
        try:
            return _zstd_dctx.decompress(content).decode('utf-8', errors='replace')
        except Exception:
            return None
    if isinstance(content, bytes):
        try:
            return content.decode('utf-8', errors='replace')
        except Exception:
            return None
    return content


# ---- 内容解析 ----

def _parse_message_content(content, local_type, is_group):
    if content is None:
        return '', ''
    if isinstance(content, bytes):
        return '', '(二进制内容)'
    sender = ''
    text = content
    if is_group and ':\n' in content:
        sender, text = content.split(':\n', 1)
    return sender, text


def _collapse_text(text):
    if not text:
        return ''
    return re.sub(r'\s+', ' ', text).strip()


def _parse_xml_root(content):
    if not content or len(content) > _XML_PARSE_MAX_LEN or _XML_UNSAFE_RE.search(content):
        return None
    try:
        return ET.fromstring(content)
    except ET.ParseError:
        return None


def _parse_int(value, fallback=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _format_app_message_text(content, local_type, is_group, chat_username, chat_display_name, names, _display_name_fn, resolve_media=False, db_dir=None, create_time_ts=0):
    if not content or '<appmsg' not in content:
        return None
    _, sub_type = _split_msg_type(local_type)
    root = _parse_xml_root(content)
    if root is None:
        return None
    appmsg = root.find('.//appmsg')
    if appmsg is None:
        return None
    title = _collapse_text(appmsg.findtext('title') or '')
    app_type = _parse_int((appmsg.findtext('type') or '').strip(), _parse_int(sub_type, 0))

    if app_type == 57:
        ref = appmsg.find('.//refermsg')
        ref_content = ''
        ref_display_name = ''
        if ref is not None:
            ref_display_name = (ref.findtext('displayname') or '').strip()
            ref_content = _collapse_text(ref.findtext('content') or '')
        if len(ref_content) > 160:
            ref_content = ref_content[:160] + "..."
        quote_text = title or "[引用消息]"
        if ref_content:
            prefix = f"回复 {ref_display_name}: " if ref_display_name else "回复: "
            quote_text += f"\n  ↳ {prefix}{ref_content}"
        return quote_text
    if app_type == 6:
        # Try to resolve file path
        if resolve_media and db_dir:
            msg_dir = os.path.join(os.path.dirname(db_dir), "msg", "file")
            if title and os.path.isdir(msg_dir):
                from datetime import datetime as _dt
                dt = _dt.fromtimestamp(create_time_ts) if create_time_ts else None
                if dt:
                    file_dir = os.path.join(msg_dir, dt.strftime("%Y-%m"))
                    if os.path.isdir(file_dir):
                        target = os.path.join(file_dir, title)
                        if os.path.isfile(target):
                            return f"[文件] {title}\n  {target}"
                        # Fuzzy match
                        for f in os.listdir(file_dir):
                            if title in f or f in title:
                                return f"[文件] {title}\n  {os.path.join(file_dir, f)}"
        return f"[文件] {title}" if title else "[文件]"
    if app_type == 5:
        return f"[链接] {title}" if title else "[链接]"
    if app_type in (33, 36, 44):
        return f"[小程序] {title}" if title else "[小程序]"
    if title:
        return f"[链接/文件] {title}"
    return "[链接/文件]"


def _format_voip_message_text(content):
    if not content or '<voip' not in content:
        return None
    root = _parse_xml_root(content)
    if root is None:
        return "[通话]"
    raw_text = _collapse_text(root.findtext('.//msg') or '')
    if not raw_text:
        return "[通话]"
    status_map = {
        'Canceled': '已取消', 'Line busy': '对方忙线',
        'Call not answered': '未接听', "Call wasn't answered": '未接听',
    }
    if raw_text.startswith('Duration:'):
        duration = raw_text.split(':', 1)[1].strip()
        return f"[通话] 通话时长 {duration}" if duration else "[通话]"
    return f"[通话] {status_map.get(raw_text, raw_text)}"


def _format_voice_message_text(content):
    if not content or '<voicemsg' not in content:
        return None
    root = _parse_xml_root(content)
    if root is None:
        return "[语音]"
    voicemsg = root.find('.//voicemsg')
    if voicemsg is None:
        return "[语音]"
    ms = _parse_int(voicemsg.attrib.get('voicelength'), 0)
    if ms > 0:
        secs = max(1, round(ms / 1000))
        return f"[语音 {secs}s]"
    return "[语音]"


def _resolve_media_path(db_dir, content, local_type, create_time_ts, chat_username=None):
    """尝试解析媒体文件在磁盘上的路径。

    Args:
        db_dir: 微信 db_storage 目录
        content: 解压后的 message_content
        local_type: 消息类型
        create_time_ts: 消息时间戳
        chat_username: 聊天对象 username（用于定位 attach 子目录）

    Returns:
        (path, exists) 元组，path 为 None 表示无法解析
    """
    base_type = local_type & 0xFFFFFFFF
    wechat_base = os.path.dirname(db_dir)
    msg_dir = os.path.join(wechat_base, "msg")
    if not os.path.isdir(msg_dir):
        return None, False

    from datetime import datetime
    dt = datetime.fromtimestamp(create_time_ts)
    date_prefix = dt.strftime("%Y-%m")

    # 文件消息 (type 49, sub 6): msg/file/YYYY-MM/filename
    if base_type == 49 and content:
        root = _parse_xml_root(content)
        if root is not None:
            appmsg = root.find('.//appmsg')
            if appmsg is not None:
                app_type = _parse_int((appmsg.findtext('type') or '').strip())
                if app_type == 6:
                    title = (appmsg.findtext('title') or '').strip()
                    if title:
                        file_dir = os.path.join(msg_dir, "file", date_prefix)
                        if os.path.isdir(file_dir):
                            # 精确匹配文件名
                            target = os.path.join(file_dir, title)
                            if os.path.isfile(target):
                                return target, True
                            # 模糊匹配（文件名可能有细微差异）
                            for f in os.listdir(file_dir):
                                if title in f or f in title:
                                    return os.path.join(file_dir, f), True
        return None, False

    # 图片消息 (type 3): msg/attach/<hash>/YYYY-MM/Img/*.dat
    # 视频/语音消息: msg/video/YYYY-MM/ 或 msg/attach/
    if base_type in (3, 34, 43):
        # 搜索 attach 目录下对应月份的文件
        attach_dir = os.path.join(msg_dir, "attach")
        if not os.path.isdir(attach_dir):
            return None, False

        # 尝试用 chat_username 的 MD5 匹配 attach 子目录
        target_hash = None
        if chat_username:
            h = hashlib.md5(chat_username.encode()).hexdigest()
            candidate = os.path.join(attach_dir, h)
            if os.path.isdir(candidate):
                target_hash = h

        # 限定搜索范围：目标目录或所有目录
        search_dirs = [target_hash] if target_hash else [
            d for d in os.listdir(attach_dir)
            if os.path.isdir(os.path.join(attach_dir, d))
        ]

        sub_dir_name = "Img" if base_type == 3 else ("Video" if base_type == 43 else "Voice")

        for d in search_dirs:
            sub = os.path.join(attach_dir, d, date_prefix, sub_dir_name)
            if os.path.isdir(sub):
                files = [f for f in os.listdir(sub) if not f.endswith("_h.dat")]
                if files:
                    # 返回目录路径（具体是哪个文件无法从 XML 精确匹配）
                    sample = files[0]
                    return os.path.join(sub, sample), True

        # 视频：也检查 msg/video/
        if base_type == 43:
            video_dir = os.path.join(msg_dir, "video", date_prefix)
            if os.path.isdir(video_dir):
                thumbs = [f for f in os.listdir(video_dir) if f.endswith("_thumb.jpg")]
                if thumbs:
                    return os.path.join(video_dir, thumbs[0]), True

    return None, False


def _format_message_text(local_id, local_type, content, is_group, chat_username, chat_display_name, names, display_name_fn, db_dir=None, create_time_ts=0, resolve_media=False):
    sender, text = _parse_message_content(content, local_type, is_group)
    base_type, _ = _split_msg_type(local_type)

    media_path = None
    media_exists = False
    if resolve_media and db_dir and content:
        try:
            media_path, media_exists = _resolve_media_path(
                db_dir, content, local_type, create_time_ts, chat_username
            )
        except Exception:
            pass

    if base_type == 3:
        if media_path:
            tag = f"[图片] {media_path}"
            if not media_exists:
                tag += " (文件不存在)"
        else:
            tag = f"[图片] (local_id={local_id})"
        text = tag
    elif base_type == 34:
        voice_formatted = _format_voice_message_text(text)
        if voice_formatted is not None:
            text = voice_formatted
        else:
            text = f"[语音] {text}" if text else "[语音]"
    elif base_type == 47:
        text = "[表情]"
    elif base_type == 50:
        text = _format_voip_message_text(text) or "[通话]"
    elif base_type == 49:
        text = _format_app_message_text(
            text, local_type, is_group, chat_username, chat_display_name, names, display_name_fn,
            resolve_media=resolve_media, db_dir=db_dir, create_time_ts=create_time_ts
        ) or "[链接/文件]"
    elif base_type != 1:
        type_label = format_msg_type(local_type)
        text = f"[{type_label}] {text}" if text else f"[{type_label}]"
    return sender, text


# ---- Name2Id ----

def _load_name2id_maps(conn):
    id_to_username = {}
    try:
        rows = conn.execute("SELECT rowid, user_name FROM Name2Id").fetchall()
    except sqlite3.Error:
        return id_to_username
    for rowid, user_name in rows:
        if not user_name:
            continue
        id_to_username[rowid] = user_name
    return id_to_username


# ---- 发送者解析 ----

def _resolve_sender_label(real_sender_id, sender_from_content, is_group, chat_username, chat_display_name, names, id_to_username, display_name_fn):
    sender_username = id_to_username.get(real_sender_id, '')
    if is_group:
        if sender_username and sender_username != chat_username:
            return display_name_fn(sender_username, names)
        if sender_from_content:
            return display_name_fn(sender_from_content, names)
        return ''
    if sender_username == chat_username:
        return chat_display_name
    if sender_username:
        return display_name_fn(sender_username, names)
    return ''


# ---- SQL 查询 ----

def _build_message_filters(start_ts=None, end_ts=None, keyword='', msg_type_filter=None):
    clauses = []
    params = []
    if start_ts is not None:
        clauses.append('create_time >= ?')
        params.append(start_ts)
    if end_ts is not None:
        clauses.append('create_time <= ?')
        params.append(end_ts)
    if keyword:
        clauses.append('message_content LIKE ?')
        params.append(f'%{keyword}%')
    if msg_type_filter is not None:
        base_type = msg_type_filter[0]
        clauses.append('(local_type & 0xFFFFFFFF) = ?')
        params.append(base_type)
        if len(msg_type_filter) > 1:
            clauses.append('((local_type >> 32) & 0xFFFFFFFF) = ?')
            params.append(msg_type_filter[1])
    return clauses, params


def _table_column_exprs(conn, table_name):
    columns = {r[1] for r in conn.execute(f"PRAGMA table_info([{table_name}])")}
    server_col = next((k for k in ('server_id', 'svr_id', 'msg_svr_id') if k in columns), None)
    server_expr = f'[{server_col}]' if server_col else 'NULL'
    sender_expr = '[real_sender_id]' if 'real_sender_id' in columns else 'NULL'
    ct_expr = '[WCDB_CT_message_content]' if 'WCDB_CT_message_content' in columns else 'NULL'
    has_packed = 'packed_info_data' in columns
    packed_expr = '[packed_info_data]' if has_packed else 'NULL'
    return server_expr, sender_expr, ct_expr, packed_expr, has_packed


def _row8_to_dict(row):
    return {
        'local_id': row[0],
        'local_type': row[1],
        'create_time': row[2],
        'real_sender_id': row[3],
        'message_content': row[4],
        'WCDB_CT_message_content': row[5],
        'server_id': row[6],
        'packed_info_data': row[7],
    }


def _message_identity(row_dict, shard):
    server_id = row_dict.get('server_id')
    if server_id:
        return f"s:{server_id}"
    return f"l:{shard}:{row_dict['local_id']}"


def _query_messages(conn, table_name, start_ts=None, end_ts=None, keyword='', limit=20, offset=0, msg_type_filter=None):
    if not _is_safe_msg_table_name(table_name):
        raise ValueError(f'非法消息表名: {table_name}')
    clauses, params = _build_message_filters(start_ts, end_ts, keyword, msg_type_filter)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ''
    sql = f"""
        SELECT local_id, local_type, create_time, real_sender_id, message_content,
               WCDB_CT_message_content
        FROM [{table_name}]
        {where_sql}
        ORDER BY create_time DESC
    """
    if limit is None:
        return conn.execute(sql, params).fetchall()
    sql += "\n        LIMIT ? OFFSET ?"
    return conn.execute(sql, (*params, limit, offset)).fetchall()


def _query_messages_extended(conn, table_name, start_ts=None, end_ts=None, keyword='', limit=20, offset=0,
                             msg_type_filter=None, exclude_voice=False):
    if not _is_safe_msg_table_name(table_name):
        raise ValueError(f'非法消息表名: {table_name}')
    server_expr, sender_expr, ct_expr, packed_expr, _ = _table_column_exprs(conn, table_name)
    clauses, params = _build_message_filters(start_ts, end_ts, keyword, msg_type_filter)
    if exclude_voice:
        clauses.append('(local_type & 0xFFFFFFFF) != 34')
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ''
    sql = f"""
        SELECT local_id, local_type, create_time, {sender_expr}, message_content,
               {ct_expr}, {server_expr}, {packed_expr}
        FROM [{table_name}]
        {where_sql}
        ORDER BY create_time DESC, local_id DESC
    """
    if limit is None:
        return conn.execute(sql, params).fetchall()
    sql += "\n        LIMIT ? OFFSET ?"
    return conn.execute(sql, (*params, limit, offset)).fetchall()


def _query_voice_search_candidates(conn, table_name, keyword, start_ts=None, end_ts=None, cached_times=None):
    if not _is_safe_msg_table_name(table_name):
        raise ValueError(f'非法消息表名: {table_name}')
    server_expr, sender_expr, ct_expr, packed_expr, has_packed = _table_column_exprs(conn, table_name)
    clauses = ['(local_type & 0xFFFFFFFF) = 34']
    params = []
    if start_ts is not None:
        clauses.append('create_time >= ?')
        params.append(start_ts)
    if end_ts is not None:
        clauses.append('create_time <= ?')
        params.append(end_ts)

    or_terms = []
    if has_packed:
        or_terms.append('length(packed_info_data) >= 5')
    if keyword:
        or_terms.append('message_content LIKE ?')
        params.append(f'%{keyword}%')
    cached_list = sorted(cached_times) if cached_times else []
    if cached_list and len(cached_list) <= 500:
        placeholders = ','.join('?' for _ in cached_list)
        or_terms.append(f'create_time IN ({placeholders})')
        params.extend(cached_list)
    elif len(cached_list) > 500:
        or_terms = []  # 缓存命中时间点过多时直接扫描该表全部语音行

    if or_terms:
        clauses.append('(' + ' OR '.join(or_terms) + ')')
    where_sql = 'WHERE ' + ' AND '.join(clauses)
    sql = f"""
        SELECT local_id, local_type, create_time, {sender_expr}, message_content,
               {ct_expr}, {server_expr}, {packed_expr}
        FROM [{table_name}]
        {where_sql}
        ORDER BY create_time DESC, local_id DESC
    """
    return conn.execute(sql, params).fetchall()


# ---- 时间解析 ----

def parse_time_value(value, field_name, is_end=False):
    value = (value or '').strip()
    if not value:
        return None
    formats = [
        ('%Y-%m-%d %H:%M:%S', False),
        ('%Y-%m-%d %H:%M', False),
        ('%Y-%m-%d', True),
    ]
    for fmt, date_only in formats:
        try:
            dt = datetime.strptime(value, fmt)
            if date_only and is_end:
                dt = dt.replace(hour=23, minute=59, second=59)
            return int(dt.timestamp())
        except ValueError:
            continue
    raise ValueError(f"{field_name} 格式无效: {value}。支持 YYYY-MM-DD / YYYY-MM-DD HH:MM / YYYY-MM-DD HH:MM:SS")


def parse_time_range(start_time='', end_time=''):
    start_ts = parse_time_value(start_time, 'start_time', is_end=False)
    end_ts = parse_time_value(end_time, 'end_time', is_end=True)
    if start_ts is not None and end_ts is not None and start_ts > end_ts:
        raise ValueError('start_time 不能晚于 end_time')
    return start_ts, end_ts


def validate_pagination(limit, offset=0, limit_max=_QUERY_LIMIT_MAX):
    if limit <= 0:
        raise ValueError("limit 必须大于 0")
    if limit_max is not None and limit > limit_max:
        raise ValueError(f"limit 不能大于 {limit_max}")
    if offset < 0:
        raise ValueError("offset 不能小于 0")


# ---- 聊天上下文 ----

def resolve_chat_context(chat_name, msg_db_keys, cache, decrypted_dir):
    from .contacts import resolve_username, get_contact_names
    username = resolve_username(chat_name, cache, decrypted_dir)
    if not username:
        return None
    names = get_contact_names(cache, decrypted_dir)
    display_name = names.get(username, username)
    message_tables = _find_msg_tables_for_user(username, msg_db_keys, cache)
    if not message_tables:
        return {
            'query': chat_name, 'username': username, 'display_name': display_name,
            'db_path': None, 'table_name': None, 'message_tables': [],
            'is_group': '@chatroom' in username,
        }
    primary = message_tables[0]
    return {
        'query': chat_name, 'username': username, 'display_name': display_name,
        'db_path': primary['db_path'], 'table_name': primary['table_name'],
        'message_tables': message_tables, 'is_group': '@chatroom' in username,
    }


def _iter_table_contexts(ctx):
    tables = ctx.get('message_tables') or []
    if not tables and ctx.get('db_path') and ctx.get('table_name'):
        tables = [{'db_path': ctx['db_path'], 'table_name': ctx['table_name']}]
    for table in tables:
        yield {
            'query': ctx['query'], 'username': ctx['username'], 'display_name': ctx['display_name'],
            'db_path': table['db_path'], 'table_name': table['table_name'],
            'rel_key': table.get('rel_key', ''),
            'shard': table.get('shard') or os.path.basename(table['db_path']),
            'is_group': ctx['is_group'],
        }


def _candidate_page_size(limit, offset):
    return limit + offset


def _page_ranked_entries(entries, limit, offset):
    ordered = sorted(entries, key=lambda item: item[0], reverse=True)
    paged = ordered[offset:offset + limit]
    paged.sort(key=lambda item: item[0])
    return paged


def _dedupe_candidates(candidates):
    unique = {}
    for item in candidates:
        key = item['dedupe_key']
        if key not in unique or (item['has_embedded'] and not unique[key]['has_embedded']):
            unique[key] = item
    return list(unique.values())


# ---- 构建行 ----

def _build_history_line(row, ctx, names, id_to_username, display_name_fn, resolve_media=False, db_dir=None):
    local_id, local_type, create_time, real_sender_id, content, ct = row
    time_str = datetime.fromtimestamp(create_time).strftime('%Y-%m-%d %H:%M')
    content = decompress_content(content, ct)
    if content is None:
        content = '(无法解压)'
    sender, text = _format_message_text(
        local_id, local_type, content, ctx['is_group'], ctx['username'], ctx['display_name'], names, display_name_fn,
        db_dir=db_dir, create_time_ts=create_time, resolve_media=resolve_media,
    )
    sender_label = _resolve_sender_label(
        real_sender_id, sender, ctx['is_group'], ctx['username'], ctx['display_name'], names, id_to_username, display_name_fn
    )
    if sender_label:
        return create_time, f'[{time_str}] {sender_label}: {text}'
    return create_time, f'[{time_str}] {text}'


def _build_search_entry(row, ctx, names, id_to_username, display_name_fn, resolve_media=False, db_dir=None):
    local_id, local_type, create_time, real_sender_id, content, ct = row
    content = decompress_content(content, ct)
    if content is None:
        return None
    sender, text = _format_message_text(
        local_id, local_type, content, ctx['is_group'], ctx['username'], ctx['display_name'], names, display_name_fn,
        db_dir=db_dir, create_time_ts=create_time, resolve_media=resolve_media,
    )
    if text and len(text) > 300:
        text = text[:300] + '...'
    sender_label = _resolve_sender_label(
        real_sender_id, sender, ctx['is_group'], ctx['username'], ctx['display_name'], names, id_to_username, display_name_fn
    )
    time_str = datetime.fromtimestamp(create_time).strftime('%Y-%m-%d %H:%M')
    entry = f"[{time_str}] [{ctx['display_name']}]"
    if sender_label:
        entry += f" {sender_label}:"
    entry += f" {text}"
    return create_time, entry


def _format_final_candidate(item, formatter, voice_service=None, resolve_media=False, db_dir=None):
    row_dict = item['row_dict']
    ctx = item['ctx']
    is_voice = item['is_voice']
    body = row_dict['message_content']
    encoding = row_dict['WCDB_CT_message_content']
    if is_voice and body in (None, '', b''):
        body, encoding = '', None
    elif is_voice and formatter is _build_search_entry:
        decompressed = item.get('body_text')
        if decompressed is None and body not in (None, '', b''):
            decompressed = decompress_content(body, encoding)
        body, encoding = (decompressed if decompressed is not None else '(无法解压)'), None

    parts = (
        row_dict['local_id'], row_dict['local_type'], row_dict['create_time'],
        row_dict['real_sender_id'], body, encoding,
    )
    entry = formatter(
        parts, ctx, item['names'], item['id_to_username'], item['display_name_fn'],
        resolve_media=resolve_media, db_dir=db_dir,
    )
    if not entry:
        return None, None
    line = entry[1]
    problem_line = None
    if is_voice and voice_service is not None:
        shard = ctx['shard']
        chat = ctx['username']
        key = voice_service.key_for(chat, row_dict, shard)
        transcript, problem = voice_service.transcript(key, row_dict, shard, chat)
        line += f' ({key[2]})'
        if transcript:
            line += ' ' + transcript
        if problem:
            problem_line = f"{ctx['display_name']} {key[2]}: {problem}"
    return line, problem_line


# ---- 聊天记录查询 ----

def collect_chat_history(ctx, names, display_name_fn, start_ts=None, end_ts=None, limit=20, offset=0,
                         msg_type_filter=None, resolve_media=False, db_dir=None, voice_service=None):
    candidates = []
    failures = []
    candidate_limit = _candidate_page_size(limit, offset)
    batch_size = min(candidate_limit, _HISTORY_QUERY_BATCH_SIZE)

    for table_ctx in _iter_table_contexts(ctx):
        try:
            with closing(sqlite3.connect(table_ctx['db_path'])) as conn:
                id_to_username = _load_name2id_maps(conn)
                fetch_offset = 0
                before = len(candidates)
                while len(candidates) - before < candidate_limit:
                    rows = _query_messages_extended(
                        conn, table_ctx['table_name'],
                        start_ts=start_ts, end_ts=end_ts,
                        limit=batch_size, offset=fetch_offset,
                        msg_type_filter=msg_type_filter,
                    )
                    if not rows:
                        break
                    fetch_offset += len(rows)
                    for row in rows:
                        row_dict = _row8_to_dict(row)
                        is_voice = (row_dict['local_type'] & 0xFFFFFFFF) == 34
                        msg_id = _message_identity(row_dict, table_ctx['shard'])
                        candidates.append({
                            'create_time': row_dict['create_time'],
                            'local_id': row_dict['local_id'],
                            'dedupe_key': (table_ctx['username'], msg_id),
                            'has_embedded': bool(is_voice and embedded_text(row_dict['packed_info_data'])),
                            'is_voice': is_voice,
                            'row_dict': row_dict,
                            'ctx': table_ctx,
                            'id_to_username': id_to_username,
                            'names': names,
                            'display_name_fn': display_name_fn,
                        })
                        if len(candidates) - before >= candidate_limit:
                            break
                    if len(rows) < batch_size:
                        break
        except Exception as e:
            failures.append(f"{table_ctx['db_path']}: {e}")

    deduped = _dedupe_candidates(candidates)
    deduped.sort(key=lambda item: (item['create_time'], item['local_id']), reverse=True)
    paged = deduped[offset:offset + limit]
    paged.sort(key=lambda item: (item['create_time'], item['local_id']))

    lines = []
    for item in paged:
        try:
            line, problem = _format_final_candidate(
                item, _build_history_line,
                voice_service=voice_service,
                resolve_media=resolve_media,
                db_dir=db_dir,
            )
            if line is not None:
                lines.append(line)
            if problem:
                failures.append(problem)
        except Exception as e:
            failures.append(f"local_id={item['local_id']}: {e}")
    return lines, failures


# ---- 搜索查询 ----

def _collect_search_entries(conn, contexts, names, keyword, display_name_fn, start_ts=None, end_ts=None,
                            candidate_limit=20, msg_type_filter=None, voice_service=None,
                            preloaded_cache=None):
    collected = []
    failures = []
    id_to_username = _load_name2id_maps(conn)
    batch_size = candidate_limit
    include_voice = voice_service is not None and (msg_type_filter is None or msg_type_filter[0] == 34)
    include_non_voice = msg_type_filter is None or msg_type_filter[0] != 34
    voice_matcher = build_voice_matcher(keyword) if include_voice else None
    needle = keyword.casefold()
    matched_cache, cached_times_by_chat = preloaded_cache if preloaded_cache is not None else ({}, {})

    for ctx in contexts:
        try:
            if include_non_voice or not include_voice:
                fetch_offset = 0
                non_voice_count = 0
                while non_voice_count < candidate_limit:
                    rows = _query_messages_extended(
                        conn, ctx['table_name'],
                        start_ts=start_ts, end_ts=end_ts,
                        keyword=keyword, limit=batch_size, offset=fetch_offset,
                        msg_type_filter=msg_type_filter,
                        exclude_voice=include_voice,
                    )
                    if not rows:
                        break
                    fetch_offset += len(rows)
                    for row in rows:
                        row_dict = _row8_to_dict(row)
                        if voice_service is None:
                            formatted = _build_search_entry(row[:6], ctx, names, id_to_username, display_name_fn)
                            if formatted:
                                collected.append(formatted)
                                non_voice_count += 1
                        else:
                            if decompress_content(row_dict['message_content'], row_dict['WCDB_CT_message_content']) is None:
                                continue
                            msg_id = _message_identity(row_dict, ctx['shard'])
                            collected.append({
                                'create_time': row_dict['create_time'],
                                'local_id': row_dict['local_id'],
                                'dedupe_key': (ctx['username'] or ctx['table_name'], msg_id),
                                'has_embedded': False,
                                'is_voice': False,
                                'row_dict': row_dict,
                                'ctx': ctx,
                                'id_to_username': id_to_username,
                                'names': names,
                                'display_name_fn': display_name_fn,
                            })
                            non_voice_count += 1
                        if non_voice_count >= candidate_limit:
                            break
                    if len(rows) < batch_size:
                        break

            if include_voice:
                chat_times = cached_times_by_chat.get(ctx['username'])
                vrows = _query_voice_search_candidates(
                    conn, ctx['table_name'], keyword,
                    start_ts=start_ts, end_ts=end_ts, cached_times=chat_times,
                )
                voice_count = 0
                for row in vrows:
                    row_dict = _row8_to_dict(row)
                    msg_id = _message_identity(row_dict, ctx['shard'])
                    emb = embedded_text(row_dict['packed_info_data'])
                    cached_t = matched_cache.get((ctx['username'], msg_id, row_dict['create_time']), '')
                    effective_transcript = emb or cached_t
                    body_text = decompress_content(row_dict['message_content'], row_dict['WCDB_CT_message_content'])
                    body_matched = bool(
                        body_text and '<voicemsg' not in body_text and needle in body_text.casefold()
                    )
                    if not body_matched and not voice_matcher(effective_transcript):
                        continue
                    collected.append({
                        'create_time': row_dict['create_time'],
                        'local_id': row_dict['local_id'],
                        'dedupe_key': (ctx['username'] or ctx['table_name'], msg_id),
                        'has_embedded': bool(emb),
                        'is_voice': True,
                        'row_dict': row_dict,
                        'body_text': body_text,
                        'ctx': ctx,
                        'id_to_username': id_to_username,
                        'names': names,
                        'display_name_fn': display_name_fn,
                    })
                    voice_count += 1
                    if voice_count >= candidate_limit:
                        break
        except Exception as e:
            failures.append(f"{ctx['display_name']}: {e}")
    return collected, failures


def collect_chat_search(ctx, names, keyword, display_name_fn, start_ts=None, end_ts=None,
                        candidate_limit=20, msg_type_filter=None, voice_service=None,
                        preloaded_cache=None):
    collected = []
    failures = []
    if voice_service is not None and preloaded_cache is None and (
        msg_type_filter is None or msg_type_filter[0] == 34
    ):
        preloaded_cache = voice_service.matching_cache(
            keyword, chats=[ctx['username']], start_ts=start_ts, end_ts=end_ts
        )
    contexts_by_db = {}
    for table_ctx in _iter_table_contexts(ctx):
        contexts_by_db.setdefault(table_ctx['db_path'], []).append(table_ctx)

    for db_path, db_contexts in contexts_by_db.items():
        try:
            with closing(sqlite3.connect(db_path)) as conn:
                db_entries, db_failures = _collect_search_entries(
                    conn, db_contexts, names, keyword, display_name_fn,
                    start_ts=start_ts, end_ts=end_ts, candidate_limit=candidate_limit,
                    msg_type_filter=msg_type_filter, voice_service=voice_service,
                    preloaded_cache=preloaded_cache,
                )
                collected.extend(db_entries)
                failures.extend(db_failures)
        except Exception as e:
            failures.extend(f"{tc['display_name']}: {e}" for tc in db_contexts)
    return collected, failures


def search_all_messages(msg_db_keys, cache, names, keyword, display_name_fn, start_ts=None, end_ts=None,
                        candidate_limit=20, msg_type_filter=None, voice_service=None):
    collected = []
    failures = []
    preloaded_cache = None
    if voice_service is not None and (msg_type_filter is None or msg_type_filter[0] == 34):
        preloaded_cache = voice_service.matching_cache(
            keyword, chats=None, start_ts=start_ts, end_ts=end_ts
        )
    for rel_key in msg_db_keys:
        path = cache.get(rel_key)
        if not path:
            continue
        shard = os.path.basename(rel_key.replace('\\', '/'))
        try:
            with closing(sqlite3.connect(path)) as conn:
                contexts = _load_search_contexts_from_db(conn, path, names, shard=shard, rel_key=rel_key)
                db_entries, db_failures = _collect_search_entries(
                    conn, contexts, names, keyword, display_name_fn,
                    start_ts=start_ts, end_ts=end_ts, candidate_limit=candidate_limit,
                    msg_type_filter=msg_type_filter, voice_service=voice_service,
                    preloaded_cache=preloaded_cache,
                )
                collected.extend(db_entries)
                failures.extend(db_failures)
        except Exception as e:
            failures.append(f"{rel_key}: {e}")
    return collected, failures


def finalize_search_entries(entries, limit, offset, voice_service=None):
    """Deduplicate, paginate, and lazily resolve voice transcripts only on final hits."""
    if not entries:
        return [], []
    if not isinstance(entries[0], dict):
        return [line for _, line in _page_ranked_entries(entries, limit, offset)], []
    deduped = _dedupe_candidates(entries)
    deduped.sort(key=lambda item: (item['create_time'], item['local_id']), reverse=True)
    paged = deduped[offset:offset + limit]
    paged.sort(key=lambda item: (item['create_time'], item['local_id']))
    lines = []
    failures = []
    for item in paged:
        line, problem = _format_final_candidate(item, _build_search_entry, voice_service=voice_service)
        if line is not None:
            lines.append(line)
        if problem:
            failures.append(problem)
    return lines, failures


def iter_chat_voice_rows(ctx, start_ts=None, end_ts=None):
    """Yield deduplicated voice message dicts (row_dict, shard, username) for a chat."""
    candidates = []
    for table_ctx in _iter_table_contexts(ctx):
        with closing(sqlite3.connect(table_ctx['db_path'])) as conn:
            rows = _query_messages_extended(
                conn, table_ctx['table_name'],
                start_ts=start_ts, end_ts=end_ts,
                limit=None, msg_type_filter=(34,),
            )
            for row in rows:
                row_dict = _row8_to_dict(row)
                msg_id = _message_identity(row_dict, table_ctx['shard'])
                candidates.append({
                    'create_time': row_dict['create_time'],
                    'local_id': row_dict['local_id'],
                    'dedupe_key': (table_ctx['username'], msg_id),
                    'has_embedded': bool(embedded_text(row_dict['packed_info_data'])),
                    'row_dict': row_dict,
                    'shard': table_ctx['shard'],
                    'username': table_ctx['username'],
                })
    deduped = _dedupe_candidates(candidates)
    deduped.sort(key=lambda item: (item['create_time'], item['local_id']), reverse=True)
    for item in deduped:
        yield item['row_dict'], item['shard'], item['username']


def _load_search_contexts_from_db(conn, db_path, names, shard=None, rel_key=''):
    tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
    ).fetchall()
    table_to_username = {}
    try:
        for (user_name,) in conn.execute("SELECT user_name FROM Name2Id").fetchall():
            if not user_name:
                continue
            table_hash = hashlib.md5(user_name.encode()).hexdigest()
            table_to_username[f"Msg_{table_hash}"] = user_name
    except sqlite3.Error:
        pass
    contexts = []
    shard_name = shard or os.path.basename(db_path)
    for (table_name,) in tables:
        username = table_to_username.get(table_name, '')
        display_name = names.get(username, username) if username else table_name
        contexts.append({
            'query': display_name, 'username': username, 'display_name': display_name,
            'db_path': db_path, 'table_name': table_name,
            'rel_key': rel_key, 'shard': shard_name,
            'is_group': '@chatroom' in username,
        })
    return contexts


# ---- 多聊天上下文解析 ----

def resolve_chat_contexts(chat_names, msg_db_keys, cache, decrypted_dir):
    resolved = []
    unresolved = []
    missing_tables = []
    seen = set()
    for chat_name in chat_names:
        name = (chat_name or '').strip()
        if not name:
            unresolved.append('(空)')
            continue
        ctx = resolve_chat_context(name, msg_db_keys, cache, decrypted_dir)
        if not ctx:
            unresolved.append(name)
            continue
        if not ctx['message_tables']:
            missing_tables.append(ctx['display_name'])
            continue
        if ctx['username'] in seen:
            continue
        seen.add(ctx['username'])
        resolved.append(ctx)
    return resolved, unresolved, missing_tables


# ---- 聊天统计 ----

def collect_chat_stats(ctx, names, display_name_fn, start_ts=None, end_ts=None):
    """聚合统计指定聊天的消息数据。

    返回: {
        total, type_breakdown: {type_name: count},
        top_senders: [{name, count}],
        hourly: {0:N, ..., 23:N}
    }
    """
    type_map = {
        1: '文本', 3: '图片', 34: '语音', 42: '名片',
        43: '视频', 47: '表情', 48: '位置', 49: '链接/文件',
        50: '通话', 10000: '系统', 10002: '撤回',
    }

    total = 0
    type_counts = {}
    sender_counts = {}
    hourly_counts = {}

    for table_ctx in _iter_table_contexts(ctx):
        try:
            with closing(sqlite3.connect(table_ctx['db_path'])) as conn:
                id_to_username = _load_name2id_maps(conn)
                tbl = table_ctx['table_name']
                if not _is_safe_msg_table_name(tbl):
                    continue

                where_parts = []
                params = []
                if start_ts is not None:
                    where_parts.append('create_time >= ?')
                    params.append(start_ts)
                if end_ts is not None:
                    where_parts.append('create_time <= ?')
                    params.append(end_ts)
                where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ''

                # 总数 + 类型分布
                for bt, cnt in conn.execute(
                    f"SELECT (local_type & 0xFFFFFFFF), COUNT(*) FROM [{tbl}] {where_sql} GROUP BY (local_type & 0xFFFFFFFF)",
                    params
                ).fetchall():
                    label = type_map.get(bt, f'type={bt}')
                    type_counts[label] = type_counts.get(label, 0) + cnt
                    total += cnt

                # 发送者排名
                for sid, cnt in conn.execute(
                    f"SELECT real_sender_id, COUNT(*) FROM [{tbl}] {where_sql} GROUP BY real_sender_id ORDER BY COUNT(*) DESC LIMIT 20",
                    params
                ).fetchall():
                    uname = id_to_username.get(sid, str(sid))
                    if uname:
                        sender_counts[uname] = sender_counts.get(uname, 0) + cnt

                # 24小时分布
                for h, cnt in conn.execute(
                    f"SELECT cast(strftime('%H', create_time, 'unixepoch', 'localtime') as integer), COUNT(*) FROM [{tbl}] {where_sql} GROUP BY cast(strftime('%H', create_time, 'unixepoch', 'localtime') as integer)",
                    params
                ).fetchall():
                    if h is not None:
                        hourly_counts[h] = hourly_counts.get(h, 0) + cnt
        except Exception:
            pass

    top_senders = sorted(sender_counts.items(), key=lambda x: x[1], reverse=True)[:10]
    top_senders = [{'name': display_name_fn(u, names), 'count': c} for u, c in top_senders]

    hourly = {h: hourly_counts.get(h, 0) for h in range(24)}

    return {
        'total': total,
        'type_breakdown': dict(sorted(type_counts.items(), key=lambda x: x[1], reverse=True)),
        'top_senders': top_senders,
        'hourly': hourly,
    }
