# 疑点追踪与班级复课单

本服务在既有盲文乐谱跨制式对照之上新增两块能力：

1. **按“疑点段（episode）”修复疑点追踪**：同一处多义只要在连续版号上持续存在，
   无论校对员每版是否都查过、查了几次，都只记一次；中间有一版读清后再次多义，
   才另记一次复发。
2. **为停用讲义的班级签发复课单**：在两份可能的更正来信（A/B）与揭晓日约束下，
   当场求出可兑现的 `(班数, 学生数)` Pareto 搭配，每个未被支配的搭配都附逐日印次凭据，
   并给出两种来信各自可用的逐日包号；随后支持送印台账、来信揭晓改排、
   老师阅览凭条（读法锁定）与对账。

## 疑点身份

一处疑点由四个坐标唯一认定，对应既有报告里的 location：

```text
{scope}/{language}/{context}/{key_kind}/{value}
```

- `scope`：谱集（如 `spanish-score`）；
- `language`：语种（`es`/`en`/`fr`）；
- `context`：谱位/语境（`pitch`/`duration`/`rest`/`accent`）；
- `key_kind`：`cells`（六点盲文短串）或 `label`（折叠大小写与重音的词名）；
- `value`：盲文单元或词名。

`track-recurring-findings` 仍返回既有字段（`report_count`、
`observations[].location/first_generation/last_generation/unresolved` 等），
但 `observations[].occurrences` 改为**疑点段数**；另返回：

- `episode_count`：各身份疑点段总数；
- `observations[].episode_count`、`observations[].episodes[]`：
  每段的 `start_generation/end_generation`（版号起止）、
  `start_edition/end_edition`（源版标识）、`generations`、
  `checked_generations`、`missed_generations`、`open`（至今未好）、
  `status`（`ongoing`/`resolved`）、`recurrence`（是否复发段）；
- `resumption_entry.action = issue-resumption-order`：值班员开复课单的入口动作。

按版号回读每次起止用 `read-doubt-episodes`（别名 `track-doubt-episodes`、
`doubt-episode-history`），入参 `scope` 与可选 `location`/`identity`、
`from_generation`、`to_generation`；响应含每个版的 `ambiguous/meanings/checked`。
未留检查报告的版号会从已发布译表逐代重算（“漏查的版也算”）。

## 复课单输入

主动作 `issue-resumption-order`（别名 `open-resumption-order`、
`create-resumption-order`、`sign-resumption-order`、`open-class-resumption` 等）。
`preview-correction-letters`（别名 `preview-resumption-plan`）只计算不落库。

```json
{
  "order_id": "RO-20261211-01",
  "scope": "spanish-score",
  "today": "2026-12-11",
  "days": ["2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15"],
  "reveal_date": "2026-12-12",
  "letters": {
    "A": ["pkg-a1"],
    "B": ["pkg-b1"]
  },
  "packages": [
    {
      "package_id": "pkg-today-24",
      "revision": 3,
      "letters": ["A", "B"],
      "release_date": "2026-12-11",
      "clears": [{"location": "es/pitch/cells/⠙", "meaning": "pitch-d"}],
      "entries": [ /* 可选：与 stage-music-crosswalk 相同的源行；送印时会真实发布新译表代 */ ]
    }
  ],
  "classes": [
    {
      "class_id": "c24",
      "students": 24,
      "start_date": "2026-12-12",
      "end_date": "2026-12-15",
      "suspended_editions": [1, 2, 3, 4],
      "spots": [
        {"position": "pitch", "language": "es", "cells": "⠙", "max_encounters": 1}
      ]
    }
  ],
  "prefer": "students",
  "choose": ["c24"]
}
```

规模上限（与验收一致）：最多 **6 个包、5 个打印日、6 个班、每班 4 处疑点**。
日期均为 `YYYY-MM-DD`；`suspended_editions` 可填发布代整数或已投影的源版 `edition`。
字段名兼容常见别名（`headcount/students`、`max_encounters/tolerance`、
`position/context`、`cells/braille/token`、`label/word` 等）。

### 业务规则

- 每个打印日至多送印一包（也可空一天）；每包在一单内至多印一次；
  包按 `revision`（现有译表修订号）生效，带 `entries`/`edition` 的包送印时走
  既有的修订栅栏投影，产生新的 `generation`，查询接口立即读到新译表。
- 来信中的包默认最早可送印日为 `reveal_date` 早上；公共现货包可用
  `release_date`/`common:true` 提前。
- 班级在 `start_date..end_date`（或显式 `course_days`）的每个上课日，
  每个所需符号在当日有效译表下必须恰好一个含义。
- 每处谱位容忍的疑点“次数”按疑点段计：与该班 `suspended_editions`
  版号区间相交的每段算一次，跨停用日的同一段不拆分、不重复。
- 求解器枚举两种来信各自的合法逐日序列；揭晓前的公共前缀必须逐包相同；
  签发的班级组必须在 A、B 两套余程下都可兑现。
- 输出 `frontier`（别名 `combinations/pareto_frontier/options/arrangements`）
  是全部未被支配的 `(class_count, student_count)` 搭配；每项含
  `print_evidence`/`schedules`（A/B 逐日包号与印次）。`signed` 为本次签发组：
  可用 `choose`（班级 id 列表或 `classes=k,students=s` 键）指定，
  否则按 `prefer`（默认 `students`，可选 `classes`）选一个前沿点。
- 同一 `order_id` 重复提交同规格返回原单（`created:false`）；
  同号不同规格返回 409 `order_conflict`。

## 送印与对账

- `print-correction-package`（别名 `print-package`、`record-package-print` 等）：
  入参 `order_id`、`package_id` 与 `day_index`/`date`（只给包号时按单上排期定位）、
  可选 `operator`、`request_id`。
  - 同包或同日重复提交返回已记录行（`created:false, already_printed:true`），
    不重复出版；同日不同包返回 409 `day_already_printed`；
  - 未到释放日 409 `package_not_released`；与单上当日包号不符 409
    `schedule_mismatch`；两来信在揭晓日安排分歧且尚未揭晓时 409 `awaiting_reveal`；
  - 两人并发提交由 `BEGIN IMMEDIATE` 事务、`(order_id,package_id)` 主键与
    `(order_id,day_index)` 唯一索引兜底；HTTP `Idempotency-Key` 对写动作启用
    回执重放，重试不重复出版。
  - 响应含 `print` 台账行、真实 `generation/revision` 与 `reconciliation`
    （译表代、当日已印包、排期对齐、已签班级保证、`ok/mismatches`）。
- `reconcile-resumption-order`（别名 `verify-resumption-order`）单独对账。
- `read-resumption-order`（别名 `get-resumption-order` 等）返回：
  签发时不可变的 `frontier`/`signed`/`plans`/`original_plans`（两份安排）、
  `prints`、`readings`、`revealed_letter`、`remaining_plan`、
  `next_printable`（同一单号接下来实际可印的包）与当前 `table_generation`。
  读动作走无写预留的只读路径，送印提交期间仍可读取同一版的单与译表。
- `list-resumption-orders` 列单。

## 来信揭晓与读法锁定

- `record-class-reading`（别名 `record-reading-slip` 等）：老师在本班阅览凭条上
  记录某日某谱位实际读到的含义（`meaning`，如 `pitch-d` 或词名）。
  同一 `(order,class,date,location)` 的凭条不可改成另一含义（409 `reading_conflict`）。
  响应的 `pin_preservation` 立即按签发时 A/B 两套安排检查该读法能否保留。
- `reveal-correction-letter`（别名 `reveal-correction-notice` 等）：记录到来的是
  `A` 或 `B`（重复同信幂等；另一封信 409 `letter_already_revealed`），随后在
  已印日/已印包固定、阅读凭条锁定的约束下重排剩余日子，结果存为
  `remaining_plan`：`daily_packages`、`schedule`、`continued_class_ids`、
  `closed_early`（实在无法在两套余程/整包约束下保住读法或唯一性的班，
  提前签闭并给出聚合原因）、`pin_checks`。
- `replan-resumption-order` 可在揭晓后再次重排；已印日子与已签班级的原课照原单兑现，
  原单中的两份签发安排永不被覆盖。
- `select-resumption-combo` 允许在任何送印前改选前沿上的另一搭配（送印后 409
  `order_already_printing`）。

## CLI / HTTP 示例

```sh
python3 -m service --db state/ro.sqlite3 issue-resumption-order \
  --input fixtures/resumption-order.json
python3 -m service --db state/ro.sqlite3 read-resumption-order \
  --json '{"order_id":"RO-CANON-FIXTURE"}'
python3 -m service --db state/ro.sqlite3 track-recurring-findings \
  --json '{"scope":"spanish-score"}'
python3 -m service --db state/ro.sqlite3 demo \
  --scenario fixtures/resumption-scenario.json
```

HTTP 侧所有动作同为 `POST /v1/actions/{action}`，写动作可用
`Idempotency-Key` 头重试；详见 [API.md](API.md) 与
[端到端场景](SCENARIO.md)（`fixtures/resumption-scenario.json` 覆盖四版疑点段、
开单、送印、凭条、揭晓、冲突来信与对账）。

## 性能验收口径

最大规模单（6 包 / 5 天 / 6 班 / 每班 4 处）下，两名校对员各回读 20 次
`read-resumption-order`（共 40 次），在并发送印与译表查询同时进行时，
P95 延迟应不超过 80 毫秒；回归测试
`tests/test_resumption.py::HttpAndPerformance::test_forty_order_reads_p95_under_80ms_while_printing`
在本机实测 P95 约 10–25 毫秒。
