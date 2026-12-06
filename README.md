# caldesk —— 合用接待室的预约台与外借匿名日历

两家虚构咨询室合用几间接待室。当事人地址、主题、与谁约见只留在各自馆内；
受托预约台只能取得**房间占用**和**自己名下预约的改约能力**。

本项目用纯 Python 标准库实现，并以测试逐条兑现题面要求。

## 隐喻 → 实现对照

| 题面表述 | 实现位置 |
| --- | --- |
| 馆内能导入 iCalendar 的周期事件、按原实例改时的例外和取消项 | `caldesk/ical.py`：RRULE 主事件、`RECURRENCE-ID` 改时 VEVENT、`STATUS:CANCELLED` + `EXDATE`，读取器可完整导回（`tests/test_icalendar.py`） |
| 交出在另一账户确能打开的外借日历 | `ExternalLender.export()`：标准 VCALENDAR、全 UTC、无 VTIMEZONE 依赖，读取器可展开为普通事件 |
| 只可取得房间占用与自己名下改约权 | `BookingEngine.room_busy()` 只回区间；`reschedule_instance/cancel_instance` 校验 `series.owner == desk_id`，越权即 `BookingError` |
| 两套内档只换私人标题或同段互换客人，外借件无法分辨 | 外借件仅由“房间+起止时间”哈希出稳定 UID；`test_private_title_or_guest_swap_is_indistinguishable` 断言逐字节相同、通知序列相同 |
| 稳定标识、例外条数、更新通知也不能分辨 | 外借件无 RRULE/RECURRENCE-ID（例外条数恒为 0）；纯私人改动不产生通知（`NoticeBoard`） |
| 按预约期重建只含匿名占用的连续区段（方案一） | `ExternalLender._merge()` 合并相交/背靠背区间，每段一个匿名 VEVENT，标题恒为“占用” |
| 具名改约留给独立经办回执 | `model.Receipt`：含客人、动作、费用，仅存馆内档案，不进外借件 |
| 按日发与可调整余量绑定的房间报价，报价期内兑现 | `policy.make_quote()` + `BookingEngine.place_hold()`：24h 有效期内锁定余量，过期才释放 |
| 把周期和临时改约的代价告诉用户 | `python -m caldesk.cli cost`，规则见 `caldesk/policy.py` |
| 无障碍房 + 连续两次同一口译员，两场都订妥再通知 | `BookingEngine.book_two_slots()`：原子提交，任一失败全部回滚；口译员占用独立登记 |
| 跨一次夏令时切换，周期挂钟时间不变 | `America/New_York` + 规则化 `VTIMEZONE`；10-21 10:00 输出 14:00Z（EDT），11-04 10:00 输出 15:00Z（EST） |
| 把一次挪到与另一实例同日；只撤一个原实例，检查另一单 | `test_move_one_instance_onto_same_day_then_cancel_one_original`：取消以 UID+RECURRENCE-ID 精确命中，南馆 14:00 一单照常可入住 |
| 还原馆内材料，只改口译员已占的半小时；已购房间不可重复占用 | `test_restore_archive_then_only_move_interpreters_half_hour`：重叠预订被拒，平移到空闲半小时后成功，原售出占用保留 |

## 代价规则（方案一）

- 新周期预约：提前 **7 天**受理，免改约费；不足 7 天转临时预订。
- 周期内单实例改时/取消：提前 **48 小时免费**（每实例一次）；
  24–48 小时收半日房费 300；不足 24 小时收全日房费 600。
- 临时预订：提前 24 小时标准价；不足 24 小时加收 50%。
- 报价有效期 24 小时，期内锁定余量按报价兑现。

## 使用

```bash
python3 -m caldesk.cli cost                  # 查看代价规则
python3 -m caldesk.cli demo sample_calendars # 跑通完整情节并写出 ICS
python3 known_issues/rebook.py               # D2 复现：二次改时后公开日历必须跟随最新时间
python3 known_issues/room.py                # D3 复现：改房目标必须出现在公开占用上
python3 sampling.py                          # 匿名忙闲采样情节同一入口（写出聚合记录）
python3 -m caldesk.cli sample sampling_output # 同上，CLI 子命令；落盘 sampling_report.json
python3 -m unittest discover -s tests -v     # 38 个测试（含 D2/D3 回归与采样全套）
```

> 本环境解释器为 `python3`（纯标准库，无需安装依赖）。

## 匿名忙闲采样（第三幕）

两馆委托外聘统计员做**当日设施周转抽查**：只采合成房间的空闲/占用布尔值，
不收来客身份与会谈主题；保密面谈窗连顺序热度都不得进入抽样本。实现集中在
`caldesk/sampling.py`，情节同一入口在 `caldesk/sampling_demo.py`
（根目录 `sampling.py` 可直接运行）。

| 题面表述 | 实现位置 |
| --- | --- |
| 场地侧维护记录扩成有据可查的抽样时段许可，追到哪次排程仍适用、哪些窗不得采样 | `sampling.MaintenanceRecord` + `SamplingPermit`（`SamplingWindow` 的 `sample`/`blackout` 两类）+ `ScheduleRef`/`schedule_fingerprint`；`PermitLedger.issue/register_revision/revoke/trace` 保留版本链，`permit.schedule_matches(engine)` 核对排程指纹 |
| 统计服务另管研究用途、合规场馆、当班有效样本预算 | `ResearchAuthorization`（purpose + `compliant_rooms` + `SampleBudget`，`update_compliant_rooms` 只改场馆并留变更记录） |
| 读取许可后实际启动、停采或恢复模拟采样 | `SamplingService.admit/start_round/pause_round/resume_round/stop_round/run_round`；每个样本都经真实 `engine.schedule_busy()` 读取忙闲 |
| 生成只有聚合计数与覆盖范围的记录 | `SamplingReport`（轮次计数、忙/闲/拦下数、按房间合并的覆盖区段），`to_dict()/to_json()` 不含逐条样本、时刻点、人名或主题 |
| 超出用途的申请不应留下单房轨迹 | `admit()` 对无有效许可的用途抛 `UnauthorizedApplication`，只写不含房间的 `AccessDenial`，不建班次/样本/在途请求 |
| 正常一次抽查须有真实采样 | `run_spot_check()` 逐点读真实排程；`SamplingReport.real_sampling` 要求 `recorded>0`，场馆全撤时一轮 0 样本被明确标为非有效抽查 |
| 先仅变预约生效时间，再保持排期只改可用场馆，同一入口观察采不采、记几个 | `sampling_demo.run_stage_time_only`（10:00→11:00 后同一计划 B@10:15 由忙变闲）与 `run_stage_venue_only`（合规场馆收窄为 A 后同计划只记 1 个 A 房样本，B 位置 `room-not-compliant` 拦下） |
| 最后一轮只剩一个样本位，设备遇到发出后才到的改约 | `SampleAttempt` + `send_attempt/commit_attempt`：提交时以收到更新后的时刻重新 `authorize_slot` |
| 馆方允许对已签出的少量抽样窗限制预约改入；同楼另有合格空房 | `BookingEngine.add_blocked_window/release_blocked_windows`（窗锁进入冲突口径但不是真实占用、不进外借日历）；改入被原接口 `BookingError` 拒绝后改约到接待室A 成功 |
| 先订出足以维持一轮的许可窗口，或写每个新样本前确认预约侧授权 | 两层都落地：终轮前锁 B 16:00–17:00（策略一）；每次写入/在途提交都重读最新许可与授权（策略二） |
| 已合法采得的部分怎样续用 | 许可 v2 只向前生效：R1/R2 的 3 个样本在 v1 下合法取得，冻结为 `Sample` 继续计入当班聚合，不回删 |
| 何时换合规房间 | 在途 B@16:15 被迟到 v2 的保密 blackout 拒写、且预算仅剩 1 位时，恢复轮次并把该位置改到当前许可仍开放、场馆合规的接待室A@16:15；该点读到改约 X 落入 A 后的真实“忙” |
| 迟到许可更新下避免在保密窗留逐条占用痕迹 | v2 把 B 16–17 改为 blackout（保密优先于采样窗）；在途写被拒、不产生 `Sample`，排队/候选位置不再落盘；报告覆盖范围不含 B 16–17 区段 |

终轮情节的确定性结果（`python3 sampling.py` 自检全部 ✔）：

- 前两轮实记 3 个样本（A@09:15 忙、B@09:15 闲、B@14:30 忙），预算 4 用 3、剩 1；
- B 16–17 窗锁使改约 X（B 14–15）改入 B 16–17 被拒，转改接待室A 16–17 成功；
- 迟到许可 v2 把 B 16–17 列为保密面谈窗；已发出的 B@16:15 在写入前确认中以
  `blackout-window` 拒写，保密窗内 0 条样本、聚合覆盖无该窗；
- 最后一位切换到接待室A@16:15，实记 1 个“忙”样本（许可 v2）；
- 当班合计 **4 个有效样本（3 忙 1 闲）**，预算用尽；对外 JSON 只有计数与
  `接待室A 09–10 / 16–17`、`接待室B 09–10 / 14–15` 四段覆盖。
  即题面之问的答案：**仍能完成的是当天最后一轮 R3——换房到同楼合规空房
  接待室A 后完成。**

## D2/D3 缺陷修复（`known_issues/` 两个复现脚本现已通过）

- **D2 二次改时沿用旧日期**：原实现对同一 `RECURRENCE-ID` 每次追加一份
  `Override`，而 `Series.override_for()` 返回第一份，第二次改时不生效。
  现在 `BookingEngine.reschedule_instance()` 按原实例 **upsert 最新例外**
  （`Series.upsert_override()`，`SEQUENCE` 递增），`override_for()` 对重复
  例外取 `SEQUENCE` 最大者；每次接受仍各留一条 append-only `Receipt`。
  外借匿名区段与 `room_busy/schedule_busy` 因此始终跟随最近接受的时间。
- **D3 改房不进公开占用**：`Override` 新增 `room`（目标 `Room`），
  `InternalArchive.all_occupancy()` 经 `Override.effective_room()` 取房，
  iCalendar 写出/读回 `LOCATION` 一并往返；二次只改时间时保留当前目标房。
- 冲突判定对同一实例的当前生效区间做自排除，避免二次改约被自己的旧区间误拒；
  全部既有 18 个测试与 5 个 D2/D3 回归测试保持通过，demo 落盘的 5 份
  ICS 与初始材料逐字节一致。

## 目录

```
caldesk/
  time_utils.py        时区、夏令时 VTIMEZONE、WEEKLY 展开、RFC5545 折行
  ical.py              iCalendar 读取（RRULE/例外/取消/EXDATE）与写出
  model.py             Room / Series / Override（含改房）/ Receipt / InternalArchive
  booking.py           占用冲突、改约权（最新例外 upsert）、报价锁定、
                       原子两场预订、抽样窗锁 BlockedWindow
  external.py          外借匿名连续区段日历与防泄露自检
  policy.py            周期/临时改约代价与报价
  notices.py           外借日历更新通知板
  sampling.py          匿名忙闲采样：许可台账、研究授权/预算、采样服务、聚合记录
  sampling_demo.py      采样情节同一入口（时间对照/场馆对照/终轮竞争）
  scenario.py          题面完整情节
tests/                  38 个测试，覆盖原有每一条 + D2/D3 回归 + 采样全套
known_issues/          rebook.py（D2）、room.py（D3）复现脚本，现均通过
sampling.py            采样情节的仓库根入口（python3 sampling.py）
sampling_output/       运行 sample 后落盘的 sampling_report.json（仅聚合）
                       与 sampling_campaign.txt（自检脚本输出）
sample_calendars/     demo 落盘的 5 份 ICS
```

## 设计要点

1. **信息边界**：引擎只持有房间忙闲与 owner 判定，外借器写出前做
   `assert_leaks_no_private_data` 自检（人名、标题、RRULE、ATTENDEE、
   RECURRENCE-ID 一律不得出现）。
2. **不可分辨性**：外借 UID = `sha256(房间|UTC起|UTC止)`，与馆内 UID、
   客人、标题无关；相同占用输入必然产生逐字节相同的外借件。
3. **时间语义**：内部一律本地挂钟时间 + 固定时区，写出时才转 UTC，
   因此夏令时切换后“每周三 10 点”仍是本地 10 点。
4. **原子性**：两场口译请求先暂存、全部成功才落地；失败时口译员占用
   与房间预订一起回滚。
