# Security Policy

## Supported versions

ModelGuard 目前处于 `0.1.x` 阶段，安全修复只保证应用在 `main` 分支的最新提交上。

## Reporting a vulnerability

请通过 GitHub 的 **Private vulnerability reporting** 提交：

1. 打开仓库的 **Security** 标签页；
2. 选择 **Report a vulnerability**；
3. 描述影响版本、复现步骤、影响范围，以及你建议的修复方向。

请不要在公开 Issue、讨论区或 PR 中披露未修复的漏洞细节。维护者会尽快确认并给出处理计划。

## Scope

以下问题属于本项目的安全范围：

- 网关鉴权绕过、API Key 哈希/校验缺陷；
- Provider 凭据或通知目标/签名密钥的加密与泄漏问题；
- 审计事件规则绕过（例如危险命令、敏感路径、外网访问漏检）；
- 通知投递、Webhook 签名校验与 Bitable 同步中的注入或越权；
- 控制台 XSS、CSRF、路径穿越与静态资源缓存风险。

以下通常是部署环境问题，不属于本项目代码漏洞：

- 未启用反向代理 / TLS 的裸机部署；
- 使用默认 bootstrap 密钥或把 `mg_` 密钥提交到仓库；
- 在不可信网络中直接暴露控制台 API（当前版本不内置多用户登录与 RBAC）。

## Hardening checklist for operators

- 设置随机的 `MODELGUARD_SECRET_KEY`，不要使用仓库默认值；
- 通过反向代理启用 HTTPS，并限制控制台访问来源；
- 只把网关密钥分发给需要调用模型的客户端，定期轮换；
- 不要把真实飞书或模型供应商凭据写入镜像、Compose 文件或提交历史；
- 生产环境使用 PostgreSQL 与独立任务队列，并按需接入统一身份认证。
