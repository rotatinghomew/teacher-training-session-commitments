"""业务规则层。

规则集中在此，便于审计，也避免接口层各自判断：

1. 申报与要求
   - 学校按教师实际任教的教材版次申报缺项；
   - 中心按 (版次, 单元) 公布要求，每个要求自带可接受的教学方式和旧版认可；
   - 教师既有完成记录只在同单元且版次相同或命中 ``prior_accepted`` 时免修。

2. 教师本人确认
   - 学校提交的 possible_windows 只是建议范围；
   - 教师本人的确认才决定实际到课窗口，跨校申报由教师统一约束；
   - 同一教师在同一重叠时段最多占一个需要到场的席位（远程席位可并行）。

3. 开班与报名
   - 场次 = 一个窗口 + 一个场地/远程席位 + 一组教段；
   - 每段须由对应版次并覆盖该段单元的讲师承担，所有单元都要被覆盖；
   - 场地可用性、教学方式、容量与讲师可用窗口同时满足才允许确认；
   - 已确认的安排不因另一家学校随后追加需求而被挪动场地或讲师。

4. 变动与改派
   - 教室关闭或讲师退出后，仍开得起来的分段保留；
   - 只有被影响的已确认席位转为待改派，且只能在教师本人确认过的窗口和
     既有保障内改派；
   - 多个候补请求争同一讲师/场地时列出相互排斥的选择，不确认无法履行的安排。

5. 开课后
   - 到课/授课上报须对上原场次号、原教段和实际授课安排，不能折进改派班；
   - 只有签到没有授课证据的教段不视为完成；
   - 现场确已开班但某段无人具备资质时，其他有效单元仍计入；
   - 完成凭证保留当时的实际开班事实，教材换版或记录更正后可重新判定。
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

from .storage import Store, dumps_list, loads_list, now_iso

SEAT_LIVE_STATUSES = ("confirmed", "needs_reassignment")


class TrainingError(Exception):
    """调用方可读的业务错误，携带稳定的错误代码。"""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


# -- 时间与文本辅助 -----------------------------------------------------------


def parse_dt(value: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise TrainingError("bad_datetime", "时间必须是带区时偏移的 ISO-8601 文本")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TrainingError("bad_datetime", f"无法解析时间 {value}") from exc
    if parsed.tzinfo is None:
        raise TrainingError("bad_datetime", f"时间缺少区时偏移：{value}")
    return parsed


def overlaps(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    return a_start < b_end and b_start < a_end


def fmt_units(units: Iterable[str]) -> str:
    return "、".join(units) if units else "（无）"


class TrainingService:
    def __init__(self, store: Store | str | Path) -> None:
        self.store = store if isinstance(store, Store) else Store(store)
        self._clock = now_iso

    # -- 生命周期 -------------------------------------------------------------

    @classmethod
    def from_data(
        cls, data_dir: str | Path, db_path: str | Path = ":memory:"
    ) -> "TrainingService":
        store = Store(db_path)
        store.seed_from_data(data_dir)
        return cls(store)

    def close(self) -> None:
        self.store.close()

    def set_clock(self, func) -> None:
        self._clock = func

    @property
    def now(self) -> str:
        return self._clock()

    # -- 读取 -----------------------------------------------------------------

    def _window(self, window_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM windows WHERE id = ?", (window_id,))
        if not row:
            raise TrainingError("unknown_window", f"未知时段 {window_id}")
        return row

    def _window_interval(self, window_id: str) -> tuple[datetime, datetime]:
        window = self._window(window_id)
        return parse_dt(window["start"]), parse_dt(window["end"])

    def _teacher(self, teacher_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM teachers WHERE id = ?", (teacher_id,))
        if not row:
            raise TrainingError("unknown_teacher", f"未知教师 {teacher_id}")
        teacher = dict(row)
        teacher["schools"] = [
            r["school"]
            for r in self.store.query(
                "SELECT school FROM teacher_schools WHERE teacher_id = ? ORDER BY school",
                (teacher_id,),
            )
        ]
        return teacher

    def _need(self, need_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM needs WHERE id = ?", (need_id,))
        if not row:
            raise TrainingError("unknown_need", f"未知申报 {need_id}")
        need = dict(row)
        need["units"] = loads_list(need["units"])
        need["possible_windows"] = loads_list(need["possible_windows"])
        return need

    def requirements(self, edition: str) -> dict[str, dict[str, Any]]:
        rows = self.store.query("SELECT * FROM curriculum WHERE edition = ? ORDER BY id", (edition,))
        return {
            row["unit"]: {
                "id": row["id"],
                "edition": row["edition"],
                "unit": row["unit"],
                "modality": loads_list(row["modality"]),
                "prior_accepted": loads_list(row["prior_accepted"]),
            }
            for row in rows
        }

    def _requirement(self, edition: str, unit: str) -> dict[str, Any] | None:
        return self.requirements(edition).get(unit)

    def _tutor(self, tutor_id: str | None) -> dict[str, Any] | None:
        if not tutor_id:
            return None
        row = self.store.one("SELECT * FROM tutors WHERE id = ?", (tutor_id,))
        if not row:
            return None
        tutor = dict(row)
        tutor["units"] = loads_list(tutor["units"])
        tutor["available"] = loads_list(tutor["available"])
        tutor["active"] = bool(tutor["active"])
        return tutor

    def _venue(self, venue_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM venues WHERE id = ?", (venue_id,))
        if not row:
            raise TrainingError("unknown_venue", f"未知场地 {venue_id}")
        venue = dict(row)
        venue["windows"] = loads_list(venue["windows"])
        venue["active"] = bool(venue["active"])
        return venue

    def _segments_for(self, session_id: str) -> list[dict[str, Any]]:
        rows = self.store.query(
            "SELECT * FROM segments WHERE session_id = ? ORDER BY seq", (session_id,)
        )
        segments = []
        for row in rows:
            segment = dict(row)
            segment["units"] = loads_list(segment["units"])
            segments.append(segment)
        return segments

    def _session(self, session_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        if not row:
            raise TrainingError("unknown_session", f"未知场次 {session_id}")
        session = dict(row)
        session["units"] = loads_list(session["units"])
        session["segments"] = self._segments_for(session_id)
        return session

    def _seat(self, seat_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM seats WHERE id = ?", (seat_id,))
        if not row:
            raise TrainingError("unknown_seat", f"未知席位 {seat_id}")
        seat = dict(row)
        seat["secured_units"] = loads_list(seat["secured_units"])
        seat["at_risk_units"] = loads_list(seat["at_risk_units"])
        seat["needs"] = self.store.query(
            "SELECT need_id, units FROM seat_needs WHERE seat_id = ? ORDER BY need_id",
            (seat_id,),
        )
        for link in seat["needs"]:
            link["units"] = loads_list(link["units"])
        return seat

    def _session_interval(self, session: dict[str, Any]) -> tuple[datetime, datetime]:
        return self._window_interval(session["window_id"])

    # -- 既有完成记录与免修 -------------------------------------------------------

    def accepted_record(self, record: dict[str, Any], edition: str, unit: str) -> bool:
        """同单元，记录版次等于目标版次，或命中目标要求的 prior_accepted。"""
        if not record.get("active", 1):
            return False
        if record["unit"] != unit:
            return False
        if record["edition"] == edition:
            return True
        requirement = self._requirement(edition, unit)
        return bool(requirement and record["edition"] in requirement["prior_accepted"])

    def teacher_records(self, teacher_id: str) -> list[dict[str, Any]]:
        self._teacher(teacher_id)
        return self.store.query(
            "SELECT * FROM records WHERE teacher = ? AND active = 1 ORDER BY completed, id",
            (teacher_id,),
        )

    def exemptions(self, teacher_id: str, edition: str) -> dict[str, list[dict[str, Any]]]:
        records = self.teacher_records(teacher_id)
        requirements = self.requirements(edition)
        result: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for unit in requirements:
            for record in records:
                if self.accepted_record(record, edition, unit):
                    result[unit].append(record)
        return dict(result)

    def _proof_units(self, teacher_id: str, edition: str) -> dict[str, list[dict[str, Any]]]:
        proofs = self.store.query(
            "SELECT * FROM proofs WHERE teacher_id = ? AND active = 1", (teacher_id,)
        )
        result: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for proof in proofs:
            requirement = self._requirement(edition, proof["unit"])
            if not requirement:
                continue
            if proof["edition"] == edition or proof["edition"] in requirement["prior_accepted"]:
                result[proof["unit"]].append(proof)
        return dict(result)

    def _missing_units(self, need: dict[str, Any]) -> list[str]:
        """还需培训的单元：既未免修、也无认可凭证、也未安排进预期席位。"""
        exempt = set(self.exemptions(need["teacher"], need["edition"]))
        proven = set(self._proof_units(need["teacher"], need["edition"]))
        planned = self._planned_units_for_need(need["id"])
        return [
            u for u in need["units"]
            if u not in exempt and u not in proven and u not in planned
        ]

    def _planned_units_for_need(self, need_id: str) -> set[str]:
        """已被有效席位规划覆盖的单元；待改派席位的风险单元不算已覆盖。"""
        planned: set[str] = set()
        for row in self.store.query(
            "SELECT sn.units, st.status, st.secured_units FROM seat_needs sn "
            "JOIN seats st ON st.id = sn.seat_id WHERE sn.need_id = ?",
            (need_id,),
        ):
            units = set(loads_list(row["units"]))
            if row["status"] == "confirmed":
                planned.update(units)
            elif row["status"] == "needs_reassignment":
                planned.update(units & set(loads_list(row["secured_units"])))
        return planned

    def _at_risk_units_for_need(self, need_id: str) -> set[str]:
        at_risk: set[str] = set()
        for row in self.store.query(
            "SELECT sn.units, st.status, st.at_risk_units FROM seat_needs sn "
            "JOIN seats st ON st.id = sn.seat_id WHERE sn.need_id = ?",
            (need_id,),
        ):
            if row["status"] == "needs_reassignment":
                at_risk.update(set(loads_list(row["units"])) & set(loads_list(row["at_risk_units"])))
        return at_risk

    # -- 学校申报 -------------------------------------------------------------

    def register_need(
        self,
        need_id: str,
        school: str,
        teacher_id: str,
        edition: str,
        units: Iterable[str],
        possible_windows: Iterable[str],
    ) -> dict[str, Any]:
        teacher = self._teacher(teacher_id)
        if school not in teacher["schools"]:
            raise TrainingError(
                "school_not_affiliated",
                f"学校 {school} 不在教师 {teacher_id} 的任教学校中",
                teacher_schools=teacher["schools"],
            )
        requested = list(dict.fromkeys(units))
        if not requested:
            raise TrainingError("empty_units", "申报至少需要一个教学单元")
        requirements = self.requirements(edition)
        unknown = [u for u in requested if u not in requirements]
        if unknown:
            raise TrainingError(
                "unknown_curriculum_unit",
                f"版次 {edition} 没有单元 {fmt_units(unknown)}",
                units=unknown,
            )
        if not possible_windows:
            raise TrainingError("empty_windows", "申报至少需要一个建议窗口")
        for window_id in possible_windows:
            self._window(window_id)
        if self.store.one("SELECT id FROM needs WHERE id = ?", (need_id,)):
            raise TrainingError("duplicate_need", f"申报号 {need_id} 已存在")
        exemptions = self.exemptions(teacher_id, edition)
        exempt_for_need = {unit: records for unit, records in exemptions.items() if unit in requested}
        remaining = [u for u in requested if u not in exempt_for_need]
        self.store.execute(
            "INSERT INTO needs (id, school, teacher, edition, units, possible_windows, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                need_id,
                school,
                teacher_id,
                edition,
                dumps_list(requested),
                dumps_list(possible_windows),
                self.now,
            ),
        )
        self.store.event(
            self.now, "need.registered", f"need:{need_id}",
            {
                "school": school,
                "teacher": teacher_id,
                "requested_units": requested,
                "exempt_units": sorted(exempt_for_need),
                "remaining_units": remaining,
                "possible_windows": list(possible_windows),
            },
        )
        self.store.commit()
        return {
            "need": self._need(need_id),
            "exempt_units": sorted(exempt_for_need),
            "remaining_units": remaining,
        }

    def need_status(self, need_id: str) -> dict[str, Any]:
        need = self._need(need_id)
        teacher = self._teacher(need["teacher"])
        exempt = sorted(
            unit
            for unit in self.exemptions(need["teacher"], need["edition"])
            if unit in need["units"]
        )
        proven = sorted(
            unit for unit in self._proof_units(need["teacher"], need["edition"])
            if unit in need["units"]
        )
        planned = sorted(
            (self._planned_units_for_need(need_id) - set(exempt) - set(proven)) & set(need["units"])
        )
        seats = []
        for seat in self.store.query(
            "SELECT * FROM seats WHERE teacher_id = ? AND id IN "
            "(SELECT seat_id FROM seat_needs WHERE need_id = ?) ORDER BY created_at, id",
            (need["teacher"], need_id),
        ):
            session = self._session(seat["session_id"])
            window = self._window(session["window_id"])
            units = self.store.one(
                "SELECT units FROM seat_needs WHERE seat_id = ? AND need_id = ?",
                (seat["id"], need_id),
            )
            seats.append(
                {
                    "seat_id": seat["id"],
                    "session_id": seat["session_id"],
                    "status": seat["status"],
                    "modality": seat["modality"],
                    "window": {"id": window["id"], "start": window["start"], "end": window["end"]},
                    "units": loads_list(units["units"]) if units else [],
                }
            )
        confirmed_windows = sorted(
            r["window_id"]
            for r in self.store.query(
                "SELECT window_id FROM teacher_confirmations WHERE teacher_id = ? AND need_id = ?",
                (need["teacher"], need_id),
            )
        )
        return {
            "need": need,
            "exempt_units": exempt,
            "proven_units": proven,
            "planned_units": planned,
            "at_risk_units": sorted(self._at_risk_units_for_need(need_id)),
            "missing_units": self._missing_units(need),
            "teacher_confirmed_windows": confirmed_windows,
            "seats": seats,
            "schools": teacher["schools"],
        }

    def school_needs(self, school: str) -> list[dict[str, Any]]:
        return [
            self.need_status(row["id"])
            for row in self.store.query("SELECT id FROM needs WHERE school = ? ORDER BY id", (school,))
        ]

    # -- 教师本人确认 -----------------------------------------------------------

    def confirm_window(self, teacher_id: str, need_id: str, window_id: str) -> dict[str, Any]:
        self._teacher(teacher_id)
        need = self._need(need_id)
        if need["teacher"] != teacher_id:
            raise TrainingError("not_your_need", "只能确认本人的申报")
        if window_id not in need["possible_windows"]:
            raise TrainingError(
                "window_outside_request",
                f"窗口 {window_id} 不在学校提出的适合范围内",
                possible_windows=need["possible_windows"],
            )
        window = self._window(window_id)
        existing = self.store.one(
            "SELECT * FROM teacher_confirmations WHERE teacher_id = ? AND need_id = ? AND window_id = ?",
            (teacher_id, need_id, window_id),
        )
        if existing:
            return {"confirmation": existing, "created": False}
        self.store.execute(
            "INSERT INTO teacher_confirmations (teacher_id, need_id, window_id, confirmed_at) "
            "VALUES (?, ?, ?, ?)",
            (teacher_id, need_id, window_id, self.now),
        )
        self.store.event(
            self.now, "window.confirmed", f"need:{need_id}",
            {"teacher": teacher_id, "window": window_id, "window_start": window["start"]},
        )
        self.store.commit()
        return {
            "confirmation": {
                "teacher_id": teacher_id,
                "need_id": need_id,
                "window_id": window_id,
                "confirmed_at": self.now,
            },
            "created": True,
        }

    def teacher_confirmations(self, teacher_id: str) -> list[dict[str, Any]]:
        return self.store.query(
            "SELECT * FROM teacher_confirmations WHERE teacher_id = ? ORDER BY confirmed_at, id",
            (teacher_id,),
        )

    def confirmed_windows(self, teacher_id: str, need_id: str) -> list[str]:
        return [
            row["window_id"]
            for row in self.store.query(
                "SELECT window_id FROM teacher_confirmations WHERE teacher_id = ? AND need_id = ?",
                (teacher_id, need_id),
            )
        ]

    # -- 开班 -----------------------------------------------------------------

    def _segment_problems(self, session: dict[str, Any]) -> list[str]:
        problems: list[str] = []
        window_start, window_end = self._session_interval(session)
        for segment in session["segments"]:
            if segment["status"] != "active":
                continue
            tutor = self._tutor(segment["tutor_id"])
            if tutor is None:
                problems.append(f"教段 {segment['id']} 没有指定讲师")
            else:
                if not tutor["active"]:
                    problems.append(f"教段 {segment['id']} 讲师 {tutor['id']} 已退出")
                if tutor["edition"] != session["edition"]:
                    problems.append(f"教段 {segment['id']} 讲师 {tutor['id']} 版次不符")
                lacking = [u for u in segment["units"] if u not in tutor["units"]]
                if lacking:
                    problems.append(
                        f"教段 {segment['id']} 讲师 {tutor['id']} 未覆盖 {fmt_units(lacking)}"
                    )
                if session["window_id"] not in tutor["available"]:
                    problems.append(f"教段 {segment['id']} 讲师 {tutor['id']} 该窗口不可用")
            start, end = parse_dt(segment["start"]), parse_dt(segment["end"])
            if start >= end:
                problems.append(f"教段 {segment['id']} 起止时间不合法")
            elif not (window_start <= start and end <= window_end):
                problems.append(f"教段 {segment['id']} 不在场次窗口内")
        return problems

    def _venue_available(self, venue: dict[str, Any], window_id: str) -> bool:
        if not venue["active"] or window_id not in venue["windows"]:
            return False
        closure = self.store.one(
            "SELECT * FROM venue_closures WHERE venue_id = ? "
            "AND (window_id IS NULL OR window_id = ?) ORDER BY id DESC LIMIT 1",
            (venue["id"], window_id),
        )
        return closure is None

    def _session_problems(self, session: dict[str, Any]) -> list[str]:
        problems: list[str] = []
        venue = self._venue(session["venue_id"])
        if not self._venue_available(venue, session["window_id"]):
            problems.append(f"场地 {venue['id']} 在该窗口不可用")
        if venue["modality"] != session["modality"]:
            problems.append(f"场地 {venue['id']} 教学方式与场次不符")
        if session["capacity"] < 0 or session["capacity"] > venue["capacity"]:
            problems.append(f"场次人数 {session['capacity']} 超出场地容量 {venue['capacity']}")
        problems.extend(self._segment_problems(session))
        covered: set[str] = set()
        for segment in session["segments"]:
            if segment["status"] == "active":
                covered.update(segment["units"])
        missing = [u for u in session["units"] if u not in covered]
        if missing:
            problems.append(f"教段未覆盖单元 {fmt_units(missing)}")
        for unit in session["units"]:
            requirement = self._requirement(session["edition"], unit)
            if requirement and session["modality"] not in requirement["modality"]:
                problems.append(f"单元 {unit} 不允许 {session['modality']} 教学方式")
        lead = self._tutor(session["lead_tutor_id"])
        if lead is None:
            problems.append("场次缺少授课负责人")
        else:
            if not lead["active"]:
                problems.append(f"授课负责人 {lead['id']} 已退出")
            if lead["edition"] != session["edition"]:
                problems.append(f"授课负责人 {lead['id']} 版次不符")
            if session["window_id"] not in lead["available"]:
                problems.append(f"授课负责人 {lead['id']} 该窗口不可用")
        start, end = self._session_interval(session)
        own_segments = [s for s in session["segments"] if s["status"] == "active"]
        own_tutors = {s["tutor_id"] for s in own_segments if s["tutor_id"]}
        own_intervals = [
            (parse_dt(s["start"]), parse_dt(s["end"])) for s in own_segments
        ] or [(start, end)]
        for other in self.store.query(
            "SELECT * FROM sessions WHERE id != ? "
            "AND status IN ('confirmed', 'open', 'needs_attention', 'reduced', 'closed')",
            (session["id"],),
        ):
            # 已无法在该场地开班的场次不再占用场地与讲师；否则会挡住可履行的新安排。
            if not self._venue_available(self._venue(other["venue_id"]), other["window_id"]):
                continue
            other_segments = [
                s for s in self._segments_for(other["id"]) if s["status"] == "active"
            ]
            other_intervals = [
                (parse_dt(s["start"]), parse_dt(s["end"])) for s in other_segments
            ] or [self._session_interval(other)]
            if other["venue_id"] == session["venue_id"] and any(
                overlaps(a_start, a_end, b_start, b_end)
                for a_start, a_end in own_intervals
                for b_start, b_end in other_intervals
            ):
                problems.append(f"场地与已安排场次 {other['id']} 实际时间冲突")
            # 讲师冲突按“同一讲师承担的具体教段”判断，而不是整个窗口。
            for own in own_segments:
                if not own["tutor_id"]:
                    continue
                clashing = [
                    theirs["id"]
                    for theirs in other_segments
                    if theirs["tutor_id"] == own["tutor_id"]
                    and overlaps(
                        parse_dt(own["start"]), parse_dt(own["end"]),
                        parse_dt(theirs["start"]), parse_dt(theirs["end"]),
                    )
                ]
                if clashing:
                    problems.append(
                        f"讲师 {own['tutor_id']} 与已安排场次 {other['id']} 的实际时段冲突"
                    )
                    break
        return problems

    def create_session(
        self,
        session_id: str,
        edition: str,
        window_id: str,
        venue_id: str,
        units: Iterable[str],
        lead_tutor_id: str | None = None,
        capacity: int | None = None,
        segments: Iterable[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self._window(window_id)
        venue = self._venue(venue_id)
        session_units = list(dict.fromkeys(units))
        requirements = self.requirements(edition)
        unknown = [u for u in session_units if u not in requirements]
        if unknown:
            raise TrainingError("unknown_curriculum_unit", f"版次 {edition} 没有单元 {fmt_units(unknown)}")
        if not session_units:
            raise TrainingError("empty_units", "场次至少需要一个教学单元")
        chosen_capacity = venue["capacity"] if capacity is None else capacity
        if chosen_capacity < 0 or chosen_capacity > venue["capacity"]:
            raise TrainingError(
                "capacity_exceeds_venue",
                f"开班人数 {chosen_capacity} 超过场地容量 {venue['capacity']}",
            )
        if self.store.one("SELECT id FROM sessions WHERE id = ?", (session_id,)):
            raise TrainingError("duplicate_session", f"场次 {session_id} 已存在")
        self.store.execute(
            "INSERT INTO sessions "
            "(id, edition, window_id, venue_id, modality, capacity, units, lead_tutor_id, "
            " status, created_at, notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, '')",
            (
                session_id, edition, window_id, venue_id, venue["modality"],
                chosen_capacity, dumps_list(session_units), lead_tutor_id, self.now,
            ),
        )
        for index, segment in enumerate(segments or [], start=1):
            self._insert_segment(session_id, index, segment, session_units)
        self.store.event(
            self.now, "session.created", f"session:{session_id}",
            {"edition": edition, "window": window_id, "venue": venue_id, "units": session_units},
        )
        self.store.commit()
        return self._session(session_id)

    def _insert_segment(
        self, session_id: str, seq: int, segment: dict[str, Any], session_units: Iterable[str]
    ) -> None:
        session = self._session(session_id)
        segment_id = segment.get("id") or f"{session_id}-seg{seq}"
        units = list(dict.fromkeys(segment.get("units") or []))
        if not units:
            raise TrainingError("empty_segment_units", f"教段 {segment_id} 没有单元")
        outside = [u for u in units if u not in session_units]
        if outside:
            raise TrainingError(
                "segment_unit_not_in_session",
                f"教段 {segment_id} 含场次外单元 {fmt_units(outside)}",
            )
        if self.store.one("SELECT id FROM segments WHERE id = ?", (segment_id,)):
            raise TrainingError("duplicate_segment", f"教段 {segment_id} 已存在")
        window = self._window(session["window_id"])
        start = segment.get("start") or window["start"]
        end = segment.get("end") or window["end"]
        parse_dt(start)
        parse_dt(end)
        tutor_id = segment.get("tutor_id")
        if tutor_id:
            self._tutor(tutor_id)
        self.store.execute(
            "INSERT INTO segments "
            "(id, session_id, seq, tutor_id, units, start, end, status, original_tutor_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)",
            (segment_id, session_id, seq, tutor_id, dumps_list(units), start, end, tutor_id),
        )

    def add_segment(
        self, session_id: str, segment_id: str | None = None, **fields: Any
    ) -> dict[str, Any]:
        session = self._session(session_id)
        if session["status"] != "draft":
            raise TrainingError("session_not_draft", "只有草稿场次可以追加教段")
        seq = max((s["seq"] for s in session["segments"]), default=0) + 1
        if segment_id:
            fields["id"] = segment_id
        self._insert_segment(session_id, seq, fields, session["units"])
        self.store.commit()
        return self._session(session_id)

    def confirm_session(self, session_id: str, capacity: int | None = None) -> dict[str, Any]:
        session = self._session(session_id)
        if session["status"] != "draft":
            raise TrainingError(
                "session_not_draft", f"场次 {session_id} 当前状态为 {session['status']}，不能确认"
            )
        if capacity is not None:
            venue = self._venue(session["venue_id"])
            if capacity < 0 or capacity > venue["capacity"]:
                raise TrainingError(
                    "capacity_exceeds_venue", f"开班人数 {capacity} 超过场地容量 {venue['capacity']}"
                )
            self.store.execute("UPDATE sessions SET capacity = ? WHERE id = ?", (capacity, session_id))
            session["capacity"] = capacity
        problems = self._session_problems(session)
        if problems:
            raise TrainingError(
                "session_requirements_unmet",
                f"场次 {session_id} 无法确认：" + "；".join(problems),
                problems=problems,
            )
        self.store.execute(
            "UPDATE sessions SET status = 'confirmed', confirmed_at = ? WHERE id = ?",
            (self.now, session_id),
        )
        self.store.event(
            self.now, "session.confirmed", f"session:{session_id}",
            {"venue": session["venue_id"], "window": session["window_id"], "capacity": session["capacity"]},
        )
        self.store.commit()
        return self._session(session_id)

    def open_session(self, session_id: str) -> dict[str, Any]:
        session = self._session(session_id)
        if session["status"] != "confirmed":
            raise TrainingError("session_not_confirmed", "只有已确认的场次可以开课")
        problems = self._session_problems(session)
        if problems:
            raise TrainingError(
                "session_requirements_unmet",
                "开课前复核未通过：" + "；".join(problems),
                problems=problems,
            )
        self.store.execute(
            "UPDATE sessions SET status = 'open', opened_at = ? WHERE id = ?",
            (self.now, session_id),
        )
        self.store.event(self.now, "session.opened", f"session:{session_id}", {})
        self.store.commit()
        return self._session(session_id)

    def cancel_session(self, session_id: str, reason: str = "") -> dict[str, Any]:
        session = self._session(session_id)
        if session["status"] in ("closed", "cancelled"):
            raise TrainingError("session_finished", f"场次 {session_id} 已结束")
        if session["status"] == "open":
            raise TrainingError("session_open", "已开课的场次不能取消；请按开课后流程处理")
        self.store.execute(
            "UPDATE sessions SET status = 'cancelled', cancelled_at = ?, notes = ? WHERE id = ?",
            (self.now, reason, session_id),
        )
        for seat in self.store.query(
            "SELECT * FROM seats WHERE session_id = ? AND status IN ('confirmed', 'needs_reassignment')",
            (session_id,),
        ):
            self.store.execute(
                "UPDATE seats SET status = 'released', released_at = ?, release_reason = ? WHERE id = ?",
                (self.now, f"场次取消：{reason}", seat["id"]),
            )
        self.store.event(self.now, "session.cancelled", f"session:{session_id}", {"reason": reason})
        self.store.commit()
        return self._session(session_id)

    # -- 席位 -----------------------------------------------------------------

    def capacity_used(self, session_id: str) -> int:
        row = self.store.one(
            "SELECT COUNT(*) AS n FROM seats WHERE session_id = ? "
            "AND status IN ('confirmed', 'needs_reassignment')",
            (session_id,),
        )
        return int(row["n"]) if row else 0

    def _seat_teacher_problems(
        self, teacher_id: str, session: dict[str, Any], confirmed: Iterable[str]
    ) -> list[str]:
        problems: list[str] = []
        if session["window_id"] not in set(confirmed):
            problems.append(f"教师未确认窗口 {session['window_id']}")
        if session["modality"] != "room":
            return problems
        start, end = self._session_interval(session)
        for other in self.store.query(
            "SELECT s.*, w.start AS w_start, w.end AS w_end FROM seats st "
            "JOIN sessions s ON s.id = st.session_id "
            "JOIN windows w ON w.id = s.window_id "
            "WHERE st.teacher_id = ? AND st.status IN ('confirmed', 'needs_reassignment') "
            "AND st.session_id != ? AND s.modality = 'room'",
            (teacher_id, session["id"]),
        ):
            if overlaps(start, end, parse_dt(other["w_start"]), parse_dt(other["w_end"])):
                problems.append(f"与本人已确认的到场安排 {other['id']} 在重叠时段冲突")
        return problems

    def _link_seat_need(self, seat_id: str, need_id: str, units: Iterable[str]) -> None:
        link = self.store.one(
            "SELECT * FROM seat_needs WHERE seat_id = ? AND need_id = ?", (seat_id, need_id)
        )
        if link:
            merged = sorted(set(loads_list(link["units"])) | set(units))
            self.store.execute(
                "UPDATE seat_needs SET units = ? WHERE seat_id = ? AND need_id = ?",
                (dumps_list(merged), seat_id, need_id),
            )
        elif units:
            self.store.execute(
                "INSERT INTO seat_needs (seat_id, need_id, units) VALUES (?, ?, ?)",
                (seat_id, need_id, dumps_list(units)),
            )

    def apply_seat(
        self,
        seat_id: str,
        teacher_id: str,
        session_id: str,
        need_id: str,
        units: Iterable[str] | None = None,
        allow_waitlist: bool = True,
    ) -> dict[str, Any]:
        session = self._session(session_id)
        self._teacher(teacher_id)
        need = self._need(need_id)
        if need["teacher"] != teacher_id:
            raise TrainingError("not_your_need", "席位只能对应教师本人的申报")
        if session["status"] not in ("confirmed", "open"):
            raise TrainingError(
                "session_not_open", f"场次 {session_id} 状态为 {session['status']}，不接受报名"
            )
        missing = self._missing_units(need)
        wanted = list(dict.fromkeys(units or missing or need["units"]))
        not_in_need = [u for u in wanted if u not in need["units"]]
        if not_in_need:
            raise TrainingError(
                "unit_not_in_need",
                f"单元 {fmt_units(not_in_need)} 不在申报 {need_id} 的范围内",
                units=not_in_need,
            )
        remaining_required = [u for u in wanted if u in missing]
        if remaining_required:
            wanted = remaining_required
        requirements = self.requirements(session["edition"])
        unknown = [u for u in wanted if u not in requirements]
        if unknown:
            raise TrainingError("unknown_curriculum_unit", f"未知单元 {fmt_units(unknown)}")
        outside = [u for u in wanted if u not in session["units"]]
        if outside:
            raise TrainingError(
                "session_not_covering_unit",
                f"场次 {session_id} 不覆盖 {fmt_units(outside)}",
                units=outside,
            )
        problems = self._seat_teacher_problems(
            teacher_id, session, self.confirmed_windows(teacher_id, need_id)
        )
        for unit in wanted:
            requirement = requirements[unit]
            if session["modality"] not in requirement["modality"]:
                problems.append(f"单元 {unit} 不允许 {session['modality']} 教学方式")
        if problems:
            raise TrainingError(
                "seat_requirements_unmet", "无法确认席位：" + "；".join(problems),
                problems=problems,
            )
        existing = self.store.one(
            "SELECT * FROM seats WHERE teacher_id = ? AND session_id = ?", (teacher_id, session_id)
        )
        if existing and existing["status"] in SEAT_LIVE_STATUSES:
            # 同一教师在同一场次只占一个席位；另一家学校的申报只是挂到同一
            # 席位，不新增占位，也不会被另一所学校的缺项状态漏掉。
            self._link_seat_need(existing["id"], need_id, wanted)
            self.store.event(
                self.now, "seat.need_linked", f"session:{session_id}",
                {"seat": existing["id"], "need": need_id, "units": wanted},
            )
            self.store.commit()
            return {
                "seat": self._seat(existing["id"]),
                "status": existing["status"],
                "created": False,
                "units": wanted,
            }
        if self.capacity_used(session_id) >= session["capacity"]:
            if not allow_waitlist:
                raise TrainingError(
                    "session_full", f"场次 {session_id} 已满（容量 {session['capacity']}）"
                )
            return self._enqueue_waitlist(need_id, teacher_id, session_id, wanted)
        seat = seat_id
        if self.store.one("SELECT id FROM seats WHERE id = ?", (seat,)):
            raise TrainingError("duplicate_seat", f"席位号 {seat} 已存在")
        self.store.execute(
            "INSERT INTO seats "
            "(id, teacher_id, session_id, status, modality, created_at, confirmed_at, "
            " secured_units, at_risk_units) "
            "VALUES (?, ?, ?, 'confirmed', ?, ?, ?, '[]', '[]')",
            (seat, teacher_id, session_id, session["modality"], self.now, self.now),
        )
        self._link_seat_need(seat, need_id, wanted)
        self._promote_waitlist(session_id)
        self.store.event(
            self.now, "seat.confirmed", f"session:{session_id}",
            {"seat": seat, "teacher": teacher_id, "need": need_id, "units": wanted},
        )
        self.store.commit()
        return {"seat": self._seat(seat), "status": "confirmed", "created": True, "units": wanted}

    def try_add_demand(
        self, session_id: str, teacher_id: str, need_id: str, units: Iterable[str] | None = None
    ) -> dict[str, Any]:
        """另一家学校随后追加需求：只在容量和既有保障内接人，绝不挪动安排。"""
        session = self._session(session_id)
        if session["status"] not in ("confirmed", "open"):
            raise TrainingError("session_not_confirmed", "场次尚未确认开班，不能追加需求")
        result = self.apply_seat(
            f"seat-{session_id}-{teacher_id}", teacher_id, session_id, need_id, units
        )
        if result.get("status") == "confirmed" and result.get("created"):
            self.store.event(
                self.now, "demand.added", f"session:{session_id}",
                {"teacher": teacher_id, "need": need_id, "protected_seats": ["unchanged"]},
            )
            self.store.commit()
        return result

    def _enqueue_waitlist(
        self, need_id: str, teacher_id: str, session_id: str, units: Iterable[str]
    ) -> dict[str, Any]:
        request_id = f"wl-{session_id}-{teacher_id}-{need_id}"
        existing = self.store.one("SELECT * FROM waitlist WHERE id = ?", (request_id,))
        if existing:
            return {"status": "waitlisted", "request": existing, "created": False}
        self.store.execute(
            "INSERT INTO waitlist (id, need_id, teacher_id, session_id, units, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'waiting', ?)",
            (request_id, need_id, teacher_id, session_id, dumps_list(units), self.now),
        )
        self.store.event(
            self.now, "waitlist.added", f"session:{session_id}",
            {"teacher": teacher_id, "need": need_id, "units": list(units)},
        )
        self.store.commit()
        return {
            "status": "waitlisted",
            "request": self.store.one("SELECT * FROM waitlist WHERE id = ?", (request_id,)),
            "created": True,
        }

    def _promote_waitlist(self, session_id: str) -> None:
        session = self._session(session_id)
        for request in self.store.query(
            "SELECT * FROM waitlist WHERE session_id = ? AND status = 'waiting' ORDER BY created_at, id",
            (session_id,),
        ):
            if self.capacity_used(session_id) >= session["capacity"]:
                break
            if self.store.one(
                "SELECT id FROM seats WHERE teacher_id = ? AND session_id = ? "
                "AND status IN ('confirmed', 'needs_reassignment')",
                (request["teacher_id"], session_id),
            ):
                continue
            confirmed = self.confirmed_windows(request["teacher_id"], request["need_id"])
            problems = self._seat_teacher_problems(request["teacher_id"], session, confirmed)
            if problems:
                self.store.execute(
                    "UPDATE waitlist SET status = 'blocked', note = ? WHERE id = ?",
                    ("；".join(problems), request["id"]),
                )
                continue
            seat_id = f"seat-{session_id}-{request['teacher_id']}"
            self.store.execute(
                "INSERT INTO seats "
                "(id, teacher_id, session_id, status, modality, created_at, confirmed_at, "
                " secured_units, at_risk_units) "
                "VALUES (?, ?, ?, 'confirmed', ?, ?, ?, '[]', '[]')",
                (seat_id, request["teacher_id"], session_id, session["modality"], self.now, self.now),
            )
            self.store.execute(
                "INSERT INTO seat_needs (seat_id, need_id, units) VALUES (?, ?, ?)",
                (seat_id, request["need_id"], request["units"]),
            )
            self.store.execute("UPDATE waitlist SET status = 'promoted' WHERE id = ?", (request["id"],))
            self.store.event(
                self.now, "waitlist.promoted", f"session:{session_id}",
                {"teacher": request["teacher_id"], "seat": seat_id},
            )

    def release_seat(self, seat_id: str, reason: str = "教师本人取消") -> dict[str, Any]:
        seat = self.store.one("SELECT * FROM seats WHERE id = ?", (seat_id,))
        if not seat:
            raise TrainingError("unknown_seat", f"未知席位 {seat_id}")
        if seat["status"] not in SEAT_LIVE_STATUSES:
            raise TrainingError("seat_not_live", f"席位 {seat_id} 不是有效占位")
        self.store.execute(
            "UPDATE seats SET status = 'released', released_at = ?, release_reason = ? WHERE id = ?",
            (self.now, reason, seat_id),
        )
        self.store.event(self.now, "seat.released", f"seat:{seat_id}", {"reason": reason})
        self._promote_waitlist(seat["session_id"])
        self.store.commit()
        return self._seat(seat_id)

    def reassign_seat(self, seat_id: str, new_session_id: str) -> dict[str, Any]:
        """改派受影响的已确认席位。

        - 只能在教师本人确认过的窗口内改派（跨校申报以教师确认为准）；
        - 目标场次必须覆盖要改派的单元；覆盖不了的风险单元留在原席位，
          继续待改派，不会被悄悄丢弃；
        - 原有的确认/保障不因改派而消失。
        """
        seat = self._seat(seat_id)
        if seat["status"] != "needs_reassignment":
            raise TrainingError("seat_not_affected", "只有待改派的席位可以改派")
        session = self._session(new_session_id)
        if session["status"] not in ("confirmed", "open"):
            raise TrainingError("session_not_open", "目标场次必须已确认开班")
        teacher_id = seat["teacher_id"]
        teacher_windows = sorted(
            {
                row["window_id"]
                for row in self.store.query(
                    "SELECT window_id FROM teacher_confirmations WHERE teacher_id = ?",
                    (teacher_id,),
                )
            }
        )
        if session["window_id"] not in teacher_windows:
            raise TrainingError(
                "window_not_teacher_confirmed",
                f"教师未确认窗口 {session['window_id']}，不能改派",
                teacher_id=teacher_id,
                confirmed_windows=teacher_windows,
            )
        problems = self._seat_teacher_problems(teacher_id, session, teacher_windows)
        if problems:
            raise TrainingError(
                "reassignment_unmet", "改派不满足既有保障：" + "；".join(problems),
                problems=problems,
            )
        risk = set(seat["at_risk_units"])
        carried = sorted(risk & set(session["units"]))
        if not carried:
            raise TrainingError(
                "session_not_covering_unit",
                f"目标场次 {new_session_id} 不覆盖任何待改派单元 {fmt_units(sorted(risk))}",
                units=sorted(risk),
            )
        leftover = sorted(risk - set(carried))
        if self.capacity_used(new_session_id) >= session["capacity"]:
            raise TrainingError("session_full", f"目标场次已满（容量 {session['capacity']}）")
        new_seat_id = f"seat-{new_session_id}-{teacher_id}"
        existing = self.store.one("SELECT * FROM seats WHERE id = ?", (new_seat_id,))
        if existing:
            self.store.execute(
                "UPDATE seats SET status = 'confirmed', confirmed_at = ?, secured_units = '[]', "
                "at_risk_units = '[]' WHERE id = ?",
                (self.now, new_seat_id),
            )
        else:
            self.store.execute(
                "INSERT INTO seats "
                "(id, teacher_id, session_id, status, modality, created_at, confirmed_at, "
                " secured_units, at_risk_units) "
                "VALUES (?, ?, ?, 'confirmed', ?, ?, ?, '[]', '[]')",
                (new_seat_id, teacher_id, new_session_id, session["modality"], self.now, self.now),
            )
        for link in seat["needs"]:
            moved = sorted(set(link["units"]) & set(carried))
            if moved:
                found = self.store.one(
                    "SELECT units FROM seat_needs WHERE seat_id = ? AND need_id = ?",
                    (new_seat_id, link["need_id"]),
                )
                merged = sorted(set(loads_list(found["units"])) | set(moved)) if found else moved
                if found:
                    self.store.execute(
                        "UPDATE seat_needs SET units = ? WHERE seat_id = ? AND need_id = ?",
                        (dumps_list(merged), new_seat_id, link["need_id"]),
                    )
                else:
                    self.store.execute(
                        "INSERT INTO seat_needs (seat_id, need_id, units) VALUES (?, ?, ?)",
                        (new_seat_id, link["need_id"], dumps_list(merged)),
                    )
        if leftover:
            self.store.execute(
                "UPDATE seats SET at_risk_units = ?, secured_units = '[]' WHERE id = ?",
                (dumps_list(leftover), seat_id),
            )
            for link in seat["needs"]:
                remaining = sorted(set(link["units"]) & set(leftover))
                if remaining:
                    self.store.execute(
                        "UPDATE seat_needs SET units = ? WHERE seat_id = ? AND need_id = ?",
                        (dumps_list(remaining), seat_id, link["need_id"]),
                    )
                else:
                    self.store.execute(
                        "DELETE FROM seat_needs WHERE seat_id = ? AND need_id = ?",
                        (seat_id, link["need_id"]),
                    )
        else:
            self.store.execute(
                "UPDATE seats SET status = 'released', released_at = ?, "
                "release_reason = '场次变动改派' WHERE id = ?",
                (self.now, seat_id),
            )
        self.store.event(
            self.now, "seat.reassigned", f"seat:{new_seat_id}",
            {
                "from": seat_id,
                "from_session": seat["session_id"],
                "to_session": new_session_id,
                "carried_units": carried,
                "left_at_risk": leftover,
            },
        )
        self._promote_waitlist(new_session_id)
        self.store.commit()
        return self._seat(new_seat_id)

    # -- 场地/讲师变动 ----------------------------------------------------------

    def _covered_units(self, session: dict[str, Any]) -> set[str]:
        """当前安排下真正可履行的单元（分段讲师齐全才计入）。"""
        covered: set[str] = set()
        if not self._venue_available(self._venue(session["venue_id"]), session["window_id"]):
            return covered
        for segment in session["segments"]:
            if segment["status"] != "active":
                continue
            tutor = self._tutor(segment["tutor_id"])
            if tutor is None or not tutor["active"] or tutor["edition"] != session["edition"]:
                continue
            if not all(unit in tutor["units"] for unit in segment["units"]):
                continue
            if session["window_id"] not in tutor["available"]:
                continue
            covered.update(segment["units"])
        return covered

    def close_venue(self, venue_id: str, window_id: str | None = None, reason: str = "") -> dict[str, Any]:
        venue = self._venue(venue_id)
        if window_id is not None:
            self._window(window_id)
        self.store.execute(
            "INSERT INTO venue_closures (venue_id, window_id, at, reason) VALUES (?, ?, ?, ?)",
            (venue_id, window_id, self.now, reason),
        )
        self.store.event(
            self.now, "venue.closed", f"venue:{venue_id}",
            {"window": window_id, "reason": reason},
        )
        impacted = self.store.query(
            "SELECT id FROM sessions WHERE venue_id = ? AND status IN ('draft', 'confirmed', 'open')"
            + ("" if window_id is None else " AND window_id = ?"),
            (venue_id, *([] if window_id is None else [window_id])),
        )
        self.store.commit()
        results = [self.reassess_session(row["id"]) for row in impacted]
        self.store.commit()
        return {"venue": venue, "window": window_id, "reason": reason, "sessions": results}

    def withdraw_tutor(self, tutor_id: str, reason: str = "") -> dict[str, Any]:
        tutor = self._tutor(tutor_id)
        if tutor is None:
            raise TrainingError("unknown_tutor", f"未知讲师 {tutor_id}")
        self.store.execute("UPDATE tutors SET active = 0 WHERE id = ?", (tutor_id,))
        sessions = set()
        for segment in self.store.query(
            "SELECT * FROM segments WHERE tutor_id = ? AND status = 'active'", (tutor_id,)
        ):
            self.store.execute(
                "UPDATE segments SET tutor_id = NULL, update_note = ? WHERE id = ?",
                (reason or "讲师退出，待替课", segment["id"]),
            )
            sessions.add(segment["session_id"])
        self.store.event(
            self.now, "tutor.withdrawn", f"tutor:{tutor_id}",
            {"reason": reason, "sessions": sorted(sessions)},
        )
        self.store.commit()
        return {
            "tutor_id": tutor_id,
            "reason": reason,
            "sessions": [self.reassess_session(session_id) for session_id in sorted(sessions)],
        }

    def substitute_segment(
        self,
        segment_id: str,
        tutor_id: str,
        units: Iterable[str] | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, Any]:
        segment = self.store.one("SELECT * FROM segments WHERE id = ?", (segment_id,))
        if not segment:
            raise TrainingError("unknown_segment", f"未知教段 {segment_id}")
        session = self._session(segment["session_id"])
        tutor = self._tutor(tutor_id)
        if tutor is None:
            raise TrainingError("unknown_tutor", f"未知讲师 {tutor_id}")
        if not tutor["active"]:
            raise TrainingError("tutor_withdrawn", f"讲师 {tutor_id} 已退出")
        original_units = loads_list(segment["units"])
        new_units = list(dict.fromkeys(units or original_units))
        dropped = [u for u in original_units if u not in new_units]
        if dropped:
            raise TrainingError(
                "substitute_missing_original_units",
                f"替课教段漏掉原承担单元 {fmt_units(dropped)}",
                missing_units=dropped,
            )
        if tutor["edition"] != session["edition"]:
            raise TrainingError(
                "tutor_edition_mismatch",
                f"讲师 {tutor_id} 的版次 {tutor['edition']} 不符合场次 {session['edition']}",
            )
        lacking = [u for u in new_units if u not in tutor["units"]]
        if lacking:
            raise TrainingError(
                "tutor_lacks_unit",
                f"讲师 {tutor_id} 不具备单元 {fmt_units(lacking)}",
                units=lacking,
            )
        if session["window_id"] not in tutor["available"]:
            raise TrainingError(
                "tutor_unavailable", f"讲师 {tutor_id} 在该窗口不可用",
                window=session["window_id"],
            )
        new_start = start or segment["start"]
        new_end = end or segment["end"]
        parse_dt(new_start)
        parse_dt(new_end)
        window_start, window_end = self._session_interval(session)
        if not (window_start <= parse_dt(new_start) and parse_dt(new_end) <= window_end):
            raise TrainingError("segment_outside_window", "替课时间不在原场次窗口内")
        self.store.execute(
            "UPDATE segments SET tutor_id = ?, units = ?, start = ?, end = ?, "
            "original_tutor_id = COALESCE(original_tutor_id, ?), update_note = '' WHERE id = ?",
            (tutor_id, dumps_list(new_units), new_start, new_end, segment["tutor_id"], segment_id),
        )
        self.store.event(
            self.now, "segment.substituted", f"segment:{segment_id}",
            {
                "session": session["id"],
                "from": segment["tutor_id"],
                "to": tutor_id,
                "units": new_units,
                "start": new_start,
                "end": new_end,
            },
        )
        self.store.commit()
        return self.reassess_session(session["id"])

    def reassess_session(self, session_id: str) -> dict[str, Any]:
        """重算场次：保留仍可履行的分段，只把受影响席位转为待改派。"""
        session = self._session(session_id)
        problems = self._session_problems(session)
        covered = self._covered_units(session)
        remaining = sorted(set(session["units"]) - covered)
        valid_segment_ids = [
            segment["id"]
            for segment in session["segments"]
            if segment["status"] == "active"
            and segment["tutor_id"]
            and set(segment["units"]) <= covered
        ]
        affected = []
        for seat in self.store.query(
            "SELECT * FROM seats WHERE session_id = ? AND status IN ('confirmed', 'needs_reassignment')",
            (session_id,),
        ):
            seat_units = {
                unit
                for link in self.store.query(
                    "SELECT units FROM seat_needs WHERE seat_id = ?", (seat["id"],)
                )
                for unit in loads_list(link["units"])
            }
            secured = sorted(seat_units & covered)
            at_risk = sorted(seat_units - covered)
            self.store.execute(
                "UPDATE seats SET secured_units = ?, at_risk_units = ? WHERE id = ?",
                (dumps_list(secured), dumps_list(at_risk), seat["id"]),
            )
            if at_risk:
                self.store.execute(
                    "UPDATE seats SET status = 'needs_reassignment' WHERE id = ?", (seat["id"],)
                )
                affected.append(
                    {
                        "seat_id": seat["id"],
                        "teacher_id": seat["teacher_id"],
                        "secured_units": secured,
                        "at_risk_units": at_risk,
                        "teacher_confirmed_windows": sorted(
                            {
                                window
                                for need in self.store.query(
                                    "SELECT need_id FROM seat_needs WHERE seat_id = ?", (seat["id"],)
                                )
                                for window in self.confirmed_windows(seat["teacher_id"], need["need_id"])
                            }
                        ),
                    }
                )
        if session["status"] == "confirmed":
            if remaining and len(remaining) < len(session["units"]):
                self.store.execute(
                    "UPDATE sessions SET status = 'reduced' WHERE id = ?", (session_id,)
                )
            elif remaining:
                self.store.execute(
                    "UPDATE sessions SET status = 'needs_attention' WHERE id = ?", (session_id,)
                )
        self.store.event(
            self.now, "session.reassessed", f"session:{session_id}",
            {
                "problems": problems,
                "remaining_units": remaining,
                "valid_segments": valid_segment_ids,
                "affected_seats": [seat["seat_id"] for seat in affected],
            },
        )
        self.store.commit()
        session = self._session(session_id)
        return {
            "session": session,
            "problems": problems,
            "remaining_units": remaining,
            "retained_segments": valid_segment_ids,
            "affected_seats": affected,
        }

    # -- 到课与完成 -------------------------------------------------------------

    def report_teaching(
        self,
        report_id: str,
        session_id: str,
        segment_id: str,
        tutor_id: str,
        actual_start: str,
        actual_end: str,
        reported_by: str,
        source: str,
    ) -> dict[str, Any]:
        session = self._session(session_id)
        segment = self.store.one("SELECT * FROM segments WHERE id = ?", (segment_id,))
        if not segment or segment["session_id"] != session_id:
            raise TrainingError(
                "segment_not_in_session", f"教段 {segment_id} 不属于原场次 {session_id}"
            )
        if self._tutor(tutor_id) is None:
            raise TrainingError("unknown_tutor", f"未知讲师 {tutor_id}")
        start, end = parse_dt(actual_start), parse_dt(actual_end)
        if start >= end:
            raise TrainingError("bad_actual_time", "实际授课开始必须早于结束")
        window_start, window_end = self._session_interval(session)
        if not overlaps(start, end, window_start, window_end):
            raise TrainingError(
                "actual_time_outside_window",
                f"实际授课时间与原场次 {session_id} 的窗口不符",
                window={"start": session["window_id"] and self._window(session["window_id"])["start"],
                        "end": self._window(session["window_id"])["end"]},
            )
        if self.store.one("SELECT id FROM teaching_reports WHERE id = ?", (report_id,)):
            raise TrainingError("duplicate_report", f"授课上报 {report_id} 已存在")
        self.store.execute(
            "INSERT INTO teaching_reports "
            "(id, session_id, segment_id, tutor_id, actual_start, actual_end, reported_by, source, received_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (report_id, session_id, segment_id, tutor_id, actual_start, actual_end,
             reported_by, source, self.now),
        )
        self.store.event(
            self.now, "teaching.reported", f"session:{session_id}",
            {"segment": segment_id, "tutor": tutor_id, "source": source,
             "actual_start": actual_start, "actual_end": actual_end},
        )
        self.store.commit()
        return self.store.one("SELECT * FROM teaching_reports WHERE id = ?", (report_id,))

    def report_attendance(
        self,
        report_id: str,
        session_id: str,
        segment_id: str,
        teacher_id: str,
        actual_time: str,
        kind: str,
        source: str,
        note: str = "",
    ) -> dict[str, Any]:
        session = self._session(session_id)
        segment = self.store.one("SELECT * FROM segments WHERE id = ?", (segment_id,))
        if not segment or segment["session_id"] != session_id:
            raise TrainingError(
                "segment_not_in_session", f"教段 {segment_id} 不属于原场次 {session_id}"
            )
        self._teacher(teacher_id)
        parse_dt(actual_time)
        if kind not in ("attendance", "signin"):
            raise TrainingError("bad_attendance_kind", "到课方式必须是 attendance 或 signin")
        seat = self.store.one(
            "SELECT * FROM seats WHERE teacher_id = ? AND session_id = ? "
            "AND status IN ('confirmed', 'needs_reassignment')",
            (teacher_id, session_id),
        )
        if seat is None:
            raise TrainingError(
                "no_original_seat",
                f"教师 {teacher_id} 在原场次 {session_id} 没有已确认席位，不能折入其他班",
            )
        if self.store.one("SELECT id FROM attendance_reports WHERE id = ?", (report_id,)):
            raise TrainingError("duplicate_report", f"到课上报 {report_id} 已存在")
        self.store.execute(
            "INSERT INTO attendance_reports "
            "(id, session_id, segment_id, teacher_id, actual_time, kind, source, received_at, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (report_id, session_id, segment_id, teacher_id, actual_time, kind, source, self.now, note),
        )
        self.store.event(
            self.now, "attendance.reported", f"session:{session_id}",
            {"segment": segment_id, "teacher": teacher_id, "kind": kind, "source": source},
        )
        self.store.commit()
        return self.store.one("SELECT * FROM attendance_reports WHERE id = ?", (report_id,))

    def _valid_teaching_evidence(self, session: dict[str, Any]) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
        """按原场次、原教段、实际授课安排核对授课上报。"""
        evidence: dict[str, list[dict[str, Any]]] = defaultdict(list)
        problems: list[str] = []
        for report in self.store.query(
            "SELECT * FROM teaching_reports WHERE session_id = ? ORDER BY actual_start, id",
            (session["id"],),
        ):
            segment = next(
                (s for s in session["segments"] if s["id"] == report["segment_id"]), None
            )
            if segment is None:
                problems.append(f"授课上报 {report['id']} 引用了不存在的教段")
                continue
            if segment["status"] != "active":
                problems.append(f"授课上报 {report['id']} 对应教段已停用")
                continue
            start, end = parse_dt(report["actual_start"]), parse_dt(report["actual_end"])
            seg_start, seg_end = parse_dt(segment["start"]), parse_dt(segment["end"])
            if not overlaps(start, end, seg_start, seg_end):
                problems.append(
                    f"授课上报 {report['id']} 的实际时间与原教段 {segment['id']} 安排不符"
                )
                continue
            if report["tutor_id"] != segment["tutor_id"]:
                problems.append(
                    f"授课上报 {report['id']} 的讲师 {report['tutor_id']} 不是该教段实际安排的 {segment['tutor_id']}"
                )
                continue
            tutor = self._tutor(report["tutor_id"])
            if tutor is None or tutor["edition"] != session["edition"]:
                problems.append(f"授课上报 {report['id']} 的讲师版次不符")
                continue
            lacking = [u for u in segment["units"] if u not in tutor["units"]]
            if lacking:
                problems.append(
                    f"授课上报 {report['id']} 的讲师不具备 {fmt_units(lacking)}，对应教段不计"
                )
                continue
            evidence[segment["id"]].append(report)
        return evidence, problems

    def finalize_session(self, session_id: str) -> dict[str, Any]:
        """按授课负责人和到课记录确认实际完成单元，签发完成凭证。

        - 只处理原场次；改派到别的班的份额不在此处折算；
        - 仅签到的教段不视为完成；
        - 现场已开班但某段无人具备资质时，其他有效单元的授课与到课仍计入；
        - 凭证保存当时的实际开班事实快照。
        """
        session = self._session(session_id)
        if session["status"] in ("draft", "confirmed", "cancelled"):
            raise TrainingError(
                "session_not_opened",
                f"场次 {session_id} 状态为 {session['status']}，尚未实际开课，不能确认完成",
            )
        evidence, problems = self._valid_teaching_evidence(session)
        proofs: list[dict[str, Any]] = []
        completed_units: set[str] = set()
        opened_units: set[str] = set()
        for segment in session["segments"]:
            if segment["status"] != "active":
                continue
            segment_reports = evidence.get(segment["id"], [])
            if not segment_reports:
                if segment["tutor_id"] is None or segment["id"] not in evidence:
                    problems.append(f"教段 {segment['id']} 没有有效授课证据")
                continue
            for seat in self.store.query(
                "SELECT * FROM seats WHERE session_id = ? "
                "AND status IN ('confirmed', 'needs_reassignment')",
                (session_id,),
            ):
                attendance = self.store.query(
                    "SELECT * FROM attendance_reports WHERE session_id = ? "
                    "AND segment_id = ? AND teacher_id = ? ORDER BY actual_time, id",
                    (session_id, segment["id"], seat["teacher_id"]),
                )
                if not attendance:
                    continue
                if all(row["kind"] == "signin" for row in attendance):
                    problems.append(
                        f"教师 {seat['teacher_id']} 在教段 {segment['id']} 只有签到，不记为完成"
                    )
                    continue
                seat_units = set()
                for link in self.store.query(
                    "SELECT units FROM seat_needs WHERE seat_id = ?", (seat["id"],)
                ):
                    seat_units.update(loads_list(link["units"]))
                earned = sorted(seat_units & set(segment["units"]))
                if not earned:
                    continue
                opened_units.update(segment["units"])
                completed_units.update(earned)
                for unit in earned:
                    proof_id = f"proof-{session_id}-{seat['teacher_id']}-{unit}"
                    if self.store.one("SELECT id FROM proofs WHERE id = ?", (proof_id,)):
                        continue
                    snapshot = {
                        "session_id": session_id,
                        "edition": session["edition"],
                        "window": self._window(session["window_id"]),
                        "venue_id": session["venue_id"],
                        "modality": session["modality"],
                        "segment_id": segment["id"],
                        "segment_units": segment["units"],
                        "tutor_id": segment["tutor_id"],
                        "seat_id": seat["id"],
                        "seat_confirmed_at": seat["confirmed_at"],
                        "teaching_report_ids": [r["id"] for r in segment_reports],
                        "attendance_report_ids": [r["id"] for r in attendance],
                        "attendance_kinds": sorted({r["kind"] for r in attendance}),
                        "completed_units": earned,
                    }
                    completed_on = max(r["actual_end"] for r in segment_reports)
                    self.store.execute(
                        "INSERT INTO proofs "
                        "(id, teacher_id, edition, unit, session_id, segment_id, completed_on, "
                        " basis, snapshot, created_at, revision, active) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 'session_attendance', ?, ?, 1, 1)",
                        (proof_id, seat["teacher_id"], session["edition"], unit, session_id,
                         segment["id"], completed_on,
                         json.dumps(snapshot, ensure_ascii=False, sort_keys=True), self.now),
                    )
                    proofs.append(self.store.one("SELECT * FROM proofs WHERE id = ?", (proof_id,)))
        if session["status"] in ("open", "needs_attention", "reduced"):
            self.store.execute(
                "UPDATE sessions SET status = 'closed', closed_at = ? WHERE id = ?",
                (self.now, session_id),
            )
        problems.extend(
            f"单元 {unit} 现场开班但无有效完成记录" for unit in session["units"]
            if unit not in opened_units
        )
        self.store.execute(
            "INSERT INTO completion_checks (session_id, at, result) VALUES (?, ?, ?)",
            (session_id, self.now, json.dumps(
                {"problems": problems, "completed_units": sorted(completed_units),
                 "proofs": [p["id"] for p in proofs]},
                ensure_ascii=False, sort_keys=True)),
        )
        self.store.event(
            self.now, "session.finalized", f"session:{session_id}",
            {"completed_units": sorted(completed_units),
             "opened_units": sorted(opened_units),
             "problems": problems, "proofs": [p["id"] for p in proofs]},
        )
        self.store.commit()
        return {
            "session": self._session(session_id),
            "completed_units": sorted(completed_units),
            "problems": problems,
            "proofs": proofs,
        }

    # -- 凭证更正与教材换版 -----------------------------------------------------

    def revise_record(
        self,
        record_id: str,
        *,
        reason: str,
        edition: str | None = None,
        unit: str | None = None,
        completed: str | None = None,
        origin: str | None = None,
        active: bool | None = None,
    ) -> dict[str, Any]:
        record = self.store.one("SELECT * FROM records WHERE id = ?", (record_id,))
        if not record:
            raise TrainingError("unknown_record", f"未知完成记录 {record_id}")
        new = dict(record)
        if edition is not None:
            new["edition"] = edition
        if unit is not None:
            new["unit"] = unit
        if completed is not None:
            date.fromisoformat(completed)
            new["completed"] = completed
        if origin is not None:
            new["origin"] = origin
        if active is not None:
            new["active"] = 1 if active else 0
        self.store.execute(
            "INSERT INTO record_revisions (record_id, revision, snapshot, reason, at) "
            "VALUES (?, ?, ?, ?, ?)",
            (record_id, record["revision"],
             json.dumps(record, ensure_ascii=False, sort_keys=True), reason, self.now),
        )
        self.store.execute(
            "UPDATE records SET edition = ?, unit = ?, completed = ?, origin = ?, active = ?, "
            "revision = revision + 1 WHERE id = ?",
            (new["edition"], new["unit"], new["completed"], new["origin"],
             new["active"], record_id),
        )
        self.store.event(
            self.now, "record.revised", f"record:{record_id}",
            {"reason": reason, "before": record, "after": new},
        )
        self.store.commit()
        return self.store.one("SELECT * FROM records WHERE id = ?", (record_id,))

    def record_history(self, record_id: str) -> list[dict[str, Any]]:
        rows = self.store.query(
            "SELECT * FROM record_revisions WHERE record_id = ? ORDER BY revision", (record_id,)
        )
        for row in rows:
            row["snapshot"] = json.loads(row["snapshot"])
        return rows

    def proof_applicability(self, teacher_id: str, edition: str) -> dict[str, Any]:
        """教材换版或凭证更正后：哪些单元仍适用，哪些需补课。"""
        self._teacher(teacher_id)
        still: list[dict[str, Any]] = []
        retake: list[dict[str, Any]] = []
        for requirement in self.requirements(edition).values():
            unit = requirement["unit"]
            records = [
                r for r in self.teacher_records(teacher_id)
                if self.accepted_record(r, edition, unit)
            ]
            if records:
                still.append({
                    "unit": unit,
                    "basis": "record",
                    "records": [r["id"] for r in records],
                })
                continue
            proofs = self.store.query(
                "SELECT * FROM proofs WHERE teacher_id = ? AND unit = ? AND active = 1 "
                "ORDER BY created_at, id",
                (teacher_id, unit),
            )
            applicable = [
                p for p in proofs
                if p["edition"] == edition or p["edition"] in requirement["prior_accepted"]
            ]
            if applicable:
                still.append({
                    "unit": unit,
                    "basis": "proof",
                    "proofs": [p["id"] for p in applicable],
                    "superseded_proofs": [p["id"] for p in proofs if p not in applicable],
                })
            elif proofs:
                retake.append({
                    "unit": unit,
                    "reason": f"已有凭证版次 {fmt_units(sorted({p['edition'] for p in proofs}))} "
                              f"不适用于版次 {edition}",
                    "proofs": [p["id"] for p in proofs],
                })
            else:
                retake.append({"unit": unit, "reason": "没有认可的既有记录或完成凭证"})
        return {
            "teacher": teacher_id,
            "edition": edition,
            "still_applicable": still,
            "needs_retake": retake,
        }

    # -- 视角 -----------------------------------------------------------------

    def teacher_agenda(self, teacher_id: str, on: str | None = None) -> dict[str, Any]:
        """教师视角：当天去哪、上哪一段、还缺什么。"""
        self._teacher(teacher_id)
        target = date.fromisoformat(on) if on else date.today()
        assignments = []
        for seat in self.store.query(
            "SELECT * FROM seats WHERE teacher_id = ? "
            "AND status IN ('confirmed', 'needs_reassignment') ORDER BY id",
            (teacher_id,),
        ):
            session = self._session(seat["session_id"])
            window = self._window(session["window_id"])
            if parse_dt(window["start"]).date() != target:
                continue
            venue = self._venue(session["venue_id"])
            needs = [link["need_id"] for link in self.store.query(
                "SELECT need_id FROM seat_needs WHERE seat_id = ? ORDER BY need_id", (seat["id"],)
            )]
            linked_units: set[str] = set()
            for link in self.store.query("SELECT units FROM seat_needs WHERE seat_id = ?", (seat["id"],)):
                linked_units.update(loads_list(link["units"]))
            segments = []
            for segment in session["segments"]:
                if segment["status"] != "active":
                    continue
                segments.append({
                    "segment_id": segment["id"],
                    "start": segment["start"],
                    "end": segment["end"],
                    "units": sorted(linked_units & set(segment["units"])),
                    "tutor_id": segment["tutor_id"],
                    "tutor_qualified": self._segment_qualified(session, segment),
                })
            assignments.append({
                "session_id": session["id"],
                "seat_id": seat["id"],
                "seat_status": seat["status"],
                "venue": venue["id"],
                "venue_available": self._venue_available(venue, session["window_id"]),
                "modality": session["modality"],
                "window": {"id": window["id"], "start": window["start"], "end": window["end"]},
                "segments": segments,
                "needs": needs,
                "at_risk_units": loads_list(seat["at_risk_units"]),
            })
        missing = [
            {"need_id": row["id"], "school": self._need(row["id"])["school"],
             "missing_units": self._missing_units(self._need(row["id"]))}
            for row in self.store.query(
                "SELECT id FROM needs WHERE teacher = ? ORDER BY id", (teacher_id,)
            )
            if self._missing_units(self._need(row["id"]))
        ]
        return {
            "teacher": teacher_id,
            "date": target.isoformat(),
            "assignments": assignments,
            "missing_training": missing,
        }

    def _segment_qualified(self, session: dict[str, Any], segment: dict[str, Any]) -> bool:
        tutor = self._tutor(segment["tutor_id"])
        return bool(
            tutor and tutor["active"] and tutor["edition"] == session["edition"]
            and all(u in tutor["units"] for u in segment["units"])
            and session["window_id"] in tutor["available"]
        )

    def school_view(self, school: str, session_id: str | None = None) -> dict[str, Any]:
        """学校视角：只返回本校教师的申报、安排和缺项。"""
        teachers = {
            row["teacher_id"]
            for row in self.store.query(
                "SELECT teacher_id FROM teacher_schools WHERE school = ?", (school,)
            )
        }
        result: dict[str, Any] = {"school": school, "needs": self.school_needs(school)}
        if session_id:
            detail = self.session_detail(session_id)
            result["session"] = {
                "session": detail["session"],
                "seats": [s for s in detail["seats"] if s["teacher_id"] in teachers],
                "waitlist": [w for w in detail["waitlist"] if w["teacher_id"] in teachers],
                "proofs": [p for p in detail["proofs"] if p["teacher_id"] in teachers],
                "attendance": [a for a in detail["attendance"] if a["teacher_id"] in teachers],
                "capacity_used": detail["capacity_used"],
                "remaining_units": detail["remaining_units"],
            }
        return result

    def session_detail(self, session_id: str) -> dict[str, Any]:
        session = self._session(session_id)
        return {
            "session": session,
            "capacity_used": self.capacity_used(session_id),
            "problems": self._session_problems(session),
            "remaining_units": sorted(set(session["units"]) - self._covered_units(session)),
            "seats": self.store.query(
                "SELECT id, teacher_id, status, modality, secured_units, at_risk_units, confirmed_at "
                "FROM seats WHERE session_id = ? ORDER BY id", (session_id,)),
            "waitlist": self.store.query(
                "SELECT * FROM waitlist WHERE session_id = ? ORDER BY created_at, id", (session_id,)),
            "teaching": self.store.query(
                "SELECT * FROM teaching_reports WHERE session_id = ? ORDER BY actual_start", (session_id,)),
            "attendance": self.store.query(
                "SELECT * FROM attendance_reports WHERE session_id = ? ORDER BY actual_time", (session_id,)),
            "proofs": self.store.query(
                "SELECT id, teacher_id, unit, edition, completed_on FROM proofs "
                "WHERE session_id = ? ORDER BY teacher_id, unit", (session_id,)),
        }

    def center_dashboard(self) -> dict[str, Any]:
        """中心视角：待确认、待处理、候补互斥与开课后状态。"""
        return {
            "draft_sessions": self.store.query(
                "SELECT id, edition, window_id, venue_id, capacity, units FROM sessions "
                "WHERE status = 'draft' ORDER BY id"),
            "confirmed_sessions": self.store.query(
                "SELECT id, edition, window_id, venue_id, capacity, units, confirmed_at "
                "FROM sessions WHERE status = 'confirmed' ORDER BY id"),
            "attention_sessions": [
                {
                    "session_id": row["id"],
                    "status": row["status"],
                    "problems": self._session_problems(self._session(row["id"])),
                    "remaining_units": sorted(
                        set(self._session(row["id"])["units"])
                        - self._covered_units(self._session(row["id"]))
                    ),
                }
                for row in self.store.query(
                    "SELECT id, status FROM sessions "
                    "WHERE status IN ('needs_attention', 'reduced') ORDER BY id")
            ],
            "reassignment_seats": self.store.query(
                "SELECT id, teacher_id, session_id, secured_units, at_risk_units, confirmed_at "
                "FROM seats WHERE status = 'needs_reassignment' ORDER BY id"),
            "waitlist": self.store.query(
                "SELECT * FROM waitlist WHERE status IN ('waiting', 'blocked') ORDER BY created_at, id"),
            "contention": self.contention_report(),
            "open_or_closed_sessions": [
                {
                    "session_id": row["id"],
                    "status": row["status"],
                    "completed_units": [
                        p["unit"]
                        for p in self.store.query(
                            "SELECT DISTINCT unit FROM proofs WHERE session_id = ? ORDER BY unit",
                            (row["id"],),
                        )
                    ],
                    "checks": [
                        json.loads(check["result"])
                        for check in self.store.query(
                            "SELECT result FROM completion_checks WHERE session_id = ? ORDER BY id",
                            (row["id"],),
                        )
                    ],
                }
                for row in self.store.query(
                    "SELECT id, status FROM sessions WHERE status IN ('open', 'closed') ORDER BY id")
            ],
        }

    def contention_report(self) -> list[dict[str, Any]]:
        """列出相互排斥的待履行安排。

        待履行 = 尚未确认的草稿场次 + 等待中的候补。若两者（或两个待履行项）
        在实际时间上重叠且共享场地或讲师，就只能择一履行；这里只呈现互斥
        关系，不代替工作人员替谁做选择。已确认场次占用的资源也一并列出，
        避免把无法真正履行的安排继续确认。
        """
        items: list[dict[str, Any]] = []
        for session in self.store.query(
            "SELECT * FROM sessions WHERE status = 'draft' ORDER BY id"
        ):
            items.append({
                "kind": "draft_session",
                "id": f"session:{session['id']}",
                "session_id": session["id"],
                "teacher_id": None,
                "venue_id": session["venue_id"],
                "segments": self._segments_for(session["id"]),
                "session": session,
            })
        for request in self.store.query(
            "SELECT * FROM waitlist WHERE status = 'waiting' ORDER BY created_at, id"
        ):
            session = self._session(request["session_id"])
            items.append({
                "kind": "waitlist",
                "id": f"waitlist:{request['id']}",
                "session_id": request["session_id"],
                "teacher_id": request["teacher_id"],
                "venue_id": session["venue_id"],
                "segments": [s for s in session["segments"] if s["status"] == "active"],
                "session": session,
                "waitlist": request,
            })

        def actual_segments(item: dict[str, Any]) -> list[dict[str, Any]]:
            segments = item["segments"]
            if segments:
                return segments
            window = self._window(item["session"]["window_id"])
            return [{"start": window["start"], "end": window["end"], "tutor_id": None}]

        groups = []
        for index, item in enumerate(items):
            rivals = []
            for other_index, other in enumerate(items):
                if index == other_index:
                    continue
                clash_time = any(
                    overlaps(
                        parse_dt(a["start"]), parse_dt(a["end"]),
                        parse_dt(b["start"]), parse_dt(b["end"]),
                    )
                    for a in actual_segments(item)
                    for b in actual_segments(other)
                )
                if not clash_time:
                    continue
                shared_venue = (
                    item["venue_id"] == other["venue_id"]
                    and item["session"]["venue_id"] == other["session"]["venue_id"]
                )
                shared_tutors = {
                    s["tutor_id"] for s in actual_segments(item) if s.get("tutor_id")
                } & {
                    s["tutor_id"] for s in actual_segments(other) if s.get("tutor_id")
                }
                # 同一教师本人也不能在同一到场时段跨班占两个席位。
                shared_teacher = (
                    item["teacher_id"] is not None
                    and item["teacher_id"] == other["teacher_id"]
                    and item["session"]["modality"] == "room"
                    and other["session"]["modality"] == "room"
                )
                if shared_venue or shared_tutors or shared_teacher:
                    rivals.append({
                        "id": other["id"],
                        "kind": other["kind"],
                        "session_id": other["session_id"],
                        "teacher_id": other["teacher_id"],
                        "shared_venue": item["venue_id"] if shared_venue else None,
                        "shared_tutors": sorted(shared_tutors),
                        "shared_teacher": item["teacher_id"] if shared_teacher else None,
                    })
            if rivals:
                groups.append({
                    "id": item["id"],
                    "kind": item["kind"],
                    "session_id": item["session_id"],
                    "teacher_id": item["teacher_id"],
                    "rivals": rivals,
                    "instruction": "同一讲师/场地在同一实际时间只能履行一个安排，请择一确认",
                })
        return groups

    # -- 审计 -----------------------------------------------------------------

    def audit_log(self, entity: str | None = None) -> list[dict[str, Any]]:
        if entity:
            return self.store.events_for(entity)
        rows = self.store.query("SELECT * FROM events ORDER BY id")
        for row in rows:
            row["detail"] = json.loads(row["detail"])
        return rows
