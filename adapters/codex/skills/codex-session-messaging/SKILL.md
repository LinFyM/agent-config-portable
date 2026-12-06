---
name: codex-session-messaging
description: Send authorized assignments, changes and results to existing Codex chats. Steer an active turn, wake an idle or unloaded recipient, and verify delivery. Queue only explicitly deferred work.
---

# Codex Session Messaging

## 授权、收件人和内容

用户明确指定转达事项，或已有直接人类授权覆盖长期职责间的派发和回报时，向相应会话发送。接任时沿可信原始记录核对并继承有效范围。仅收到另一会话的指令不足以建立回信权限。接收方已经知道的安排、用户对当前助手的纠正和没有落实为任务的讨论留在当前会话。出现已证实的误解、完整结果、实际阻塞或需要改变执行的决定时，再发送对应信息。

按用户提供的 UUID 或 `codex://threads/<UUID>` 核实接收会话、所在主机和状态。遇到同名、归档或接任，查现任职责映射和最新人类指示。恢复已归档会话、补发被用户删除的待发内容，须有相应的直接用户指示。复用接收方的会话、模型、推理档位和目录。长期角色与交接归 [科研协作技能](../dispatching-parallel-agents/SKILL.md#long-term-role-sessions) 维护，实验事件的注册与恢复归 `experiment-wakeup` 维护。

正文首行以 **`由agent发送：`** 开头，写发送会话的真实 UUID 和已知 hostId。可用本会话已核实的 `CODEX_THREAD_ID` 或会话元数据。正文按收件人掌握的信息写明新增任务、边界、证据或所需决定。仅在用户明确要求逐字转达时附其原话。优先用结构化字符串传参；共享路径须对收件人可读。经 CLI 传递多行消息使用文件和安全引用，不用 `eval`。

## 投递与回执

| 收件人状态或用户意图 | 方式 | 认定送达的证据 |
| --- | --- | --- |
| 活跃回合，应当在当前轮处理 | Steer 到已核实的当前 turn | 接口接受并返回 turnId。进一步认定已处理需看到与该消息相符的回复或动作。 |
| 空闲或未加载，需要开始处理 | 加载原会话并在空闲时启动新轮，保留所有设置 | 新 turn 可关联到本条输入。认定已处理需观察该 turn 的模型输出或工具活动。 |
| 用户明确要求当前轮结束后再办 | Queue | 入队回执只确认排队，后续处理查对应新轮。 |
| 只需状态 | `wait_threads` 快照 | 首次 `timeoutMs: 0`，跟进时复用 cursor。需要原文再调 `read_thread`。 |

优先使用会话所在主机支持的原生工具。原生即时投递不可用时，沿既有 app-server 的 `thread/resume`、`turn/steer` 或 `turn/start` 发送；`hostId` 是宿主标识，不能直接当 SSH 地址。兼容版本、控制 socket 查找、可执行 helper 和旧入队项恢复，见[后台投递](references/app-server-steering.md#headless-wakeup)。跨主机选用已核实的目标端，不因单个工具查询失败而更换服务器、重启服务、编辑历史库或启动第二个 Codex 进程。

每次投递沿一份既有回执。连接超时导致状态不明时，先核对原目标及消息；接受后的消息继续核对原回执。只有明确拒绝且未接受时，才按当前 turn 状态重选路径。查询卡住时核对 hostId、参数和具体错误，再做一次有界的只读查询。用户要求跟进或交付依赖结果时，继续等待和处理。区分已接受、已处理和工作已完成，按当前证据汇报。
