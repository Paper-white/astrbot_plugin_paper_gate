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
_VERSION = 1
_SCHEMA = (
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


def _revision(db: sqlite3.Connection) -> int:
    # 删除空档后也不复用旧版本，避免旧的清空确认误删新档案。
    return db.execute("UPDATE revision SET value=value+1 RETURNING value").fetchone()[0]


def _validate(scope: Scope) -> None:
    for key in (scope.platform, scope.user_id, scope.group_id):
        if not isinstance(key, str) or key != key.strip() or "\x00" in key:
            raise ValueError("会话标识无效。")
    if not scope.platform or not scope.user_id:
        raise ValueError("缺少平台实例或用户标识。")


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
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def _run[T](
        self, operation: Callable[[sqlite3.Connection], T], *, write: bool = True
    ) -> T:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            # 首次读也可能建表，取得写锁后再检查版本；不能用会隐式提交的 executescript。
            if not write and db.execute("PRAGMA user_version").fetchone()[0] == 0:
                write = True
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            app = db.execute("PRAGMA application_id").fetchone()[0]
            if (
                not version
                and not app
                and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            ):
                for statement in _SCHEMA:
                    db.execute(statement)
                db.execute(f"PRAGMA application_id={_APP_ID}")
                db.execute(f"PRAGMA user_version={_VERSION}")
            elif (app, version) != (_APP_ID, _VERSION):
                raise ValueError("分层记忆数据库标识或版本不兼容，已停止操作。")
            return operation(db)

    async def revision(self) -> int:
        """读取全库变更序号，供锁外排序返回前排除并发修改或删除。"""
        return await asyncio.to_thread(
            self._run,
            lambda db: db.execute("SELECT value FROM revision").fetchone()[0],
            write=False,
        )

    async def get_profile(self, scope: Scope) -> dict:
        """仅返回当前本人所在层的档案；群内不回退到私聊。"""
        profile, _ = await self._profile(scope)
        return profile

    async def remember(self, scope: Scope, field: str, value: str) -> dict:
        """替换称呼或追加不重复的偏好，返回提交后的档案。"""
        if field not in ("name", "likes"):
            raise ValueError("仅支持称呼和偏好。")
        profile, _ = await self._profile(scope, field, _text(value, 32))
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
        if field not in ("name", "likes", "all"):
            raise ValueError("不支持的档案字段。")
        if field == "all" and type(expected_version) is not int:
            raise ValueError("清空档案前请先确认当前版本。")
        if field == "likes" or value:
            value = _text(value, 32)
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
    ) -> tuple[dict, bool]:
        _validate(scope)
        if scope.group_id:
            table, columns = "group_members", ("platform", "group_id", "user_id")
            key = (scope.platform, scope.group_id, scope.user_id)
        else:
            table, columns = "user_profiles", ("platform", "user_id")
            key = (scope.platform, scope.user_id)
        where = " AND ".join(f"{column}=?" for column in columns)

        def apply(db: sqlite3.Connection) -> tuple[dict, bool]:
            row = db.execute(
                f"SELECT name, likes, version FROM {table} WHERE {where}", key
            ).fetchone()
            name, likes, version = (
                (row[0], json.loads(row[1]), row[2]) if row else ("", [], 0)
            )
            old = {"name": name, "likes": likes, "version": version}
            if not field or (expected is not None and expected != version):
                return old, False
            if field == "all":
                name, likes = "", []
            elif field == "name":
                if remove and value and name != value:
                    return old, False
                name = "" if remove else value
            elif remove:
                likes = [item for item in likes if item != value]
            elif value not in likes:
                likes = [*likes, value]
            if (name, likes) == (old["name"], old["likes"]):
                return old, False
            if not name and not likes:
                db.execute(f"DELETE FROM {table} WHERE {where}", key)
                _revision(db)
                return {"name": "", "likes": [], "version": 0}, True
            if len(likes) > 20:
                raise ValueError("偏好最多保留 20 项，请先删除旧项。")
            budget = 512 if scope.group_id else 2048
            if len((name + "".join(likes)).encode()) > budget:
                raise ValueError(f"档案内容超过 {budget} 字节，请先精简。")
            version = _revision(db)
            db.execute(
                f"INSERT INTO {table} ({','.join(columns)}, name, likes, updated_at, version, source) "
                f"VALUES ({'?, ' * len(key)}?, ?, ?, ?, 'command') "
                "ON CONFLICT DO UPDATE SET name=excluded.name, likes=excluded.likes, "
                "updated_at=excluded.updated_at, version=excluded.version, source=excluded.source",
                (*key, name, json.dumps(likes, ensure_ascii=False), time(), version),
            )
            return {"name": name, "likes": likes, "version": version}, True

        return await asyncio.to_thread(self._run, apply, write=bool(field))

    async def set_fact(self, scope: Scope, topic: str, text: str) -> None:
        """按主题更新当前群事实，满额时仍允许纠正。"""
        group = _group(scope, write=True)
        topic, text = _text(topic, 32), _text(text, 200)

        def save(db: sqlite3.Connection) -> None:
            total, exists = db.execute(
                "SELECT count(*), max(topic=?) FROM group_profiles WHERE platform=? AND group_id=?",
                (topic, *group),
            ).fetchone()
            if total >= 50 and not exists:
                raise ValueError("本群事实已达 50 条，请先删除旧项。")
            db.execute(
                "INSERT INTO group_profiles (platform, group_id, topic, text, updated_at, version, source) "
                "VALUES (?, ?, ?, ?, ?, ?, 'command') ON CONFLICT(platform, group_id, topic) "
                "DO UPDATE SET text=excluded.text, updated_at=excluded.updated_at, "
                "version=excluded.version, source=excluded.source",
                (*group, topic, text, time(), _revision(db)),
            )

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

    async def add_event(self, scope: Scope, text: str) -> dict:
        """记录群事；相同摘要直接返回原事件。"""
        group = _group(scope, write=True)
        text = _text(text, 200)

        def add(db: sqlite3.Connection) -> dict:
            row = db.execute(
                "SELECT id, text, created_at FROM group_events WHERE platform=? AND group_id=? AND text=?",
                (*group, text),
            ).fetchone()
            if row:
                return dict(row)
            if (
                db.execute(
                    "SELECT count(*) FROM group_events WHERE platform=? AND group_id=?",
                    group,
                ).fetchone()[0]
                >= 300
            ):
                raise ValueError("本群事件已达 300 条，请先删除旧项。")
            event_id, now = uuid4().hex, time()
            db.execute(
                "INSERT INTO group_events (id, platform, group_id, text, created_at, updated_at, version, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'command')",
                (event_id, *group, text, now, now, _revision(db)),
            )
            return {"id": event_id, "text": text, "created_at": now}

        return await asyncio.to_thread(self._run, add)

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
            db.execute(
                "UPDATE group_events SET text=?, updated_at=?, version=?, source='command' "
                "WHERE platform=? AND group_id=? AND id=?",
                (text, time(), _revision(db), *group, target),
            )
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
            sql = "SELECT id, text, created_at FROM group_events WHERE platform=? AND group_id=? AND instr(text, ?)"
            if bounds:
                sql += " AND created_at>=? AND created_at<?"
            sql += " ORDER BY created_at DESC, rowid DESC"
            return [dict(row) for row in db.execute(sql, (*group, keyword, *bounds))]

        return await asyncio.to_thread(self._run, query, write=False)
