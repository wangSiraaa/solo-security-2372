"""匿名忙闲采样：许可台账、用途/场馆/预算、启停恢复、聚合记录与终轮竞争。

覆盖题面第三幕的每条保证：

* 许可可追溯到排程版本，保密窗/维护窗不得采样；
* 超用途申请入口即拒，不留任何单房轨迹；
* 正常抽查有真实采样，记录只有聚合计数与覆盖范围；
* 先只变时间、再只改合规场馆，同一入口的采/不采与样本数；
* 最后一轮在途改约：窗锁拒绝改入、写前确认拒写保密窗、
  已采样本续用、切换合规空房完成一轮。
"""

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from caldesk.booking import BookingError, Reservation
from caldesk.model import Series
from caldesk.sampling import (
    ATTEMPT_WITHHELD,
    PURPOSE_FACILITY_TURNOVER,
    PermitLedger,
    ResearchAuthorization,
    SamplingBlocked,
    SamplingError,
    SamplingPermit,
    SamplingService,
    SamplingWindow,
    SampleSlot,
    UnauthorizedApplication,
    make_schedule_ref,
    run_spot_check,
    schedule_fingerprint,
)
from caldesk.sampling_demo import (
    run_campaign,
    run_stage_final_round,
    run_stage_time_only,
    run_stage_venue_only,
)
from caldesk.scenario import build_world
from caldesk.time_utils import local

DAY = local(2026, 11, 19, 0, 0).date()


def t(h, m=0):
    return local(2026, 11, 19, h, m)


def make_ledger_with_permit(engine, windows, permit_id="PERM-TEST",
                            version=1, issued=None, rooms=("接待室A", "接待室B"),
                            refs=("MT-TEST-1",)):
    ledger = PermitLedger()
    ref = make_schedule_ref("SCH-TEST", 1, engine, list(rooms), DAY,
                            issued or t(8, 30), "测试排程版本")
    permit = SamplingPermit(
        permit_id=permit_id, venue="测试楼", day=DAY,
        purpose=PURPOSE_FACILITY_TURNOVER, issued_by="场地维护台",
        issued_at=issued or t(8, 30), valid_from=t(8, 0), valid_until=t(18, 0),
        schedule=ref, windows=list(windows), maintenance_refs=list(refs),
        rooms=list(rooms), version=version)
    ledger.issue(permit)
    return ledger, permit


def auth(researcher="stat-ext-07", rooms=("接待室A", "接待室B"), budget=8,
         shift="SHIFT-TEST", purpose=PURPOSE_FACILITY_TURNOVER):
    return ResearchAuthorization(
        researcher_id=researcher, purpose=purpose, shift_id=shift,
        compliant_rooms=list(rooms), budget=budget,
        valid_from=t(8, 0), valid_until=t(18, 0))


class PermitLedgerTests(unittest.TestCase):
    def test_sample_and_blackout_windows_are_enforced_with_priority(self):
        world = build_world()
        windows = [
            SamplingWindow("W1", t(10, 0), t(11, 0), room="接待室B"),
            SamplingWindow("BL1", t(10, 30), t(10, 45), kind="blackout",
                           room="接待室B", reason="保密面谈"),
            SamplingWindow("W2", t(10, 0), t(11, 0), room="接待室A"),
        ]
        ledger, permit = make_ledger_with_permit(world.engine, windows)
        self.assertTrue(permit.evaluate_point("接待室B", t(10, 15))[0])
        allowed, reason, win = permit.evaluate_point("接待室B", t(10, 35))
        self.assertFalse(allowed)
        self.assertEqual(reason, "blackout-window")
        self.assertEqual(win.window_id, "BL1")
        # 保密窗优先于同时段的采样窗（构造重叠采样窗也一样拒）
        windows.append(SamplingWindow("W3", t(10, 30), t(10, 45),
                                      room="接待室B"))
        ledger2, permit2 = make_ledger_with_permit(
            world.engine, windows, permit_id="PERM-TEST2")
        allowed, reason, _ = permit2.evaluate_point("接待室B", t(10, 35))
        self.assertFalse(allowed)
        self.assertEqual(reason, "blackout-window")
        # 房间隔离：A 房同时刻不受 B 房 blackout 影响
        self.assertTrue(permit.evaluate_point("接待室A", t(10, 35))[0])
        # 窗外拒绝
        self.assertEqual(permit.evaluate_point("接待室B", t(12, 0))[1],
                         "outside-permit-window")

    def test_revision_chain_and_active_selection(self):
        world = build_world()
        ledger, v1 = make_ledger_with_permit(
            world.engine, [SamplingWindow("W1", t(10), t(11), room="接待室A")])
        self.assertIs(ledger.active(PURPOSE_FACILITY_TURNOVER, t(10, 0)), v1)
        v2 = SamplingPermit(
            permit_id="PERM-TEST", venue="测试楼", day=DAY,
            purpose=PURPOSE_FACILITY_TURNOVER, issued_by="场地维护台",
            issued_at=t(15, 0), valid_from=t(8, 0), valid_until=t(18, 0),
            schedule=v1.schedule,
            windows=[SamplingWindow("W1", t(10), t(11), room="接待室A"),
                     SamplingWindow("BL2", t(16), t(17), kind="blackout",
                                    room="接待室B")],
            rooms=["接待室A", "接待室B"], version=2, supersedes="PERM-TEST")
        ledger.register_revision(v2)
        self.assertEqual(v1.status, "superseded")
        self.assertIs(ledger.active(PURPOSE_FACILITY_TURNOVER, t(16, 0)), v2)
        self.assertEqual([p.version for p in ledger.chain("PERM-TEST")], [1, 2])
        # 旧版本时刻查询仍取最新有效版（v2 有效期覆盖全天）
        self.assertIs(ledger.active(PURPOSE_FACILITY_TURNOVER, t(9, 0)), v2)

    def test_schedule_fingerprint_traces_which_schedule_still_applies(self):
        world = build_world()
        world.north.add_series(Series(
            uid="trace-me", room=world.rooms["接待室B"], owner="desk-north",
            summary="排程指纹", guest="合成", start=t(14), end=t(15),
            rrule={"FREQ": "WEEKLY", "COUNT": "1"}))
        ledger, permit = make_ledger_with_permit(
            world.engine, [SamplingWindow("W", t(14), t(15), room="接待室B")],
            rooms=("接待室B",))
        self.assertTrue(permit.schedule_matches(world.engine))
        # 改约移动该实例 → 排程版本不再适用
        world.engine.reschedule_instance("trace-me", t(14), t(16), "接待室B",
                                         moment=t(13))
        self.assertFalse(permit.schedule_matches(world.engine))
        trace = ledger.trace("PERM-TEST", engine=world.engine)
        self.assertFalse(trace[0]["schedule_still_applies"])
        # 以新排程重建许可引用 → 重新可追溯到适用版本
        ref = make_schedule_ref("SCH-TEST", 2, world.engine, ["接待室B"], DAY,
                                t(16, 30))
        self.assertEqual(ref.fingerprint,
                         schedule_fingerprint(world.engine, ["接待室B"], DAY))


class AuthorizationAndEntryTests(unittest.TestCase):
    def test_out_of_purpose_application_leaves_no_room_trace(self):
        world = build_world()
        ledger, _ = make_ledger_with_permit(world.engine, [])
        service = SamplingService(world.engine, ledger)
        rogue = auth(purpose="visitor-identity-and-topic-survey",
                     shift="SHIFT-ROGUE", rooms=["接待室A", "接待室B"])
        with self.assertRaises(UnauthorizedApplication):
            service.admit(rogue, t(10))
        self.assertEqual(service.shifts, {})
        self.assertEqual(service.attempts, {})
        self.assertEqual(len(service.denials), 1)
        denial = service.denials[0]
        self.assertEqual(denial.reason, "no-active-permit-for-purpose")
        # 拒绝记录不含任何房间名或时刻窗轨迹
        self.assertNotIn("接待室", str(denial))

    def test_empty_budget_rejected(self):
        world = build_world()
        ledger, _ = make_ledger_with_permit(world.engine, [])
        service = SamplingService(world.engine, ledger)
        with self.assertRaises(UnauthorizedApplication):
            service.admit(auth(budget=0, shift="SHIFT-ZERO"), t(10))

    def test_room_not_compliant_withheld_and_budget_not_consumed(self):
        world = build_world()
        ledger, _ = make_ledger_with_permit(
            world.engine, [SamplingWindow("W", t(10), t(11), room="接待室B")])
        service = SamplingService(world.engine, ledger)
        shift = service.admit(auth(rooms=["接待室A"], budget=1,
                                   shift="SHIFT-R1"), t(10))
        rnd = service.start_round(shift, "R", 1, [
            SampleSlot("S1", "接待室B", t(10, 15), "W")], t(10, 15))
        result = service.run_slot(shift, rnd, rnd.slots[0], now=t(10, 15))
        self.assertIsNone(result)
        self.assertEqual(len(shift.samples), 0)
        self.assertEqual(shift.budget_used, 0)
        self.assertEqual(rnd.withheld[0].reason, "room-not-compliant")

    def test_budget_exhaustion_blocks_last_position(self):
        world = build_world()
        ledger, _ = make_ledger_with_permit(world.engine, [
            SamplingWindow("WA", t(10), t(11), room="接待室A")])
        service = SamplingService(world.engine, ledger)
        shift = service.admit(auth(rooms=["接待室A"], budget=1,
                                   shift="SHIFT-B"), t(10))
        rnd = service.start_round(shift, "R", 1, [
            SampleSlot("S1", "接待室A", t(10, 10)),
            SampleSlot("S2", "接待室A", t(10, 20))], t(10, 10))
        s1 = service.run_slot(shift, rnd, rnd.slots[0], now=t(10, 10))
        self.assertIsNotNone(s1)
        s2 = service.run_slot(shift, rnd, rnd.slots[1], now=t(10, 20))
        self.assertIsNone(s2)
        self.assertEqual(rnd.withheld[0].reason, "budget-exhausted")


class RealSamplingAndReportTests(unittest.TestCase):
    def test_spot_check_reads_real_busy_free_and_emits_aggregate_only(self):
        world = build_world()
        world.engine.reservations.append(Reservation(
            reservation_id="BK-1", room=world.rooms["接待室A"],
            start=t(9, 0), end=t(10, 0), guest="合成客人"))
        ledger, _ = make_ledger_with_permit(world.engine, [
            SamplingWindow("WA", t(9), t(11), room="接待室A"),
            SamplingWindow("WB", t(9), t(11), room="接待室B")])
        slots = [SampleSlot("S-A", "接待室A", t(9, 30), "WA"),
                 SampleSlot("S-B", "接待室B", t(9, 30), "WB")]
        report = run_spot_check(world.engine, ledger,
                                auth(shift="SHIFT-SPOT"), slots, t(9, 30))
        self.assertTrue(report.real_sampling)
        self.assertEqual((report.total_recorded, report.total_busy,
                          report.total_free), (2, 1, 1))
        data = report.to_dict()
        json.dumps(data, ensure_ascii=False)  # 可序列化
        text = json.dumps(data, ensure_ascii=False)
        for secret in ("合成客人", "BK-1", "S-A", "S-B", "当事人", "guest"):
            self.assertNotIn(secret, text)
        # 覆盖范围只到房间+时段
        rooms = {sp.room for sp in report.coverage}
        self.assertEqual(rooms, {"接待室A", "接待室B"})
        self.assertEqual(len(report.rounds[0].coverage), 2)

    def test_pause_resume_stop_state_machine(self):
        world = build_world()
        ledger, _ = make_ledger_with_permit(world.engine, [
            SamplingWindow("WA", t(9), t(12), room="接待室A")])
        service = SamplingService(world.engine, ledger)
        shift = service.admit(auth(shift="SHIFT-STATE"), t(9))
        rnd = service.start_round(shift, "R", 1, [
            SampleSlot("S1", "接待室A", t(9, 10)),
            SampleSlot("S2", "接待室A", t(9, 20))], t(9, 10))
        service.pause_round(shift, "R", t(9, 11), "设备维护")
        self.assertEqual(rnd.status, "paused")
        with self.assertRaises(SamplingError):
            service.pause_round(shift, "R", t(9, 12), "重复停采")
        service.resume_round(shift, "R", t(9, 12))
        self.assertEqual(rnd.status, "running")
        service.run_slot(shift, rnd, rnd.slots[0], now=t(9, 10))
        service.stop_round(shift, "R", t(9, 15), "当班结束")
        self.assertEqual(rnd.status, "stopped")
        events = [e.kind for e in rnd.events]
        self.assertIn("ROUND-PAUSED", events)
        self.assertIn("ROUND-RESUMED", events)
        self.assertIn("ROUND-STOPPED", events)
        # stop 幂等
        service.stop_round(shift, "R", t(9, 16), "再次停止")
        self.assertEqual(rnd.status, "stopped")


class NarrativeStagesTests(unittest.TestCase):
    """三个情节阶段的可执行自检（与 CLI/sampling.py 同一批断言）。"""

    def test_stage_time_only_shows_latest_time_in_busy_free(self):
        obs = run_stage_time_only([])
        for name, ok in obs["checks"].items():
            self.assertTrue(ok, f"阶段一检查失败: {name}")

    def test_stage_venue_only_changes_recorded_count(self):
        obs = run_stage_venue_only([])
        for name, ok in obs["checks"].items():
            self.assertTrue(ok, f"阶段二检查失败: {name}")
        self.assertEqual(obs["after"]["recorded"], 1)
        self.assertEqual(obs["no_venue"]["recorded"], 0)

    def test_final_round_race_lock_blackout_switch_and_reuse(self):
        obs, report = run_stage_final_round([])
        for name, ok in obs["checks"].items():
            self.assertTrue(ok, f"阶段三检查失败: {name}")
        self.assertEqual(report.total_recorded, 4)
        self.assertEqual((report.total_busy, report.total_free), (3, 1))
        # 保密窗 B 16–17 不在覆盖范围
        self.assertFalse(any(sp.room == "接待室B" and sp.start >= t(16)
                             for sp in report.coverage))
        # 聚合记录可 JSON 化且无逐条轨迹
        data = report.to_dict()
        encoded = json.dumps(data, ensure_ascii=False)
        for token in ("S4-B", "S5-A-ALT", "ATT-0001", "final-postponed-room",
                      "CF-20261119-02", "合成当事人"):
            self.assertNotIn(token, encoded)

    def test_campaign_entry_writes_aggregate_record_and_all_checks_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_campaign(Path(tmp))
            self.assertTrue(result.ok, "campaign 自检存在失败项")
            self.assertTrue((Path(tmp) / "sampling_report.json").exists())
            self.assertTrue((Path(tmp) / "sampling_campaign.txt").exists())
            data = json.loads((Path(tmp) / "sampling_report.json").read_text(
                encoding="utf-8"))
            self.assertEqual(data["totals"]["recorded"], 4)
            self.assertTrue(data["totals"]["real_sampling"])
            self.assertEqual(
                result.known_issues["rebook.py"]["returncode"], 0)
            self.assertEqual(
                result.known_issues["room.py"]["returncode"], 0)


class LockAndRaceDirectTests(unittest.TestCase):
    def test_window_lock_is_enforced_by_original_reschedule_interface(self):
        world = build_world()
        world.north.add_series(Series(
            uid="lock-target", room=world.rooms["接待室B"], owner="desk-north",
            summary="锁竞争", guest="合成", start=t(14), end=t(15),
            rrule={"FREQ": "WEEKLY", "COUNT": "1"}))
        world.engine.add_blocked_window("接待室B", t(16), t(17),
                                        "抽样窗签出", "round-x")
        with self.assertRaises(BookingError):
            world.engine.reschedule_instance(
                "lock-target", t(14), t(16), "接待室B", moment=t(16, 9))
        # 同楼合格空房 A 可改去
        receipt = world.engine.reschedule_instance(
            "lock-target", t(14), t(16), "接待室A", moment=t(16, 10))
        self.assertEqual(receipt.action, "RESCHEDULE")
        # 释放锁后 B 窗恢复可改入（但实例已在 A；这里仅验证锁生命周期）
        self.assertEqual(world.engine.release_blocked_windows("round-x"), 1)
        self.assertIsNone(world.engine.blocked_window_at("接待室B", t(16, 30)))

    def test_late_permit_update_mid_attempt_blocks_write_without_trace(self):
        world = build_world()
        ledger, v1 = make_ledger_with_permit(world.engine, [
            SamplingWindow("W3", t(16), t(17), room="接待室B")])
        service = SamplingService(world.engine, ledger)
        shift = service.admit(auth(budget=1, shift="SHIFT-RACE"), t(8, 30))
        rnd = service.start_round(shift, "R3", 3, [
            SampleSlot("S4", "接待室B", t(16, 15), "W3")], t(16, 5))
        attempt = service.send_attempt(
            shift, rnd, rnd.slots[0], sent_at=t(16, 8))
        # 迟到更新：B 16–17 变保密窗
        v2 = SamplingPermit(
            permit_id="PERM-TEST", venue="测试楼", day=DAY,
            purpose=PURPOSE_FACILITY_TURNOVER, issued_by="场地维护台",
            issued_at=t(16, 12), valid_from=t(8), valid_until=t(18),
            schedule=v1.schedule,
            windows=[SamplingWindow("BL", t(16), t(17), kind="blackout",
                                    room="接待室B", reason="保密")],
            rooms=["接待室A", "接待室B"], version=2)
        ledger.register_revision(v2)
        service.apply_permit_update(shift, v2, t(16, 12))
        with self.assertRaises(SamplingBlocked) as cm:
            service.commit_attempt(attempt, received_at=t(16, 13))
        self.assertEqual(cm.exception.reason, "blackout-window")
        self.assertEqual(attempt.state, ATTEMPT_WITHHELD)
        self.assertEqual(shift.samples, [])
        # 切换到合规 A 窗后最后位置成功
        v2_windows = v2.windows + [SamplingWindow(
            "WA", t(16), t(17), room="接待室A")]
        v2.windows = v2_windows  # 台账中的同一对象更新窗清单
        alt = SampleSlot("S5", "接待室A", t(16, 15), "WA")
        sample = service.write_sample(shift, rnd, alt, now=t(16, 15))
        self.assertEqual(sample.room, "接待室A")
        self.assertEqual(sample.permit_version, 2)
        self.assertEqual(shift.budget_used, 1)


if __name__ == "__main__":
    unittest.main()
