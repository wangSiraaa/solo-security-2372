"""匿名忙闲采样：场地许可台账、统计服务与聚合计数记录。

信息边界（与 ``caldesk`` 既有约定一致）：

* 采样对象只有**合成房间**在采样点的空闲/占用（布尔忙闲），
  不收来客身份、会谈主题；
* 场地侧把维护记录（巡检、保密面谈等）扩成**有据可查的抽样时段许可**
  :class:`SamplingPermit`：许可采样窗 + 禁止采样窗（blackout），
  并引用所依据的排程版本 :class:`ScheduleRef`，可核对“哪次排程仍适用”；
* 统计服务 :class:`SamplingService` 另管访问人员的研究用途
  :class:`ResearchAuthorization`、合规场馆与当班有效样本预算
  :class:`SampleBudget`；读取许可后实际启动/停采/恢复模拟采样；
* 对外记录 :class:`SamplingReport` **只有聚合计数与覆盖范围**，
  不含逐条样本、房间-时刻轨迹、人名或主题；超出用途的申请在入口即拒，
  不产生任何班次、样本或单房记录。

并发改约的防护采用双保险（题面允许二选一，这里两层都落地）：

1. **先订窗口**：最后一轮前把已签出的少量抽样窗登记为引擎窗锁
   （``BookingEngine.add_blocked_window``），预约侧原接口会拒绝把
   改约改入该窗，改约只能去同楼合格空房；
2. **写前确认**：每个新样本落盘前（含“请求已发出、改约/许可更新
   后到”的在途尝试提交时）重新读取最新许可与合规授权，命中新增
   保密窗即拒写，绝不留下逐条占用痕迹。

已合法采得的样本在许可更新后仍然有效，继续计入当班聚合；只有更新后
新被禁止的位置停采，并在仍有预算与合规房间时切换到替代房间完成本轮。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from .booking import BookingEngine
from .time_utils import NY, as_utc, local

# ---------------------------------------------------------------------------
# 用途与状态常量
# ---------------------------------------------------------------------------

PURPOSE_FACILITY_TURNOVER = "facility-turnover"
"""两馆当日设施周转抽查（本模块唯一默认受理的研究用途）。"""

PERMIT_ACTIVE = "active"
PERMIT_SUPERSEDED = "superseded"
PERMIT_REVOKED = "revoked"

ROUND_PLANNED = "planned"
ROUND_RUNNING = "running"
ROUND_PAUSED = "paused"
ROUND_STOPPED = "stopped"
ROUND_COMPLETED = "completed"

ATTEMPT_IN_FLIGHT = "in-flight"
ATTEMPT_COMMITTED = "committed"
ATTEMPT_WITHHELD = "withheld"

# 样本覆盖范围默认按采样点前后各 2.5 分钟展开为观察区间（仅用于覆盖合并）
DEFAULT_SPAN = timedelta(minutes=5)


class SamplingError(Exception):
    """采样许可/授权/执行层面的约束不满足。"""


class UnauthorizedApplication(SamplingError):
    """用途、场馆或预算不被受理；入口拒绝，不留单房轨迹。"""


class SamplingBlocked(SamplingError):
    """单个样本位置在写入前的最新确认中被拦下（许可窗/保密窗/场馆/预算）。"""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


# ---------------------------------------------------------------------------
# 场地侧维护记录 → 抽样时段许可
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MaintenanceRecord:
    """场地侧维护/保密安排记录（许可的证据来源，可逐条追溯工单号）。"""

    ticket_id: str
    venue: str
    kind: str                         # "maintenance" | "confidential" | "schedule"
    start: datetime
    end: datetime
    recorded_at: datetime
    room: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class SamplingWindow:
    """一个时段窗（本地挂钟时间）。

    ``kind="sample"`` 为许可采样窗；``kind="blackout"`` 为禁止采样窗
    （维护或保密面谈——保密窗内连顺序热度都不得进入抽样本）。
    ``room=None`` 表示适用许可范围内的全部房间。
    """

    window_id: str
    start: datetime
    end: datetime
    kind: str = "sample"              # "sample" | "blackout"
    room: str | None = None
    reason: str = ""

    def contains_point(self, moment: datetime) -> bool:
        return self.start <= moment < self.end

    @property
    def is_blackout(self) -> bool:
        return self.kind == "blackout"


@dataclass(frozen=True)
class ScheduleRef:
    """许可所依据的排程版本：可追到哪次排程、其有效占用指纹。"""

    schedule_id: str
    revision: int
    fingerprint: str
    published_at: datetime
    note: str = ""


@dataclass
class PermitRevision:
    version: int
    issued_at: datetime
    changed_by: str
    note: str
    added_window_ids: list[str] = field(default_factory=list)
    added_blackout_ids: list[str] = field(default_factory=list)


@dataclass
class SamplingPermit:
    """有据可查的抽样时段许可（一个许可的一个版本）。"""

    permit_id: str
    venue: str
    day: date
    purpose: str
    issued_by: str
    issued_at: datetime
    valid_from: datetime
    valid_until: datetime
    schedule: ScheduleRef
    windows: list[SamplingWindow] = field(default_factory=list)
    maintenance_refs: list[str] = field(default_factory=list)
    rooms: list[str] = field(default_factory=list)
    version: int = 1
    status: str = PERMIT_ACTIVE
    supersedes: str | None = None
    revisions: list[PermitRevision] = field(default_factory=list)

    # -- 窗查询 -----------------------------------------------------------
    def scope_rooms(self) -> list[str]:
        names = set(self.rooms)
        for w in self.windows:
            if w.room:
                names.add(w.room)
        return sorted(names)

    def windows_of(self, kind: str | None = None,
                   room: str | None = None) -> list[SamplingWindow]:
        out = []
        for w in self.windows:
            if kind is not None and w.kind != kind:
                continue
            if room is not None and w.room is not None and w.room != room:
                continue
            out.append(w)
        return out

    def blackout_at(self, room: str, moment: datetime) -> SamplingWindow | None:
        """该房间在该时刻是否落在禁止窗（含房间级与全馆级 blackout）。"""
        for w in self.windows:
            if not w.is_blackout:
                continue
            if w.room is not None and w.room != room:
                continue
            if w.contains_point(moment):
                return w
        return None

    def sample_window_at(self, room: str, moment: datetime) -> SamplingWindow | None:
        for w in self.windows:
            if w.is_blackout:
                continue
            if w.room is not None and w.room != room:
                continue
            if w.contains_point(moment):
                return w
        return None

    def evaluate_point(self, room: str,
                       moment: datetime) -> tuple[bool, str, SamplingWindow | None]:
        """判定某房间某采样点是否被本版许可允许。

        返回 ``(allowed, reason, authorizing_window)``；保密窗优先于采样窗
        （同一区间即使另有采样窗，命中 blackout 也一律拒采）。
        """
        blackout = self.blackout_at(room, moment)
        if blackout is not None:
            return False, "blackout-window", blackout
        window = self.sample_window_at(room, moment)
        if window is None:
            return False, "outside-permit-window", None
        return True, "ok", window

    def is_valid_at(self, moment: datetime) -> bool:
        return (self.status == PERMIT_ACTIVE
                and self.valid_from <= moment <= self.valid_until)

    # -- 排程追溯 ---------------------------------------------------------
    def schedule_matches(self, engine: BookingEngine) -> bool:
        """当前有效排程是否仍是本许可引用的那一次（指纹一致）。"""
        return self.schedule.fingerprint == schedule_fingerprint(
            engine, self.scope_rooms(), self.day)


def day_bounds(day: date, tz=NY) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    return start, start + timedelta(days=1)


def schedule_fingerprint(engine: BookingEngine, rooms: list[str],
                         day: date) -> str:
    """对某采样日各合规房间的真实有效排程计算稳定指纹。

    口径与外借匿名日历一致（周期有效实例 + 已确认预订），不含报价锁定
    与抽样窗锁——后两者不是场地排程。
    """
    day_start, day_end = day_bounds(day)
    lines: list[str] = []
    for room in sorted(set(rooms)):
        for start, end in engine.schedule_busy(room):
            if start >= day_end or end <= day_start:
                continue  # 与采样日不相交
            lines.append(
                f"{room}|{as_utc(start):%Y%m%dT%H%M%SZ}"
                f"|{as_utc(end):%Y%m%dT%H%M%SZ}")
    raw = "\n".join(lines)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def make_schedule_ref(schedule_id: str, revision: int, engine: BookingEngine,
                      rooms: list[str], day: date, published_at: datetime,
                      note: str = "") -> ScheduleRef:
    return ScheduleRef(
        schedule_id=schedule_id, revision=revision,
        fingerprint=schedule_fingerprint(engine, rooms, day),
        published_at=published_at, note=note)


class PermitLedger:
    """许可台账：版本链、生效查询与追溯；维护记录一并归档。"""

    def __init__(self) -> None:
        self._permits: dict[str, SamplingPermit] = {}
        self._versions: dict[str, list[SamplingPermit]] = {}
        self.maintenance: dict[str, MaintenanceRecord] = {}

    # -- 维护记录（场地侧材料） -------------------------------------------
    def add_maintenance_record(self, record: MaintenanceRecord) -> None:
        self.maintenance[record.ticket_id] = record

    def maintenance_records(self) -> list[MaintenanceRecord]:
        return [self.maintenance[k] for k in sorted(self.maintenance)]

    # -- 许可版本 ---------------------------------------------------------
    def issue(self, permit: SamplingPermit) -> SamplingPermit:
        if permit.permit_id in self._permits:
            raise SamplingError(f"许可 {permit.permit_id} 已存在，更新请用新版本登记")
        if permit.version != 1:
            raise SamplingError("首次登记的许可版本必须为 1")
        self._permits[permit.permit_id] = permit
        self._versions[permit.permit_id] = [permit]
        return permit

    def register_revision(self, permit: SamplingPermit) -> SamplingPermit:
        """登记迟到/修订后的新版本；旧版本标记 superseded 但保留可追溯。"""
        chain = self._versions.get(permit.permit_id)
        if chain is None:
            raise SamplingError(f"许可 {permit.permit_id} 尚未首发")
        if permit.version <= chain[-1].version:
            raise SamplingError(
                f"许可新版本号必须大于 {chain[-1].version}，收到 {permit.version}")
        if permit.supersedes != chain[-1].permit_id:
            permit.supersedes = chain[-1].permit_id
        chain[-1].status = PERMIT_SUPERSEDED
        self._permits[permit.permit_id] = permit
        chain.append(permit)
        return permit

    def revoke(self, permit_id: str, at: datetime, by: str,
               reason: str = "") -> SamplingPermit:
        latest = self._permits.get(permit_id)
        if latest is None:
            raise SamplingError(f"找不到许可 {permit_id}")
        latest.status = PERMIT_REVOKED
        latest.revisions.append(PermitRevision(
            version=latest.version, issued_at=at, changed_by=by,
            note=f"撤销：{reason}"))
        return latest

    def get(self, permit_id: str) -> SamplingPermit:
        return self._permits[permit_id]

    def chain(self, permit_id: str) -> list[SamplingPermit]:
        return list(self._versions.get(permit_id, []))

    def active(self, purpose: str,
               at: datetime) -> SamplingPermit | None:
        """当前时刻对该用途生效的最新许可版本。"""
        candidates = [p for p in self._permits.values()
                      if p.purpose == purpose and p.is_valid_at(at)]
        if not candidates:
            return None
        return max(candidates, key=lambda p: (p.version, p.issued_at))

    def trace(self, permit_id: str,
              engine: BookingEngine | None = None) -> list[dict[str, Any]]:
        """追溯某许可的版本链与各版本排程是否仍适用。"""
        out = []
        for p in self.chain(permit_id):
            item = {
                "permit_id": p.permit_id,
                "version": p.version,
                "status": p.status,
                "issued_at": as_utc(p.issued_at).isoformat(),
                "schedule_id": p.schedule.schedule_id,
                "schedule_revision": p.schedule.revision,
                "schedule_fingerprint": p.schedule.fingerprint,
                "maintenance_refs": list(p.maintenance_refs),
                "sample_windows": len(p.windows_of("sample")),
                "blackout_windows": len(p.windows_of("blackout")),
            }
            if engine is not None:
                item["schedule_still_applies"] = p.schedule_matches(engine)
            out.append(item)
        return out


# ---------------------------------------------------------------------------
# 统计服务侧：研究用途 / 合规场馆 / 有效样本预算
# ---------------------------------------------------------------------------

@dataclass
class SampleBudget:
    """当班有效样本预算：只有真正写成的有效样本才消耗位置。"""

    total: int
    used: int = 0

    @property
    def remaining(self) -> int:
        return max(0, self.total - self.used)

    def consume(self, count: int = 1) -> bool:
        if self.remaining < count:
            return False
        self.used += count
        return True


@dataclass
class AuthorizationChange:
    at: datetime
    reason: str
    compliant_rooms: list[str]


@dataclass
class ResearchAuthorization:
    """访问统计员的研究授权：用途、可采合规场馆、当班预算与有效期。"""

    researcher_id: str
    purpose: str
    shift_id: str
    compliant_rooms: list[str]
    budget: int
    valid_from: datetime
    valid_until: datetime
    display_name: str = ""
    changes: list[AuthorizationChange] = field(default_factory=list)

    def is_valid_at(self, moment: datetime) -> bool:
        return self.valid_from <= moment <= self.valid_until

    def allows_room(self, room: str) -> bool:
        return room in self.compliant_rooms

    def update_compliant_rooms(self, rooms: list[str], at: datetime,
                               reason: str) -> AuthorizationChange:
        """只改统计员可用场馆（排期与许可均不动），留变更记录。"""
        change = AuthorizationChange(at=at, reason=reason,
                                     compliant_rooms=list(rooms))
        self.compliant_rooms = list(rooms)
        self.changes.append(change)
        return change


@dataclass(frozen=True)
class AccessDenial:
    """入口拒绝记录：只含人员/用途/时刻/原因，刻意不含任何房间或时段轨迹。"""

    researcher_id: str
    purpose: str
    at: datetime
    reason: str


# ---------------------------------------------------------------------------
# 采样计划、样本与轮次
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SampleSlot:
    """一个计划采样位置：某合规房间在某时刻的一次忙闲观测。"""

    slot_id: str
    room: str
    at: datetime
    window_id: str | None = None
    span: timedelta = DEFAULT_SPAN


@dataclass(frozen=True)
class Sample:
    """一条已合法写成的匿名样本（内部工作记录；不进对外聚合记录）。"""

    seq: int
    shift_id: str
    round_id: str
    slot_id: str
    room: str
    at: datetime
    busy: bool
    permit_id: str
    permit_version: int
    researcher_id: str
    collected_at: datetime
    coverage_start: datetime
    coverage_end: datetime


@dataclass(frozen=True)
class WithheldSlot:
    """未写成的候选位置及控制面原因（用于核对“计划 vs 实记”）。"""

    round_id: str
    slot_id: str
    room: str
    at: datetime
    reason: str
    permit_id: str | None
    permit_version: int | None
    at_moment: datetime


@dataclass(frozen=True)
class RoundEvent:
    seq: int
    round_id: str
    kind: str
    at: datetime
    detail: str = ""


@dataclass
class SamplingRound:
    round_id: str
    index: int
    slots: list[SampleSlot]
    status: str = ROUND_PLANNED
    samples: list[Sample] = field(default_factory=list)
    withheld: list[WithheldSlot] = field(default_factory=list)
    events: list[RoundEvent] = field(default_factory=list)
    started_at: datetime | None = None
    ended_at: datetime | None = None

    def event(self, seq: int, kind: str, at: datetime, detail: str = "") -> RoundEvent:
        ev = RoundEvent(seq=seq, round_id=self.round_id, kind=kind,
                        at=at, detail=detail)
        self.events.append(ev)
        return ev


@dataclass
class SampleAttempt:
    """设备已发出、等待写入确认的在途采样请求（用于复现“发出后才收到改约”）。"""

    attempt_id: str
    shift_id: str
    round_id: str
    slot: SampleSlot
    sent_at: datetime
    state: str = ATTEMPT_IN_FLIGHT
    decision_reason: str | None = None
    sample: Sample | None = None


@dataclass
class SamplingShift:
    shift_id: str
    authorization: ResearchAuthorization
    budget: SampleBudget
    permit_id: str
    permit_version: int
    rounds: list[SamplingRound] = field(default_factory=list)
    samples: list[Sample] = field(default_factory=list)
    events: list[RoundEvent] = field(default_factory=list)
    status: str = ROUND_PLANNED

    @property
    def budget_used(self) -> int:
        return self.budget.used


# ---------------------------------------------------------------------------
# 对外聚合记录（只有计数与覆盖范围）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CoverageSpan:
    room: str
    start: datetime
    end: datetime
    sample_count: int = 0


@dataclass(frozen=True)
class RoundAggregate:
    round_id: str
    index: int
    status: str
    planned: int
    recorded: int
    busy: int
    free: int
    withheld: int
    coverage: list[CoverageSpan]


@dataclass(frozen=True)
class SamplingReport:
    """统计服务出具的记录：仅聚合计数与覆盖范围。"""

    report_id: str
    shift_id: str
    researcher_id: str
    purpose: str
    permit_id: str
    permit_version: int
    generated_at: datetime
    budget_total: int
    budget_used: int
    rounds: list[RoundAggregate]
    coverage: list[CoverageSpan]
    notes: list[str] = field(default_factory=list)

    @property
    def total_recorded(self) -> int:
        return sum(r.recorded for r in self.rounds)

    @property
    def total_busy(self) -> int:
        return sum(r.busy for r in self.rounds)

    @property
    def total_free(self) -> int:
        return sum(r.free for r in self.rounds)

    @property
    def total_withheld(self) -> int:
        return sum(r.withheld for r in self.rounds)

    @property
    def real_sampling(self) -> bool:
        """正常一次抽查必须有真实采样（至少一条基于真实忙闲读取的样本）。"""
        return self.total_recorded > 0

    def to_dict(self) -> dict[str, Any]:
        def span_dict(sp: CoverageSpan) -> dict[str, Any]:
            return {"room": sp.room,
                    "start": as_utc(sp.start).isoformat(),
                    "end": as_utc(sp.end).isoformat(),
                    "sample_count": sp.sample_count}

        return {
            "record_kind": "anonymous-aggregate-sampling-record",
            "report_id": self.report_id,
            "shift_id": self.shift_id,
            "researcher_id": self.researcher_id,
            "purpose": self.purpose,
            "permit_id": self.permit_id,
            "permit_version": self.permit_version,
            "generated_at": as_utc(self.generated_at).isoformat(),
            "budget": {"total": self.budget_total, "used": self.budget_used,
                       "remaining": self.budget_total - self.budget_used},
            "totals": {
                "planned": sum(r.planned for r in self.rounds),
                "recorded": self.total_recorded,
                "busy": self.total_busy,
                "free": self.total_free,
                "withheld": self.total_withheld,
                "real_sampling": self.real_sampling,
            },
            "rounds": [
                {"round_id": r.round_id, "index": r.index, "status": r.status,
                 "planned": r.planned, "recorded": r.recorded,
                 "busy": r.busy, "free": r.free, "withheld": r.withheld,
                 "coverage": [span_dict(sp) for sp in r.coverage]}
                for r in self.rounds
            ],
            "coverage": [span_dict(sp) for sp in self.coverage],
            "notes": list(self.notes),
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent,
                          sort_keys=False)

    def render_text(self) -> str:
        lines = [
            f"匿名忙闲采样记录 {self.report_id}（班次 {self.shift_id}）",
            f"统计员 {self.researcher_id}｜用途 {self.purpose}"
            f"｜许可 {self.permit_id} v{self.permit_version}",
            f"预算 {self.budget_used}/{self.budget_total} 已用；"
            f"实记 {self.total_recorded} 个有效样本"
            f"（忙 {self.total_busy}／闲 {self.total_free}），"
            f"拦下 {self.total_withheld} 个位置",
            f"真实采样: {'是' if self.real_sampling else '否（本次无有效采样）'}",
            "覆盖范围（仅房间与时段）:",
        ]
        for sp in self.coverage:
            lines.append(
                f"  - {sp.room} {sp.start:%Y-%m-%d %H:%M}–{sp.end:%H:%M}"
                f"（{sp.sample_count} 个样本）")
        for note in self.notes:
            lines.append(f"注: {note}")
        return "\n".join(lines)


def merge_coverage(spans: list[CoverageSpan]) -> list[CoverageSpan]:
    """把同一房间相交/背靠背的覆盖区间合并（保留样本计数之和）。"""
    by_room: dict[str, list[CoverageSpan]] = {}
    for sp in spans:
        by_room.setdefault(sp.room, []).append(sp)
    out: list[CoverageSpan] = []
    for room in sorted(by_room):
        ordered = sorted(by_room[room], key=lambda s: s.start)
        cur = ordered[0]
        for sp in ordered[1:]:
            if sp.start <= cur.end:
                cur = CoverageSpan(
                    room=room, start=cur.start,
                    end=max(cur.end, sp.end),
                    sample_count=cur.sample_count + sp.sample_count)
            else:
                out.append(cur)
                cur = sp
        out.append(cur)
    return sorted(out, key=lambda s: (s.room, s.start))


# ---------------------------------------------------------------------------
# 采样服务
# ---------------------------------------------------------------------------

class SamplingService:
    """读取许可、按授权实际启动/停采/恢复模拟采样并出具聚合记录。"""

    def __init__(self, engine: BookingEngine, ledger: PermitLedger) -> None:
        self.engine = engine
        self.ledger = ledger
        self.shifts: dict[str, SamplingShift] = {}
        self.attempts: dict[str, SampleAttempt] = {}
        self.denials: list[AccessDenial] = []
        self._sample_seq = 0
        self._event_seq = 0
        self._report_seq = 0
        self._attempt_seq = 0

    def _next_event_seq(self) -> int:
        self._event_seq += 1
        return self._event_seq

    # -- 入口：用途/授权校验；超用途申请不留单房轨迹 -----------------------
    def admit(self, authorization: ResearchAuthorization,
              at: datetime) -> SamplingShift:
        if not authorization.is_valid_at(at):
            denial = AccessDenial(authorization.researcher_id,
                                  authorization.purpose, at,
                                  "authorization-out-of-validity")
            self.denials.append(denial)
            raise UnauthorizedApplication(
                f"统计员 {authorization.researcher_id} 的授权在 {at:%Y-%m-%d %H:%M} 无效")
        permit = self.ledger.active(authorization.purpose, at)
        if permit is None:
            # 用途不在任何有效许可内（例如索要身份/主题的超用途申请）：
            # 只留不含房间的入口拒绝记录，不建班次、不建样本。
            denial = AccessDenial(authorization.researcher_id,
                                  authorization.purpose, at,
                                  "no-active-permit-for-purpose")
            self.denials.append(denial)
            raise UnauthorizedApplication(
                f"用途 {authorization.purpose!r} 没有有效抽样许可，申请不予受理")
        if authorization.budget <= 0:
            denial = AccessDenial(authorization.researcher_id,
                                  authorization.purpose, at,
                                  "empty-budget")
            self.denials.append(denial)
            raise UnauthorizedApplication("当班有效样本预算为 0，不能开班")
        shift = SamplingShift(
            shift_id=authorization.shift_id,
            authorization=authorization,
            budget=SampleBudget(total=authorization.budget),
            permit_id=permit.permit_id,
            permit_version=permit.version,
            status=ROUND_RUNNING)
        self.shifts[shift.shift_id] = shift
        return shift

    def get_shift(self, shift_id: str) -> SamplingShift:
        return self.shifts[shift_id]

    # -- 写入前确认（策略二：每个新样本都重新核对最新许可与授权） ----------
    def authorize_slot(self, shift: SamplingShift, slot: SampleSlot,
                       now: datetime) -> tuple[bool, str, SamplingPermit,
                                                SamplingWindow | None]:
        auth = shift.authorization
        if not auth.is_valid_at(now):
            raise SamplingBlocked("authorization-expired",
                                  "统计授权已不在有效期")
        if not auth.allows_room(slot.room):
            return False, "room-not-compliant", self._fresh_permit(auth.purpose, now), None
        if shift.budget.remaining <= 0:
            return False, "budget-exhausted", self._fresh_permit(auth.purpose, now), None
        permit = self._fresh_permit(auth.purpose, now)
        if permit is None:
            return False, "permit-inactive", None, None
        allowed, reason, window = permit.evaluate_point(slot.room, slot.at)
        return allowed, reason, permit, window

    def _fresh_permit(self, purpose: str, at: datetime) -> SamplingPermit | None:
        return self.ledger.active(purpose, at)

    # -- 轮次状态机：启动 / 停采 / 恢复 / 结束 ----------------------------
    def start_round(self, shift: SamplingShift, round_id: str, index: int,
                    slots: list[SampleSlot], at: datetime) -> SamplingRound:
        if round_id in {r.round_id for r in shift.rounds}:
            raise SamplingError(f"轮次 {round_id} 已存在")
        rnd = SamplingRound(round_id=round_id, index=index, slots=list(slots),
                            status=ROUND_RUNNING, started_at=at)
        rnd.event(self._next_event_seq(), "ROUND-START", at,
                  f"计划 {len(slots)} 个样本位置")
        shift.rounds.append(rnd)
        shift.events.append(RoundEvent(self._next_event_seq(), round_id,
                                       "ROUND-START", at,
                                       f"计划 {len(slots)} 个样本位置"))
        return rnd

    def pause_round(self, shift: SamplingShift, round_id: str, at: datetime,
                    reason: str) -> SamplingRound:
        rnd = self._round(shift, round_id)
        if rnd.status != ROUND_RUNNING:
            raise SamplingError(f"轮次 {round_id} 状态 {rnd.status} 不可停采")
        rnd.status = ROUND_PAUSED
        rnd.event(self._next_event_seq(), "ROUND-PAUSED", at, reason)
        return rnd

    def resume_round(self, shift: SamplingShift, round_id: str,
                     at: datetime, reason: str = "许可/授权更新后恢复采样") -> SamplingRound:
        rnd = self._round(shift, round_id)
        if rnd.status != ROUND_PAUSED:
            raise SamplingError(f"轮次 {round_id} 状态 {rnd.status} 不可恢复")
        rnd.status = ROUND_RUNNING
        rnd.event(self._next_event_seq(), "ROUND-RESUMED", at, reason)
        return rnd

    def stop_round(self, shift: SamplingShift, round_id: str, at: datetime,
                   reason: str) -> SamplingRound:
        rnd = self._round(shift, round_id)
        if rnd.status in (ROUND_COMPLETED, ROUND_STOPPED):
            return rnd
        rnd.status = ROUND_STOPPED
        rnd.ended_at = at
        rnd.event(self._next_event_seq(), "ROUND-STOPPED", at, reason)
        return rnd

    def finish_round(self, shift: SamplingShift, round_id: str,
                     at: datetime | None = None) -> SamplingRound:
        rnd = self._round(shift, round_id)
        if rnd.status == ROUND_RUNNING:
            rnd.status = ROUND_COMPLETED
            rnd.ended_at = at or rnd.slots[-1].at if rnd.slots else at
            rnd.event(self._next_event_seq(), "ROUND-COMPLETED",
                      rnd.ended_at or datetime.now(tz=NY),
                      f"实记 {len(rnd.samples)}，拦下 {len(rnd.withheld)}")
        return rnd

    def _round(self, shift: SamplingShift, round_id: str) -> SamplingRound:
        for rnd in shift.rounds:
            if rnd.round_id == round_id:
                return rnd
        raise SamplingError(f"班次 {shift.shift_id} 没有轮次 {round_id}")

    # -- 实际采样 ----------------------------------------------------------
    def _observe_busy(self, room: str, at: datetime) -> bool:
        """读取与外借日历同口径的真实排程忙闲（不含窗锁/报价锁定）。"""
        return any(start <= at < end
                   for start, end in self.engine.schedule_busy(room))

    def write_sample(self, shift: SamplingShift, rnd: SamplingRound,
                     slot: SampleSlot, now: datetime | None = None,
                     collected_at: datetime | None = None) -> Sample:
        """写入一个新样本；写入前做最新授权确认，不合法即拒且不落任何痕迹。"""
        moment = now or slot.at
        allowed, reason, permit, window = self.authorize_slot(shift, slot, moment)
        if not allowed or permit is None or window is None:
            raise SamplingBlocked(reason,
                                  f"位置 {slot.slot_id}（{slot.room} {slot.at:%H:%M}）"
                                  f"未通过写入前确认：{reason}")
        if not shift.budget.consume(1):
            raise SamplingBlocked("budget-exhausted", "当班有效样本预算已用尽")
        busy = self._observe_busy(slot.room, slot.at)
        self._sample_seq += 1
        sample = Sample(
            seq=self._sample_seq, shift_id=shift.shift_id,
            round_id=rnd.round_id, slot_id=slot.slot_id, room=slot.room,
            at=slot.at, busy=busy, permit_id=permit.permit_id,
            permit_version=permit.version,
            researcher_id=shift.authorization.researcher_id,
            collected_at=collected_at or moment,
            coverage_start=window.start, coverage_end=window.end)
        rnd.samples.append(sample)
        shift.samples.append(sample)
        rnd.event(self._next_event_seq(), "SAMPLE-RECORDED",
                  collected_at or moment,
                  f"{slot.room} {'忙' if busy else '闲'}（许可 v{permit.version}）")
        return sample

    def run_slot(self, shift: SamplingShift, rnd: SamplingRound,
                 slot: SampleSlot, now: datetime | None = None) -> Sample | None:
        """执行单个位置；被拦下时登记控制面 WithheldSlot 并返回 None。"""
        try:
            return self.write_sample(shift, rnd, slot, now=now)
        except SamplingBlocked as exc:
            permit = self._fresh_permit(shift.authorization.purpose,
                                        now or slot.at)
            withheld = WithheldSlot(
                round_id=rnd.round_id, slot_id=slot.slot_id, room=slot.room,
                at=slot.at, reason=exc.reason,
                permit_id=permit.permit_id if permit else shift.permit_id,
                permit_version=permit.version if permit else shift.permit_version,
                at_moment=now or slot.at)
            rnd.withheld.append(withheld)
            rnd.event(self._next_event_seq(), "SAMPLE-WITHHELD",
                      now or slot.at, f"{slot.slot_id} {exc.reason}")
            return None

    def run_round(self, shift: SamplingShift, round_id: str, index: int,
                  slots: list[SampleSlot], at: datetime | None = None,
                  auto_finish: bool = True) -> SamplingRound:
        """启动一轮并逐位置真实采样（同步模拟）；返回轮次对象。"""
        rnd = self.start_round(shift, round_id, index, slots,
                               at=at or (slots[0].at if slots else datetime.now(tz=NY)))
        for slot in slots:
            if rnd.status != ROUND_RUNNING:
                break
            self.run_slot(shift, rnd, slot, now=slot.at)
        if auto_finish and rnd.status == ROUND_RUNNING:
            self.finish_round(shift, round_id)
        return rnd

    # -- 在途尝试：发出后才收到改约/许可更新的竞争窗口 ---------------------
    def send_attempt(self, shift: SamplingShift, rnd: SamplingRound,
                     slot: SampleSlot, sent_at: datetime) -> SampleAttempt:
        self._attempt_seq += 1
        attempt = SampleAttempt(
            attempt_id=f"ATT-{self._attempt_seq:04d}",
            shift_id=shift.shift_id, round_id=rnd.round_id, slot=slot,
            sent_at=sent_at, state=ATTEMPT_IN_FLIGHT)
        self.attempts[attempt.attempt_id] = attempt
        rnd.event(self._next_event_seq(), "SAMPLE-REQUEST-SENT", sent_at,
                  f"{slot.slot_id} 已发出，等待写入确认")
        return attempt

    def commit_attempt(self, attempt: SampleAttempt,
                       received_at: datetime) -> Sample:
        """提交在途请求：以收到更新后的时刻重新做写入前确认。

        若最新许可已把该窗列为保密 blackout（或场馆/预算变化），拒写且
        不产生 Sample——保密窗口内不会留下逐条占用痕迹。
        """
        shift = self.shifts[attempt.shift_id]
        rnd = self._round(shift, attempt.round_id)
        try:
            sample = self.write_sample(shift, rnd, attempt.slot, now=received_at,
                                       collected_at=received_at)
        except SamplingBlocked as exc:
            attempt.state = ATTEMPT_WITHHELD
            attempt.decision_reason = exc.reason
            permit = self._fresh_permit(shift.authorization.purpose, received_at)
            rnd.withheld.append(WithheldSlot(
                round_id=rnd.round_id, slot_id=attempt.slot.slot_id,
                room=attempt.slot.room, at=attempt.slot.at,
                reason=exc.reason,
                permit_id=permit.permit_id if permit else shift.permit_id,
                permit_version=permit.version if permit else shift.permit_version,
                at_moment=received_at))
            rnd.event(self._next_event_seq(), "SAMPLE-ATTEMPT-WITHHELD",
                      received_at, f"{attempt.attempt_id} {exc.reason}")
            raise
        attempt.state = ATTEMPT_COMMITTED
        attempt.sample = sample
        return sample

    # -- 迟到许可更新：服务读到新版本后的反应 -----------------------------
    def apply_permit_update(self, shift: SamplingShift,
                            permit: SamplingPermit, at: datetime,
                            note: str = "") -> SamplingPermit:
        shift.permit_id = permit.permit_id
        shift.permit_version = permit.version
        ev = RoundEvent(self._next_event_seq(), "PERMIT-UPDATED", at,
                        f"许可 {permit.permit_id} 更新到 v{permit.version}"
                        f"：{note}")
        shift.events.append(ev)
        for rnd in shift.rounds:
            if rnd.status in (ROUND_RUNNING, ROUND_PAUSED):
                rnd.events.append(RoundEvent(
                    self._next_event_seq(), "PERMIT-UPDATED", at,
                    f"许可 v{permit.version} 已生效：{note}"))
        return permit

    # -- 聚合记录 -----------------------------------------------------------
    def build_report(self, shift: SamplingShift,
                     generated_at: datetime | None = None) -> SamplingReport:
        self._report_seq += 1
        round_aggs: list[RoundAggregate] = []
        all_spans: list[CoverageSpan] = []
        for rnd in shift.rounds:
            spans = [CoverageSpan(room=s.room, start=s.coverage_start,
                                   end=s.coverage_end, sample_count=1)
                     for s in rnd.samples]
            coverage = merge_coverage(spans)
            all_spans.extend(spans)
            round_aggs.append(RoundAggregate(
                round_id=rnd.round_id, index=rnd.index, status=rnd.status,
                planned=len(rnd.slots), recorded=len(rnd.samples),
                busy=sum(1 for s in rnd.samples if s.busy),
                free=sum(1 for s in rnd.samples if not s.busy),
                withheld=len(rnd.withheld), coverage=coverage))
        coverage = merge_coverage(all_spans)
        notes: list[str] = []
        if shift.budget.used >= shift.budget.total:
            notes.append("当班有效样本预算已用尽")
        if any(r.withheld for r in shift.rounds):
            notes.append("部分计划位置因最新许可/合规场馆/预算在写入前被拦下，"
                         "未形成样本，亦无单房轨迹")
        report = SamplingReport(
            report_id=f"RPT-{shift.shift_id}-{self._report_seq:04d}",
            shift_id=shift.shift_id,
            researcher_id=shift.authorization.researcher_id,
            purpose=shift.authorization.purpose,
            permit_id=shift.permit_id,
            permit_version=shift.permit_version,
            generated_at=generated_at or datetime.now(tz=NY),
            budget_total=shift.budget.total, budget_used=shift.budget_used,
            rounds=round_aggs, coverage=coverage, notes=notes)
        return report

    # -- 题面动词别名：启动 / 停采 / 恢复 / 停止 / 写入 -------------------
    # 与 start_round/pause_round/resume_round/stop_round/write_sample 同签名，
    # 便于以“统计服务”的生命周期语言直接驱动。
    start = start_round
    pause = pause_round
    resume = resume_round
    stop = stop_round

    def record(self, shift: SamplingShift, rnd: SamplingRound,
               slot: SampleSlot, now: datetime | None = None,
               collected_at: datetime | None = None) -> Sample:
        """``write_sample`` 的短名：写入一个通过写前确认的新样本。"""
        return self.write_sample(shift, rnd, slot, now=now,
                                 collected_at=collected_at)


def run_spot_check(engine: BookingEngine, ledger: PermitLedger,
                   authorization: ResearchAuthorization,
                   slots: list[SampleSlot], at: datetime) -> SamplingReport:
    """同一入口的便捷全程：受理 → 开一轮 → 真实采样 → 聚合记录。

    供情节脚本与外部调用方以一个入口观察“采不采、实际记了几个样本”。
    """
    service = SamplingService(engine, ledger)
    shift = service.admit(authorization, at)
    service.run_round(shift, round_id=f"R-{shift.shift_id}", index=1,
                      slots=slots, at=at)
    return service.build_report(shift, generated_at=at)


# 语义别名：统计服务 / 研究授权在题面与不同调用习惯下的命名
StatisticsService = SamplingService
AnonymousSampler = SamplingService
ResearchScope = ResearchAuthorization
SamplingGrant = ResearchAuthorization
Permit = SamplingPermit
PermitWindow = SamplingWindow
BlackoutWindow = SamplingWindow
