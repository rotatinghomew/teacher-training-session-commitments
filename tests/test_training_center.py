"""后端业务规则测试：按交接资料中的真实约束逐条演练。

每个用例使用独立的 SQLite 内存库，并从 ``data/`` 导入样例资料，避免相互污染。
"""

import json
import unittest
from pathlib import Path

from training_center import TrainingError, TrainingService

DATA = Path(__file__).resolve().parents[1] / "data"

MORNING = "morning"
AFTERNOON = "afternoon"
MORNING_START = "2026-12-08T08:30:00+08:00"
MORNING_END = "2026-12-08T11:30:00+08:00"
AFTERNOON_START = "2026-12-08T14:00:00+08:00"
AFTERNOON_END = "2026-12-08T17:00:00+08:00"


def service() -> TrainingService:
    svc = TrainingService.from_data(DATA)
    svc.set_clock(lambda: "2026-12-07T09:00:00+08:00")
    return svc


def segments(*rows):
    """按 (id, tutor, units, start, end) 生成教段字典。"""
    return [
        {"id": row[0], "tutor_id": row[1], "units": list(row[2]), "start": row[3], "end": row[4]}
        for row in rows
    ]


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.svc = service()

    def tearDown(self):
        self.svc.close()

    def assertError(self, code, func, *args, **kwargs):
        with self.assertRaises(TrainingError) as ctx:
            func(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code, ctx.exception.message)
        return ctx.exception

    def confirmed_session(self, **overrides):
        svc = self.svc
        defaults = dict(
            session_id="S1",
            edition="physics-b",
            window_id=MORNING,
            venue_id="lab-east",
            units=["安全导览", "测量演示"],
            lead_tutor_id="inst-a",
            segments=segments(
                ("S1-a", "inst-a", ["安全导览"], MORNING_START, "2026-12-08T09:30:00+08:00"),
                ("S1-b", "inst-b", ["测量演示"], "2026-12-08T09:30:00+08:00", MORNING_END),
            ),
        )
        defaults.update(overrides)
        created = svc.create_session(**defaults)
        self.assertEqual(created["status"], "draft")
        return svc.confirm_session(defaults["session_id"])


class ExemptionTests(BaseCase):
    def test_prior_accepted_record_only_exempts_same_unit_and_listed_edition(self):
        # nom-02 申报“数据记录 + 测量演示”，t01 持有 physics-a 的“数据记录”记录。
        status = self.svc.need_status("nom-02")
        self.assertEqual(status["exempt_units"], ["数据记录"])
        self.assertEqual(status["need"]["units"], ["数据记录", "测量演示"])
        self.assertEqual(status["missing_units"], ["测量演示"])

    def test_exemption_is_limited_to_requested_units(self):
        # nom-01 不含“数据记录”，即使有旧记录也不应算作本次免修。
        status = self.svc.need_status("nom-01")
        self.assertEqual(status["exempt_units"], [])

    def test_record_wrong_unit_is_not_accepted(self):
        self.svc.register_need("n-x", "s02", "t01", "physics-b", ["安全导览"], [MORNING])
        status = self.svc.need_status("n-x")
        self.assertEqual(status["exempt_units"], [])

    def test_current_edition_record_always_applies(self):
        self.svc.store.execute(
            "INSERT INTO records (id, teacher, unit, edition, completed, origin) "
            "VALUES ('cert-b', 't01', '测量演示', 'physics-b', '2026-10-01', '本期凭证')"
        )
        self.svc.store.commit()
        status = self.svc.need_status("nom-01")
        self.assertEqual(status["exempt_units"], ["测量演示"])

    def test_unlisted_edition_is_not_prior_accepted(self):
        # physics-c 的“测量演示”只认可 physics-b；physics-a 不在其中。
        self.svc.store.execute(
            "INSERT INTO records (id, teacher, unit, edition, completed, origin) "
            "VALUES ('cert-other', 't04', '数据记录', 'physics-a', '2026-01-01', '旧证明')"
        )
        self.svc.store.commit()
        status = self.svc.need_status("nom-04")
        # 只有 physics-b 的“测量演示”可免；physics-a 的“数据记录”不被认可。
        self.assertEqual(status["exempt_units"], ["测量演示"])

    def test_record_revision_keeps_history(self):
        self.svc.revise_record("cert-old", reason="更正版次", edition="physics-a2")
        history = self.svc.record_history("cert-old")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["snapshot"]["edition"], "physics-a")
        status = self.svc.need_status("nom-02")
        self.assertEqual(status["exempt_units"], [])


class RegistrationTests(BaseCase):
    def test_school_cannot_register_for_unaffiliated_teacher(self):
        self.assertError(
            "school_not_affiliated",
            self.svc.register_need, "n-1", "s01", "t02", "physics-b", ["数据记录"], [MORNING],
        )

    def test_unknown_unit_rejected(self):
        self.assertError(
            "unknown_curriculum_unit",
            self.svc.register_need, "n-1", "s01", "t01", "physics-b", ["不存在单元"], [MORNING],
        )

    def test_register_resolves_exemptions(self):
        result = self.svc.register_need(
            "n-new", "s02", "t01", "physics-b", ["数据记录", "测量演示"], [MORNING, AFTERNOON]
        )
        self.assertEqual(result["exempt_units"], ["数据记录"])
        self.assertEqual(result["remaining_units"], ["测量演示"])

    def test_same_teacher_may_be_registered_by_two_schools(self):
        first = self.svc.need_status("nom-01")
        second = self.svc.need_status("nom-02")
        self.assertIn("s01", first["schools"])
        self.assertIn("s02", second["schools"])
        self.assertEqual(first["need"]["teacher"], second["need"]["teacher"])


class TeacherConfirmationTests(BaseCase):
    def test_only_teacher_can_confirm_own_need(self):
        self.assertError("not_your_need", self.svc.confirm_window, "t02", "nom-01", MORNING)

    def test_confirmation_must_be_inside_school_requested_range(self):
        # nom-01 只提出 morning，教师不能直接确认 afternoon。
        self.assertError(
            "window_outside_request", self.svc.confirm_window, "t01", "nom-01", AFTERNOON
        )

    def test_cross_school_confirmation_is_unified(self):
        self.svc.confirm_window("t01", "nom-01", MORNING)
        self.svc.confirm_window("t01", "nom-02", MORNING)
        self.assertEqual(
            self.svc.confirmed_windows("t01", "nom-01"), self.svc.confirmed_windows("t01", "nom-02")
        )


class SessionConfirmationTests(BaseCase):
    def test_session_without_lead_or_full_coverage_is_rejected(self):
        self.svc.create_session(
            "draft", "physics-b", MORNING, "lab-east", ["安全导览", "测量演示"],
            lead_tutor_id="inst-b",
            segments=segments(
                ("d-a", "inst-a", ["安全导览"], MORNING_START, "2026-12-08T09:30:00+08:00"),
            ),
        )
        error = self.assertError("session_requirements_unmet", self.svc.confirm_session, "draft")
        self.assertIn("测量演示", "；".join(error.details["problems"]))

    def test_tutor_must_hold_matching_edition_and_units(self):
        self.svc.create_session(
            "draft", "physics-c", MORNING, "lab-east", ["测量演示"],
            lead_tutor_id="inst-a",
            segments=segments(
                ("d-a", "inst-a", ["测量演示"], MORNING_START, MORNING_END),
            ),
        )
        error = self.assertError("session_requirements_unmet", self.svc.confirm_session, "draft")
        joined = "；".join(error.details["problems"])
        self.assertIn("版次不符", joined)

    def test_venue_modality_must_match_requirement(self):
        # 数据记录只允许 room；远程场地不能直接开班。
        self.svc.create_session(
            "draft", "physics-b", MORNING, "online-01", ["数据记录"],
            lead_tutor_id="inst-a",
            segments=segments(("d-a", "inst-a", ["数据记录"], MORNING_START, MORNING_END)),
        )
        error = self.assertError("session_requirements_unmet", self.svc.confirm_session, "draft")
        self.assertIn("不允许 remote", "；".join(error.details["problems"]))

    def test_capacity_cannot_exceed_venue(self):
        self.assertError(
            "capacity_exceeds_venue",
            self.svc.create_session, "draft", "physics-b", MORNING, "lab-west",
            ["安全导览"], "inst-a", 5,
            segments(("d-a", "inst-a", ["安全导览"], MORNING_START, MORNING_END)),
        )

    def test_multi_tutor_split_segments_can_confirm(self):
        session = self.confirmed_session()
        self.assertEqual(session["status"], "confirmed")
        detail = self.svc.session_detail("S1")
        self.assertEqual(detail["problems"], [])
        self.assertEqual(detail["remaining_units"], [])


class SeatTests(BaseCase):
    def test_teacher_confirmation_is_required_before_seat(self):
        self.confirmed_session()
        self.assertError(
            "seat_requirements_unmet", self.svc.apply_seat, "seat-1", "t01", "S1", "nom-01"
        )

    def test_same_teacher_cannot_take_two_room_seats_in_overlapping_time(self):
        self.confirmed_session()
        self.svc.confirm_window("t01", "nom-01", MORNING)
        self.svc.apply_seat("seat-1", "t01", "S1", "nom-01")
        # 同一窗口、另一间教室，属于重叠时段的到场席位。S2 覆盖 nom-02 的缺项“测量演示”。
        self.svc.create_session(
            "S2", "physics-b", MORNING, "lab-west", ["测量演示"],
            lead_tutor_id="inst-b",
            capacity=2,
            segments=segments(("S2-a", "inst-b", ["测量演示"],
                               "2026-12-08T08:30:00+08:00", "2026-12-08T09:30:00+08:00")),
        )
        self.svc.confirm_session("S2")
        self.svc.confirm_window("t01", "nom-02", MORNING)
        error = self.assertError(
            "seat_requirements_unmet", self.svc.apply_seat, "seat-2", "t01", "S2", "nom-02"
        )
        self.assertIn("重叠时段冲突", "；".join(error.details["problems"]))

    def test_remote_seat_may_run_in_parallel_with_room_seat(self):
        # 远程场次由同一讲师在后续时段承担，与到场场次不冲突。
        self.svc.create_session(
            "remote", "physics-b", MORNING, "online-01", ["安全导览"],
            lead_tutor_id="inst-a",
            segments=segments(("R-a", "inst-a", ["安全导览"],
                               "2026-12-08T09:30:00+08:00", MORNING_END)),
        )
        self.svc.confirm_session("remote")
        self.confirmed_session()
        self.svc.confirm_window("t01", "nom-01", MORNING)
        self.svc.apply_seat("seat-remote", "t01", "remote", "nom-01", ["安全导览"])
        self.svc.apply_seat("seat-room", "t01", "S1", "nom-01", ["测量演示"])
        # 远程与到场席位同时存在是允许的，因为远程不占到场的重叠约束。
        self.assertEqual(self.svc.capacity_used("remote"), 1)
        self.assertEqual(self.svc.capacity_used("S1"), 1)

    def test_full_session_puts_teacher_on_waitlist(self):
        self.svc.create_session(
            "small", "physics-b", MORNING, "lab-west", ["安全导览"],
            lead_tutor_id="inst-a", capacity=1,
            segments=segments(("W-a", "inst-a", ["安全导览"], MORNING_START, MORNING_END)),
        )
        self.svc.confirm_session("small")
        self.svc.register_need("n-t03", "s01", "t03", "physics-b", ["安全导览"], [MORNING])
        self.svc.confirm_window("t03", "n-t03", MORNING)
        self.svc.apply_seat("seat-t03", "t03", "small", "n-t03")
        self.svc.register_need("n-t04", "s03", "t04", "physics-b", ["安全导览"], [MORNING])
        self.svc.confirm_window("t04", "n-t04", MORNING)
        result = self.svc.apply_seat("seat-t04", "t04", "small", "n-t04")
        self.assertEqual(result["status"], "waitlisted")
        self.assertEqual(self.svc.capacity_used("small"), 1)

    def test_waitlist_promoted_when_seat_released(self):
        self.svc.create_session(
            "small", "physics-b", MORNING, "lab-west", ["安全导览"],
            lead_tutor_id="inst-a", capacity=1,
            segments=segments(("W-a", "inst-a", ["安全导览"], MORNING_START, MORNING_END)),
        )
        self.svc.confirm_session("small")
        self.svc.register_need("n-t04", "s03", "t04", "physics-b", ["安全导览"], [MORNING])
        self.svc.confirm_window("t04", "n-t04", MORNING)
        self.svc.apply_seat("seat-t04", "t04", "small", "n-t04")
        self.svc.register_need("n-t03", "s01", "t03", "physics-b", ["安全导览"], [MORNING])
        self.svc.confirm_window("t03", "n-t03", MORNING)
        result = self.svc.apply_seat("seat-t03", "t03", "small", "n-t03")
        self.assertEqual(result["status"], "waitlisted")
        self.svc.release_seat("seat-t04")
        promoted = self.svc.store.one("SELECT * FROM waitlist WHERE teacher_id='t03'")
        self.assertEqual(promoted["status"], "promoted")
        self.assertEqual(self.svc.capacity_used("small"), 1)


class ChangeAndReassignmentTests(BaseCase):
    def test_protected_seats_are_not_moved_by_later_demand(self):
        self.confirmed_session()
        self.svc.confirm_window("t01", "nom-01", MORNING)
        self.svc.apply_seat("seat-t01", "t01", "S1", "nom-01")
        before = self.svc.session_detail("S1")
        # 另一家学校随后追加需求，只改容量内的报名，不动场地/讲师。
        self.svc.register_need("n-extra", "s02", "t02", "physics-b", ["安全导览"], [MORNING])
        self.svc.confirm_window("t02", "n-extra", MORNING)
        self.svc.try_add_demand("S1", "t02", "n-extra")
        after = self.svc.session_detail("S1")
        self.assertEqual(before["session"]["venue_id"], after["session"]["venue_id"])
        self.assertEqual(before["session"]["segments"], after["session"]["segments"])
        self.assertEqual(
            [s for s in after["seats"] if s["id"] == "seat-t01"][0]["status"], "confirmed"
        )

    def test_venue_closure_keeps_valid_segments_and_flags_only_affected_seats(self):
        self.confirmed_session()
        self.svc.confirm_window("t01", "nom-01", MORNING)
        result = self.svc.apply_seat("seat-t01", "t01", "S1", "nom-01")
        self.assertEqual(result["status"], "confirmed")
        reassessment = self.svc.close_venue("lab-east", MORNING, reason="停电")
        session_result = reassessment["sessions"][0]
        self.assertEqual(session_result["session"]["status"], "needs_attention")
        # 两段都在同一场地，所以两个单元都受影响；已确认席位转为待改派。
        self.assertEqual(session_result["remaining_units"], ["安全导览", "测量演示"])
        affected = session_result["affected_seats"]
        self.assertEqual(len(affected), 1)
        self.assertEqual(affected[0]["seat_id"], "seat-t01")
        self.assertEqual(affected[0]["at_risk_units"], ["安全导览", "测量演示"])

    def test_tutor_withdrawal_keeps_other_segment_and_flags_partial_seat(self):
        self.confirmed_session()
        # 教师只需补“测量演示”，由 inst-b 承担。
        self.svc.confirm_window("t01", "nom-02", MORNING)
        self.svc.apply_seat("seat-t01", "t01", "S1", "nom-02", ["测量演示"])
        result = self.svc.withdraw_tutor("inst-a", reason="调岗")
        session_result = result["sessions"][0]
        self.assertEqual(session_result["remaining_units"], ["安全导览"])
        self.assertEqual(session_result["retained_segments"], ["S1-b"])
        # 该教师只报测量演示，仍有保障，不应被转待改派。
        affected = session_result["affected_seats"]
        self.assertEqual(affected, [])
        seat = self.svc.store.one("SELECT * FROM seats WHERE id='seat-t01'")
        self.assertEqual(seat["status"], "confirmed")
        self.assertEqual(json.loads(seat["secured_units"]), ["测量演示"])

    def test_substitution_must_cover_original_units_and_edition(self):
        self.confirmed_session()
        # 替课教段不能漏掉原承担单元。
        self.assertError(
            "substitute_missing_original_units",
            self.svc.substitute_segment, "S1-a", "inst-a", ["数据记录"],
        )
        # inst-c 版次正确但不具备“安全导览”。
        self.assertError(
            "tutor_lacks_unit", self.svc.substitute_segment, "S1-a", "inst-c"
        )
        # inst-d 是 physics-c，版次不符。
        self.assertError(
            "tutor_edition_mismatch", self.svc.substitute_segment, "S1-a", "inst-d"
        )
        # inst-a 覆盖原单元且版次正确，可以确认替课。
        self.assertEqual(
            self.svc.substitute_segment("S1-a", "inst-a")["remaining_units"], []
        )

    def test_withdrawn_tutor_cannot_be_assigned_as_substitute(self):
        self.confirmed_session()
        self.svc.withdraw_tutor("inst-a", reason="调岗")
        self.assertError(
            "tutor_withdrawn", self.svc.substitute_segment, "S1-a", "inst-a"
        )

    def test_reassignment_requires_teacher_confirmed_window(self):
        self.confirmed_session()
        self.svc.confirm_window("t01", "nom-01", MORNING)
        self.svc.apply_seat("seat-t01", "t01", "S1", "nom-01")
        self.svc.close_venue("lab-east", MORNING)
        # 备选场次只覆盖 nom-01 的风险单元，且由合格讲师承担。
        self.svc.create_session(
            "alt", "physics-b", AFTERNOON, "lab-east", ["安全导览"],
            lead_tutor_id="inst-a",
            segments=segments(
                ("alt-a", "inst-a", ["安全导览"], "2026-12-08T16:30:00+08:00", AFTERNOON_END),
            ),
        )
        self.svc.confirm_session("alt")
        # 教师只确认过 nom-01 的 morning，不能直接改派到 afternoon。
        error = self.assertError(
            "window_not_teacher_confirmed", self.svc.reassign_seat, "seat-t01", "alt"
        )
        self.assertEqual(error.details["confirmed_windows"], ["morning"])
        # 只有教师本人新增确认 afternoon（且学校提出过 afternoon）才能改派。
        self.svc.register_need("n-alt", "s01", "t01", "physics-b", ["安全导览"], [AFTERNOON])
        self.svc.confirm_window("t01", "n-alt", AFTERNOON)
        seat = self.svc.reassign_seat("seat-t01", "alt")
        self.assertEqual(seat["status"], "confirmed")
        self.assertEqual(seat["session_id"], "alt")


class AttendanceAndCompletionTests(BaseCase):
    def open_session(self):
        self.confirmed_session()
        self.svc.confirm_window("t01", "nom-01", MORNING)
        self.svc.apply_seat("seat-t01", "t01", "S1", "nom-01")
        self.svc.open_session("S1")
        return self.svc

    def teaching_for_all(self, start="2026-12-08T08:30:00+08:00", offsets=(0, 1)):
        svc = self.svc
        svc.report_teaching(
            "tr-a", "S1", "S1-a", "inst-a",
            "2026-12-08T08:30:00+08:00", "2026-12-08T09:30:00+08:00",
            "inst-a", "设备记录",
        )
        svc.report_teaching(
            "tr-b", "S1", "S1-b", "inst-b",
            "2026-12-08T09:30:00+08:00", "2026-12-08T11:00:00+08:00",
            "inst-b", "设备记录",
        )

    def test_only_signin_does_not_prove_completion(self):
        self.open_session()
        self.teaching_for_all()
        self.svc.report_attendance(
            "ar-1", "S1", "S1-a", "t01", "2026-12-08T08:31:00+08:00", "signin", "签到机",
        )
        self.svc.report_attendance(
            "ar-2", "S1", "S1-b", "t01", "2026-12-08T09:31:00+08:00", "attendance", "点名",
        )
        result = self.svc.finalize_session("S1")
        self.assertEqual(result["completed_units"], ["测量演示"])
        self.assertIn("只有签到", "；".join(result["problems"]))
        self.assertEqual(len(result["proofs"]), 1)
        self.assertEqual(result["proofs"][0]["unit"], "测量演示")

    def test_late_report_checked_against_original_session_time(self):
        self.open_session()
        self.teaching_for_all()
        self.svc.report_attendance(
            "ar-1", "S1", "S1-a", "t01", "2026-12-08T08:31:00+08:00", "attendance", "点名",
        )
        self.svc.report_attendance(
            "ar-2", "S1", "S1-b", "t01", "2026-12-08T09:31:00+08:00", "attendance", "点名",
        )
        # 设备晚传，但上报的实际授课时间必须落在原场次安排内。
        error = self.assertError(
            "actual_time_outside_window", self.svc.report_teaching,
            "tr-late", "S1", "S1-a", "inst-a",
            "2026-12-08T18:00:00+08:00", "2026-12-08T19:00:00+08:00",
            "设备", "补传",
        )
        self.assertEqual(self.svc.finalize_session("S1")["completed_units"], ["安全导览", "测量演示"])

    def test_attendance_cannot_be_folded_into_reassigned_session(self):
        self.open_session()
        self.svc.create_session(
            "other", "physics-b", AFTERNOON, "lab-east", ["安全导览"],
            lead_tutor_id="inst-a",
            segments=segments(("O-a", "inst-a", ["安全导览"],
                               "2026-12-08T14:30:00+08:00", AFTERNOON_END)),
        )
        self.svc.confirm_session("other")
        # t01 在 other 没有已确认席位，不能把其他班的到课记录折进来。
        self.assertError(
            "no_original_seat", self.svc.report_attendance,
            "ar-x", "other", "O-a", "t01", "2026-12-08T14:31:00+08:00", "attendance", "点名",
        )

    def test_teaching_report_tutor_must_match_arranged_segment(self):
        self.open_session()
        self.svc.report_teaching(
            "tr-wrong", "S1", "S1-a", "inst-b",
            "2026-12-08T08:30:00+08:00", "2026-12-08T09:30:00+08:00", "inst-b", "设备记录",
        )
        result = self.svc.finalize_session("S1")
        self.assertEqual(result["completed_units"], [])
        self.assertIn("不是该教段实际安排", "；".join(result["problems"]))

    def test_unqualified_segment_does_not_block_other_units(self):
        self.open_session()
        # inst-a 被调走后，安全导览段无人具备资质；测量演示段仍有效。
        self.svc.withdraw_tutor("inst-a", reason="临时退出")
        self.svc.report_teaching(
            "tr-a", "S1", "S1-a", "inst-a",
            "2026-12-08T08:30:00+08:00", "2026-12-08T09:30:00+08:00", "inst-a", "设备记录",
        )
        self.svc.report_teaching(
            "tr-b", "S1", "S1-b", "inst-b",
            "2026-12-08T09:30:00+08:00", "2026-12-08T11:00:00+08:00", "inst-b", "设备记录",
        )
        for segment in ("S1-a", "S1-b"):
            self.svc.report_attendance(
                f"ar-{segment}", "S1", segment, "t01", "2026-12-08T08:31:00+08:00",
                "attendance", "点名",
            )
        result = self.svc.finalize_session("S1")
        self.assertEqual(result["completed_units"], ["测量演示"])
        self.assertEqual([p["unit"] for p in result["proofs"]], ["测量演示"])


class VersionChangeTests(BaseCase):
    def test_new_edition_points_out_which_units_still_apply(self):
        # t04 持有 physics-b 的测量演示记录。
        applicability = self.svc.proof_applicability("t04", "physics-c")
        units = {row["unit"] for row in applicability["still_applicable"]}
        self.assertIn("测量演示", units)
        retake = {row["unit"] for row in applicability["needs_retake"]}
        self.assertIn("数据记录", retake)

    def test_certificate_correction_reevaluates_applicability(self):
        self.svc.revise_record("cert-old2", reason="误录版次", edition="physics-a")
        applicability = self.svc.proof_applicability("t04", "physics-c")
        retake = {row["unit"] for row in applicability["needs_retake"]}
        self.assertIn("测量演示", retake)

    def test_proof_snapshot_keeps_original_session_facts(self):
        case = AttendanceAndCompletionTests("test_only_signin_does_not_prove_completion")
        case.setUp()
        try:
            case.open_session()
            case.teaching_for_all()
            case.svc.report_attendance(
                "ar-2", "S1", "S1-b", "t01", "2026-12-08T09:31:00+08:00", "attendance", "点名",
            )
            proof = case.svc.finalize_session("S1")["proofs"][0]
            snapshot = json.loads(proof["snapshot"])
            self.assertEqual(snapshot["session_id"], "S1")
            self.assertEqual(snapshot["venue_id"], "lab-east")
            self.assertEqual(snapshot["segment_units"], ["测量演示"])
            self.assertEqual(snapshot["attendance_kinds"], ["attendance"])
        finally:
            case.tearDown()


class ViewTests(BaseCase):
    def test_teacher_agenda_shows_where_and_which_segment(self):
        self.confirmed_session()
        self.svc.confirm_window("t01", "nom-01", MORNING)
        self.svc.apply_seat("seat-t01", "t01", "S1", "nom-01")
        agenda = self.svc.teacher_agenda("t01", "2026-12-08")
        self.assertEqual(len(agenda["assignments"]), 1)
        assignment = agenda["assignments"][0]
        self.assertEqual(assignment["venue"], "lab-east")
        self.assertTrue(assignment["venue_available"])
        units = [u for segment in assignment["segments"] for u in segment["units"]]
        self.assertIn("安全导览", units)
        self.assertIn("测量演示", units)

    def test_same_teacher_reported_by_two_schools_uses_one_seat(self):
        self.confirmed_session()
        self.svc.confirm_window("t01", "nom-01", MORNING)
        self.svc.confirm_window("t01", "nom-02", MORNING)
        first = self.svc.apply_seat("seat-s01", "t01", "S1", "nom-01")
        second = self.svc.apply_seat("seat-s02", "t01", "S1", "nom-02")
        self.assertEqual(first["status"], "confirmed")
        self.assertEqual(second["status"], "confirmed")
        self.assertEqual(first["seat"]["id"], second["seat"]["id"])
        self.assertEqual(self.svc.capacity_used("S1"), 1)
        # 两所学校的申报都能从这个共享席位看到自己的安排。
        # nom-01 申报两单元，nom-02 的“数据记录”已免修，只剩“测量演示”。
        self.assertEqual(self.svc.need_status("nom-01")["planned_units"], ["安全导览", "测量演示"])
        self.assertEqual(self.svc.need_status("nom-02")["planned_units"], ["测量演示"])
        self.assertEqual(self.svc.need_status("nom-01")["missing_units"], [])
        self.assertEqual(self.svc.need_status("nom-02")["missing_units"], [])

    def test_school_view_only_shows_own_teachers(self):
        self.confirmed_session()
        self.svc.confirm_window("t01", "nom-01", MORNING)
        self.svc.apply_seat("seat-t01", "t01", "S1", "nom-01")
        self.svc.register_need("n-t03", "s01", "t03", "physics-b", ["安全导览"], [MORNING])
        self.svc.confirm_window("t03", "n-t03", MORNING)
        self.svc.apply_seat("seat-t03", "t03", "S1", "n-t03")
        s02 = self.svc.school_view("s02", session_id="S1")
        teacher_ids = {s["teacher_id"] for s in s02["session"]["seats"]}
        self.assertNotIn("t03", teacher_ids)
        self.assertIn("t01", teacher_ids)
        s01 = self.svc.school_view("s01", session_id="S1")
        self.assertIn("t03", {s["teacher_id"] for s in s01["session"]["seats"]})

    def test_center_dashboard_reports_contention_between_unconfirmed_sessions(self):
        # 两个草稿场次同一实际时段、同一讲师与场地：只能择一确认。
        for sid in ("A", "B"):
            self.svc.create_session(
                sid, "physics-b", MORNING, "lab-east", ["安全导览"],
                lead_tutor_id="inst-a",
                segments=segments((f"{sid}-a", "inst-a", ["安全导览"],
                                   MORNING_START, "2026-12-08T10:30:00+08:00")),
            )
        report = self.svc.center_dashboard()["contention"]
        ids = {row["id"] for row in report}
        self.assertIn("session:A", ids)
        self.assertIn("session:B", ids)
        # 确认 A 后，B 无法再确认（资源已被占用），提示工作人员择一。
        self.svc.confirm_session("A")
        self.assertError("session_requirements_unmet", self.svc.confirm_session, "B")

    def test_waitlist_rivals_are_surfaced_when_same_teacher_queues_across_classes(self):
        # 两个班次时段重叠、场地与讲师都不同，但同一教师 t02 在两个班候补。
        # 到场席位只能占一个，后台应指出两项互斥。
        for sid, venue, tutor, start in (
            ("A", "lab-west", "inst-c", "2026-12-08T10:00:00+08:00"),
            ("B", "lab-east", "inst-a", "2026-12-08T10:00:00+08:00"),
        ):
            self.svc.create_session(
                sid, "physics-b", MORNING, venue, ["数据记录"],
                lead_tutor_id=tutor, capacity=1,
                segments=segments((f"{sid}-a", tutor, ["数据记录"], start, MORNING_END)),
            )
            self.svc.confirm_session(sid)
        self.svc.register_need("n-t03", "s01", "t03", "physics-b", ["数据记录"], [MORNING])
        self.svc.register_need("n-t04", "s03", "t04", "physics-b", ["数据记录"], [MORNING])
        self.svc.confirm_window("t03", "n-t03", MORNING)
        self.svc.confirm_window("t04", "n-t04", MORNING)
        self.svc.apply_seat("seat-t03", "t03", "A", "n-t03")
        self.svc.apply_seat("seat-t04", "t04", "B", "n-t04")
        self.svc.register_need("n-t02-a", "s02", "t02", "physics-b", ["数据记录"], [MORNING])
        self.svc.register_need("n-t02-b", "s02", "t02", "physics-b", ["数据记录"], [MORNING])
        self.svc.confirm_window("t02", "n-t02-a", MORNING)
        self.svc.confirm_window("t02", "n-t02-b", MORNING)
        first = self.svc.apply_seat("seat-t02-a", "t02", "A", "n-t02-a")
        second = self.svc.apply_seat("seat-t02-b", "t02", "B", "n-t02-b")
        self.assertEqual(first["status"], "waitlisted")
        self.assertEqual(second["status"], "waitlisted")
        report = self.svc.contention_report()
        row = next(r for r in report if r["teacher_id"] == "t02")
        self.assertTrue(any(r["teacher_id"] == "t02" for r in row["rivals"]))


if __name__ == "__main__":
    unittest.main()
