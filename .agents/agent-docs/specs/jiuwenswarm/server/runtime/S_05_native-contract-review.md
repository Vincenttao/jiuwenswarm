---
id: S_05_native-contract-review
title: WorkSwarm 原会话合同会审接口
type: S
author: taoyi
author_email: taoyi3@huawei.com
modules:
  - jiuwenswarm/server
  - jiuwenswarm/server/runtime/session
files:
  - jiuwenswarm/server/agent_http_routes.py
  - jiuwenswarm/server/runtime/session/contract_review_commands.py
  - jiuwenswarm/server/runtime/session/contract_review_confirmation.py
  - jiuwenswarm/server/runtime/session/contract_review_consumer.py
  - jiuwenswarm/server/runtime/session/contract_review_projection.py
  - jiuwenswarm/server/runtime/session/contract_review_feed.py
  - tests/contract_review/test_native_chat_route.py
  - tests/contract_review/test_native_chat_consumer.py
  - tests/contract_review/test_native_review_projection.py
---

# WorkSwarm 原会话合同会审接口

## 运行边界

Gateway 用已验证的登录身份和请求会话访问 AgentServer。宿主要求受信的内部凭据，把委托限定在宿主实例、登录用户和来源会话内，并从当前会话元数据取得项目。开启接入时，Gateway 配置 `REVIEW_NATIVE_AGENT_HTTP_URL`，两侧配置 `JIUWENSWARM_GATEWAY_INTERNAL_TOKEN`。宿主配置 `REVIEW_NATIVE_HOST_ID`、`REVIEW_API_URL` 和 `REVIEW_WORKBENCH_SIGNING_KEY`。

## 请求与状态

| Gateway 方法 | AgentServer 接口 | 请求和结果 |
| --- | --- | --- |
| `contract_review.upload` | `POST /api/v1/contract-review/uploads` | 原会话逐块上传 PDF。提交 SHA-256 `fileRef`、总字节数、当前偏移和 Base64 块。宿主返回下一个偏移，校验完整文件后才返回 `filename`。 |
| `chat.send` | `POST /api/v1/chat/completions` | 显式 `contract_review` 携带提交键和附件引用。宿主返回 `messageId` 和接收状态，同键同内容复用已有委托。普通聊天沿用常规路径。 |
| `contract_review.status` | `GET /api/v1/contract-review/commands/{messageId}` | 原会话用稳定消息 ID 读取 `pending`、`failed` 或 `plan_ready`。扫描件无正文时可返回页码，计划回执通过当前 Java 项目授权后返回。补件落库后返回 `supplement_received`，并按原成员、尝试、请求及提交键复查 Java 回执。 |
| `contract_review.plan` | `GET /api/v1/contract-review/commands/{messageId}/plan` | 读取原委托绑定的最新计划。Java 检查原委托用户及当前项目权限。计划包含候选资格、可增补的专业及已确认的批次 ID。 |
| `contract_review.revise` | `PATCH /api/v1/contract-review/commands/{messageId}/plan` | 提交当前展示的 `planId`、`rev`、`action`、`specialty`、`reason` 及动作要求的 `expert`。Java 在保存时比对修订号。成功后返回当前计划。 |
| `contract_review.refresh` | `POST /api/v1/contract-review/commands/{messageId}/plan` | 提交当前展示的 `planId` 和 `rev`。宿主在原委托范围内请求 Java 按现行目录和策略拟定新修订，再读取同一委托的最新计划。刷新只保存计划。 |
| `contract_review.confirm` | `POST /api/v1/contract-review/commands/{messageId}/confirm` | 提交用户看到的 `planId`、`rev` 和 `digest`。宿主从原委托复核计划标识，再把修订号与摘要交给 Java 裁决。首次确认返回 201，同内容重试返回 200，均包含 `messageId`、`runId`、`memberIds` 和 `replay`。 |
| `contract_review.snapshot` | `GET /api/v1/contract-review/snapshot` | 从登录主体及来源会话恢复计划引用和协调员，返回 `highSequence`、`viewTag`、`members`、`cards`、`tasks`。确认后包含原会话的专业成员和待派单任务。查看计划正文仍走计划查询。 |
| `contract_review.events` | `GET /api/v1/contract-review/events` | 按 `after` 读取后续事件，每页 1 至 128 条，携带快照的 `viewTag`，可等待 0 至 4000 毫秒。返回 `nextSequence`、`highSequence` 和 `resetRequired`。 |
| `contract_review.graph` | `GET /api/v1/contract-review/commands/{messageId}/execution/graph` | 以 `runId` 打开原会话的确认批次，返回合同版本、成员、报告节点和实际依赖边。 |
| `contract_review.attempts` | `GET /api/v1/contract-review/commands/{messageId}/execution/attempts` | 以 `runId` 和 `memberId` 查询成员的活动尝试和已采集尝试。 |
| `contract_review.steps` 与 `contract_review.step` | `GET /api/v1/contract-review/commands/{messageId}/execution/{steps 或 step}` | 按同一批次、成员和尝试读取已验证步骤前缀。列表可用 `after` 分页，详情按 `seq` 读取和重查授权。 |
| `contract_review.evidence` | `GET /api/v1/contract-review/commands/{messageId}/execution/evidence` | 按原会话、批次、成员、尝试、步骤序号及准确的 `ref` 查询引用页，返回材料标识、版本、页码与该页文本。 |
| `contract_review.retry` | `POST /api/v1/contract-review/commands/{messageId}/retry` | 按 `runId`、`memberId`、当前失败 `attempt` 和 `reason` 确认重试。返回原尝试与新尝试编号。 |
| `contract_review.opinion` | `GET /api/v1/contract-review/commands/{messageId}/execution/opinion` | 按 `runId`、`memberId`、`attempt`、`revision` 在原会话独立读取已验收的署名意见和授权引文。 |
| `contract_review.opinion_conflicts` | `GET /api/v1/contract-review/commands/{messageId}/opinion-conflicts` | 原会话按 `runId`、`memberId` 和 `attempt` 读取已采纳及待裁决的意见和当前采纳修订。 |
| `contract_review.resolve_opinion` | `POST /api/v1/contract-review/commands/{messageId}/opinion-conflicts` | 负责人按同一批次、成员及尝试提交当前采纳修订、待裁决意见摘要、保留或采纳决定与理由。回执含动作及生效意见修订。 |
| `contract_review.report` | `GET /api/v1/contract-review/commands/{messageId}/execution/report` | 以 `runId` 和 `revision` 打开原会话中已落库的报告修订，返回委托重点、署名意见以及仍有授权的条款引文和位置。 |
| `contract_review.supplement_decide` | `POST /api/v1/contract-review/commands/{messageId}/supplement-decision` | 负责人在原会话按持久卡片标识提交用途和理由。附件续接原专家任务。正文修订返回正文版本及原批次是否冻结。 |

读取和确认时，宿主重查来源会话的所有者、项目及有效性。其他来源或已撤销的项目权限返回 404。Java 统一校验负责人权限、计划修订及摘要，并原子登记批次、成员任务及待派发记录。已存在且尚未确认的过期修订返回 `REVISION_CONFLICT`，专家授权撤销返回 `EXPERT_GRANT_REVOKED`。状态、确认及快照响应禁用缓存，错误只保留供调用方处理的公开字段。

专家授权撤销或目录、策略换版时，客户端保留原方案和具体原因，暂停确认。用户主动刷新后，客户端展示目录与策略版本、专业名单、选中专家及可选候选的变化。负责人须再次确认新修订和摘要才能创建批次。收到刷新成功或确定的修订冲突后，宿主重读并核对同一原委托的计划、受理标识和更高修订号。刷新响应丢失时，重提旧修订可读取已经保存的较新计划。

宿主在委托回执事务中登记一个会审协调员和每条委托修订的计划引用。回执重放沿用既有记录。升级时，宿主从已保留的委托回执补建计划引用。快照从同一个 SQLite 读事务取得记录和 `highSequence`，发送前再次核对来源会话，并向 Java 校验各计划版本的读取权限。

客户端在快照水位之后通过现有 WebSocket RPC 发起带游标的长轮询。宿主从同一读事务取得事件序号和对应的当前实体，发送前按来源和当前权限投影。已被较新版本取代的事件只返回序号，客户端仍推进游标。客户端只应用连续页和更高的实体版本。出现缺号、游标超前，或当前可见范围和专家活动与视图标记不一致时，客户端撤下旧展示并重新取得快照。暂时读取失败时继续重试。切换会话、断线或会话读取被拒绝时清除当前展示。未返回视图标记的旧宿主继续使用快照轮询。

## 原生聊天委托

用户在普通聊天输入审查重点，再通过「合同会审」选择 PDF 和材料角色。每条委托最多 8 份 PDF，每份最多 32 MiB，且有一份合同正文。每块原始数据最多 512 KiB。宿主将分块与当前会话和用户绑定，相同内容重放复用已接收偏移，缺块或不同内容产生冲突。只有完成文件可进入委托。聊天请求记录文件引用和角色，附件字节只走上传接口。

客户端在首次发送前保存提交键。回执丢失后，重发相同审查重点及附件沿用原键。客户端用指纹识别同一份草稿，收到回执后用它的消息编号在原会话跟踪待处理状态、计划或失败原因。开发环境的 WebSocket 日志仅记录这些请求的方法和标识。

## 原生聊天计划卡

普通聊天在 WebSocket 传输模式下读取来源会话的快照。用户展开卡片后，界面展示 Java 持久化的最新计划、原始审查重点、专家分工和已有条款依据。用户可以从有资格的候选人中更换或补充专家，也可以填写理由移除可选专业。有待确认的条款专业需要明确纳入或排除，卡片保留相应的条款依据。Java 负责必审规则和并发检查。确认使用界面实际展示的修订及摘要。版本冲突撤下旧操作，用户可以重新打开计划。确认回执显示批次 ID，重新打开已确认计划时恢复该批次 ID。切换会话或断线时清除当前展示，重连后重新校验权限。

## 确认后的专家名单

Java 在确认事务内记录来源会话和批次。宿主后台从同一事务提交的记录读取实际专家名单，核对项目、宿主、会话、消息、委托、计划及修订，再将成员、任务及恢复标记一并写入 SQLite。未确认的计划没有专家任务。确认响应丢失后仍可恢复。重放和宿主重启不会重复登记。快照仍以只读方式提供数据，并重新校验当前权限。

原会话右侧成员区可打开 Agent-Hub 会审协调员及各批次的专家。相同专业在不同批次分别显示。当前初始任务状态为「待派单」。客户端更新会话快照后刷新名单，切换或断线时清除旧展示。

快照对已确认批次再次读取 Java 的来源绑定及当前尝试证据。宿主只向已授权的原会话返回匹配成员的派单操作和意见状态。有效的发送租约显示「派单中」。回执不明确或发送租约过期时显示「待核实」。只有已持久化的受理记录及任务标识才显示「已受理」。意见通过、拒收和待复核分别引用已记录的意见修订、拒收码和未裁决冲突。协调员详情按批次显示同一组证据。刷新不创建派单，意见原文仍走独立授权接口。

从协调员批次或专家详情打开执行 Graph，选择成员后可查看当前和历史尝试的步骤。Graph 和轨迹请求由宿主验证原消息的确认记录及实际成员，再使用当前登录主体读取 Java 数据。每次步骤详情查询都重查材料访问权。已撤销授权的步骤仅返回脱敏信息。采集冲突缩短连续前缀后，详情也仅能读取前缀中的序号。

步骤中的明确页引用可以打开原页文本预览。宿主验证原会话和批次归属。Java 在同一读快照里核对连续前缀、步骤中记录的原始引用和当前的材料授权，再读取准确的材料页。轮询得到拒绝、步骤脱敏或切换引用后，客户端清除先前展示的文本。

在原生成员详情打开某一专家当前已验收的意见。宿主复核来源会话和确认名单后，向编排服务提供本条委托的来源绑定。编排服务按批次、成员、尝试和意见修订读取已验收记录，并同时核对项目角色和授予该尝试的材料，验证引文确实出现在所标页码。用户可在其他专家待补件期间查看意见。关闭面板、改变会话或权限检查被拒绝时撤下正文。

负责人只能对 Java 标记可重试的当前失败尝试提交理由。宿主用来源会话、消息、批次、成员、失败尝试和原理由计算稳定请求键。重发同一操作可恢复回执。Java 在锁定批次与成员的事务里再次检查负责人的权限、确认来源和旧受理记录。成功时登记一个新尝试和待派发操作，旧回执保留在历史。冻结批次拒绝新重试。添加尝试回执表示已排队，收到对应远端证据才显示专家已受理。

## 原会话定向补件

Java 只公布当前生效的缺件请求。缺件卡绑定来源消息、计划修订、批次、成员、尝试、请求号和材料类别。宿主后台用稳定卡片标识持久登记引用。快照只展示仍有来源授权且当前可补件的卡片。多个批次中的同一专业各自保留自己的卡片。

用户从选定的缺件卡回复，上传一份该请求所需的 PDF。客户端沿用原生 PDF 分块上传，以不透明的 `replyTo` 指明目标，复用提交键恢复丢失的聊天回执。宿主从当前会话的持久记录解析成员和批次，在独立队列登记。后台消费时先复核原命令和当前批次。若已有相同提交的持久化回执，则恢复该回执。新提交需要请求仍有效，并在读取附件前重新复核来源会话和项目。Java 在写入事务中拦截旧请求和对同一请求的第二次续接。

补件上传成功只表示已登记。协调员在取得本次续接操作自己的受理记录后显示已受理。原远端任务返回工作中并且当前请求有对应受理回执时，成员状态回到审查中。补件材料只授权给目标专家，既往已采纳的其他专家意见保持原修订。用途不明确时选择「待确认用途」。Java 在当前批次和缺件请求下持久登记该材料，不派单。后台把待负责人裁决卡恢复到发起会审的原会话。负责人选择作为附件或正文修订，并填写理由后提交。Java 在裁决事务内重查项目所有者、当前正文、成员尝试和缺件请求，拒绝过期裁决。重复提交相同决定可恢复已有回执。正文发生变化时发布新版本并冻结原批次。正文摘要相同则保留原版本和批次。裁决完成后待办卡退出，原会话中的结果以已确认回执为准。

## 原生会话报告卡

Java 仅向带有效来源绑定的确认回执提供已提交的报告引用。每个引用包含报告修订及摘要。宿主后台重新校验来源会话，分页检查已经导入的批次。确认批次的所有必审交付通过验收并由 Java 生成报告后，宿主按「批次、报告修订」将引用写入原会话的卡片和事件序列。同一修订的重试复用已经提交的卡片。若同一修订返回不同摘要，保留原记录并停止展示该引用，直到来源与持久记录重新一致。

原会话快照返回当前报告引用前，复核消息、项目、批次、确认计划修订和摘要。客户端显示由 Agent-Hub 发布的报告及修订。切换会话或撤销读取权后，客户端清除卡片。用户展开报告后，宿主比对原会话的持久化卡片和 Java 确认回执，再请求该修订的正文。Java 在同一读快照中复核来源消息、当前项目权限和全部意见引用的材料授权，核对引文确实位于对应版本和页码。任一引用授权失效时拒绝正文读取。客户端展现原委托重点和各专家署名意见，按材料编号、版本和页码展示核验引文。有未裁决的冲突时显示「复核中」。关闭报告、切换会话或正文复核被拒绝后清除正文。

## 验证入口

宿主的调用契约见 [`test_native_chat_route.py`](../../../../../../tests/contract_review/test_native_chat_route.py)。跨仓业务设计见 `infrastructure-contract-review/docs/03-architecture/L2-Low-Level-Design/contract-expert-review.md` 的「主会话委托、成员登记与结果回传」。


## Windows 原生会审联调目录包

在 Windows PowerShell 7 中将已核验的 Gateway wheel 传给 Electron 构建脚本。

```powershell
.\scripts\build-electron-exe.ps1 -Test -NoSign -SkipInstaller -GatewayWheelPath C:\path\to\agent_gateway-0.0.1-py3-none-any.whl
```

脚本在独立的 Python 3.11 虚拟环境同步锁定依赖，然后安装指定的 Gateway wheel。编译和冻结校验使用临时数据根及旧布局开关，避开构建期的用户数据迁移。PyInstaller 使用测试虚拟环境，冻结后端的验证子进程会检查原生会审 RPC 能否到达预期的权限边界。联调产物位于 `dist/native-gateway-wheel-test/`。正式构建仍从 WorkSwarm 依赖锁取得 Gateway。
