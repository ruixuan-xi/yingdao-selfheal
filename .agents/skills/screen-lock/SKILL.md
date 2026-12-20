---
name: screen-lock
description: 用户问电脑是否锁屏，或要求解锁屏幕时使用；直接调用已有脚本。
---

# 屏幕状态与解锁（临时请求）

脚本目录：`../yingdao-selfheal/scripts/`（相对本 skill 所在目录；从项目根为 `.agents/skills/yingdao-selfheal/scripts/`）。
只做下面两件事，不要进入 yingdao-selfheal 的 7 步自愈流程。

## 只判断是否锁屏（只读）

```powershell
powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "<脚本目录>\Test-LockState.ps1" -Json
```

- `state`：`Locked` = 已锁屏，`Unlocked` = 未锁屏，`Unknown` = 无法确定。
- 退出码 0/1/2 分别对应 未锁/已锁/无法确定；退出码 1 是正常结果，不是报错。
- 向用户回报 `state` 和 `detail`。

## 用户明确要求解锁屏幕

```powershell
powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "<脚本目录>\Ensure-ScreenReady.ps1" -Json -TimeoutSeconds 90
```

- 它会确认亮屏、判断锁屏；锁屏时调用影刀「屏幕解锁」应用，完成后复检。
- `ready=true` 才算成功；否则报告 `summary`。
- 用户只是问“锁屏了吗”时不要运行这个脚本——它会真的尝试解锁。
