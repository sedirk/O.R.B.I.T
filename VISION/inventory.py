"""Homebox inventory reads and the local, restart-safe intake journal."""
import json
import os
import sqlite3
import threading
import time
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from labels import canonical_asset_code, rfid_epc_code


class HomeboxError(RuntimeError):
    def __init__(self, message, *, operation=None):
        super().__init__(message)
        self.operation = operation


def inventory_rows(data):
    """Reject unknown response shapes instead of interpreting them as empty stock."""
    rows = data
    if isinstance(data, dict):
        rows = next((data[key] for key in ("items", "entities", "data", "results", "rows", "item")
                     if isinstance(data.get(key), list)), None)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise HomeboxError("Homebox 库存列表格式无法识别")
    return rows


def item_code(item):
    return rfid_epc_code(item)


def is_location(row):
    kind = row.get("entityType")
    return (row.get("type") == "location" or row.get("isLocation") is True
            or (isinstance(kind, dict) and kind.get("isLocation") is True))


class InventoryIndex:
    """A single read snapshot. Partial snapshots can never authorize a binding."""

    def __init__(self, client, last_success_ms=None):
        self.items = []
        self.by_code = defaultdict(list)
        self.metadata = {
            "instance_id": client.instance_id, "state": "unavailable", "pages": 0,
            "count": 0, "total": None, "last_success_ms": last_success_ms, "error": "",
        }
        try:
            self._read(client)
        except Exception as exc:
            self.metadata.update(state="partial" if self.metadata["pages"] else "unavailable",
                                 error=str(exc) if isinstance(exc, HomeboxError) else "Homebox 库存读取失败")
        else:
            self.metadata.update(state="complete", last_success_ms=int(time.time() * 1000))
        self.metadata["count"] = len(self.items)

    def _read(self, client):
        seen = set()
        page_size = 100
        page = 1
        while True:
            data = client.list_items(page=page, page_size=page_size)
            rows = inventory_rows(data)
            total = data.get("total") if isinstance(data, dict) else None
            if total is not None:
                total = int(total)
                if total < 0 or self.metadata["total"] not in (None, total):
                    raise HomeboxError("翻页期间库存数量变化，请重新同步")
                self.metadata["total"] = total
            self.metadata["pages"] = page
            for row in rows:
                key = str(row.get("id") or "")
                if not key or key in seen:
                    raise HomeboxError("库存分页有缺失或重复的物品 ID，请重新同步")
                seen.add(key)
                if is_location(row):
                    continue
                self.items.append(row)
                code = item_code(row)
                if not code and any(canonical_asset_code(row.get(k)) for k in ("assetId", "asset_id")):
                    raise HomeboxError("物品存在不一致的资产码字段，请先核对")
                if code:
                    self.by_code[code].append(row)
            total = self.metadata["total"]
            if total is not None:
                if len(seen) == total:
                    return
                if not rows or len(seen) > total:
                    raise HomeboxError("库存分页与总数不一致，请重新同步")
            elif len(rows) < page_size:
                return
            page += 1

    def lookup(self, code):
        key = canonical_asset_code(code)
        if not key:
            return "invalid", None
        rows = self.by_code.get(key, [])
        if len(rows) > 1:
            return "duplicate", None
        if self.metadata["state"] != "complete":
            return self.metadata["state"], None
        return ("matched", rows[0]) if rows else ("unregistered", None)

    def require_complete(self):
        if self.metadata["state"] != "complete":
            raise HomeboxError(self.metadata["error"] or "库存未查全")
        return self


def next_asset_code(codes, date_prefix=None):
    prefix = date_prefix or datetime.now().strftime("%y%m%d")
    highest = max((int(code[6:]) for code in codes if code.startswith(prefix)), default=0)
    if highest >= 9999:
        raise HomeboxError(f"当日资产编号已用尽 {prefix}")
    return f"{prefix}{highest + 1:04d}"


_writer = threading.Lock()


@contextmanager
def workstation_writer(path):
    """Serialize CLI and Web through all checkpoints, without a long SQL transaction.

    The OS releases the file lock even if the process exits during an HTTP call.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with _writer, path.with_suffix(path.suffix + ".lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise HomeboxError("另一进程正在入库，请稍后重试") from exc
        yield


class IntakeJournal:
    """Small local receipts, never a second inventory or a copy of the scans."""

    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def _connection(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS intakes (
                operation_id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, asset_code TEXT NOT NULL,
                receipt TEXT NOT NULL, UNIQUE (instance_id, asset_code))""")
            yield db

    def load(self, operation_id, instance_id):
        if not self.path.exists():
            return None
        with self._connection() as db:
            row = db.execute("SELECT instance_id, receipt FROM intakes WHERE operation_id=?",
                             (operation_id,)).fetchone()
        if row is None:
            return None
        if row[0] != instance_id:
            raise HomeboxError("此操作属于另一个 Homebox 实例，请切回原实例")
        return json.loads(row[1])

    def codes(self, instance_id):
        with self._connection() as db:
            rows = db.execute("SELECT asset_code FROM intakes WHERE instance_id=?", (instance_id,))
            return {row[0] for row in rows}

    def save(self, op, stage, error=""):
        updated = dict(op, stage=stage, error=error, updated_at=int(time.time() * 1000))
        with self._connection() as db:
            db.execute("""INSERT INTO intakes (operation_id,instance_id,asset_code,receipt)
                          VALUES (?,?,?,?) ON CONFLICT(operation_id) DO UPDATE SET receipt=excluded.receipt""",
                       (op["operation_id"], op["instance_id"], op["asset_code"],
                        json.dumps(updated, ensure_ascii=False, allow_nan=False)))
        op.update(updated)

    @staticmethod
    def summary(op):
        if not op:
            return None
        return {key: op.get(key) for key in (
            "operation_id", "instance_id", "asset_code", "item_id", "stage", "error", "updated_at"
        )}
