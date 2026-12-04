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
  - tests/contract_review/test_native_chat_route.py
---

# WorkSwarm 原会话合同会审接口

## 运行边界

Gateway 用已验证的登录身份和请求会话访问 AgentServer。宿主要求受信的内部凭据，把委托限定在宿主实例、登录用户和来源会话内，并从当前会话元数据取得项目。开启接入时，Gateway 配置 `REVIEW_NATIVE_AGENT_HTTP_URL`，两侧配置 `JIUWENSWARM_GATEWAY_INTERNAL_TOKEN`。宿主配置 `REVIEW_NATIVE_HOST_ID`、`REVIEW_API_URL` 和 `REVIEW_WORKBENCH_SIGNING_KEY`。

## 请求与状态

| Gateway 方法 | AgentServer 接口 | 请求和结果 |
| --- | --- | --- |
| `chat.send` | `POST /api/v1/chat/completions` | 显式 `contract_review` 携带提交键和附件引用。宿主返回 `messageId` 和接收状态，同键同内容复用已有委托。普通聊天沿用常规路径。 |
| `contract_review.status` | `GET /api/v1/contract-review/commands/{messageId}` | 原会话用稳定消息 ID 读取 `pending`、`failed` 或 `plan_ready`。扫描件无正文时可返回页码，计划回执通过当前 Java 项目授权后返回。 |
| `contract_review.confirm` | `POST /api/v1/contract-review/commands/{messageId}/confirm` | 提交用户看到的 `planId`、`rev` 和 `digest`。宿主从原委托复核计划标识，再把修订号与摘要交给 Java 裁决。首次确认返回 201，同内容重试返回 200，均包含 `messageId`、`runId`、`memberIds` 和 `replay`。 |

读取和确认时，宿主重查来源会话的所有者、项目及有效性。其他来源或已撤销的项目权限返回 404。Java 统一校验负责人权限、计划修订及摘要，并原子登记批次、成员任务及待派发记录。已存在且尚未确认的过期修订返回 `REVISION_CONFLICT`，专家授权撤销返回 `EXPERT_GRANT_REVOKED`。状态和确认响应禁用缓存，错误只保留供调用方处理的公开字段。

## 验证入口

宿主的调用契约见 [`test_native_chat_route.py`](../../../../../../tests/contract_review/test_native_chat_route.py)。跨仓业务设计见 `infrastructure-contract-review/docs/03-architecture/L2-Low-Level-Design/contract-expert-review.md` 的「主会话委托、成员登记与结果回传」。
