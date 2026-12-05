# 单键盘排练接口（FastAPI + 模拟 MIDI 端口）

一个踏板、一个键盘、一块音源模拟。按键/松键、踩/抬踏板、换音色都通过
HTTP 打到同一台“单键盘”，真实 MIDI 消息只写入内存中的模拟端口，
不会碰真实硬件。启动后在 `/docs` 可以直接点按钮复现排练里的换音色场景。

## 快速启动（Docker Compose）

```bash
docker compose up --build
```

服务监听 `http://localhost:8000`：

- Swagger 调试台：<http://localhost:8000/docs>
- 健康检查：`GET /health`
- 完整状态：`GET /state`
- 最近发给模拟端口的消息：`GET /midi/log?limit=50`
- 重置模拟（方便反复在 /docs 里试）：`POST /reset`

环境变量（都可在 `docker-compose.yml` 里改）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MIDI_CHANNELS` | `0,1` | 逗号分隔的通道池。第一个初始为活动通道，其余为空闲备用通道 |
| `INITIAL_PROGRAM` | `0` | 初始音色（0–127） |

## 接口

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/key/down` | 按键：在当前活动通道发 `note_on` |
| POST | `/key/up` | 松键：回到**起音的那个通道**发 `note_off`；踏板踩着时只延住，不发消息 |
| POST | `/pedal/down` | 踩踏板：活动通道发 `control_change 64=127` |
| POST | `/pedal/up` | 抬踏板：所有踩下过的通道发 `CC64=0`，再对每个延住的音发 `note_off`；仍按住的音不释放 |
| POST | `/program` | 换音色：`{"program": 5, "strategy": "auto"｜"wait"}` |
| GET | `/state` | 当前/待切换音色、占用通道、各通道按住/延住的音 |

所有写操作的回包都包含：

- `active_channel`、`current_program`、`pending_program`、`pending_strategy`
- `occupied_channels`：还占着（按住或延住）的通道
- `channels[]`：每通道的音色、角色（`active` / `finishing` / `spare`）、
  `held_notes`、`sustained_notes`、`pedal_down`
- `messages[]`：**本次请求**实际发给模拟 MIDI 端口的消息

## 规则实现

1. **松键回原通道**：每个按下的音记录起音通道（`_held: note -> channel`），
   `/key/up` 按这个通道发 `note_off`。换音色借通道后按旧音色的音，
   松开仍然回到旧通道。
2. **踏板延音**：踏板按下后松键不发 `note_off`，音进入 `_sustained`
   （延住池）。抬踏板时先给每个踩过踏板的通道发 `CC64=0`，再给延住池里
   每个音发 `note_off`——包括换音色**之前**延住的音。抬踏板时仍按住的音
   不受影响，继续响。
3. **换音色要等通道干净**：`_channel_is_idle()` 要求该通道既没有按住的音，
   也没有延住的音。只有空闲通道才允许发 `program_change`，
   写入前有不变量断言兜底。
4. **两种换音色策略**：
   - `auto`（默认）：活动通道忙时，若存在空闲备用通道，就把新音色发到
     备用通道并把它设为活动通道，新按键立即用新音色（`applied_on_spare`）；
     同时若踏板正踩着，会补发 `CC64=127` 给新通道。
   - 活动通道忙且没有备用通道时（或用 `wait` 指定等待），换音色挂起
     （`queued_waiting`），**新按键仍用当前音色**；之后每次松键/抬踏板都会
     尝试落地（`_settle()`），通道一空闲就发 `program_change`。
   - `strategy: "wait"` 可强制等待，不借通道。
5. **等待可取消/改主意**：等待中再次请求当前音色会取消挂起
   （`pending_cancelled`）；请求另一个音色则替换挂起目标。

## 在 /docs 里试一遍

1. `POST /reset`。
2. `POST /pedal/down` → 回包只有 `CC64=127`（通道 0）。
3. `POST /key/down {"note": 60}` → `note_on ch0`。
4. `POST /key/up {"note": 60}` → 无消息；`channels[0].sustained_notes == [60]`。
5. `POST /program {"program": 5}` → `status=applied_on_spare`，活动通道变 1，
   消息为 `ch1 program_change 5` + `ch1 CC64=127`（补踩踏板）。旧音 60
   还延在通道 0 上。
6. `POST /key/down {"note": 61}` / `{"note": 62}` → 都发在通道 1（新音色）。
7. `POST /key/up {"note": 61}` → 被延住，无消息。
8. `POST /pedal/up` → `CC64=0` 发给通道 0 和 1；`note_off ch0 60`（换音色
   前延住的）和 `note_off ch1 61`；62 仍按住不出 `note_off`，`/state` 里
   通道 1 的 `held_notes` 还有 62。
9. `POST /key/up {"note": 62}` → `note_off ch1 62`，回到起音通道 1。

不想借通道、只想等旧音收尾：第 5 步改用
`{"program": 5, "strategy": "wait"}`，此时 `current_program` 还是 0、
`pending_program=5`；继续按键仍发在当前音色；等通道 0 的按住/延住音全
释放后，下一次松键或抬踏板会把 5 落到通道 0。

## 本地开发与自测

```bash
pip install -r requirements-dev.txt
python3 -m pytest -q
# 或起服务
uvicorn app.main:app --reload --port 8000
```

测试覆盖 19 个用例（`tests/test_keyboard.py`）：基本路由、重复按键冲突、
踏板延音与抬踏板只释放延住音、三种换音色落地路径（立即/借备用/等待）、
单通道不能借、换音色后抬踏板释放换音色前的延住音、等待中按键仍用旧音色、
取消挂起、MIDI 日志等。

## 实测记录

在本机（Python 3.11）直接跑 `uvicorn` 并用 `curl` 走完整场景，结果与上面
第 2–9 步逐条一致；`python3 -m pytest -q` 结果为 `19 passed`。

**Docker 待补**：当前执行环境没有 Docker 守护进程/CLI，`docker compose up --build`
未能实际执行，只做了 Dockerfile/Compose 的静态准备（基于
`python:3.11-slim` + `uvicorn`，含 `/health` healthcheck）。需要在有 Docker
的机器上补跑一次 `docker compose up --build` 并确认 `/docs` 可访问。

## 待补项

- 真实 MIDI 输出（如 `python-rtmidi`）尚未接入；当前端口是纯内存模拟。
- 多键盘/多输入设备未考虑，接口按单键盘设计。
- 备用通道耗尽后的换音色只能等待；未实现“抢占最旧音色”等策略。
- 没有鉴权、限流、持久化；模拟状态在进程内存中，重启即清空。
- 踏板事件没有按通道细分（单键盘只有一块踏板）；回包 `pedal_down` 是全局语义。
