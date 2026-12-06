"""匿名忙闲采样情节的同一入口脚本。

按题面顺序在 *同一个采样服务入口*（:class:`~caldesk.sampling.SamplingService`
/ :func:`~caldesk.sampling.run_spot_check`）上观察三段情节：

1. 回归 ``known_issues/rebook.py``、``known_issues/room.py``：二次改时与
   改房后，最新有效改约已体现在忙闲对照上；
2. 阶段一 **只变预约生效时间**（排期/场馆/许可不动），同一计划重采，
   忙闲对照跟随最新时间；阶段二 **保持排期，只改统计员可用场馆**，
   观察采不采、实际记了几个样本；
3. 当天最后一轮只剩一个有效样本位置：在途请求发出后才收到改约与迟到
   许可更新——窗锁拒绝预约改入保密窗、写前确认拒写 B 窗、已合法采得
   的样本续用、切换到同楼合规空房接待室A 完成最后一轮。

运行：``python3 -m caldesk.cli sample [输出目录]`` 或
``python3 sampling.py [输出目录]``。落盘的 ``sampling_report.json``
只有聚合计数与覆盖范围。
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .booking import BookingError, Reservation
from .model import Series
from .sampling import (
    ATTEMPT_WITHHELD,
    PURPOSE_FACILITY_TURNOVER,
    BlackoutWindow,
    MaintenanceRecord,
    PermitLedger,
    ResearchAuthorization,
    SamplingBlocked,
    SamplingService,
    SamplingWindow,
    SampleSlot,
    make_schedule_ref,
)
from .scenario import build_world
from .time_utils import local

DAY_Y, DAY_M, DAY_D = 2026, 11, 19


def at(hour: int, minute: int = 0):
    return local(DAY_Y, DAY_M, DAY_D, hour, minute)


def window(wid: str, room: str | None, h1: int, m1: int, h2: int, m2: int,
           kind: str = "sample", reason: str = "") -> SamplingWindow:
    return SamplingWindow(wid, at(h1, m1), at(h2, m2), kind=kind,
                          room=room, reason=reason)


def make_permit(permit_id: str, version: int, issued_at, windows, refs,
                engine, rooms, schedule_id: str, revision: int,
                note: str = ""):
    ref = make_schedule_ref(schedule_id, revision, engine, rooms,
                            at(0, 0).date(), issued_at, note)
    from .sampling import SamplingPermit
    return SamplingPermit(
        permit_id=permit_id, venue="两馆合用接待室楼", day=at(0, 0).date(),
        purpose=PURPOSE_FACILITY_TURNOVER, issued_by="场地维护台",
        issued_at=issued_at, valid_from=at(8, 0), valid_until=at(18, 0),
        schedule=ref, windows=windows, maintenance_refs=list(refs),
        rooms=list(rooms), version=version)


def counts(report) -> dict[str, int]:
    d = report.to_dict()["totals"]
    return {k: d[k] for k in ("planned", "recorded", "busy", "free",
                              "withheld", "real_sampling")}


def verify_known_issues() -> dict:
    """实际运行题面指定的两个复现脚本，确认 D2/D3 修复生效。"""
    root = Path(__file__).resolve().parents[1]
    out: dict[str, dict] = {}
    for name in ("rebook.py", "room.py"):
        proc = subprocess.run(
            [sys.executable, str(root / "known_issues" / name)],
            capture_output=True, text=True)
        tail = [ln for ln in (proc.stdout + proc.stderr).splitlines()
                if ln.strip()][-2:]
        out[name] = {"returncode": proc.returncode, "tail": tail}
    return out


# ---------------------------------------------------------------------------
# 阶段一：仅变预约生效时间
# ---------------------------------------------------------------------------

def run_stage_time_only(log: list[str]) -> dict:
    world = build_world()
    room_b = world.rooms["接待室B"]
    # 当日 10:00–11:00 接待室B 的合成单次排程（私人标题/客人只留馆内）
    world.north.add_series(Series(
        uid="stage-time-b", room=room_b, owner="desk-north",
        summary="时间对照会谈（合成）", guest="合成当事人-时间",
        start=at(10, 0), end=at(11, 0),
        rrule={"FREQ": "WEEKLY", "COUNT": "1"}))

    ledger = PermitLedger()
    windows = [window("W-T-A10", "接待室A", 10, 0, 11, 0),
               window("W-T-B10", "接待室B", 10, 0, 11, 0)]
    permit = make_permit("PERM-STAGE-T", 1, at(8, 30), windows,
                         ["MT-1119-T01"], world.engine,
                         ["接待室A", "接待室B"], "SCH-STAGE-T", 1,
                         "阶段一：当日上午周转抽查许可")
    ledger.issue(permit)
    service = SamplingService(world.engine, ledger)

    plan = [SampleSlot("S-T-A", "接待室A", at(10, 15), "W-T-A10"),
            SampleSlot("S-T-B", "接待室B", at(10, 15), "W-T-B10")]

    auth0 = ResearchAuthorization(
        "stat-ext-07", PURPOSE_FACILITY_TURNOVER, "SHIFT-T0",
        ["接待室A", "接待室B"], 8, at(8, 0), at(18, 0),
        display_name="外聘统计员07")
    shift0 = service.admit(auth0, at(10, 15))
    r0 = service.run_round(shift0, "R-T0", 1, plan, at=at(10, 15))
    report0 = service.build_report(shift0, generated_at=at(10, 16))
    before = counts(report0)

    # —— 唯一变更：预约生效时间 10:00 → 11:00（房间、场馆、许可均不变）——
    receipt = world.engine.reschedule_instance(
        "stage-time-b", at(10, 0), at(11, 0), None, moment=at(9, 0))
    busy_b_after = world.engine.schedule_busy("接待室B")

    auth1 = ResearchAuthorization(
        "stat-ext-07", PURPOSE_FACILITY_TURNOVER, "SHIFT-T1",
        ["接待室A", "接待室B"], 8, at(8, 0), at(18, 0),
        display_name="外聘统计员07")
    shift1 = service.admit(auth1, at(10, 15))
    r1 = service.run_round(shift1, "R-T1", 1, plan, at=at(10, 15))
    report1 = service.build_report(shift1, generated_at=at(10, 20))
    after = counts(report1)

    log += [
        "【阶段一】先仅变预约生效的时间（同一采样入口、同一计划）",
        f"  改约回执 {receipt.receipt_id}：{receipt.action}，"
        f"新生效 {receipt.new_start:%H:%M}（{receipt.note}）",
        f"  改前实记 {before['recorded']} 个（忙 {before['busy']}／闲 {before['free']}）"
        f"：B@10:15 命中 10:00–11:00 排程=忙，A@10:15=闲",
        f"  改后 B 房真实排程区间: "
        f"{[f'{s:%m-%d %H:%M}–{e:%H:%M}' for s, e in busy_b_after]}",
        f"  改后实记 {after['recorded']} 个（忙 {after['busy']}／闲 {after['free']}）"
        f"：同一计划下 B@10:15 已随最新生效时间变为闲——忙闲对照跟随改约",
    ]
    return {"before": before, "after": after,
            "receipt": receipt.receipt_id,
            "busy_b_after": [(s.isoformat(), e.isoformat())
                             for s, e in busy_b_after],
            "checks": {
                "改前B忙A闲": before["recorded"] == 2 and before["busy"] == 1
                and before["free"] == 1,
                "改后全闲": after["recorded"] == 2 and after["busy"] == 0
                and after["free"] == 2,
                "B排程移到11点": (at(11, 0), at(12, 0)) in busy_b_after
                and (at(10, 0), at(11, 0)) not in busy_b_after,
            }}


# ---------------------------------------------------------------------------
# 阶段二：排期不动，只改统计员可用场馆
# ---------------------------------------------------------------------------

def run_stage_venue_only(log: list[str]) -> dict:
    world = build_world()
    # B 房 14:00–15:00 有排程（本阶段全程不再动排期）
    world.north.add_series(Series(
        uid="stage-venue-b", room=world.rooms["接待室B"], owner="desk-north",
        summary="场馆对照会谈（合成）", guest="合成当事人-场馆",
        start=at(14, 0), end=at(15, 0),
        rrule={"FREQ": "WEEKLY", "COUNT": "1"}))

    ledger = PermitLedger()
    windows = [window("W-V-A10", "接待室A", 10, 0, 11, 0),
               window("W-V-B14", "接待室B", 14, 0, 15, 0)]
    permit = make_permit("PERM-STAGE-V", 1, at(8, 30), windows,
                         ["MT-1119-V01"], world.engine,
                         ["接待室A", "接待室B"], "SCH-STAGE-V", 1,
                         "阶段二：合规场馆对照许可")
    ledger.issue(permit)
    service = SamplingService(world.engine, ledger)

    plan = [SampleSlot("S-V-A", "接待室A", at(10, 15), "W-V-A10"),
            SampleSlot("S-V-B", "接待室B", at(14, 30), "W-V-B14")]

    auth_all = ResearchAuthorization(
        "stat-ext-07", PURPOSE_FACILITY_TURNOVER, "SHIFT-V0",
        ["接待室A", "接待室B"], 8, at(8, 0), at(18, 0))
    shift0 = service.admit(auth_all, at(10, 0))
    service.run_round(shift0, "R-V0", 1, plan, at=at(10, 0))
    report0 = service.build_report(shift0, generated_at=at(14, 35))
    before = counts(report0)

    # —— 唯一变更：统计员可用场馆收窄为接待室A（排期与许可原样）——
    auth_a = ResearchAuthorization(
        "stat-ext-07", PURPOSE_FACILITY_TURNOVER, "SHIFT-V1",
        ["接待室A"], 8, at(8, 0), at(18, 0))
    auth_a.update_compliant_rooms(
        ["接待室A"], at(13, 0),
        "当班合规场馆调整：接待室B 暂不在该统计员可用场馆清单")
    shift1 = service.admit(auth_a, at(10, 0))
    r1 = service.run_round(shift1, "R-V1", 1, plan, at=at(10, 0))
    report1 = service.build_report(shift1, generated_at=at(14, 35))
    after = counts(report1)
    withheld_reasons = [w.reason for w in r1.withheld]

    # 额外边界：合规场馆全部撤销 → 一轮 0 真实样本，记录不得冒充有效抽查
    auth_none = ResearchAuthorization(
        "stat-ext-07", PURPOSE_FACILITY_TURNOVER, "SHIFT-V2",
        [], 8, at(8, 0), at(18, 0))
    shift2 = service.admit(auth_none, at(10, 0))
    r2 = service.run_round(shift2, "R-V2", 1, plan, at=at(10, 0))
    report2 = service.build_report(shift2, generated_at=at(14, 40))
    none_counts = counts(report2)

    log += [
        "【阶段二】保持排期不变，只改统计员可用场馆（同一入口）",
        f"  场馆未调整：实记 {before['recorded']} 个"
        f"（忙 {before['busy']}：B@14:30 有排程；闲 {before['free']}：A@10:15）",
        f"  可用场馆收窄为[接待室A]后：采了，实记 {after['recorded']} 个"
        f"（闲 {after['free']}）；B@14:30 被拦下 {after['withheld']} 个，"
        f"原因 {withheld_reasons}——B 房没有留下任何样本轨迹",
        f"  合规场馆全部撤销：实记 {none_counts['recorded']} 个，"
        f"real_sampling={none_counts['real_sampling']}（不构成有效抽查）",
    ]
    return {"before": before, "after": after,
            "withheld_reasons": withheld_reasons,
            "no_venue": none_counts,
            "checks": {
                "场馆调整前记2个": before["recorded"] == 2 and before["busy"] == 1,
                "收窄后只记A房1个": after["recorded"] == 1 and after["free"] == 1
                and after["withheld"] == 1
                and withheld_reasons == ["room-not-compliant"],
                "B房无样本": all(s.room != "接待室B" for s in shift1.samples),
                "无场馆时零真实采样": none_counts["recorded"] == 0
                and none_counts["real_sampling"] is False,
            }}


# ---------------------------------------------------------------------------
# 阶段三：最后一轮 + 在途改约 + 迟到许可更新 + 换房
# ---------------------------------------------------------------------------

def run_stage_final_round(log: list[str]) -> tuple[dict, SamplingReport]:
    world = build_world()
    engine = world.engine
    room_a = world.rooms["接待室A"]
    room_b = world.rooms["接待室B"]

    # 当日既有排程：A 房 09:00–09:30 一段已确认占用；
    # B 房 14:00–15:00 一单（即被“推迟半天”的改约主体 X）。
    engine.reservations.append(Reservation(
        reservation_id="BK-SYN-MORNING-A", room=room_a,
        start=at(9, 0), end=at(9, 30), guest="合成晨间会谈"))
    world.north.add_series(Series(
        uid="final-postponed-room", room=room_b, owner="desk-north",
        summary="下午周转会谈（合成）", guest="合成当事人-终轮",
        start=at(14, 0), end=at(15, 0),
        rrule={"FREQ": "WEEKLY", "COUNT": "1"}))

    ledger = PermitLedger()
    ledger.add_maintenance_record(MaintenanceRecord(
        ticket_id="MT-20261119-01", venue="两馆合用接待室楼",
        kind="maintenance", room="接待室A",
        start=at(8, 0), end=at(8, 30), recorded_at=at(8, 10),
        detail="开楼前设备巡检"))

    windows_v1 = [
        window("W-R1-A", "接待室A", 9, 0, 10, 0),
        window("W-R1-B", "接待室B", 9, 0, 10, 0),
        window("W-R2-B", "接待室B", 14, 0, 15, 0),
        window("W-R3-B", "接待室B", 16, 0, 17, 0),   # 最后一个位置原计划窗
        window("W-R3-A", "接待室A", 16, 0, 17, 0),   # 同楼替代合规空房窗
        window("BL-MAINT-A", "接待室A", 8, 0, 8, 30, kind="blackout",
               reason="开楼前维护，禁止采样"),
    ]
    permit_v1 = make_permit(
        "PERM-FINAL", 1, at(8, 30), windows_v1,
        ["MT-20261119-01"], engine, ["接待室A", "接待室B"],
        "SCH-FINAL-1119", 1, "当日周转抽查许可 v1（含最后一轮 B 窗）")
    ledger.issue(permit_v1)

    auth = ResearchAuthorization(
        "stat-ext-07", PURPOSE_FACILITY_TURNOVER, "SHIFT-FINAL-07",
        ["接待室A", "接待室B"], budget=4,
        valid_from=at(8, 0), valid_until=at(18, 0),
        display_name="外聘统计员07（当班）")
    service = SamplingService(engine, ledger)
    shift = service.admit(auth, at(8, 35))

    # 前两轮合法采得 3 个样本，预算剩 1 —— 即“当天最后一轮只剩一个有效样本位置”
    r1 = service.run_round(shift, "R1", 1, [
        SampleSlot("S1-A", "接待室A", at(9, 15), "W-R1-A"),
        SampleSlot("S2-B", "接待室B", at(9, 15), "W-R1-B"),
    ], at=at(9, 15))
    r2 = service.run_round(shift, "R2", 2, [
        SampleSlot("S3-B", "接待室B", at(14, 30), "W-R2-B"),
    ], at=at(14, 30))
    used_before_final = shift.budget_used

    # 最后一轮：唯一位置 S4=B@16:15。先订出足以维持一轮的许可窗口——
    # 把已签出的 B 16:00–17:00 登记为窗锁，限制预约改入。
    r3 = service.start_round(shift, "R3", 3, [
        SampleSlot("S4-B", "接待室B", at(16, 15), "W-R3-B")], at(16, 5))
    lock = engine.add_blocked_window(
        "接待室B", at(16, 0), at(17, 0),
        reason="最后一轮抽样窗已签出，限制预约改入", source="R3-PERM-FINAL")

    # 统计员设备发出采样请求（尚未写入）
    attempt = service.send_attempt(
        shift, r3, SampleSlot("S4-B", "接待室B", at(16, 15), "W-R3-B"),
        sent_at=at(16, 8))

    # 发出后才收到的改约：X（B 14:00–15:00）想推迟改入被签出的 B 16–17
    try:
        engine.reschedule_instance(
            "final-postponed-room", at(14, 0), at(16, 0), "接待室B",
            moment=at(16, 9))
        move_to_b = "accepted"
    except BookingError as exc:
        move_to_b = f"rejected: {exc}"

    # 同楼另有可改去的合格空房接待室A → 改约成功，占用落到 A 16–17
    receipt_alt = engine.reschedule_instance(
        "final-postponed-room", at(14, 0), at(16, 0), "接待室A",
        moment=at(16, 10))
    move_to_a = receipt_alt.new_start.isoformat()

    # 迟到的许可更新 v2：场地维护记录 CF-... 表明 B 16–17 是保密面谈，
    # 该窗由许可采样窗改为禁止采样窗（连顺序热度都不得记录）
    ledger.add_maintenance_record(MaintenanceRecord(
        ticket_id="CF-20261119-02", venue="两馆合用接待室楼",
        kind="confidential", room="接待室B",
        start=at(16, 0), end=at(17, 0), recorded_at=at(16, 11),
        detail="保密面谈：约定时段，禁止任何采样（含顺序热度）"))
    windows_v2 = [w for w in windows_v1 if w.window_id != "W-R3-B"]
    windows_v2.append(BlackoutWindow(
        "BL-CF-B16", at(16, 0), at(17, 0), kind="blackout",
        room="接待室B", reason="保密面谈，禁止采样"))
    permit_v2 = make_permit(
        "PERM-FINAL", 2, at(16, 12), windows_v2,
        ["MT-20261119-01", "CF-20261119-02"], engine,
        ["接待室A", "接待室B"], "SCH-FINAL-1119", 2,
        "迟到更新：B 16–17 保密面谈列禁采窗；改约已转接待室A")
    permit_v2.supersedes = "PERM-FINAL"
    ledger.register_revision(permit_v2)

    # 服务读到更新：先停采复核，再恢复
    service.pause_round(shift, "R3", at(16, 12),
                        "收到迟到许可更新，暂停并复核在途请求")
    service.apply_permit_update(shift, permit_v2, at(16, 12),
                                "B 16–17 改为保密禁采窗")

    # 提交发出已久的 B 请求：写入前按最新许可确认 → 拒写，无样本落盘
    commit_reason = None
    try:
        service.commit_attempt(attempt, received_at=at(16, 13))
    except SamplingBlocked as exc:
        commit_reason = exc.reason

    # 恢复采样：最后一个预算位置改到同楼合规房间 A 的 16:15
    service.resume_round(shift, "R3", at(16, 14),
                         "v2 生效；B 窗禁采，切换接待室A")
    alt_slot = SampleSlot("S5-A-ALT", "接待室A", at(16, 15), "W-R3-A")
    alt_sample = service.write_sample(shift, r3, alt_slot,
                                     now=at(16, 15), collected_at=at(16, 15))
    service.finish_round(shift, "R3", at(16, 16))

    # 轮次结束，释放窗锁（锁只在一轮期间限制改入）
    released = engine.release_blocked_windows("R3-PERM-FINAL")

    report = service.build_report(shift, generated_at=at(16, 20))
    trace = ledger.trace("PERM-FINAL", engine=engine)
    b_samples = [s for s in shift.samples if s.room == "接待室B"
                 and s.at >= at(16, 0) and s.at < at(17, 0)]
    b_coverage = [sp for sp in report.coverage
                  if sp.room == "接待室B" and sp.start >= at(16, 0)]

    log += [
        "【阶段三】当天最后一轮：唯一有效样本位置 + 发出后才到的改约",
        f"  前两轮已合法采得 {used_before_final} 个样本"
        f"（R1: A@09:15=忙[晨间占用]、B@09:15=闲；R2: B@14:30=忙[X 14–15]），"
        f"预算剩余 {auth.budget - used_before_final}",
        f"  已签出窗锁: {lock.room} {lock.start:%H:%M}–{lock.end:%H:%M}"
        f"（source={lock.source}）",
        f"  在途请求 {attempt.attempt_id}（S4 B@16:15）已于 {attempt.sent_at:%H:%M} 发出",
        f"  改约想改入被锁 B 16–17：{move_to_b}",
        f"  改约转去同楼合格空房接待室A：回执确认新时间 "
        f"{move_to_a[11:16] if 'T' in move_to_a else move_to_a}，"
        f"D3 修复后公开忙闲对照显示 A 16–17 占用",
        f"  迟到许可 v2 生效：B 16–17 列入保密 blackout"
        f"（{ledger.maintenance['CF-20261119-02'].ticket_id}）",
        f"  在途 B 请求提交时写前确认结果: {commit_reason or '已写入（异常！）'}"
        f"；attempt 状态={attempt.state}",
        f"  B 保密窗内实际落盘样本数={len(b_samples)}；"
        f"聚合覆盖中 B 16–17 区段数={len(b_coverage)}",
        f"  已合法采得的前 {used_before_final} 个样本按原许可继续续用、计入当班聚合",
        f"  最后位置切换 {alt_sample.room}@{alt_sample.at:%H:%M}："
        f"观测={'忙' if alt_sample.busy else '闲'}（改约 X 已落入 A 16–17），"
        f"许可 v{alt_sample.permit_version}，预算用满 {shift.budget_used}/{auth.budget}",
        f"  窗锁释放 {released} 条；许可追溯: "
        + "；".join(f"v{t['version']} {t['status']} 排程仍适用="
                    f"{t.get('schedule_still_applies')}" for t in trace),
        "",
        report.render_text(),
        "",
        "  结论：房间改约再度推迟后，受托统计岗仍能完成的是【当天最后一轮 R3】——",
        "  它在 B 窗被迟到许可划为保密窗、改入被签出窗锁拒绝后，切换到同楼",
        "  合规空房接待室A 完成，实记 1 个有效样本（忙）；当班合计 4 个匿名",
        "  样本（3 忙 1 闲），对外记录仅含聚合计数与覆盖范围。",
    ]

    checks = {
        "前两轮3样本": used_before_final == 3,
        "窗锁拒绝B改入": move_to_b.startswith("rejected"),
        "改约转A成功": receipt_alt.action == "RESCHEDULE",
        "v1排程已不适用": trace[0].get("schedule_still_applies") is False,
        "v2排程适用": trace[1].get("schedule_still_applies") is True,
        "在途B被保密窗拒写": commit_reason == "blackout-window"
        and attempt.state == ATTEMPT_WITHHELD,
        "保密窗无B样本": len(b_samples) == 0 and len(b_coverage) == 0,
        "换A记1个忙样本": alt_sample.room == "接待室A" and alt_sample.busy is True
        and alt_sample.permit_version == 2,
        "当班合计4样本3忙1闲": report.total_recorded == 4
        and report.total_busy == 3 and report.total_free == 1,
        "预算用尽": report.budget_used == 4 and report.budget_total == 4,
        "报告只有聚合": _report_is_aggregate(report.to_dict()),
    }
    return {"checks": checks, "report_dict": report.to_dict(),
            "trace": trace, "move_to_b": move_to_b}, report


def _report_is_aggregate(data: dict) -> bool:
    """结构自检：对外记录不得包含逐条样本/身份/主题字段。"""
    text = str(data)
    forbidden = ("S4-B", "S5-A-ALT", "当事人", "主题", "guest",
                 "sample_id" )  # slot ids 不应出现在聚合记录
    return not any(tok in text for tok in forbidden)


@dataclass
class CampaignResult:
    text: str
    ok: bool
    known_issues: dict
    stages: dict = field(default_factory=dict)
    report: SamplingReport | None = None
    output_files: list[str] = field(default_factory=list)


def run_campaign(out_dir: str | Path | None = None) -> CampaignResult:
    log: list[str] = []
    log.append("=" * 72)
    log.append("caldesk 匿名忙闲采样情节（两馆当日设施周转抽查）")
    log.append("=" * 72)

    known = verify_known_issues()
    log.append("【回归】题面指定复现脚本（起始工作树即初始提交，已先修 D2/D3）")
    for name, info in known.items():
        log.append(f"  {name}: exit={info['returncode']} "
                   f"{'PASS' if info['returncode'] == 0 else 'FAIL'}")
        if info["returncode"] != 0:
            log.extend("    " + ln for ln in info["tail"])

    stage_t = run_stage_time_only(log)
    stage_v = run_stage_venue_only(log)
    stage_f, final_report = run_stage_final_round(log)

    all_checks: dict[str, bool] = {}
    for label, stage in (("阶段一", stage_t), ("阶段二", stage_v),
                         ("阶段三", stage_f)):
        for name, ok in stage["checks"].items():
            all_checks[f"{label}/{name}"] = bool(ok)
    ki_ok = all(info["returncode"] == 0 for info in known.values())
    ok = ki_ok and all(all_checks.values())

    log.append("")
    log.append("【自检清单】")
    for name, passed in all_checks.items():
        log.append(f"  {'✔' if passed else '✘'} {name}")
    log.append(f"  {'✔' if ki_ok else '✘'} known_issues/rebook.py + room.py")
    log.append("")
    log.append(f"总体结果: {'全部通过' if ok else '存在未满足项'}")

    text = "\n".join(log)
    files: list[str] = []
    if out_dir is not None:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        report_path = out / "sampling_report.json"
        report_path.write_text(final_report.to_json() + "\n", encoding="utf-8")
        campaign_path = out / "sampling_campaign.txt"
        campaign_path.write_text(text + "\n", encoding="utf-8")
        files = [str(report_path), str(campaign_path)]

    return CampaignResult(text=text, ok=ok, known_issues=known,
                          stages={"time": stage_t, "venue": stage_v,
                                  "final": stage_f},
                          report=final_report, output_files=files)


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    out_dir = argv[0] if argv else "sampling_output"
    result = run_campaign(out_dir)
    print(result.text)
    if result.output_files:
        print(f"\n聚合记录已写出: {', '.join(result.output_files)}")
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
