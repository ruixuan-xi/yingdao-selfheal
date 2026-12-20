# 本机插件补丁

这里保存 **DSH 本机插件/基础设施** 的补丁记录、幂等重打脚本和回归测试。
这些补丁不是影刀调度失败的自愈业务，因此**不放进 `.agents/skills/yingdao-selfheal/`**：
skill 被加载时会把 `SKILL.md` 作为指令读入，这类平时不用的插件维护内容不应占用每次自愈的上下文。

只有插件升级、重装或怀疑补丁被覆盖时才需要来这里检查/重打；平时修复影刀流程不需要读取本目录。

## 当前补丁

| 插件 | 补丁 | 入口 |
|---|---|---|
| `dsh-plugin-feishu-im` 1.16.1 | 进度卡与最终回复 PATCH 竞态；审批/提问卡片按 RPA 工作区过滤 | [`feishu-plugin/README.md`](feishu-plugin/README.md) |
| `dsh-api-gateway` 23.0.3 | 12 处兼容/缺陷修补（4 个 `.patch`）＋会话改名路由 `gateway_session_rename.py` | [`dsh-api-gateway/README.md`](dsh-api-gateway/README.md) |

## 约定

1. 升级/重装相关插件后先 `--check`；退出 1 表示补丁缺失，执行 `--apply`。
2. 补丁脚本必须幂等；锚点找不到时退出 2、**不写文件**，提示按说明人工移植到新版。
3. 写入插件文件后需要重启 DSH Desktop（或重新加载插件）才生效；已结束的旧卡片不会被自动修复。
4. 本目录里的 `baselines/` 是当前本机版本的 before/after 快照，仅供 diff、回退和人工移植参考，**不要跨插件版本整文件覆盖**。

2026-12-15 已把原先放在 skill 里的插件维护内容迁到本目录：
`dsh-plugin-feishu-im` 的 `notify.js` 竞态、`answers.js` 工作区过滤，以及
`dsh-api-gateway` 的补丁包和会话改名路由。`yingdao-selfheal/SKILL.md` 中的飞书过滤
说明段已移除；将来升级插件后只看本目录，不需要加载自愈 skill 的上下文。

`setup/patches/feishu-plugin/baselines/` 只存 1.16.1 本机版本快照；`setup/patches/dsh-api-gateway/references/`
存上游 23.0.3 的补丁记录。升级后不要直接拿旧快照整文件覆盖新版。
