# 区青少年中心 · 乐器课同楼层排课与噪声校核 HTTP 服务

一个仅使用 Python 标准库的本地 HTTP 服务，用于：

- 接纳已确定的乐器课程，并联合所有已接纳课程生成可执行排法；
- 按**有向房间对 + 门状态**登记整数线性声能传递系数；
- 用精确有理数求和校核相邻课程噪声，而不是用浮点数近似；
- 锚定值班员已确认的实际开课、转场、下课记录；
- 在教室管理员提交新实测隔音报告后，作废旧的未开始排法、保留并展示既有违规时段；
- 返回可执行新方案，或返回无方案原因、需要换房的正在进行课程与候选房间；
- **移动器材（电钢琴）配送**：器材编号/类型/初始教室登记，有向搬运路线，
  练习阶段注明移动器材需求，联合排法给出每件器材的使用链与配送单，
  现场按当前指令出发确认/签收，开课确认锚定计划指定且已到房的器材；
- **按学员实际练习分钟结算课费**：学期账期、固定单价与补助、老师在场区间整组登记/更正、
  家庭学期补助跨期再分配、每家庭每账期不可变原账单与当时依据、当前核定与费用变化对账、
  分次实收与引用原收款的原路退款及余额约束；
- 用线程锁 + 原子 JSON 持久化保证两个站点并发确认时记录一致。

没有外部服务、数据库或第三方 Python 依赖。

## 启动

```bash
cd /workspace
python3 server.py --host 127.0.0.1 --port 8080
```

也可以：

```bash
python3 -m music_scheduler --port 8080
# 或
python3 run_server.py --port 8080
```

状态文件默认是 `/workspace/data/state.json`，可用环境变量覆盖：

```bash
MUSIC_CENTER_STATE=/tmp/music-state.json python3 /workspace/server.py --port 8080
```

启动后查看接口目录：

```bash
curl http://127.0.0.1:8080/api
curl http://127.0.0.1:8080/health
```

运行测试：

```bash
cd /workspace
python3 -m unittest discover -s tests -v
```

## 时间与声学模型

- 所有调度计算使用整数分钟，区间采用半开区间 `[start, end)`；边界相接不算重叠。
  API 边界也接受 `"HH:MM"`（按当日分钟）和 ISO-8601 时间（朴素时间按 UTC 处理），
  进入领域模型前会转换为整数分钟。
- 服务有一个可设置的模拟时钟：`GET/POST /api/clock`。未设置时使用系统 Unix 分钟。
- 课程的 `window_start/window_end`、阶段时长、实际确认时间都使用同一分钟坐标。
- 声源等级 `max_source_level` 是非负整数线性声能单位。
- 有向房间对的传递系数是精确有理数，例如 `"1/100"`、`[1, 200]` 或
  `{"numerator": 1, "denominator": 200}`。
- 对接收房间 `R`，某一时刻的外声为：

```text
external(R) = Σ source_level(C) × transfer(source_room(C) -> R, door_state, time)
```

- 该值必须 `<= phase.max_external_noise`。比较和求和全部使用 `fractions.Fraction`。
- 只校核：
  - 已接纳且进入方案的课程练习阶段；
  - 已由值班员确认的实际练习阶段；
  - 已登记的有向相邻/房间对传递路径。
- 背景声、没有课程活动的房间、未登记传递路径不参与计算。
- 同一房间的两个练习段不能时间重叠。

门是有状态对象；同一物理门的两个方向可以分别登记 `closed_transfer` 和
`open_transfer`。门状态确认会追加不可变事件，并按事件时间参与声学时间线。

## 主要工作流

### 1. 设置模拟时钟（可选但推荐用于复现）

```bash
curl -X POST http://127.0.0.1:8080/api/clock \
  -H 'Content-Type: application/json' \
  -d '{"now": 1000}'
```

### 2. 登记房间和有向遮声关系

```bash
curl -X POST http://127.0.0.1:8080/api/rooms \
  -H 'Content-Type: application/json' \
  -d '{"id":"R-A","name":"A琴房","equipment_types":["piano","violin"]}'

curl -X POST http://127.0.0.1:8080/api/rooms \
  -H 'Content-Type: application/json' \
  -d '{"id":"R-B","name":"B小提琴房","equipment_types":["violin"]}'

curl -X POST http://127.0.0.1:8080/api/room-pairs \
  -H 'Content-Type: application/json' \
  -d '{
    "room_a_id":"R-A", "room_b_id":"R-B", "door_id":"D-AB",
    "travel_minutes": 2,
    "directed": [
      {"source_room_id":"R-A","target_room_id":"R-B",
       "closed_transfer":"1/100","open_transfer":"1/10"},
      {"source_room_id":"R-B","target_room_id":"R-A",
       "closed_transfer":"1/200","open_transfer":"1/20"}
    ]
  }'
```

也可以分别调用：

- `POST /api/doors`
- `POST /api/acoustic-links`

### 3. 接纳新课

`POST /api/courses` 默认接纳课程，并立即为所有已接纳课程求解一次联合方案。

```bash
curl -X POST http://127.0.0.1:8080/api/courses \
  -H 'Content-Type: application/json' \
  -d '{
    "id":"C-VIOLIN",
    "name":"小提琴课",
    "window_start":1000,
    "window_end":1200,
    "equipment_type":"violin",
    "reachable_room_ids":["R-B","R-A"],
    "max_source_level":70,
    "transition_minutes":5,
    "phases":[
      {"name":"音阶","duration_minutes":30,"max_external_noise":5,
       "transition_allowed":true},
      {"name":"合奏","duration_minutes":35,"max_external_noise":10,
       "transition_allowed":false}
    ]
  }'
```

如果课程只有一个阶段，也可以直接给顶层 `duration_minutes` 和
`max_external_noise`。

响应中的关键字段：

- `course`：已接纳课程；顶层也展开课程字段，方便直接读取 `id`；
- `plan.status`：`executable` 或 `infeasible`；
- `plan.assignments`：所有课程阶段的房间、起止分钟、`planned/actual` 状态；
- `plan.existing_violations`：已确认实际练习中已经发生的违规时段；
- `plan.required_relocations`：可执行方案要求的换房，或无方案时必须处理的换房；
- `plan.relocation_advice`：每个正在进行课程在下一边界的候选房间、最短转场时间和原因；
- `plan.reasons`：不可行原因及候选冲突明细。

不想在创建时自动求解可传 `"auto_plan": false`，之后调用：

```bash
curl -X POST http://127.0.0.1:8080/api/plans/generate \
  -H 'Content-Type: application/json' \
  -d '{"now":1000}'
```

别名：`POST /api/plans`、`POST /api/plans/solve`、`POST /api/schedule`。

### 4. 两个站点并发确认门状态和实际开课

门状态：

```bash
curl -X POST http://127.0.0.1:8080/api/doors/D-AB/confirm \
  -H 'Content-Type: application/json' \
  -d '{
    "state":"open",
    "at_minute":1000,
    "station_id":"station-door",
    "request_id":"door-DAB-open-001"
  }'
```

实际开课必须由值班员确认到房；计划本身永远不会自动变成“正在上”：

```bash
curl -X POST http://127.0.0.1:8080/api/courses/C-VIOLIN/confirm-start \
  -H 'Content-Type: application/json' \
  -d '{
    "room_id":"R-B",
    "at_minute":1000,
    "station_id":"station-start",
    "request_id":"start-C-VIOLIN-001"
  }'
```

支持 `Idempotency-Key` 请求头，或在 body 中传 `request_id`。相同键和相同
body 的并发/重试只产生一条业务记录；相同键复用不同 body 返回 `409`。

重复确认同一阶段开课会返回 `409 START_ALREADY_CONFIRMED`，不会创建第二条
实际记录。门确认支持 `expected_version` 做乐观并发检查。

### 5. 阶段边界转场和下课

只有前一阶段声明 `transition_allowed: true` 时，才允许在该边界换房。换房时
实际到达时间必须满足课程 `transition_minutes` 与房间对 `travel_minutes`
的较大值：

```bash
curl -X POST http://127.0.0.1:8080/api/courses/C-VIOLIN/confirm-transition \
  -H 'Content-Type: application/json' \
  -d '{
    "from_phase_index":0,
    "to_phase_index":1,
    "to_room_id":"R-A",
    "arrived_at":1035,
    "station_id":"station-transition",
    "request_id":"move-C-VIOLIN-001"
  }'

curl -X POST http://127.0.0.1:8080/api/courses/C-VIOLIN/confirm-end \
  -H 'Content-Type: application/json' \
  -d '{"phase_index":1,"ended_at":1070,"station_id":"station-end"}'
```

转场确认会把上一实际阶段标记完成，并创建下一阶段的实际记录。即使噪声校核
发现违规，实际事实仍会保留并在响应中返回违规时段；工作流硬校验主要阻止
非法边界、不足转场时间和同一房间实际占用冲突。

### 6. 管理员报告新的实测隔音

```bash
curl -X POST http://127.0.0.1:8080/api/compliance-reports \
  -H 'Content-Type: application/json' \
  -d '{
    "id":"RPT-2026-12-05-01",
    "effective_at":1000,
    "station_id":"admin-room-manager",
    "note":"C->B 关门实测隔音下降",
    "entries":[
      {
        "source_room_id":"R-C",
        "target_room_id":"R-B",
        "door_state":"closed",
        "transfer":"1/2"
      }
    ]
  }'
```

报告处理会：

1. 保存不可变报告和带生效时间的有理系数变更；
2. 从 `effective_at` 起重新校核所有已确认实际练习，生成违规时段记录；
3. 将仍为 `executable` 且包含未开始阶段、在新模型下失效的旧方案标记为
   `invalidated`，保留原方案和失效明细；
4. 立即联合所有课程和不可移动实际锚点重新求解，返回新的 `plan`。

如果固定实际课程之间已经违规，新求解器不会试图抹掉事实：

- `existing_violations` 保留固定实际段之间的既有违规；
- 新安排不能给已违规的固定接收课增加任何正声能；
- 新的计划接收阶段必须满足容差；
- 若无法安排后续部分，返回 `infeasible`、`reasons` 和换房建议。

复核旧报告：

```bash
curl http://127.0.0.1:8080/api/compliance-reports
curl http://127.0.0.1:8080/api/compliance-reports/RPT-2026-12-05-01
curl http://127.0.0.1:8080/api/violations
curl http://127.0.0.1:8080/api/plans
curl http://127.0.0.1:8080/api/plans/latest
curl http://127.0.0.1:8080/api/plans/{plan_id}
```

## 移动器材配送（电钢琴）

中心购入可在教室间搬运的电钢琴后，排课服务在声学模型之上增加器材物流子系统
（`music_scheduler/logistics.py`）。所有时间仍是整数分钟、左闭右开区间。

### 复跑示例（推荐先跑）

```bash
cd /workspace
python3 examples/logistics_demo.py
# 或保留状态文件以便用 curl 复查：
python3 examples/logistics_demo.py --state /tmp/logistics-demo-state.json
```

示例在进程内启动真实 HTTP 服务（临时状态、随机端口），用 HTTP 走完
“原声学排法因配送时间调整 → 开课/下课确认 → 同一分钟发出配送 → 重新排课后
按原编号原目的地签收 → 用该器材开课 → 逾期器材暂不纳入排法 → 转场间隙配送 →
请求号幂等与重启续办”的完整故事，共 66 项断言，退出码 0 表示全部通过。
对应测试在 `tests/test_logistics.py`。

### 业务规则（与实现一一对应）

1. **器材登记**：`POST /api/equipment` 登记每件器材的唯一编号、类型和初始所在教室；
   器材运行时状态（`idle` 在某一教室 / `in_transit` 在途 / `in_use` 在用）只由
   现场确认改变，排课求解从不改写它。
2. **搬运路线**：`POST /api/transport-routes` 登记**有向**教室对的最短搬运分钟数；
   未登记的跨房路线不可用于排法（同房间等待不需要路线）。重复登记同一方向即更新。
3. **阶段器材需求**：课程阶段可注明 `mobile_equipment_type`。该需求只能由实物器材
   满足——房间的固定设备清单（`equipment_types`）不能代替；没有注明的阶段按原规则
   办理。课程的 `equipment_type`（固定设备要求）现在可省略，省略时房间域只按
   可到达房间与其余既有约束过滤。
4. **联合排法**：生成可执行排法时，求解器同时给出
   - `equipment_assignments`：每个需器材阶段用哪一件（含在用阶段的实际锚点）；
   - `deliveries`：使用之间需要执行的配送单（编号、起讫房间、计划出发/到达、
     搬运分钟、服务的课程阶段）。
   器材可以在房间等待；跨房必须有对应的已登记直接搬运时间；同一件在预计使用和
   搬运期间不能另作他用；后一段承接前一段结束时所在房间。声学可行但配不出器材的
   排法不会直接判无解——搜索会继续回溯，直到找到同时满足教室与器材条件的排法。
   无法安排时 `reasons` 点名被挡住的阶段（`NO_USABLE_MOBILE_EQUIPMENT` /
   `EQUIPMENT_ASSIGNMENT_FAILED` 及每件器材的失败原因）；`search_exhausted` 区分
   “搜索耗尽已证实无解”与 `SEARCH_LIMIT_REACHED`（达到节点上限，尚未证实）。
5. **配送执行**：
   - 出发确认（`POST /api/deliveries/{id}/depart`）只能依据**仍可执行的当前指令**
     （最新可执行方案中的未发出配送单），且器材当时空闲、确实在起点；
   - 出发后器材进入在途；只有对这笔配送确认签收才算到达；
   - 签收时间不得早于**实际出发 + 搬运分钟数**（否则 `DELIVERY_SIGN_TOO_EARLY`）；
   - 重新排课替换所有未发出的指令（旧指令变为 `superseded`，再发出返回
     `DELIVERY_INSTRUCTION_STALE`）；**已出发的配送仍按原编号和原目的地签收**；
   - 计划可按尚未到期的预计到达/预计练习结束时间安排后续使用；到期仍未签收或
     未结束的器材**暂不可纳入新排法**（查询中 `overdue=true`），确认事实后恢复。
6. **开课与转场**：实际开课或转场开始新阶段时，必须确认使用**计划指定且已到房的
   空闲器材**（`EQUIPMENT_PLAN_MISMATCH` / `EQUIPMENT_NOT_IDLE` /
   `EQUIPMENT_NOT_IN_ROOM` / `NO_CURRENT_EQUIPMENT_ASSIGNMENT`）。阶段结束才释放
   器材。值班员可以先确认上一阶段实际结束（`confirm-end` 带
   `"end_phase_only": true`，课程不结束），在转场间隙办理配送，再用
   `confirm-transition` 确认下一阶段到房。课时结算继续使用实际阶段起止，不受影响。
7. **器材动作时间**：器材的现场动作按该件的确认时间向前登记
   （`EQUIPMENT_ACTION_REGRESSES` 拒绝倒退）；同一分钟可先结束使用或签收，
   再发生下一次动作（先释放、后出发可以同分钟）。
8. **并发与请求号**：排课发布、配送和开课确认共用同一把可重入锁与同一份原子
   JSON 状态——两处不会同时取得同一件器材，旧方案也不会覆盖已确认的状态。
   涉及器材的现场操作带 `request_id`（或 `Idempotency-Key` 头）支持重送：
   同号同内容返回首次成功结果，同号换内容返回 `409 IDEMPOTENCY_KEY_REUSED`，
   幂等记录持久化，重启后仍可继续办理。

### 器材 HTTP 路由

见上文“主要 HTTP 路由”表中的 `/api/equipment`、`/api/transport-routes`、
`/api/deliveries` 各条。典型查询：

```bash
curl http://127.0.0.1:8080/api/deliveries/current        # 当前可执行指令 + 在途配送
curl http://127.0.0.1:8080/api/equipment/EP-1            # 器材位置/占用/逾期/事件流
curl "http://127.0.0.1:8080/api/deliveries?equipment_id=EP-1"  # 该件配送台账
```

## 内置演示模型

```bash
curl -X POST http://127.0.0.1:8080/api/demo/seed \
  -H 'Content-Type: application/json' \
  -d '{"base_minute":1000,"reset":true}'
```

它会建立 A/B/C 三个房间、两个有向门对、三门课程，并返回初始可执行方案。
测试 `tests/test_service.py` 包含“新报告导致实际违规 → 旧方案作废 → 新方案
避开 loud block”的完整场景，以及两个 HTTP 站点并发确认的测试。

## 主要 HTTP 路由

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 |
| GET | `/api` | 接口目录 |
| GET/POST | `/api/clock` | 读取/设置模拟分钟 |
| POST | `/api/demo/seed` | 装载本地演示模型 |
| GET/POST | `/api/rooms` | 房间列表/创建 |
| GET/PATCH | `/api/rooms/{id}` | 房间详情/更新 |
| GET/POST | `/api/doors` | 门列表/创建 |
| GET | `/api/doors/{id}` | 门及事件 |
| POST | `/api/doors/{id}/confirm` | 站点确认门状态 |
| GET/POST | `/api/acoustic-links` | 有向声学传递链接 |
| POST | `/api/room-pairs` | 一次创建门和两个方向链接 |
| GET/POST | `/api/compliance-reports` | 旧报告列表/新实测报告 |
| GET | `/api/compliance-reports/{id}` | 复核报告及关联记录 |
| GET | `/api/violations` | 当前违规和历史违规记录 |
| GET/POST | `/api/courses` | 课程列表/接纳并求解 |
| GET | `/api/courses/{id}` | 课程、实际记录和事件 |
| POST | `/api/courses/{id}/accept` | 接纳草稿课程并求解 |
| POST | `/api/courses/{id}/cancel` | 取消未开始课程 |
| POST | `/api/courses/{id}/confirm-start` | 确认实际开课到房 |
| POST | `/api/courses/{id}/confirm-transition` | 确认阶段边界转场/到新房间 |
| POST | `/api/courses/{id}/confirm-end` | 确认下课 |
| POST | `/api/plans/generate` | 联合求解并持久化新方案 |
| GET | `/api/plans` | 方案历史 |
| GET | `/api/plans/latest` | 最新可执行方案（`?status=infeasible` 看最近求解） |
| GET | `/api/plans/{id}` | 方案详情 |
| POST | `/api/plans/{id}/validate` | 用当前模型重新校验旧方案 |
| GET | `/api/relocations/required` | 最新方案中的换房事项 |
| GET/POST | `/api/equipment` | 移动器材列表（含位置/占用）/登记器材 |
| GET | `/api/equipment/{id}` | 器材详情：状态、当前配送/使用、事件流 |
| GET/POST | `/api/transport-routes` | 有向搬运路线列表/登记（重复登记即更新分钟数） |
| GET | `/api/deliveries` | 配送台账（`?status=&equipment_id=&plan_id=`） |
| GET | `/api/deliveries/current` | 当前可执行指令 + 在途配送 |
| GET | `/api/deliveries/{id}` | 配送单详情 |
| POST | `/api/deliveries/{id}/depart` | 出发确认（别名 `/dispatch`） |
| POST | `/api/deliveries/{id}/sign` | 签收确认（别名 `/receive`） |

实际确认还有 `/api/classes/{id}/start|transition|end` 别名，以及
`/api/courses/{id}/start|transition|end` 别名。

## 课费结算（按学员实际练习分钟）

服务在排课/确认模型之上增加了完整的学期课费结算子系统（`music_scheduler/billing.py`），
全部金额使用**整数分**（单价为正整数），全部时间使用**整数分钟**与左闭右开区间
`[start, end)`，不使用浮点数记账。

### 复跑示例（推荐先跑）

```bash
cd /workspace
python3 examples/billing_demo.py
# 或保留状态文件以便用 curl 复查：
python3 examples/billing_demo.py --state /tmp/billing-demo-state.json
```

示例在进程内启动真实 HTTP 服务（临时状态、随机端口），用 HTTP 走完
“两期账单 → 收清 → 重启 → 更正前一期出勤 → 第二期因补助跨期再分配出现退款余额
→ 原路退款结清 → 约束拒绝与请求号幂等”的完整故事，共 39 项断言，退出码 0 表示全部通过。
对应测试在 `tests/test_billing.py`（含 `tests/test_billing.ExampleScriptTests` 会子进程复跑该示例）。

### 业务规则（与实现一一对应）

1. **学期账期**：`billing_periods` 是若干互不重叠的 `[start, end)` 区间；重叠登记返回
   `PERIOD_OVERLAPS`。
2. **开学固定登记**：
   - `price-book`：每门课程的每分钟单价 `unit_price_cents`（正整数分）与是否可享补助
     `subsidy_eligible`；之后更新会保留 `billing_price_changes` 版本历史；
   - `families`：家庭与整个学期共用的补助额 `subsidy_cents`（非负整数分，可为 0）；
   - `students`：学员及其归属家庭；
   - `enrollments`：学员报名课程（可选 `subsidy_eligible=false` 对单个报名取消补助资格）。
3. **阶段事实**：计费阶段必须存在值班员确认的开始与结束（`phase_actuals` 的
   `started_at`/`ended_at`；`confirm-transition` 会把前一阶段在边界置为已结束）。
   只有开始没有结束的阶段视为待确认，暂不计费（对账/评估里给出
   `STAGE_END_NOT_CONFIRMED` 等跳过原因）。
4. **在场区间组**：`POST /api/billing/attendance` 按
   `(student_id, course_id, phase_index)` 登记**一整组**区间；同一自然键再次写入即
   整组更正（`revision` 递增并保留 `history`）；`intervals: []` 表示撤回出勤。
   计费用量 = 登记区间**并集** ∩ 该阶段实际起止 `[started_at, ended_at)`，
   再按账期边界切分；落在所有账期之外的分钟不计费（`coverage.outside_period_minutes`）。
5. **补助分配（学期、家庭全局）**：符合补助条件的收费片段按
   `(start 升序, course_id 升序, phase_index 升序, student_id 升序)` 排序；
   每片段抵扣 `min(家庭剩余补助, 片段课费)`，课费扣除补助后为应收。更正出勤后整学期
   重新分配，补助可以在账期之间移动——这正是“前一期更正 → 第二期产生退款余额”的机制。
6. **原账单**：账期结束（业务时钟 `now >= period.end`）后，可为每个家庭×账期出具
   **一张不可变原账单**（重复出具返回 `BILL_ALREADY_ISSUED`）。账单快照包含当期片段、
   全局补助分配轨迹 `subsidy_allocation`、当时出勤区间/阶段跨度/价格/各组 revision 等
   全部依据；之后的任何更正都不会改写原账单。
7. **当前核定与对账**：`GET /api/billing/assessment` 按当前证据重新核定所有家庭×账期；
   `GET /api/billing/bills/{id}/reconciliation` 返回原账单快照、当前合计、差值
   （分钟/原价/补助/核定课费）、关联出勤与价格变化清单（家庭范围，因此前一期的更正会
   出现在第二期账单的 `changes` 里）、收退款汇总与当前余额。
8. **收退款（各期分别结算）**：只能对**已出账**的家庭×账期登记款项。
   - `balance = 当前核定课费 − 净实收（收款 − 退款）`；
   - `kind=receipt`：仅当 `balance > 0`，单笔金额不得超过当时余额（否则
     `PAYMENT_EXCEEDS_RECEIVABLE` / `NO_RECEIVABLE_BALANCE`）；
   - `kind=refund`：必须 `source_payment_id` 引用**同一家庭同一期**的一笔原收款；
     仅当 `balance < 0`，单笔退款不得超过当时应退 `−balance`
     （`REFUND_EXCEEDS_REFUNDABLE` / `NO_REFUNDABLE_BALANCE`）；
   - 累计向同一原收款退款不得超过该笔实收（`REFUND_EXCEEDS_SOURCE_RECEIPT`）；
   - 更正出勤保留已发生的收退款与原账单；余额可以由应收反转为应退，再按规则退款结清。
9. **并发与请求号**：所有写操作必须带业务请求号（body `request_id`，或
   `Idempotency-Key` 头）。HTTP 层按 `方法+路径+请求号` 去重：相同请求重送返回首次
   受理结果；同号更换请求体返回 `409 IDEMPOTENCY_KEY_REUSED`。所有计费变更与排课确认
   共用同一把可重入锁和同一份原子 JSON 状态，校验—计算—写入在一个完整业务状态内完成；
   状态文件落盘后重启可继续办账（幂等记录也持久化）。

### 计费 HTTP 路由

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/billing` | 计费子系统概览与计数 |
| GET/POST | `/api/billing/periods` | 账期列表/登记不重叠账期 |
| GET/POST | `/api/billing/families` | 家庭列表/登记（含学期补助额） |
| GET | `/api/billing/families/{family_id}` | 家庭 + 两期评估 + 账单摘要 + 收退款 |
| GET/POST | `/api/billing/students` | 学员列表（`?family_id=`）/登记归属家庭 |
| GET/POST | `/api/billing/enrollments` | 报名列表/登记学员-课程 |
| GET/POST | `/api/billing/price-book` | 课程每分钟单价与补助资格（别名 `/api/billing/course-prices`） |
| GET/POST | `/api/billing/attendance` | 出勤组查询（`?student_id=&course_id=&phase_index=`）/整组登记更正 |
| GET | `/api/billing/assessment` | 当前全量重新核定（`?family_id=&period_id=`） |
| GET | `/api/billing/ledger?family_id=&period_id=` | 单家庭单期台账（原账单+当前+款项+余额） |
| GET/POST | `/api/billing/bills` | 账单列表（过滤） |
| POST | `/api/billing/bills/issue` | 账期结束后出具原账单 |
| GET | `/api/billing/bills/{bill_id}` | 原账单完整快照与当时依据 |
| GET | `/api/billing/bills/{bill_id}/reconciliation` | 原账单 vs 当前核定、费用变化与关联出勤 |
| GET/POST | `/api/billing/payments` | 收退款列表/登记（body `kind=receipt|refund`） |
| POST | `/api/billing/receipts` | 登记实收（等价 `kind=receipt`） |
| POST | `/api/billing/refunds` | 登记原路退款（需 `source_payment_id`） |
| GET | `/api/billing/events` | 计费审计事件流（`?kind=&family_id=`） |

不带 `/api` 前缀的 `/billing/...` 同样可用（与既有别名规则一致）。

### 手工 curl 走查（数字与示例脚本一致）

```bash
# 0) 可选：固定模拟时钟，便于复现
curl -X POST http://127.0.0.1:8080/api/clock -H 'Content-Type: application/json' -d '{"now":990}'

# 1) 房间/课程沿用既有接口（此处省略 /api/rooms 与 /api/courses，详见上文工作流）
# 2) 两个账期、家庭补助 500 分、学员、报名、单价 10 分/分钟且可补助
curl -X POST .../api/billing/periods -H 'Content-Type: application/json' \
  -d '{"id":"P1","start":1000,"end":1060,"request_id":"p1"}'
curl -X POST .../api/billing/periods -H 'Content-Type: application/json' \
  -d '{"id":"P2","start":1060,"end":1120,"request_id":"p2"}'
curl -X POST .../api/billing/families -H 'Content-Type: application/json' \
  -d '{"id":"F-WANG","name":"王家庭","subsidy_cents":500,"request_id":"f"}'
curl -X POST .../api/billing/students -H 'Content-Type: application/json' \
  -d '{"id":"S-MING","name":"王小明","family_id":"F-WANG","request_id":"s"}'
curl -X POST .../api/billing/enrollments -H 'Content-Type: application/json' \
  -d '{"student_id":"S-MING","course_id":"C-PIANO","request_id":"e1"}'
curl -X POST .../api/billing/enrollments -H 'Content-Type: application/json' \
  -d '{"student_id":"S-MING","course_id":"C-VIOLIN","request_id":"e2"}'
curl -X POST .../api/billing/price-book -H 'Content-Type: application/json' \
  -d '{"course_id":"C-PIANO","unit_price_cents":10,"subsidy_eligible":true,"request_id":"pr1"}'
curl -X POST .../api/billing/price-book -H 'Content-Type: application/json' \
  -d '{"course_id":"C-VIOLIN","unit_price_cents":10,"subsidy_eligible":true,"request_id":"pr2"}'

# 3) 值班员确认两阶段起止（详见第 4/5 节），老师登记 60+60 分钟在场区间
curl -X POST .../api/billing/attendance -H 'Content-Type: application/json' \
  -d '{"student_id":"S-MING","course_id":"C-PIANO","phase_index":0,
       "intervals":[{"start":1000,"end":1060}],"request_id":"a1"}'
curl -X POST .../api/billing/attendance -H 'Content-Type: application/json' \
  -d '{"student_id":"S-MING","course_id":"C-VIOLIN","phase_index":0,
       "intervals":[{"start":1060,"end":1120}],"request_id":"a2"}'

# 4) 时钟过账期结束点，出两张原账单：P1 应收 100 分（补助 500），P2 应收 600 分（补助 0）
curl -X POST .../api/clock -H 'Content-Type: application/json' -d '{"now":1125}'
curl -X POST .../api/billing/bills/issue -H 'Content-Type: application/json' \
  -d '{"family_id":"F-WANG","period_id":"P1","request_id":"b1"}'
curl -X POST .../api/billing/bills/issue -H 'Content-Type: application/json' \
  -d '{"family_id":"F-WANG","period_id":"P2","request_id":"b2"}'

# 5) 两期分别收清 100 / 600 分
curl -X POST .../api/billing/payments -H 'Content-Type: application/json' \
  -d '{"family_id":"F-WANG","period_id":"P1","kind":"receipt","amount_cents":100,
       "id":"RCP-P1-1","request_id":"pay1"}'
curl -X POST .../api/billing/payments -H 'Content-Type: application/json' \
  -d '{"family_id":"F-WANG","period_id":"P2","kind":"receipt","amount_cents":600,
       "id":"RCP-P2-1","request_id":"pay2"}'

# 6) 前一期更正为 30 分钟：P1 只占用 300 分补助，200 分移到 P2，
#    P2 当前核定 600 -> 400，已收 600 -> 余额 -200（应退）
curl -X POST .../api/billing/attendance -H 'Content-Type: application/json' \
  -d '{"student_id":"S-MING","course_id":"C-PIANO","phase_index":0,
       "intervals":[{"start":1000,"end":1030}],"request_id":"a1-v2"}'
curl ... /api/billing/bills/<P2_BILL_ID>/reconciliation

# 7) 引用同期原收款原路退款 200（P2）与 100（P1），两期结清
curl -X POST .../api/billing/refunds -H 'Content-Type: application/json' \
  -d '{"family_id":"F-WANG","period_id":"P2","amount_cents":200,
       "source_payment_id":"RCP-P2-1","request_id":"r2"}'
curl -X POST .../api/billing/refunds -H 'Content-Type: application/json' \
  -d '{"family_id":"F-WANG","period_id":"P1","amount_cents":100,
       "source_payment_id":"RCP-P1-1","request_id":"r1"}'

# 8) 财务核对同一家庭两期全景
curl ... "/api/billing/families/F-WANG"
curl ... "/api/billing/assessment?family_id=F-WANG"
```

### 结果字段速查

- 评估行（assessment/ledger/reconciliation.current_totals）：`minutes`、`fragment_count`、
  `gross_cents`（原价合计）、`subsidy_cents`（补助）、`net_cents`（当前核定课费）、
  `fragments`（逐片段：起止、分钟、单价、课费、抵扣补助、排序依据）。
- 款项汇总：`receipt_cents`、`refund_cents`、`net_received_cents`；
  余额 `balance_cents = net_cents - net_received_cents`，正数可收、负数可退。
- 对账 `delta` 与 `changes[]`：`attendance_corrected` / `attendance_withdrawn` /
  `attendance_added` / `stage_confirmation_changed` / `price_changed`，均带账单时与当前的
  区间/revision 对照及关联 `group_key`。

## 求解器说明

`scheduler.py` 使用确定性的回溯 CSP 搜索：

1. 从状态中取出所有 `accepted` 且未结束的课程；
2. 把已有实际开始记录的阶段转换为不可移动固定段；
3. 为未开始阶段生成“可达且设备匹配房间 × 整数分钟起点”候选；
4. 用 MRV（最少可行候选优先）和回溯联合分配；
5. 每个候选都检查：
   - 课程阶段顺序、窗口和时长；
   - 声明允许的转场边界与最短分钟；
   - 房间同一时间唯一占用；
   - 精确有理噪声和；
   - 固定实际违规基线，避免新安排增加既有违规；
6. 对含移动器材需求的阶段，完整的房间/时间解还要通过
   `logistics.assign_equipment` 的器材链校验（实物分配 + 配送衔接）；
   配不出器材时继续回溯下一个声学可行解，而不是直接判无解；
7. 找到第一个完整可行解后返回；搜索耗尽时聚合所有候选失败原因和换房建议。

搜索有节点上限保护；正常的小型本地楼层模型会在很少节点内完成。若触发上限，
接口会返回 `SEARCH_LIMIT_REACHED`（`search_exhausted=false`，尚未证实无解）
而不是伪装成可行方案。

## 并发与持久化

- `ThreadingHTTPServer` 处理并发 HTTP 请求；
- `Service` 内使用可重入锁串行化状态变更；
- 每个提交后的状态通过临时文件 + `os.replace` 原子写入 JSON；
- 门事件、课程事件、实际阶段、报告、系数变更、违规记录和方案均保留在状态文件；
- 移动器材的登记、搬运路线、配送单（含出发/签收事实）与器材事件流同样保存在
  状态文件（`equipment`、`transport_routes`、`deliveries`、`equipment_events` 键），
  重启后可继续办理配送与开课确认；
- 课费结算的账期、家庭/学员/报名/单价、出勤组及更正历史、原账单快照、收退款与
  计费审计事件同样保存在状态文件（`billing_*` 键），重启后可继续办账；
- `request_id` / `Idempotency-Key` 用于并发重试去重（计费写操作强制携带业务请求号）；
- 门版本号支持 `expected_version` 乐观冲突检测。

## 安全边界

本服务只建模本地房间和课程数据，不连接任何外部声学服务或网络资源。它是排课
与噪声合规辅助系统；值班员确认的实际到房、转场和下课是业务事实的唯一来源。
