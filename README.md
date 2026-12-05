# 区青少年中心 · 乐器课同楼层排课与噪声校核 HTTP 服务

一个仅使用 Python 标准库的本地 HTTP 服务，用于：

- 接纳已确定的乐器课程，并联合所有已接纳课程生成可执行排法；
- 按**有向房间对 + 门状态**登记整数线性声能传递系数；
- 用精确有理数求和校核相邻课程噪声，而不是用浮点数近似；
- 锚定值班员已确认的实际开课、转场、下课记录；
- 在教室管理员提交新实测隔音报告后，作废旧的未开始排法、保留并展示既有违规时段；
- 返回可执行新方案，或返回无方案原因、需要换房的正在进行课程与候选房间；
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

实际确认还有 `/api/classes/{id}/start|transition|end` 别名，以及
`/api/courses/{id}/start|transition|end` 别名。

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
6. 找到第一个完整可行解后返回；搜索耗尽时聚合所有候选失败原因和换房建议。

搜索有节点上限保护；正常的小型本地楼层模型会在很少节点内完成。若触发上限，
接口会返回 `SEARCH_LIMIT_REACHED` 而不是伪装成可行方案。

## 并发与持久化

- `ThreadingHTTPServer` 处理并发 HTTP 请求；
- `Service` 内使用可重入锁串行化状态变更；
- 每个提交后的状态通过临时文件 + `os.replace` 原子写入 JSON；
- 门事件、课程事件、实际阶段、报告、系数变更、违规记录和方案均保留在状态文件；
- `request_id` / `Idempotency-Key` 用于并发重试去重；
- 门版本号支持 `expected_version` 乐观冲突检测。

## 安全边界

本服务只建模本地房间和课程数据，不连接任何外部声学服务或网络资源。它是排课
与噪声合规辅助系统；值班员确认的实际到房、转场和下课是业务事实的唯一来源。
