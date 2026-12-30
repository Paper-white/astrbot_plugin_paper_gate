"""分层记忆管理服务。仅由总控在完成管理员鉴权后调用。"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from time import time
from uuid import uuid4

from ...sdk import ModuleContext
from .scope import _identifier
from .store import (
    LayeredStore,
    VersionConflict,
    _check_event_slot,
    _check_profile,
    _revision,
    _text,
)

# 所有 SQL 标识符只来自本地白名单；事件编号也必须和实例、群一起定位。
_KINDS = {
    "users": (
        "user_profiles",
        ("platform", "user_id"),
        ("name", "likes", "impression", "dynamic_impression"),
    ),
    "members": (
        "group_members",
        ("platform", "group_id", "user_id"),
        ("name", "likes", "impression", "dynamic_impression"),
    ),
    "facts": ("group_profiles", ("platform", "group_id", "topic"), ("text",)),
    "events": (
        "group_events",
        ("platform", "group_id", "id"),
        ("text", "pinned", "minor"),
    ),
}
_FILTERS = ("platform", "group_id", "user_id")
_PAGE_SIZE = 20


def _public(record: sqlite3.Row) -> dict:
    row = dict(record)
    if "likes" in row:
        row["likes"] = json.loads(row["likes"])
    if "pinned" in row:
        row["pinned"] = bool(row["pinned"])
        row["minor"] = bool(row["minor"])
    return row


async def dispatch(ctx: ModuleContext, body: dict, config: dict) -> dict:
    """分页查询、按完整版本快照修改单行，或预览和执行清理。

    Args:
        ctx: 总控提供的模块上下文，唯一可信的数据目录来源。
        body: 已鉴权请求的 JSON 对象。
        config: 模块当前生效的配置。

    Returns:
        查询页、变更确认或清理报告。

    Raises:
        ValueError: 参数无效或超出限额。
        VersionConflict: 记录或清理预览已失效。
    """
    if not isinstance(body, dict):
        raise ValueError("请求必须是对象。")
    store = LayeredStore(ctx.data_dir / "layered_memory.db", config)
    action = body.get("action")
    if action == "preview" and body.keys() == {"action"}:
        return await store.maintenance()
    if action == "cleanup":
        revision = body.get("revision")
        if (
            body.keys() != {"action", "revision", "confirm"}
            or body.get("confirm") is not True
            or type(revision) is not int
            or not 0 <= revision < 2**63
        ):
            raise ValueError("请先预览并确认清理版本。")
        return await store.maintenance(execute=True, expected_revision=revision)

    kind = body.get("kind")
    if not isinstance(kind, str) or kind not in _KINDS:
        raise ValueError("未知的记忆类别。")
    table, keys, fields = _KINDS[kind]
    columns = (*keys, *fields, "updated_at", "version")
    select = f"SELECT {','.join(columns)} FROM {table}"
    if action == "list":
        page = body.get("page", 1)
        if (
            body.keys() - {"action", "kind", "keyword", "page", *_FILTERS}
            or type(page) is not int
            or not 1 <= page <= (2**63 - 1) // _PAGE_SIZE
        ):
            raise ValueError("查询参数或页码无效。")
        conditions = ["1"]
        params = []
        for key in _FILTERS:
            value = body.get(key, "")
            if value != "":
                if not isinstance(value, str):
                    raise ValueError("筛选标识必须为字符串。")
                _identifier(value)
                if key in keys:
                    conditions.append(f"{key}=?")
                    params.append(value)
                else:
                    conditions.append("0")
        keyword = body.get("keyword", "")
        if not isinstance(keyword, str) or len(keyword) > 200 or "\x00" in keyword:
            raise ValueError("关键词无效。")
        if keyword:
            if "likes" in fields:
                search = "instr(name, ?) OR instr(impression, ?) OR instr(dynamic_impression, ?) OR EXISTS (SELECT 1 FROM json_each(likes) WHERE instr(value, ?))"
                params.extend((keyword, keyword))
            elif kind == "facts":
                search = "instr(topic, ?) OR instr(text, ?)"
            else:
                search = "instr(id, ?) OR instr(text, ?)"
            conditions.append(f"({search})")
            params.extend((keyword, keyword))

        def query(db: sqlite3.Connection) -> dict:
            if kind == "events":
                expired, args = store._expiry(time())
                conditions.append(f"NOT ({expired})")
                params.extend(args)
            where = " WHERE " + " AND ".join(conditions)
            total = db.execute(
                f"SELECT count(*) FROM {table}{where}", params
            ).fetchone()[0]
            rows = db.execute(
                f"{select}{where} ORDER BY updated_at DESC, version DESC LIMIT ? OFFSET ?",
                (*params, _PAGE_SIZE, (page - 1) * _PAGE_SIZE),
            )
            return {
                "kind": kind,
                "rows": [_public(r) for r in rows],
                "total": total,
                "page": page,
                "page_size": _PAGE_SIZE,
            }

        return await asyncio.to_thread(store._run, query, write=False)

    row = body.get("row")
    creating = action == "create"
    expected = (
        set(columns) - {"id", "updated_at", "version"} if creating else set(columns)
    )
    if (
        action not in ("create", "update", "delete")
        or body.keys() != {"action", "kind", "row", "confirm"}
        or body.get("confirm") is not True
        or not isinstance(row, dict)
        or row.keys() not in (expected, expected - {"dynamic_impression"})
    ):
        raise ValueError("请提供完整记录并明确确认操作。")
    if not creating and (
        type(row["version"]) is not int
        or not 0 < row["version"] < 2**63
        or type(row["updated_at"]) not in (int, float)
    ):
        raise ValueError("请提供完整的记录和版本，并明确确认操作。")
    if creating and kind == "events":
        row = row | {"id": uuid4().hex}
    for key in keys:
        value = row[key]
        if not isinstance(value, str):
            raise ValueError("记录标识无效。")
        if key == "topic":
            if _text(value, 32) != value:
                raise ValueError("主题无效。")
        elif key == "id":
            if not re.fullmatch(r"[0-9a-f]{32}", value):
                raise ValueError("需要完整事件编号。")
        else:
            _identifier(value)
    if kind == "events" and (
        type(row["pinned"]) is not bool or type(row["minor"]) is not bool
    ):
        raise ValueError("置顶和次要标记必须是布尔值。")
    match = keys if creating else (*keys, "version")
    where = " AND ".join(f"{k}=?" for k in match)
    target = tuple(row[k] for k in match)

    def change(db: sqlite3.Connection) -> dict:
        now = time()
        sql = f"{select} WHERE {where}"
        args = ()
        if kind == "events" and not creating:
            expired, args = store._expiry(now)
            sql += f" AND NOT ({expired})"
        old = db.execute(sql, (*target, *args)).fetchone()
        if creating:
            if old is not None:
                raise ValueError("该记录已存在，请刷新后编辑。")
            if (
                kind == "facts"
                and db.execute(
                    "SELECT count(*) FROM group_profiles WHERE platform=? AND group_id=?",
                    target[:2],
                ).fetchone()[0]
                >= 50
            ):
                raise ValueError("本群事实已达 50 条，请先删除旧项。")
        elif old is None or old["updated_at"] != row["updated_at"]:
            raise VersionConflict("记录不存在、已过期或已变更，请刷新。")
        if action == "delete":
            snapshot = _public(old)
            if "dynamic_impression" not in row:
                snapshot.pop("dynamic_impression", None)
            if snapshot != row:
                raise VersionConflict("删除内容与当前记录不符，请刷新。")
            db.execute(f"DELETE FROM {table} WHERE {where}", target)
            _revision(db)
            return {"changed": True}

        if "likes" in fields:
            name = _text(row["name"], 32) if row["name"] != "" else ""
            if not isinstance(row["likes"], list) or len(row["likes"]) > 20:
                raise ValueError("偏好必须为最多 20 项的列表。")
            likes = [_text(item, 32) for item in row["likes"]]
            impression = (
                _text(row["impression"], 160) if row["impression"] != "" else ""
            )
            if len(set(likes)) != len(likes) or not (name or likes or impression):
                raise ValueError("偏好不能重复，清空档案请使用删除。")
            _check_profile(name, likes, impression, group=kind == "members")
            values = (name, json.dumps(likes, ensure_ascii=False), impression)
            # 旧客户端只提交自述；更正自述时不得把随表单带回的旧归纳继续保留。
            previous = "" if creating else old["dynamic_impression"]
            dynamic = row.get("dynamic_impression", previous)
            if dynamic != "":
                dynamic = _text(dynamic, 160)
            if not creating:
                if values == (old["name"], old["likes"], old["impression"]):
                    now = old["updated_at"]
                elif dynamic == previous:
                    dynamic = ""
            values += (dynamic,)
            before = "" if creating else "".join(old[field] for field in fields)
            after = "".join(values)
        else:
            before, after = "" if creating else old["text"], _text(row["text"], 200)
            values = (after,)
            if kind == "events":
                group = (row["platform"], row["group_id"])
                if creating or row["pinned"] != old["pinned"]:
                    _check_event_slot(db, group, row["pinned"])
                if db.execute(
                    "SELECT 1 FROM group_events WHERE platform=? AND group_id=? AND text=? AND id<>?",
                    (*group, after, row["id"]),
                ).fetchone():
                    raise ValueError("本群已有相同摘要的事件。")
                values = (after, row["pinned"], row["minor"])
        growth = store._check_growth(db, before, after)
        if creating:
            insert_columns = (*columns, "source")
            params = (*target, *values, now, _revision(db), "admin")
            if kind == "events":
                insert_columns += ("created_at",)
                params += (now,)
            placeholders = ",".join("?" for _ in insert_columns)
            db.execute(
                f"INSERT INTO {table} ({','.join(insert_columns)}) VALUES ({placeholders})",
                params,
            )
        else:
            assignments = ", ".join(f"{field}=?" for field in fields)
            if "likes" in fields:
                assignments += ", dynamic_turns=0"
            db.execute(
                f"UPDATE {table} SET {assignments}, updated_at=?, version=?, source='admin' WHERE {where}",
                (*values, now, _revision(db), *target),
            )
        if growth:
            store._check_hard_limit(db)
        return {"changed": True}

    return await asyncio.to_thread(store._run, change)
