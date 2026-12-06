"""预约台引擎：房间占用、改约权、冲突与原子预订。

预约台 *只能* 取得：

1. 房间维度的忙闲（看不到当事人地址、主题等私人字段）；
2. 对 owner 为自己的预约行使改约/取消权。

跨馆的占用通过两个馆的 :class:`~caldesk.model.InternalArchive` 汇总，
但引擎从不把对方馆的标题/客人暴露给调用方。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .model import InternalArchive, Override, Receipt, Room, Series
from .policy import Quote, reschedule_fee


class BookingError(Exception):
    """占用冲突、权限不足或约束不满足。"""


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    room: Room
    start: datetime
    end: datetime
    guest: str
    interpreter: str | None = None
    accessible_required: bool = False


@dataclass(frozen=True)
class BlockedWindow:
    """已签出抽样窗的预约改入限制（场地侧允许的“窗锁”）。

    它是统计采样侧对 *预约改入* 的保护性占用：进入引擎的忙闲判定，
    使任何把预约改入该窗的请求被原接口以冲突拒绝；但它不是真实房间
    占用，不进外借匿名日历，采样服务观测真实排程时也不把它计作忙。
    """

    room: str
    start: datetime
    end: datetime
    reason: str
    source: str                       # 许可/轮次标识，便于到期释放


def _overlaps(a_start, a_end, b_start, b_end) -> bool:
    return a_start < b_end and b_start < a_end


class BookingEngine:
    def __init__(self, desk_id: str, rooms: list[Room],
                 archives: list[InternalArchive],
                 horizon: datetime | None = None) -> None:
        self.desk_id = desk_id
        self.rooms = {r.name: r for r in rooms}
        self.archives = archives
        self.horizon = horizon
        self.reservations: list[Reservation] = []
        self.interpreter_busy: dict[str, list[tuple[datetime, datetime]]] = {}
        self.holds: list[Quote] = []
        # 抽样窗锁：已签出的少量采样窗，限制预约改入
        self.blocked_windows: list[BlockedWindow] = []
        self._receipt_seq = 0

    # ------------------------------------------------------------------
    # 只读忙闲：预约台可见的全部信息
    # ------------------------------------------------------------------
    def schedule_busy(self, room_name: str) -> list[tuple[datetime, datetime]]:
        """真实排程占用：两馆周期档案的有效实例 + 本台已确认预订。

        采样服务的匿名忙闲观测与外借匿名日历使用同一口径——只反映
        房间真正被预约占用的区间，不含报价锁定与抽样窗锁。
        """
        out: list[tuple[datetime, datetime]] = []
        for archive in self.archives:
            for room, start, end, _s, _ov in archive.all_occupancy(self.horizon):
                if room.name == room_name:
                    out.append((start, end))
        for r in self.reservations:
            if r.room.name == room_name:
                out.append((r.start, r.end))
        return sorted(out)

    def room_busy(self, room_name: str) -> list[tuple[datetime, datetime]]:
        """某房间的全部占用区间（真实排程 + 报价锁定 + 抽样窗锁）。

        这是预约/改约冲突判定口径：任何让房间在该区间被占用的承诺
        （含已签出采样窗的改入限制）都必须挡住新的预约改入。
        """
        out = self.schedule_busy(room_name)
        for q in self.holds:
            if q.room == room_name:
                out.append((q.start, q.end))
        for w in self.blocked_windows:
            if w.room == room_name:
                out.append((w.start, w.end))
        return sorted(out)

    def is_room_free(self, room: Room, start: datetime, end: datetime) -> bool:
        return not any(_overlaps(start, end, bs, be)
                       for bs, be in self.room_busy(room.name))

    # ------------------------------------------------------------------
    # 抽样窗锁：先订出足以维持一轮的许可窗口，限制预约改入
    # ------------------------------------------------------------------
    def add_blocked_window(self, room_name: str, start: datetime, end: datetime,
                           reason: str, source: str) -> BlockedWindow:
        if end <= start:
            raise BookingError("抽样窗锁的结束时间必须晚于开始时间")
        window = BlockedWindow(room=room_name, start=start, end=end,
                               reason=reason, source=source)
        self.blocked_windows.append(window)
        return window

    def release_blocked_windows(self, source: str | None = None) -> int:
        """按来源释放窗锁；``source=None`` 释放全部。返回释放条数。"""
        if source is None:
            removed = len(self.blocked_windows)
            self.blocked_windows.clear()
            return removed
        kept = [w for w in self.blocked_windows if w.source != source]
        removed = len(self.blocked_windows) - len(kept)
        self.blocked_windows = kept
        return removed

    def blocked_window_at(self, room_name: str,
                          moment: datetime) -> BlockedWindow | None:
        for w in self.blocked_windows:
            if w.room == room_name and w.start <= moment < w.end:
                return w
        return None

    def available_rooms(self, start: datetime, end: datetime,
                        accessible: bool = False) -> list[Room]:
        candidates = [r for r in self.rooms.values()
                      if not accessible or r.accessible]
        return [r for r in candidates if self.is_room_free(r, start, end)]

    def is_interpreter_free(self, interpreter: str,
                            start: datetime, end: datetime) -> bool:
        return not any(_overlaps(start, end, bs, be)
                       for bs, be in self.interpreter_busy.get(interpreter, []))

    # ------------------------------------------------------------------
    # 报价锁定：有效期内余量必须兑现
    # ------------------------------------------------------------------
    def place_hold(self, quote: Quote) -> None:
        room = self.rooms[quote.room]
        if not self.is_room_free(room, quote.start, quote.end):
            raise BookingError(f"房间 {quote.room} 在该时段已占用，无法报价锁定")
        self.holds.append(quote)

    def release_expired_holds(self, moment: datetime) -> None:
        self.holds = [q for q in self.holds if q.is_valid(moment)]

    # ------------------------------------------------------------------
    # 改约权：仅 owner 为本台的周期实例
    # ------------------------------------------------------------------
    def _owned_series(self, uid: str) -> tuple[Series, InternalArchive]:
        for archive in self.archives:
            for s in archive.series:
                if s.uid == uid:
                    if s.owner != self.desk_id:
                        raise BookingError(
                            f"预约台 {self.desk_id} 无权改约 {uid}（属 {s.owner}）")
                    return s, archive
        raise BookingError(f"找不到周期事件 {uid}")

    def _target_conflicts(self, series: Series, recurrence_id: datetime,
                          target_room: Room, new_start: datetime,
                          new_end: datetime) -> list[tuple[datetime, datetime]]:
        """目标房间在目标时段的冲突区间。

        同一实例此前已生效的改时/改房区间不算与自己冲突（二次改时把
        时间挪走时，旧例外的区间仍在忙闲视图里）；其余来源（含抽样窗锁、
        报价锁定、他馆占用）一律视为冲突。
        """
        current = series.override_for(recurrence_id)
        duration = series.end - series.start
        if current is not None and not current.cancelled and current.new_start is not None:
            own_start = current.new_start
            own_room = current.effective_room(series)
        else:
            own_start = recurrence_id
            own_room = series.room
        own_interval = (own_start, own_start + duration)
        conflicts = []
        for bs, be in self.room_busy(target_room.name):
            if target_room.name == own_room.name and (bs, be) == own_interval:
                continue
            if _overlaps(new_start, new_end, bs, be):
                conflicts.append((bs, be))
        return conflicts

    def reschedule_instance(self, uid: str, recurrence_id: datetime,
                            new_start: datetime, new_room_name: str | None,
                            interpreter: str | None = None,
                            moment: datetime | None = None) -> Receipt:
        """把一个原实例改到新时间/新房间；冲突即拒，不产生半成品。

        对同一 ``recurrence_id`` 的再次改约就地更新最新例外（D2：二次
        改时后外借忙闲必须跟随最近接受的时间；D3：改房目标必须出现在
        公开占用上），历次接受仍各有一条 :class:`Receipt`。
        """
        series, archive = self._owned_series(uid)
        if recurrence_id not in series.expand(self.horizon):
            raise BookingError("RECURRENCE-ID 不是该周期的真实实例")
        target_room = self.rooms[new_room_name] if new_room_name else series.room
        new_end = new_start + (series.end - series.start)

        conflicts = self._target_conflicts(
            series, recurrence_id, target_room, new_start, new_end)
        if conflicts:
            bs, be = conflicts[0]
            raise BookingError(
                f"目标房间 {target_room.name} 在 {new_start:%Y-%m-%d %H:%M} "
                f"已被占用（冲突区间 {bs:%Y-%m-%d %H:%M}–{be:%H:%M}）")
        if interpreter and not self.is_interpreter_free(
                interpreter, new_start, new_end):
            raise BookingError(f"口译员 {interpreter} 该时段已有占用")

        fee, reason = (reschedule_fee(moment, recurrence_id)
                       if moment else (0.0, "未计费（未提供当前时刻）"))
        existing = series.override_for(recurrence_id)
        next_sequence = series.sequence + 1
        ov = Override(recurrence_id=recurrence_id, new_start=new_start,
                      sequence=next_sequence, room=target_room
                      if new_room_name else (existing.room if existing else None))
        series.upsert_override(ov)
        series.sequence = next_sequence
        if interpreter:
            self.interpreter_busy.setdefault(interpreter, []).append(
                (new_start, new_end))
        receipt = self._receipt(series, recurrence_id, "RESCHEDULE",
                                new_start, reason, fee)
        archive.receipts.append(receipt)
        return receipt

    def cancel_instance(self, uid: str, recurrence_id: datetime,
                        moment: datetime | None = None) -> Receipt:
        series, archive = self._owned_series(uid)
        if recurrence_id not in series.expand(self.horizon):
            raise BookingError("RECURRENCE-ID 不是该周期的真实实例")
        fee, reason = (reschedule_fee(moment, recurrence_id)
                       if moment else (0.0, "未计费（未提供当前时刻）"))
        next_sequence = series.sequence + 1
        series.upsert_override(Override(
            recurrence_id=recurrence_id, cancelled=True,
            sequence=next_sequence))
        series.exdates.add(recurrence_id)
        series.sequence = next_sequence
        receipt = self._receipt(series, recurrence_id, "CANCEL", None,
                                reason, fee)
        archive.receipts.append(receipt)
        return receipt

    def _receipt(self, series: Series, recurrence_id: datetime, action: str,
                 new_start, reason: str, fee: float) -> Receipt:
        self._receipt_seq += 1
        return Receipt(
            receipt_id=f"R-{self.desk_id}-{self._receipt_seq:04d}",
            uid=series.uid, recurrence_id=recurrence_id, action=action,
            actor=self.desk_id, guest=series.guest,
            old_start=recurrence_id, new_start=new_start,
            note=f"{reason}；费用 {fee:.0f}")

    # ------------------------------------------------------------------
    # 新请求：无障碍房 + 连续两场同一口译员，原子确认
    # ------------------------------------------------------------------
    def book_two_slots(self, guest: str, interpreter: str,
                       slots: list[tuple[datetime, datetime]],
                       accessible: bool = True) -> list[Reservation]:
        """两个时段都真正订妥才返回；任一失败则全部不落地。"""
        if len(slots) != 2:
            raise BookingError("该请求必须恰好包含两个时段")
        staged: list[Reservation] = []
        try:
            for idx, (start, end) in enumerate(slots, start=1):
                if not self.is_interpreter_free(interpreter, start, end):
                    raise BookingError(
                        f"口译员 {interpreter} 在 {start:%H:%M} 已有占用")
                room = next((r for r in self.available_rooms(start, end,
                                                             accessible)),
                            None)
                if room is None:
                    kind = "无障碍" if accessible else ""
                    raise BookingError(f"第 {idx} 场没有可用的{kind}房间")
                res = Reservation(
                    reservation_id=f"BK-{self.desk_id}-{len(self.reservations) + idx:04d}",
                    room=room, start=start, end=end, guest=guest,
                    interpreter=interpreter,
                    accessible_required=accessible)
                # 先登记口译员占用，保证第二场不会重复订到同一口译员
                self.interpreter_busy.setdefault(interpreter, []).append(
                    (start, end))
                staged.append(res)
        except BookingError:
            # 回滚口译员占用
            for res in staged:
                self.interpreter_busy[res.interpreter].remove(
                    (res.start, res.end))
            raise
        # 原地扩展，保证外借日历等持有同一列表引用的组件能看到新预订
        self.reservations.extend(staged)
        return staged
