"""本周收听反馈统计：按节目身份跨发布代次连续累计。

背景
----
旧的 ``observability.measurements`` 以发布代次 ``generation`` 为聚合轴。
一条节目的简介改字后重新发布就会产生新代次，新代次下没有历史曝光与反馈，
于是同一份播单里的所有节目看起来都“归零”。

本模块把统计轴换成**节目 id**（``responses.item`` 与
``impressions.ids`` 中的文档 id），并按自然周（周一至周日，UTC，与
SQLite ``CURRENT_TIMESTAMP`` 一致）累计：

* 中性重发布（改简介、改文案）只产生新的 ``generation`` / 新快照，节目 id
  不变，周累计数字不变；
* 周窗口按曝光记录 ``impressions.created`` 归属；反馈通过
  ``responses.impression`` 关联回同一次曝光，因此晚到的反馈仍计入曝光
  所在的那一周，也不会因为反馈到达时已经换了发布代次而错位；
* 在播范围是当前 ``live`` 发布快照 ``release_documents``，即值班台当前
  播单。节目撤回并发布后离开该快照，“当周退出”：不计入本周在播合计，
  明细保留在 ``exited`` 中留痕；同一份播单里的其他节目照常累计；
* 读取全部在 SQLite 内完成聚合（``json_each`` 展开曝光的节目列表），
  Python 只接收分组后的少量行，两万曝光 / 五千反馈下读取为毫秒级，
  内存占用与事实总量无关。

反馈的恰好一次由 ``responses`` 的主键 ``(impression, item, event)`` 与
写入侧 ``INSERT OR IGNORE`` 保证；本模块只做只读聚合，任何发布事务回滚
都不可能改动周统计。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date as Date, datetime, timedelta, timezone
import datetime as _datetime

from app import feedback
from app.errors import BusinessError

EVENTS = feedback.EVENTS  # ("opened", "selected", "completed", "rejected")

_WEEK_ID = re.compile(r"^(\d{4})-?[Ww](\d{1,2})$")


@dataclass(frozen=True)
class WeekWindow:
    """一个周一至周日的自然周，日期均为 UTC 日历日。"""

    week: str
    start: Date  # 周一，含
    end: Date    # 周日，含

    @property
    def next_start(self) -> Date:
        """下一周周一，用作半开区间上界（不含）。"""
        return self.start + timedelta(days=7)


def _parse_date(value, name):
    if not isinstance(value, str) or not value.strip():
        raise BusinessError(f"{name} must be a YYYY-MM-DD date")
    try:
        return Date.fromisoformat(value.strip())
    except ValueError as error:
        raise BusinessError(f"{name} must be a valid YYYY-MM-DD date") from error


def week_window(week=None, week_start=None, date=None, now=None):
    """解析周窗口。

    优先级：显式 ISO 周 ``week``（如 ``2026-W50``）> ``week_start``
    （周内任意日期，归一到周一）> ``date``（同义）> 当前 UTC 周。
    """
    if week is not None:
        if not isinstance(week, str):
            raise BusinessError("week must look like 2026-W50")
        match = _WEEK_ID.fullmatch(week.strip())
        if match is None:
            raise BusinessError("week must look like 2026-W50")
        year, number = int(match.group(1)), int(match.group(2))
        try:
            monday = Date.fromisocalendar(year, number, 1)
        except ValueError as error:
            raise BusinessError(f"Unknown week: {week}") from error
    elif week_start is not None:
        monday = _parse_date(week_start, "week_start")
        monday -= timedelta(days=monday.weekday())
    elif date is not None:
        anchor = _parse_date(date, "date")
        monday = anchor - timedelta(days=anchor.weekday())
    else:
        moment = now if now is not None else datetime.now(timezone.utc)
        anchor = moment.date() if isinstance(moment, datetime) else moment
        if not isinstance(anchor, _datetime.date):
            raise BusinessError("now must be a date or datetime")
        monday = anchor - timedelta(days=anchor.weekday())
    sunday = monday + timedelta(days=6)
    iso = monday.isocalendar()
    return WeekWindow(f"{iso.year:04d}-W{iso.week:02d}", monday, sunday)


def _zero_events():
    return {event: 0 for event in EVENTS}


def _item_row(item_id, *, sequence=None, on_air=True, withdrawn=False, reason=None):
    row = {
        "id": item_id,
        "item_id": item_id,
        "on_air": on_air,
        "withdrawn": withdrawn,
        "sequence": sequence,
        "impressions": 0,   # 本周包含该节目的曝光记录数（跨全部发布代次）
        "exposures": 0,    # 该节目在曝光结果中被命中的条目次数
        "feedback": 0,      # 该节目本周的反馈条数（每种事件各计一次）
        "events": _zero_events(),
        "reason": reason,
    }
    # 同时在节目行顶层平铺各事件计数，方便不同读取方式直接取数。
    row.update({event: 0 for event in EVENTS})
    return row


def _aggregate_facts(db, window):
    """返回 {item_id: row}，只含本周事实，不含播单零活动节目。"""
    start = window.start.isoformat()
    end_exclusive = window.next_start.isoformat()

    stats = {}

    def entry(item_id):
        return stats.setdefault(item_id, _item_row(item_id))

    # 曝光：impressions.ids 是 JSON 数组，json_each 在 SQLite 内展开，
    # 避免把上万条 JSON 拉进 Python。每个 (impression, item) 在写入时已
    # 去重，所以 COUNT(*) 与 COUNT(DISTINCT i.id) 在节目粒度相等。
    exposure_rows = db.execute(
        "SELECT je.value AS item_id, COUNT(*) AS memberships, "
        "       COUNT(DISTINCT i.id) AS impression_count "
        "FROM impressions AS i, json_each(i.ids) AS je "
        "WHERE date(i.created) >= ? AND date(i.created) < ? "
        "GROUP BY je.value",
        (start, end_exclusive),
    ).fetchall()
    for row in exposure_rows:
        item_id = row["item_id"]
        if not isinstance(item_id, str) or not item_id:
            continue
        target = entry(item_id)
        target["exposures"] = row["memberships"]
        target["impressions"] = row["impression_count"]

    # 反馈：responses 主键保证同一 (impression, item, event) 只有一行，
    # 重复提交被 INSERT OR IGNORE 丢弃，因此这里 COUNT(*) 即“每条反馈一次”。
    # 周归属跟随曝光（impressions.created），迟到反馈不会落到别的周。
    feedback_rows = db.execute(
        "SELECT r.item AS item_id, r.event AS event, COUNT(*) AS n "
        "FROM responses AS r JOIN impressions AS i ON i.id = r.impression "
        "WHERE date(i.created) >= ? AND date(i.created) < ? "
        "GROUP BY r.item, r.event",
        (start, end_exclusive),
    ).fetchall()
    for row in feedback_rows:
        event = row["event"]
        if event not in EVENTS:
            # 写入侧已限制事件集合；遇到历史脏数据时不计入标准事件桶，
            # 但仍计入 feedback 总数，避免悄悄丢数。
            target = entry(row["item_id"])
            target["feedback"] += row["n"]
            target["events"].setdefault(event, 0)
            target["events"][event] += row["n"]
            continue
        target = entry(row["item_id"])
        target["events"][event] += row["n"]
        target[event] = target.get(event, 0) + row["n"]
        target["feedback"] += row["n"]

    week_impression_rows = db.execute(
        "SELECT COUNT(*) FROM impressions "
        "WHERE date(created) >= ? AND date(created) < ?",
        (start, end_exclusive),
    ).fetchone()[0]
    return stats, week_impression_rows


def _scoped_impression_count(db, window, live_ids):
    """本周至少命中一个在播节目的去重曝光记录数。"""
    if not live_ids:
        return 0
    start = window.start.isoformat()
    end_exclusive = window.next_start.isoformat()
    placeholders = ",".join("?" for _ in live_ids)
    return db.execute(
        "SELECT COUNT(DISTINCT i.id) "
        "FROM impressions AS i, json_each(i.ids) AS je "
        "WHERE date(i.created) >= ? AND date(i.created) < ? "
        f"AND je.value IN ({placeholders})",
        (start, end_exclusive, *live_ids),
    ).fetchone()[0]


def summary(db, week=None, *, week_start=None, date=None, now=None):
    """生成某一周的节目连续累计统计。

    ``db`` 为已打开的 SQLite 连接（通常来自 ``Store.transaction``）。
    ``week`` 可作位置参数传入 ISO 周 id（如 ``"2026-W50"``）。
    返回的 ``items`` 是当前 live 播单中的全部节目（按 id 排序，零活动也
    补零），``exited`` 是本周有事实但已不在当前播单的节目（撤回等）。
    """
    window = week_window(week=week, week_start=week_start, date=date, now=now)
    stats, week_impression_rows = _aggregate_facts(db, window)

    live_row = db.execute("SELECT generation FROM live WHERE singleton=1").fetchone()
    live_generation = live_row["generation"] if live_row is not None else None

    live_sequences = {}
    if live_generation is not None:
        rows = db.execute(
            "SELECT document_id, sequence FROM release_documents "
            "WHERE generation=? ORDER BY document_id",
            (live_generation,),
        ).fetchall()
        live_sequences = {row["document_id"]: row["sequence"] for row in rows}

    head_rows = db.execute("SELECT id, sequence, withdrawn FROM documents").fetchall()
    head = {row["id"]: row for row in head_rows}

    items = []
    by_item = {}
    for item_id in sorted(live_sequences):
        row = stats.get(item_id)
        if row is None:
            row = _item_row(item_id, sequence=live_sequences[item_id])
        else:
            row["sequence"] = live_sequences[item_id]
            row["on_air"] = True
            row["withdrawn"] = False
            row["reason"] = None
        items.append(row)
        by_item[item_id] = row

    exited = []
    for item_id in sorted(stats):
        if item_id in live_sequences:
            continue
        row = stats[item_id]
        head_row = head.get(item_id)
        withdrawn = bool(head_row is not None and head_row["withdrawn"] == 1)
        row["on_air"] = False
        row["withdrawn"] = withdrawn
        row["reason"] = "withdrawn" if withdrawn else "not_in_live_release"
        if head_row is not None:
            row["sequence"] = head_row["sequence"]
        exited.append(row)
        by_item[item_id] = row

    live_ids = list(live_sequences)
    scoped_impressions = _scoped_impression_count(db, window, live_ids)

    totals_events = {event: sum(row["events"][event] for row in items) for event in EVENTS}
    totals = {
        "impressions": scoped_impressions,
        "exposures": sum(row["exposures"] for row in items),
        "feedback": sum(row["feedback"] for row in items),
        "events": totals_events,
        "program_count": len(items),
    }

    all_events = {event: sum(row["events"].get(event, 0) for row in stats.values()) for event in EVENTS}
    totals_including_exited = {
        "impressions": week_impression_rows,
        "exposures": sum(row["exposures"] for row in stats.values()),
        "feedback": sum(row["feedback"] for row in stats.values()),
        "events": all_events,
        "program_count": len(stats),
    }

    return {
        "week": window.week,
        "week_start": window.start.isoformat(),
        "week_end": window.end.isoformat(),
        "week_end_exclusive": window.next_start.isoformat(),
        "timezone": "UTC",
        "scope": "live_playlist",
        "generation": live_generation,
        # 顶层平铺字段与 observability.measurements 的读法保持一致。
        "impressions": totals["impressions"],
        "exposures": totals["exposures"],
        "feedback": totals["feedback"],
        "events": totals_events,
        "totals": totals,
        "totals_including_exited": totals_including_exited,
        "items": items,
        "by_item": by_item,
        "programs": by_item,
        "exited": exited,
    }


# 与本仓库其他模块的命名习惯对齐的别名。
aggregate = summary
weekly_report = summary
weekly_stats = summary
weekly_summary = summary
weekly_aggregate = summary
build_weekly = summary
