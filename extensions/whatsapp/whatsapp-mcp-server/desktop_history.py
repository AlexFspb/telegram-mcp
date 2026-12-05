"""Read only the cursor needed to backfill one group from WhatsApp Desktop."""

import os
from pathlib import Path
import re
import time


def find_group_history_anchor(chat_jid):
    # Only incoming group messages can serve as account-independent cursors.
    # Never pull bodies, media keys or credentials out of the Desktop cache.
    if not re.fullmatch(r"[0-9-]+@g\.us", chat_jid):
        return None
    root = os.environ.get("LOCALAPPDATA")
    if not root:
        return None
    pattern = (
        "5319275A.WhatsAppDesktop_*/LocalCache/EBWebView/Default/IndexedDB/"
        "https_web.whatsapp.com_0.indexeddb.leveldb"
    )
    anchors = []
    for directory in (Path(root) / "Packages").glob(pattern):
        try:
            anchor = _read_group_anchor(directory, chat_jid)
        except Exception:
            # Desktop can compact the live database while we read it. Let the
            # bridge's normal missing-cursor result stand in that case.
            continue
        if anchor:
            anchors.append(anchor)
    return max(anchors, key=lambda anchor: anchor["timestamp"], default=None)


def _read_group_anchor(directory, chat_jid):
    from ccl_chromium_reader.ccl_chromium_indexeddb import WrappedIndexDB

    prefix = f"false_{chat_jid}_"
    seen = {}
    with WrappedIndexDB(directory) as db:
        records = db["model-storage"]["message"].iterate_records(
            bad_deserializer_data_handler=lambda *_: None
        )
        for record in records:
            key = record.key.value
            if not isinstance(key, str) or not key.startswith(prefix):
                continue
            if key in seen and record.ldb_seq_no <= seen[key][0]:
                continue
            timestamp = (
                record.value.get("t")
                if record.is_live and isinstance(record.value, dict)
                else None
            )
            seen[key] = (record.ldb_seq_no, timestamp)
    return _latest_anchor(prefix, seen, time.time())


def _latest_anchor(prefix, records, now):
    best = None
    for key, (_, timestamp) in records.items():
        if type(timestamp) not in (int, float) or not 0 < timestamp <= now + 300:
            continue
        message_id = key[len(prefix) :].split("_", 1)[0]
        if not re.fullmatch(r"[0-9A-Za-z]{8,80}", message_id):
            continue
        if best is None or timestamp > best["timestamp"]:
            best = {"id": message_id, "timestamp": int(timestamp)}
    return best
