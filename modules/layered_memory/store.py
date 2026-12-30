"""分层记忆的独立 SQLite 存储；仅接受当前事件解析出的可信作用域。"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from time import time
from uuid import uuid4

from .scope import Scope

_APP_ID = 0x50474C4D  # PGLM
_VERSION = 3
_SCHEMA_V1 = (
    "CREATE TABLE revision (value INTEGER NOT NULL)",
    "INSERT INTO revision VALUES (0)",
    """CREATE TABLE user_profiles (
        platform TEXT NOT NULL, user_id TEXT NOT NULL, name TEXT NOT NULL, likes TEXT NOT NULL,
        updated_at REAL NOT NULL, version INTEGER NOT NULL, source TEXT NOT NULL,
        PRIMARY KEY(platform, user_id))""",
    """CREATE TABLE group_members (
        platform TEXT NOT NULL, group_id TEXT NOT NULL, user_id TEXT NOT NULL,
        name TEXT NOT NULL, likes TEXT NOT NULL, updated_at REAL NOT NULL,
        version INTEGER NOT NULL, source TEXT NOT NULL,
        PRIMARY KEY(platform, group_id, user_id))""",
    """CREATE TABLE group_profiles (
        platform TEXT NOT NULL, group_id TEXT NOT NULL, topic TEXT NOT NULL, text TEXT NOT NULL,
        updated_at REAL NOT NULL, version INTEGER NOT NULL, source TEXT NOT NULL,
        PRIMARY KEY(platform, group_id, topic))""",
    """CREATE TABLE group_events (
        id TEXT PRIMARY KEY NOT NULL, platform TEXT NOT NULL, group_id TEXT NOT NULL,
        text TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
        version INTEGER NOT NULL, source TEXT NOT NULL, UNIQUE(platform, group_id, text))""",
    "CREATE INDEX event_time ON group_events(platform, group_id, created_at DESC)",
    "CREATE INDEX event_id_scope ON group_events(platform, group_id, id)",
)
_UPGRADE_V2 = (
    "ALTER TABLE user_profiles ADD COLUMN impression TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE group_members ADD COLUMN impression TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE group_events ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE group_events ADD COLUMN minor INTEGER NOT NULL DEFAULT 0",
    "CREATE INDEX event_expiry ON group_events(updated_at) WHERE pinned=0",
)
_UPGRADE_V3 = tuple(
    f"ALTER TABLE {table} ADD COLUMN {column}"
    for table in ("user_profiles", "group_members")
    for column in (
        "dynamic_impression TEXT NOT NULL DEFAULT ''",
        "dynamic_turns INTEGER NOT NULL DEFAULT 0",
        "dynamic_at REAL",
    )
)


class VersionConflict(ValueError):
    """预览或确认后数据已变化，调用方需要重新读取。"""


def _used_bytes(db: sqlite3.Connection) -> int:
    # 仅计实际占用的页（含索引），删除后可复用的空闲页不占额度。
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    free = db.execute("PRAGMA freelist_count").fetchone()[0]
    return (pages - free) * db.execute("PRAGMA page_size").fetchone()[0]


def _check_profile(
    name: str, likes: list[str], impression: str = "", *, group: bool
) -> None:
    if len(impression) > 160:
        raise ValueError("印象最多 160 字。")
    if len(likes) > 20:
        raise ValueError("偏好最多保留 20 项，请先删除旧项。")
    budget = 512 if group else 2048
    if len((name + impression + "".join(likes)).encode()) > budget:
        raise ValueError(f"档案内容超过 {budget} 字节，请先精简。")


def _check_event_slot(
    db: sqlite3.Connection, group: tuple[str, str], pinned: bool
) -> None:
    count = db.execute(
        "SELECT count(*) FROM group_events WHERE platform=? AND group_id=? AND pinned=?",
        (*group, pinned),
    ).fetchone()[0]
    if pinned and count >= 30:
        raise ValueError("本群置顶事件已达 30 条，请先取消其他置顶。")
    if not pinned and count >= 300:
        raise ValueError("本群普通事件已达 300 条，请先删除旧项。")


def _revision(db: sqlite3.Connection) -> int:
    # 删除空档后也不复用旧版本，避免旧的清空确认误删新档案。
    return db.execute("UPDATE revision SET value=value+1 RETURNING value").fetchone()[0]


def _validate(scope: Scope) -> None:
    for key in (scope.platform, scope.user_id, scope.group_id):
        if not isinstance(key, str) or key != key.strip() or "\x00" in key:
            raise ValueError("会话标识无效。")
    if not scope.platform or not scope.user_id:
        raise ValueError("缺少平台实例或用户标识。")


def _profile_target(scope: Scope) -> tuple[str, tuple[str, ...], tuple[str, ...], str]:
    _validate(scope)
    if scope.group_id:
        table, columns = "group_members", ("platform", "group_id", "user_id")
    else:
        table, columns = "user_profiles", ("platform", "user_id")
    key = tuple(getattr(scope, column) for column in columns)
    return table, columns, key, " AND ".join(f"{column}=?" for column in columns)


def _group(scope: Scope, *, write: bool = False) -> tuple[str, str]:
    _validate(scope)
    if not scope.group_id:
        raise ValueError("请在群聊中使用。")
    if write and scope.can_manage is not True:
        raise PermissionError("只有管理员可以修改群记忆。")
    return scope.platform, scope.group_id


def _text(value: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError("内容不能为空或含有无效字符。")
    value = value.strip()
    if len(value) > limit:
        raise ValueError(f"内容不能超过 {limit} 字。")
    return value


def _event(row: sqlite3.Row) -> dict:
    return {**dict(row), "pinned": bool(row["pinned"]), "minor": bool(row["minor"])}


def _event_id(
    db: sqlite3.Connection, group: tuple[str, str], prefix: str
) -> str | None:
    if not isinstance(prefix, str) or not re.fullmatch(r"[0-9a-fA-F]{8,32}", prefix):
        raise ValueError("请提供 8 至 32 位十六进制事件编号。")
    rows = db.execute(
        "SELECT id FROM group_events WHERE platform=? AND group_id=? AND id GLOB ? LIMIT 2",
        (*group, prefix.lower() + "*"),
    ).fetchall()
    if len(rows) > 1:
        raise ValueError("编号不唯一，请提供更长的事件编号。")
    return rows[0][0] if rows else None


class LayeredStore:
    """每次调用独立连接，在工作线程内完成初始化、事务和关闭。

    Args:
        path: 模块专用数据库文件路径，构造时不访问磁盘。
        config: 保留期限及容量预算；未明确启用时不隐藏、不清理。
    """

    def __init__(self, path: Path, config: dict | None = None) -> None:
        self.path = path
        config = config or {}
        self.retention_enabled = config.get("retention_enabled") is True
        self.event_days = config.get("event_days", 90)
        self.minor_days = config.get("minor_days", 7)
        self.profile_days = config.get("profile_days", 180)
        if any(
            type(n) is not int or n < 1
            for n in (self.event_days, self.minor_days, self.profile_days)
        ):
            raise ValueError("保留天数必须为正整数。")
        soft, hard = config.get("soft_mb", 64), config.get("hard_mb", 128)
        if any(
            type(n) not in (int, float) or not 0 < n < float("inf")
            for n in (soft, hard)
        ):
            raise ValueError("容量预算必须为正数。")
        self.soft_bytes = soft * 1024**2
        self.hard_bytes = hard * 1024**2

    def _check_growth(self, db: sqlite3.Connection, before: str, after: str) -> bool:
        growth = len(after.encode()) > len(before.encode())
        if growth and _used_bytes(db) >= self.hard_bytes:
            raise ValueError("分层记忆已达容量硬上限，请先清理或精简。")
        return growth

    def _check_hard_limit(self, db: sqlite3.Connection) -> None:
        # 写后再检查索引分裂等新增页，超额时连同 revision 一起回滚。
        if _used_bytes(db) > self.hard_bytes:
            raise ValueError("此次写入将超过容量硬上限，请先清理或精简。")

    def _expiry(self, now: float, *, preview: bool = False) -> tuple[str, tuple]:
        if not self.retention_enabled and not preview:
            return "0", ()
        return (
            "(pinned=0 AND updated_at<=CASE WHEN minor=1 THEN ? ELSE ? END)",
            (now - self.minor_days * 86400, now - self.event_days * 86400),
        )

    def _run[T](
        self,
        operation: Callable[[sqlite3.Connection], T],
        *,
        write: bool = True,
        guard: Callable[[], bool] | None = None,
    ) -> T:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            # 首次读也可能建表，取得写锁后再检查版本；不能用会隐式提交的 executescript。
            if not write and db.execute("PRAGMA user_version").fetchone()[0] < _VERSION:
                write = True
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if guard is not None and guard() is not True:
                raise PermissionError("写入授权已失效。")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            app = db.execute("PRAGMA application_id").fetchone()[0]
            if (
                not version
                and not app
                and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            ):
                for statement in _SCHEMA_V1:
                    db.execute(statement)
                db.execute(f"PRAGMA application_id={_APP_ID}")
                app, version = _APP_ID, 1
            if (app, version) == (_APP_ID, 1):
                for statement in _UPGRADE_V2:
                    db.execute(statement)
                version = 2
            if (app, version) == (_APP_ID, 2):
                for statement in _UPGRADE_V3:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version={_VERSION}")
            elif (app, version) != (_APP_ID, _VERSION):
                raise ValueError("分层记忆数据库标识或版本不兼容，已停止操作。")
            result = operation(db)
            # 等待写锁及写入过程中均可能撤权；提交前再检查一次以便整笔回滚。
            if guard is not None and guard() is not True:
                raise PermissionError("写入授权已失效。")
            return result

    async def revision(self) -> int:
        """读取全库变更序号，供锁外排序返回前排除并发修改或删除。"""
        return await asyncio.to_thread(
            self._run,
            lambda db: db.execute("SELECT value FROM revision").fetchone()[0],
            write=False,
        )

    async def maintenance(
        self,
        *,
        execute: bool = False,
        expected_revision: int | None = None,
        guard: Callable[[], bool] | None = None,
    ) -> dict:
        """预览期限与容量；确认版本后每次最多删除 500 条未置顶过期事件。

        Returns:
            expired 为本批执行前的候选总数，其余库存和版本为执行后快照。

        Raises:
            ValueError: 未启用保留或未确认有效版本时拒绝执行。
        """
        if type(execute) is not bool:
            raise ValueError("维护执行标记必须为布尔值。")
        if execute and not self.retention_enabled:
            raise ValueError("尚未启用保留策略。")

        def maintain(db: sqlite3.Connection) -> dict:
            revision = db.execute("SELECT value FROM revision").fetchone()[0]
            if execute and (
                type(expected_revision) is not int or expected_revision != revision
            ):
                raise VersionConflict("记忆版本已变化，请重新预览。")
            now = time()
            expiry, args = self._expiry(now, preview=True)
            expired = db.execute(
                f"SELECT count(*) FROM group_events WHERE {expiry}", args
            ).fetchone()[0]
            removed = 0
            if execute and expired:
                removed = db.execute(
                    "DELETE FROM group_events WHERE rowid IN ("
                    f"SELECT rowid FROM group_events WHERE {expiry} "
                    "ORDER BY updated_at, rowid LIMIT 500)",
                    args,
                ).rowcount
                if removed:
                    revision = _revision(db)
            cutoff = now - self.profile_days * 86400
            stale = sum(
                db.execute(
                    f"SELECT count(*) FROM {table} WHERE likes<>'[]' AND updated_at<=?",
                    (cutoff,),
                ).fetchone()[0]
                for table in ("user_profiles", "group_members")
            )
            used = _used_bytes(db)
            return {
                "revision": revision,
                "expired": expired,
                "removed": removed,
                "stale_profiles": stale,
                "bytes": used,
                "soft_limit": used >= self.soft_bytes,
                "hard_limit": used >= self.hard_bytes,
                "users": db.execute("SELECT count(*) FROM user_profiles").fetchone()[0],
                "members": db.execute("SELECT count(*) FROM group_members").fetchone()[
                    0
                ],
                "facts": db.execute("SELECT count(*) FROM group_profiles").fetchone()[
                    0
                ],
                "events": db.execute("SELECT count(*) FROM group_events").fetchone()[0],
                "pinned": db.execute(
                    "SELECT count(*) FROM group_events WHERE pinned=1"
                ).fetchone()[0],
                "retention_enabled": self.retention_enabled,
            }

        return await asyncio.to_thread(self._run, maintain, write=execute, guard=guard)

    async def get_profile(self, scope: Scope) -> dict:
        """仅返回当前本人所在层的档案；群内不回退到私聊。"""
        profile, _ = await self._profile(scope)
        return profile

    async def note_interaction(
        self, scope: Scope, *, min_turns: int, cooldown_seconds: int
    ) -> dict | None:
        """为已放行的本人回合计数，满足门槛时在写锁内预占归纳机会。

        Returns:
            仅含当前本人资料和预占版本的快照；无资料、已有摘要或未到期返回 None。
        """
        table, _, key, where = _profile_target(scope)
        if (
            type(min_turns) is not int
            or min_turns < 1
            or type(cooldown_seconds) is not int
            or cooldown_seconds < 0
        ):
            raise ValueError("归纳门槛应为正整数，冷却秒数应为非负整数。")

        def note(db: sqlite3.Connection) -> dict | None:
            row = db.execute(
                f"SELECT name, likes, impression, dynamic_turns, dynamic_at FROM {table} "
                f"WHERE {where} AND dynamic_impression=''",
                key,
            ).fetchone()
            if not row:
                return None
            likes = json.loads(row["likes"])
            if (
                not (row["name"] or likes or row["impression"])
                or _used_bytes(db) >= self.hard_bytes
            ):
                return None
            now, last = time(), row["dynamic_at"]
            turns = row["dynamic_turns"] + 1
            if turns < min_turns or (
                last is not None and now - last < cooldown_seconds
            ):
                db.execute(
                    f"UPDATE {table} SET dynamic_turns=? WHERE {where}", (turns, *key)
                )
                self._check_hard_limit(db)
                return None
            # 慢请求跨过下次冷却期时，旧结果不得覆盖新的归纳任务。
            version = _revision(db)
            db.execute(
                f"UPDATE {table} SET dynamic_turns=0, dynamic_at=?, version=? WHERE {where}",
                (now, version, *key),
            )
            self._check_hard_limit(db)
            return {
                "name": row["name"],
                "likes": likes,
                "impression": row["impression"],
                "dynamic_impression": "",
                "version": version,
            }

        return await asyncio.to_thread(self._run, note)

    async def save_dynamic(
        self,
        scope: Scope,
        text: str,
        *,
        expected_version: int,
        guard: Callable[[], bool],
    ) -> bool:
        """仅回写当前本人资料的独立摘要，不刷新自述和偏好确认时间。

        Returns:
            本人档案不存在、版本变化或授权失效时丢弃结果并返回 False。
        """
        table, _, key, where = _profile_target(scope)
        if (
            not callable(guard)
            or type(expected_version) is not int
            or not 0 < expected_version < 2**63
        ):
            return False
        text = _text(text, 160)

        def save(db: sqlite3.Connection) -> bool:
            row = db.execute(
                f"SELECT dynamic_impression FROM {table} WHERE {where} AND version=? "
                "AND (name<>'' OR likes<>'[]' OR impression<>'')",
                (*key, expected_version),
            ).fetchone()
            if not row:
                return False
            growth = self._check_growth(db, row[0], text)
            db.execute(
                f"UPDATE {table} SET dynamic_impression=?, dynamic_turns=0, version=? WHERE {where}",
                (text, _revision(db), *key),
            )
            if growth:
                self._check_hard_limit(db)
            return True

        try:
            return await asyncio.to_thread(self._run, save, guard=guard)
        except PermissionError:
            return False

    async def remember(
        self,
        scope: Scope,
        field: str,
        value: str,
        *,
        expected_version: int | None = None,
        guard: Callable[[], bool] | None = None,
    ) -> dict:
        """替换称呼、印象或追加不重复的偏好，返回提交后的档案。"""
        if field not in ("name", "likes", "impression"):
            raise ValueError("仅支持称呼、偏好和印象。")
        profile, _ = await self._profile(
            scope,
            field,
            _text(value, 160 if field == "impression" else 32),
            expected=expected_version,
            guard=guard,
        )
        return profile

    async def forget(
        self,
        scope: Scope,
        field: str,
        value: str = "",
        *,
        expected_version: int | None = None,
    ) -> bool:
        """删除单项或经版本确认的全部档案；不存在或确认过期返回 False。"""
        if field not in ("name", "likes", "impression", "all"):
            raise ValueError("不支持的档案字段。")
        if field == "all" and type(expected_version) is not int:
            raise ValueError("清空档案前请先确认当前版本。")
        if field == "likes" or value:
            value = _text(value, 160 if field == "impression" else 32)
        _, changed = await self._profile(
            scope, field, value, remove=True, expected=expected_version
        )
        return changed

    async def _profile(
        self,
        scope: Scope,
        field: str = "",
        value: str = "",
        *,
        remove: bool = False,
        expected: int | None = None,
        guard: Callable[[], bool] | None = None,
    ) -> tuple[dict, bool]:
        table, columns, key, where = _profile_target(scope)

        def apply(db: sqlite3.Connection) -> tuple[dict, bool]:
            row = db.execute(
                f"SELECT name, likes, version, impression, dynamic_impression FROM {table} WHERE {where}",
                key,
            ).fetchone()
            name, likes, version = (
                (row[0], json.loads(row[1]), row[2]) if row else ("", [], 0)
            )
            impression = row[3] if row else ""
            old = {
                "name": name,
                "likes": likes,
                "version": version,
                "impression": impression,
                "dynamic_impression": row[4] if row else "",
            }
            if expected is not None and (
                type(expected) is not int or expected != version
            ):
                if not remove:
                    raise VersionConflict("档案版本已变化，请重新查看。")
                return old, False
            if not field:
                return old, False
            if field == "all":
                name, likes, impression = "", [], ""
            elif field == "impression":
                if remove and value and impression != value:
                    return old, False
                impression = "" if remove else value
            elif field == "name":
                if remove and value and name != value:
                    return old, False
                name = "" if remove else value
            elif remove:
                likes = [item for item in likes if item != value]
            elif value not in likes:
                likes = [*likes, value]
            if (name, likes, impression) == (
                old["name"],
                old["likes"],
                old["impression"],
            ):
                return old, False
            if not name and not likes and not impression:
                db.execute(f"DELETE FROM {table} WHERE {where}", key)
                _revision(db)
                return {
                    "name": "",
                    "likes": [],
                    "version": 0,
                    "impression": "",
                    "dynamic_impression": "",
                }, True
            _check_profile(name, likes, impression, group=bool(scope.group_id))
            encoded = json.dumps(likes, ensure_ascii=False)
            growth = self._check_growth(
                db,
                row[0] + row[1] + row[3] + row[4] if row else "",
                name + encoded + impression,
            )
            version = _revision(db)
            db.execute(
                f"INSERT INTO {table} ({','.join(columns)}, name, likes, impression, updated_at, version, source) "
                f"VALUES ({'?, ' * len(key)}?, ?, ?, ?, ?, 'command') "
                "ON CONFLICT DO UPDATE SET name=excluded.name, likes=excluded.likes, impression=excluded.impression, "
                "dynamic_impression='', dynamic_turns=0, "
                "updated_at=excluded.updated_at, version=excluded.version, source=excluded.source",
                (*key, name, encoded, impression, time(), version),
            )
            if growth:
                self._check_hard_limit(db)
            return {
                "name": name,
                "likes": likes,
                "version": version,
                "impression": impression,
                "dynamic_impression": "",
            }, True

        return await asyncio.to_thread(self._run, apply, write=bool(field), guard=guard)

    async def set_fact(self, scope: Scope, topic: str, text: str) -> None:
        """按主题更新当前群事实，满额时仍允许纠正。"""
        group = _group(scope, write=True)
        topic, text = _text(topic, 32), _text(text, 200)

        def save(db: sqlite3.Connection) -> None:
            total, previous = db.execute(
                "SELECT count(*), max(CASE WHEN topic=? THEN text END) FROM group_profiles WHERE platform=? AND group_id=?",
                (topic, *group),
            ).fetchone()
            if total >= 50 and previous is None:
                raise ValueError("本群事实已达 50 条，请先删除旧项。")
            growth = self._check_growth(db, previous or "", text)
            db.execute(
                "INSERT INTO group_profiles (platform, group_id, topic, text, updated_at, version, source) "
                "VALUES (?, ?, ?, ?, ?, ?, 'command') ON CONFLICT(platform, group_id, topic) "
                "DO UPDATE SET text=excluded.text, updated_at=excluded.updated_at, "
                "version=excluded.version, source=excluded.source",
                (*group, topic, text, time(), _revision(db)),
            )
            if growth:
                self._check_hard_limit(db)

        await asyncio.to_thread(self._run, save)

    async def delete_fact(self, scope: Scope, topic: str) -> bool:
        """按完整主题删除当前群事实，返回是否删除。"""
        group = _group(scope, write=True)
        topic = _text(topic, 32)

        def delete(db: sqlite3.Connection) -> bool:
            changed = db.execute(
                "DELETE FROM group_profiles WHERE platform=? AND group_id=? AND topic=?",
                (*group, topic),
            ).rowcount
            if changed:
                _revision(db)
            return bool(changed)

        return await asyncio.to_thread(self._run, delete)

    async def list_facts(self, scope: Scope, keyword: str = "") -> list[dict]:
        """按最近修改顺序返回主题或正文包含关键词的本群事实。"""
        group = _group(scope)

        def query(db: sqlite3.Connection) -> list[dict]:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT topic, text FROM group_profiles WHERE platform=? AND group_id=? "
                    "AND (instr(topic, ?) OR instr(text, ?)) ORDER BY version DESC",
                    (*group, keyword, keyword),
                )
            ]

        return await asyncio.to_thread(self._run, query, write=False)

    async def add_event(
        self,
        scope: Scope,
        text: str,
        *,
        pinned: bool = False,
        minor: bool = False,
        guard: Callable[[], bool] | None = None,
    ) -> dict:
        """记录群事；相同摘要直接返回原事件。"""
        return await self._insert_event(
            _group(scope, write=True),
            text,
            "command",
            guard,
            pinned=pinned,
            minor=minor,
        )

    async def record_group_event(
        self, scope: Scope, text: str, *, guard: Callable[[], bool]
    ) -> dict:
        """仅供已绑定本轮真实群消息的工具追加普通公共事件。

        Args:
            scope: 可信群作用域，不授予发言人管理权限。
            text: 工具已核验的公共事件摘要。
            guard: 入事务及提交前在线程内复核本轮授权。
        """
        if not callable(guard):
            raise PermissionError("缺少本轮群事件写入授权。")
        return await self._insert_event(_group(scope), text, "llm", guard)

    async def _insert_event(
        self,
        group: tuple[str, str],
        text: str,
        source: str,
        guard: Callable[[], bool] | None,
        *,
        pinned: bool = False,
        minor: bool = False,
    ) -> dict:
        text = _text(text, 200)
        if type(pinned) is not bool or type(minor) is not bool:
            raise ValueError("事件标记必须是布尔值。")

        def add(db: sqlite3.Connection) -> dict:
            row = db.execute(
                "SELECT id, text, created_at, pinned, minor FROM group_events WHERE platform=? AND group_id=? AND text=?",
                (*group, text),
            ).fetchone()
            if row:
                return _event(row)
            _check_event_slot(db, group, pinned)
            self._check_growth(db, "", text)
            event_id, now = uuid4().hex, time()
            db.execute(
                "INSERT INTO group_events (id, platform, group_id, text, created_at, updated_at, version, source, pinned, minor) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event_id,
                    *group,
                    text,
                    now,
                    now,
                    _revision(db),
                    source,
                    pinned,
                    minor,
                ),
            )
            self._check_hard_limit(db)
            return {
                "id": event_id,
                "text": text,
                "created_at": now,
                "pinned": pinned,
                "minor": minor,
            }

        return await asyncio.to_thread(self._run, add, guard=guard)

    async def set_event_flags(
        self, scope: Scope, event_id: str, *, pinned: bool, minor: bool
    ) -> bool:
        """仅在当前群内切换标记；两类独立配额均不自动挤出旧项。

        Returns:
            事件存在且标记已符合要求时返回 True；重复设置不刷新期限。
        """
        group = _group(scope, write=True)
        if type(pinned) is not bool or type(minor) is not bool:
            raise ValueError("事件标记必须是布尔值。")

        def change(db: sqlite3.Connection) -> bool:
            target = _event_id(db, group, event_id)
            if not target:
                return False
            previous = db.execute(
                "SELECT pinned, minor FROM group_events WHERE id=?", (target,)
            ).fetchone()
            if tuple(previous) == (pinned, minor):
                return True
            if previous[0] != pinned:
                _check_event_slot(db, group, pinned)
            db.execute(
                "UPDATE group_events SET pinned=?, minor=?, updated_at=?, version=?, source='command' WHERE id=?",
                (pinned, minor, time(), _revision(db), target),
            )
            return True

        return await asyncio.to_thread(self._run, change)

    async def update_event(self, scope: Scope, event_id: str, text: str) -> bool:
        """更正本群唯一匹配事件的摘要，不改变记录日期。"""
        group = _group(scope, write=True)
        text = _text(text, 200)

        def update(db: sqlite3.Connection) -> bool:
            target = _event_id(db, group, event_id)
            if not target:
                return False
            if db.execute(
                "SELECT 1 FROM group_events WHERE platform=? AND group_id=? AND text=? AND id<>?",
                (*group, text, target),
            ).fetchone():
                raise ValueError("本群已有相同摘要的事件。")
            previous = db.execute(
                "SELECT text FROM group_events WHERE id=?", (target,)
            ).fetchone()[0]
            growth = self._check_growth(db, previous, text)
            db.execute(
                "UPDATE group_events SET text=?, updated_at=?, version=?, source='command' "
                "WHERE platform=? AND group_id=? AND id=?",
                (text, time(), _revision(db), *group, target),
            )
            if growth:
                self._check_hard_limit(db)
            return True

        return await asyncio.to_thread(self._run, update)

    async def delete_event(self, scope: Scope, event_id: str) -> bool:
        """仅删除当前群内唯一匹配编号的事件。"""
        group = _group(scope, write=True)

        def delete(db: sqlite3.Connection) -> bool:
            target = _event_id(db, group, event_id)
            if not target:
                return False
            db.execute(
                "DELETE FROM group_events WHERE platform=? AND group_id=? AND id=?",
                (*group, target),
            )
            _revision(db)
            return True

        return await asyncio.to_thread(self._run, delete)

    async def list_events(
        self, scope: Scope, keyword: str = "", *, day: str = ""
    ) -> list[dict]:
        """在本群按字面关键词及本机日期 YYYY-MM-DD 检索，记录时间倒序。"""
        group = _group(scope)
        bounds = ()
        if day != "":
            try:
                target = date.fromisoformat(day)
                if day != target.isoformat():
                    raise ValueError
                # 分别换算两次本地午夜，避免夏令时切换日固定加 86400 秒。
                bounds = tuple(
                    datetime.combine(d, datetime.min.time()).timestamp()
                    for d in (target, target + timedelta(days=1))
                )
            except (ValueError, TypeError, OverflowError, OSError):
                raise ValueError("请使用有效的本地日期 YYYY-MM-DD。") from None

        def query(db: sqlite3.Connection) -> list[dict]:
            expiry, args = self._expiry(time())
            sql = (
                "SELECT id, text, created_at, pinned, minor FROM group_events "
                f"WHERE platform=? AND group_id=? AND instr(text, ?) AND NOT {expiry}"
            )
            if bounds:
                sql += " AND created_at>=? AND created_at<?"
            sql += " ORDER BY created_at DESC, rowid DESC"
            return [
                _event(row)
                for row in db.execute(sql, (*group, keyword, *args, *bounds))
            ]

        return await asyncio.to_thread(self._run, query, write=False)
