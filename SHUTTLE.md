# 无障碍轮椅接驳车 HTTP 服务（Shuttle API）

本能力实现于既有「触读折页服务」同一个进程、同一个端口、同一份持久化状态中：
站台乘候指引绑定一份**已发行折页**的发行号、阅读方向（`origin`/`destination`）和
路标（折页路线中的 marker id），行程返回的上下车页码由折页排版引擎实际计算，
不允许手写。

- 代码：`tactile/shuttle.py`（领域引擎与状态）、`tactile/server.py`（路由）、
  `tactile/service.py`（与折页 Store 共用锁、状态快照和发行号解析）。
- 测试：`tests/test_shuttle.py`（30 个用例，全部走真实 HTTP + 临时状态文件）。
- 可重跑演示：`python3 scripts/shuttle_demo.py`（自带建折页、时刻表、全流程断言）。
- 手动 curl 种子：`python3 scripts/seed_demo_state.py --state /tmp/shuttle.json`
  后 `python3 -m tactile serve --state /tmp/shuttle.json --port 8000`。

仅依赖 Python 3.10+ 标准库。时间一律为「运营日当天 00:00 起的分钟数」整数
（如 482 = 08:02），业务不跨午夜；暂停区间为左闭右开 `[start, end)`。

---

## 1. 启动与持久化

```sh
# 内存模式（与既有折页服务一致，进程重启后状态清空）
python3 -m tactile serve --port 8000

# 持久化模式：每次成功变更原子重写状态文件，重启后可继续办理
python3 -m tactile serve --host 127.0.0.1 --port 8000 --state state.json
```

所有写接口都支持 `Idempotency-Key` 请求头（或 body 内 `idempotency_key`），
语义与折页 API 相同：同键同内容重放原响应；同键不同内容返回
`409 idempotency_conflict`。

健康检查 `GET /health`；接口形状文档 `GET /api/shuttle/schema`；
端点索引 `GET /api/shuttle`；全量先后顺序日志 `GET /api/shuttle/events?day=YYYY-MM-DD`。

---

## 2. 核心业务规则（实现口径）

### 2.1 时刻表（调度员，按运营日一次登记启用整份）

- `POST /api/shuttle/days/{day}/timetable`，`day` 必须是 `YYYY-MM-DD`。
- 一次请求登记当天**全部**车次；启用后当天时刻表固定，重复登记返回
  `409 timetable_already_enabled`。
- 一趟车 `trip_no` 当天唯一，`wheelchair_capacity >= 1`；`stops` 按顺序排列，
  数组下标即 0 基「上下车停靠序号」（并列比较用）。
- 每个停靠：`station`（站）、`platform`（站台，全局唯一标识）、
  `minute`（到发同分钟的简写）或 `arrive_minute`/`depart_minute`（缺省一侧
  取另一侧）；时刻沿顺序单调不减。
- 每个停靠必须带 `guide`：`{issue, orientation, sign}`。登记时立即通过折页服务
  解析为实际页码；任一绑定无法解析则整份时刻表拒绝（`422 guide_unresolved`，
  不写入任何状态）。同一站台在不同车次中出现时，站与指引绑定必须一致。

### 2.2 席位核算

- 容量按**每两个相邻停靠之间**分别核算：车次 `T` 的容量为 `C`，一段行程从停靠
  序号 `i` 上、`j` 下（`i<j`），则在相邻区段 `(i,i+1),…,(j-1,j)` 上各占用
  本预约的轮椅位数 `n`。
- 同行整组 `n` 个位在行程的每一段都同乘；预约的各段原子提交，要么全部占上、
  要么一个新段都不占。
- 一组人下车后，同一车次后续相邻区段的空位可被其他预约使用（不同预约、不同
  区段范围互不影响）。
- `held`（已预留未登车）与 `boarded`（已确认登车）的段都计占用；
  `released` 不计。

### 2.3 可行行程与排序

一条行程是至多 **3 段**、且各段车次互不相同的链；相邻两段在**同一站**换乘，
且 `下一段上车发车分钟 − 上一段下车到站分钟 >= 5`。第一段发车还须满足
`>= max(旅客最早可出发分钟, 当前运营分钟)`（补配场景的起点见 2.5）。

暂停过滤：对每个未登车候选段，若存在任一有效（未撤销）暂停记录满足

- 段的**上车发车分钟**落在其上车站台的 `[start,end)`，或
- 段的**下车到站分钟**落在其下车站台的 `[start,end)`，

则该段不可用。列车经过中间站台不受影响；区间端点左闭右开（恰好等于 `start`
被覆盖，恰好等于 `end` 不覆盖）。

候选行程按以下键取最小：

```
(最终到达分钟, 段数, 逐段 (车次编号字符串, 上车停靠序号, 下车停靠序号))
```

即：**最早到达优先 → 搭车次数最少 → 按各段车次编号、上下车停靠序号依次
字典序比较**。

### 2.4 运营分钟推进、暂停与撤销

- `POST /api/shuttle/days/{day}/clock`：body 给 `{"minute": M}`（绝对推进，
  只能向前，回退 `409 clock_rewind`）或 `{"advance": N}`（增量）。`M<=1440`。
- 推进后先做**错过登车**处理：任何 `held` 段的上车发车分钟 `< 当前分钟`
  （超过发车分钟；等于不算错过）即视为错过。
- `POST .../suspensions` 登记站台暂停（`platform/start_minute/end_minute/reason`），
  登记后立即按 2.3 重新判定所有未登车段。
- `POST .../suspensions/{sid}/revoke` 撤销一条记录；撤销只移除该记录自身的
  约束，其余暂停仍生效；重复撤销 `409 suspension_already_revoked`。

### 2.5 失败恢复与 FIFO 补配

当某预约因暂停或错过登车而走不通时：

1. 释放该预约**所有尚未登车的段**（标记 `released` 并释放区段席位）；
2. **保留已登车段及其区段席位**，已登车旅客保有原定下车接应——即使之后登记的
   暂停覆盖其下车时间；
3. 重新安排的起点：没有已登车段 → 原出发站，下界
   `max(当前运营分钟, 旅客最早出发分钟)`；有已登车段 → 最近一段已登车车次的
   **原定下车站**，下界 `max(当前运营分钟, 该段原定到站分钟 + 5)`，且新链不得
   复用任何已登车车次，全程总段数仍不超过 3；
4. 每次「推进时钟 / 登记暂停 / 撤销暂停 / 取消 / 新收预约」后，按**原预约先后
   顺序**对所有没有完整后续行程的预约执行一次补配扫描：能找到完整链就原子提交
   （改配使预约 `version += 1`，首次分配版本保持 1）；缺任何一段就继续候补
   （`waitlist`），**不占用部分席位**。
5. 已经持有完整有效行程的预约一律保留原行程，不被重新优化或替换。

### 2.6 登车确认、取消与完成

- 站务员在发车分钟确认整组登车：`POST /api/shuttle/bookings/{bid}/board`，
  body 必须给 `{"segment_id": <当前下一段>, "version": <所见预约版本>}`。
  - 版本与当前 `version` 不符 → `409 stale_version`（改配后旧版本不能确认，
    响应 details 带 `current_version` 与 `current_segment_id`）。
  - 指定段不是当前第一个 `held` 段 → `409 segment_not_next`；段已释放/已登车
    → `409 segment_not_boardable`；段不存在 → `404`。
  - 当前时钟超过该段发车分钟（正常已被时钟推进扫描改配，此为并发兜底）→
    `409 segment_missed`。
- 旅客取消：`POST /api/shuttle/bookings/{bid}/cancel`。
  - 尚未登车（无 `boarded` 段）→ 可取消，释放全部 `held` 段；
  - 已有已登车段且当前时钟 **>= 最近已登车段的原定到站分钟**（已到达上一段
    原定下车时间）→ 可取消尚未履行的 `held` 段；
  - 仍在已登车车程上（时钟 < 最近已登车段到站）→ `409 cancel_not_allowed`；
  - 已登车且到达最终目的站（`completed`）→ `409 booking_completed`；
  - 重复取消 → `409 booking_already_cancelled`。取消释放席位后同样触发 FIFO
    补配。
- 完成判定（查询时派生）：预约最后一段已 `boarded` 且当前时钟 >= 其到站分钟、
  到站为目的站 → `status = completed`。

### 2.7 查询

`GET /api/shuttle/bookings/{booking_id}` 返回当前状态、版本、当前待确认段
`current_next_segment`、`boarded_segments`（已登车段）、`reserved_segments`
（仍预留的未登车段）、`segments`（含已释放历史）、`itinerary` 汇总；每个段的
`boarding.guide` / `alighting.guide` 含 `issue/orientation/sign/page/page_count`
实际页码，以及 `boarding.time_text` 等可读时间。
`GET /api/shuttle/days/{day}/bookings` 列出当天全部预约视图。

### 2.8 并发与重启顺序

所有写操作经同一把可重入锁串行化（与折页/实物套件/费用恢复共用），每次变更
追加一条单调递增的 `events` 记录（含 `seq/kind/day/booking_id/at_clock`）。
调度变更、登车确认、预约同时到达时，提交顺序即锁顺序，结果对应一个完整全序；
带 `--state` 时每次变更原子快照，重启后时刻表、暂停、预约、段状态、版本与事件
日志全部恢复，可继续办理（`tests/test_shuttle.py` 的重启与竞速用例覆盖）。

---

## 3. 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 存活 |
| GET | `/api/shuttle` | 端点索引 |
| GET | `/api/shuttle/schema` | 请求形状与规则文档 |
| GET | `/api/shuttle/events?day=` | 单调全序事件日志 |
| POST | `/api/shuttle/days/{day}/timetable` | 一次登记并启用当天整份时刻表（201） |
| GET | `/api/shuttle/days/{day}/timetable` | 读取时刻表 |
| GET | `/api/shuttle/days/{day}` | 当天总览（时钟/时刻表/站台/暂停/预约摘要） |
| POST | `/api/shuttle/days/{day}/clock` | 推进运营分钟 `{minute}` 或 `{advance}` |
| POST | `/api/shuttle/days/{day}/suspensions` | 登记站台暂停（201） |
| GET | `/api/shuttle/days/{day}/suspensions` | 暂停记录（含已撤销） |
| POST | `/api/shuttle/days/{day}/suspensions/{sid}/revoke` | 撤销一条暂停 |
| POST | `/api/shuttle/days/{day}/bookings` | 旅客预约（201；无完整行程时 `waitlist`） |
| GET | `/api/shuttle/days/{day}/bookings` | 当天预约列表 |
| GET | `/api/shuttle/bookings/{bid}` | 按预约查状态/段/指引页码 |
| POST | `/api/shuttle/bookings/{bid}/board` | 站务员确认整组登车（段 id + 版本） |
| POST | `/api/shuttle/bookings/{bid}/cancel` | 取消尚未履行行程并释放席位 |

错误响应统一为 `{"error":{"code","message","details":[...]}}`。常见码：

| HTTP | code | 触发 |
| --- | --- | --- |
| 400 | `validation_error` | 字段/时刻/日期/区间校验失败 |
| 404 | `operating_day_not_found` | 当天未启用时刻表 |
| 404 | `booking_not_found` / `suspension_not_found` / `not_found` |  id/段/折页不存在 |
| 422 | `guide_unresolved` | 指引发行号/方向/路标解析不到页码 |
| 409 | `timetable_already_enabled` | 当天时刻表已固定 |
| 409 | `clock_rewind` | 运营分钟回退 |
| 409 | `suspension_already_revoked` | 重复撤销 |
| 409 | `stale_version` | 登车确认携带旧版本 |
| 409 | `segment_not_next` | 指定段不是当前下一段 |
| 409 | `segment_not_boardable` | 段已登车/已释放 |
| 409 | `segment_missed` | 确认时已过发车分钟 |
| 409 | `cancel_not_allowed` | 仍在已登车车程上 |
| 409 | `booking_cancelled` / `booking_already_cancelled` / `booking_completed` | 取消/登车状态冲突 |
| 409 | `idempotency_conflict` | 幂等键复用但内容不同 |

---

## 4. curl 完整示例

### 4.1 准备一份已发行折页与种子时刻表

```sh
python3 scripts/seed_demo_state.py --state /tmp/shuttle.json
# 输出 JSON 中的 issue 形如 c22bf08630-001；种子已登记 2026-12-02 两条车次：
#   W1 容量2：中央站 P-CEN-N 08:00到/08:02发 -> 会展中心 -> 市民广场 -> 机场 P-AIR 08:32到
#   W2 容量1：中央站 P-CEN-S 08:05到/08:07发 -> 机场 P-AIR 08:38到
python3 -m tactile serve --state /tmp/shuttle.json --port 8000 &
B=http://127.0.0.1:8000
```

若不用种子脚本，也可先走既有折页 API（`POST /api/artifacts` → 逐面
`POST /api/releases/{id}/review` → `POST /api/releases/{id}/publish`）取得发行号，
再把下面时刻表中的 `<ISSUE>` 替换掉。

### 4.2 调度员登记时刻表（种子脚本已做；手工等价请求）

```sh
curl -s -X POST $B/api/shuttle/days/2026-12-02/timetable \
  -H 'content-type: application/json' \
  -d @- <<'JSON'
{"trips":[
 {"trip_no":"W1","wheelchair_capacity":2,"stops":[
   {"station":"中央站","platform":"P-CEN-N","arrive_minute":480,"depart_minute":482,
    "guide":{"issue":"<ISSUE>","orientation":"origin","sign":"L_platform_north"}},
   {"station":"机场","platform":"P-AIR","arrive_minute":512,
    "guide":{"issue":"<ISSUE>","orientation":"origin","sign":"L_arrive"}}]},
 {"trip_no":"W2","wheelchair_capacity":1,"stops":[
   {"station":"中央站","platform":"P-CEN-S","arrive_minute":485,"depart_minute":487,
    "guide":{"issue":"<ISSUE>","orientation":"origin","sign":"L_platform_south"}},
   {"station":"机场","platform":"P-AIR","arrive_minute":518,
    "guide":{"issue":"<ISSUE>","orientation":"origin","sign":"L_arrive"}}]}
]}
JSON
```

> 手工重复登记同一天会得到 `409 timetable_already_enabled`；换一个日期
> （如 `2026-12-03`）即可再登记一份。

### 4.3 旅客预约（整组 1 个轮椅位，最早 07:50 可出发）

```sh
curl -s -X POST $B/api/shuttle/days/2026-12-02/bookings \
  -H 'content-type: application/json' \
  -d '{"origin_station":"中央站","destination_station":"机场",
       "earliest_minute":470,"wheelchairs":1}'
```

响应（节选）：

```json
{
  "booking_id": "BK-0001", "status": "booked", "version": 1,
  "itinerary": {"trip_count": 1, "trip_numbers": ["W1"],
                "departure_minute": 482, "arrival_minute": 512},
  "current_segment_id": "SG-00001",
  "reserved_segments": [{
    "segment_id": "SG-00001", "trip_no": "W1",
    "board_stop_seq": 0, "alight_stop_seq": 1,
    "boarding":  {"station": "中央站", "platform": "P-CEN-N", "minute": 482,
                  "time_text": "08:02",
                  "guide": {"issue": "<ISSUE>", "orientation": "origin",
                            "sign": "L_platform_north", "page": 2, "page_count": 3}},
    "alighting": {"station": "机场", "platform": "P-AIR", "minute": 512,
                  "time_text": "08:32",
                  "guide": {"issue": "<ISSUE>", "orientation": "origin",
                            "sign": "L_arrive", "page": 3, "page_count": 3}}
  }]
}
```

`page` 即折页排版算出的实际页码（示例样本中 `L_platform_north` 在 `origin`
方向第 2 页、`L_arrive` 第 3 页）。

### 4.4 推进时钟 → 站务员按版本确认登车

```sh
curl -s -X POST $B/api/shuttle/days/2026-12-02/clock \
  -H 'content-type: application/json' -d '{"minute":482}'

curl -s -X POST $B/api/shuttle/bookings/BK-0001/board \
  -H 'content-type: application/json' \
  -d '{"segment_id":"SG-00001","version":1,"actor":"station-staff-07"}'
# -> status "in_progress"，boarded_segments[0].state == "boarded"
```

### 4.5 站台暂停与改配（用另一个日期演示最清晰）

在 `2026-12-03` 登记同样的时刻表并预约后，调度员暂停 W1 上车站台
`[480,490)`（覆盖 08:02 发车）：

```sh
curl -s -X POST $B/api/shuttle/days/2026-12-03/suspensions \
  -H 'content-type: application/json' \
  -d '{"platform":"P-CEN-N","start_minute":480,"end_minute":490,
       "reason":"站台无障碍设施临时维护"}'
# 响应 changes.affected_bookings 含预约号；预约自动改配到 W2，version=2，
# 旧 W1 段 state=released/released_reason=suspension。

# 旧版本确认被拒：
curl -s -w '\nHTTP %{http_code}\n' -X POST \
  $B/api/shuttle/bookings/BK-0002/board \
  -H 'content-type: application/json' \
  -d '{"segment_id":"SG-00002","version":1}'
# -> 409 stale_version，details[0].current_version = 2

# 用新版本与新段确认：
curl -s -X POST $B/api/shuttle/days/2026-12-03/clock \
  -H 'content-type: application/json' -d '{"minute":487}'
curl -s -X POST $B/api/shuttle/bookings/BK-0002/board \
  -H 'content-type: application/json' \
  -d '{"segment_id":"SG-00003","version":2}'

# 撤销该暂停（只解除这一条）；若仍有其他暂停/候补，FIFO 补配会继续运行
curl -s -X POST $B/api/shuttle/days/2026-12-03/suspensions/SP-0001/revoke \
  -H 'content-type: application/json' -d '{"reason":"维护结束"}'
```

### 4.6 取消与查询

```sh
curl -s -X POST $B/api/shuttle/bookings/BK-0001/cancel \
  -H 'content-type: application/json' -d '{"reason":"旅客改期"}'
curl -s $B/api/shuttle/bookings/BK-0001 | python3 -m json.tool
curl -s "$B/api/shuttle/events?day=2026-12-02" | python3 -m json.tool
```

---

## 5. 测试与可重跑验证

```sh
# 仅轮椅接驳套件（30 个用例，每个用例自建临时状态文件与临时端口 HTTP 服务）
python3 -m unittest discover -s tests -p "test_shuttle.py" -v

# 全量套件（既有触读折页 147 个 + 接驳 30 个 = 177）
python3 -m unittest discover -s tests

# 端到端脚本：自动发布真实折页、登记时刻表、走完预约/登车/暂停改配/
# 容量 FIFO/取消补配/重启恢复并逐项断言
python3 scripts/shuttle_demo.py
python3 scripts/shuttle_demo.py --keep-state /tmp/shuttle-demo.json
```

`tests/test_shuttle.py` 覆盖的规则点：

- 折页发行号/方向/路标 → 实际页码解析；坏绑定 422 且整份原子拒绝；
  时刻表形状/单调性/重复车次/固定日与各类 400/409。
- 排序三优先级（到达、段数、车次/停靠序号字典序）与 5 分钟换乘、3 段上限。
- 相邻区段分别核算容量、整组同乘、FIFO 原子补配、候补不占部分席位、
  取消释放后补配、多人并发预约的容量不变量。
- 暂停左闭右开边界（482 被覆盖 / 483 与 480→482 不覆盖）、
  已登车段不受后续暂停影响、多条暂停独立撤销。
- 错过首段从原出发站重配；错过后续段保留已登车前序并从原下车点接续；
  版本/段匹配的登车规则与幂等重放。
- 取消资格（未登车 / 到达上一段下车时间 / 仍在车上拒绝 / 完成态拒绝）。
- 状态文件重启后完整恢复并可继续办理；登车与时钟推进竞速只产生两种
  一致全序结果；事件序号单调唯一。

## 6. 模块地图

- `tactile/shuttle.py`：`Shuttle` 引擎——时刻表归一化与指引解析、
  区段占用、枚举+排序选程、暂停/错过判定、释放与 FIFO 补配、版本化登车、
  取消资格、视图序列化、JSON 状态快照/恢复。
- `tactile/server.py`：`_shuttle_route` HTTP 路由与 `SHUTTLE_SCHEMA`。
- `tactile/service.py`：`Service` 持有 `Shuttle`（共享 RLock 与
  `_persist`），用 `Store.find_issue` + `reader.decode_marker` 把
  `(issue, orientation, sign)` 解析为实际页码；快照含 `"shuttle"` 段。
- `scripts/shuttle_demo.py`：带断言的端到端走查；
  `scripts/seed_demo_state.py`：curl 手工验证用种子状态。
