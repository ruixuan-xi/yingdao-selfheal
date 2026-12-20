<#
.SYNOPSIS
    检测当前 Windows 会话是否处于锁屏状态。

.DESCRIPTION
    判断依据是“当前前台窗口属于哪个进程”，不依赖 DSH 的 sessionLocked 字段，
    也不依赖 OpenInputDesktop（Windows 11 锁屏时它仍可能返回 Default）：
      * 前台窗口属于 LockApp.exe  -> 已锁屏（Windows 锁屏界面）
      * 前台窗口属于 LogonUI.exe  -> 已锁屏（登录 / 凭据界面）
      * 前台窗口属于其他用户程序  -> 未锁屏
      * 没有前台窗口 / 查不到进程 -> 无法确定
    默认连续采样 3 次，结果全部一致才给出结论，避免锁屏 / 解锁切换瞬间的误判。

.PARAMETER Json
    输出 JSON（适合其他脚本 / RPA 调用）。

.PARAMETER Watch
    持续监测；状态发生变化时打印一次结果，按 Ctrl+C 退出。

.PARAMETER IntervalSeconds
    Watch 模式的采样间隔（秒），默认 2。

.PARAMETER Samples
    每次判定连续采样的次数，默认 3。

.EXAMPLE
    .\Test-LockState.ps1

.EXAMPLE
    .\Test-LockState.ps1 -Json

.EXAMPLE
    .\Test-LockState.ps1 -Watch

.NOTES
    退出码：0 = 未锁屏，1 = 已锁屏，2 = 无法确定
#>
[CmdletBinding()]
param(
    [switch]$Json,
    [switch]$Watch,
    [ValidateRange(0.2, 3600)][double]$IntervalSeconds = 2,
    [ValidateRange(1, 20)][int]$Samples = 3
)

$ErrorActionPreference = 'Stop'

# 统一用 UTF-8 输出，避免重定向 / 管道给其他程序时中文变成乱码
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { }

if (-not ('LockState.Native' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Text;
using System.Runtime.InteropServices;

namespace LockState
{
    public static class Native
    {
        [DllImport("user32.dll")]
        public static extern IntPtr GetForegroundWindow();

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);

        [DllImport("user32.dll")]
        public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint processId);
    }
}
'@
}

# 锁屏相关的系统进程：LockApp = 锁屏界面，LogonUI = 登录 / 凭据界面
$script:LockProcessNames = @('LockApp', 'LogonUI')

function Get-LockSample {
    # 采集一次：当前前台窗口属于哪个进程
    $hwnd = [LockState.Native]::GetForegroundWindow()
    $sample = [ordered]@{
        state       = 'Unknown'
        processName = $null
        processId   = $null
        windowTitle = ''
        windowClass = ''
    }

    if ($hwnd -eq [IntPtr]::Zero) {
        return [pscustomobject]$sample   # 没有前台窗口
    }

    [uint32]$procId = 0
    [void][LockState.Native]::GetWindowThreadProcessId($hwnd, [ref]$procId)

    $titleSb = New-Object System.Text.StringBuilder 512
    [void][LockState.Native]::GetWindowText($hwnd, $titleSb, $titleSb.Capacity)
    $classSb = New-Object System.Text.StringBuilder 256
    [void][LockState.Native]::GetClassName($hwnd, $classSb, $classSb.Capacity)
    $sample.windowTitle = $titleSb.ToString()
    $sample.windowClass = $classSb.ToString()

    if ($procId -eq 0) {
        return [pscustomobject]$sample
    }
    $sample.processId = [int]$procId

    $procName = $null
    try {
        $procName = (Get-Process -Id $procId -ErrorAction Stop).ProcessName
    } catch {
        # 进程可能刚好退出，稍等再试一次
        Start-Sleep -Milliseconds 30
        try { $procName = (Get-Process -Id $procId -ErrorAction Stop).ProcessName } catch { }
    }

    if (-not $procName) {
        return [pscustomobject]$sample   # 查不到进程，保持 Unknown
    }

    $sample.processName = $procName
    if ($script:LockProcessNames -contains $procName) {
        $sample.state = 'Locked'
    } else {
        $sample.state = 'Unlocked'
    }
    return [pscustomobject]$sample
}

function Get-LockVerdict {
    param([int]$SampleCount)

    $list = @()
    for ($i = 0; $i -lt $SampleCount; $i++) {
        $list += Get-LockSample
        if ($i -lt $SampleCount - 1) { Start-Sleep -Milliseconds 120 }
    }

    $consistent = $true
    for ($i = 1; $i -lt $list.Count; $i++) {
        if ($list[$i].state -ne $list[0].state) { $consistent = $false; break }
    }

    if ($consistent) { $state = $list[0].state } else { $state = 'Unknown' }
    $last = $list[$list.Count - 1]

    switch ($state) {
        'Locked' {
            $summary = '已锁屏'
            if ($last.processName -eq 'LockApp') {
                $detail = "前台窗口属于 LockApp.exe（Windows 锁屏界面）"
            } else {
                $detail = "前台窗口属于 LogonUI.exe（Windows 登录 / 凭据界面）"
            }
            $detail += "；PID $($last.processId)，标题「$($last.windowTitle)」"
        }
        'Unlocked' {
            $summary = '未锁屏'
            $detail = "前台窗口属于 $($last.processName).exe（PID $($last.processId)），不是锁屏程序"
            if ($last.windowTitle) { $detail += "，标题「$($last.windowTitle)」" }
        }
        default {
            $summary = '无法确定'
            if (-not $consistent) {
                $counts = @($list | Group-Object state | ForEach-Object { "$($_.Name)×$($_.Count)" }) -join '、'
                $detail = "连续采样结果不一致：$counts（可能正处于锁屏 / 解锁切换瞬间）"
            } elseif ($last.processName) {
                $detail = "前台窗口属于 $($last.processName).exe，但状态异常"
            } elseif ($last.windowClass) {
                $detail = "查不到前台窗口所属的进程（标题「$($last.windowTitle)」）"
            } else {
                $detail = '没有前台窗口（可能正处于锁屏 / 解锁切换瞬间）'
            }
        }
    }

    $sampling = if ($consistent) { "$SampleCount/$SampleCount 次采样一致" } else { '采样不一致' }

    $locked = $null
    if ($state -eq 'Locked') { $locked = $true } elseif ($state -eq 'Unlocked') { $locked = $false }

    return [pscustomobject]@{
        time       = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss zzz')
        state      = $state
        locked     = $locked
        summary    = $summary
        detail     = $detail
        sampling   = $sampling
        consistent = $consistent
        samples    = $list
    }
}

function Write-Verdict {
    param($Verdict)
    Write-Output ("[{0}] {1}" -f $Verdict.time, $Verdict.summary)
    Write-Output ("  依据: {0}" -f $Verdict.detail)
    Write-Output ("  采样: {0}" -f $Verdict.sampling)
}

if ($Watch) {
    $lastState = $null
    while ($true) {
        $verdict = Get-LockVerdict -SampleCount $Samples
        if ($verdict.state -eq 'Unknown') {
            # 切换瞬间不播报，稍后重试
            Start-Sleep -Milliseconds 250
            continue
        }
        if ($verdict.state -ne $lastState) {
            if ($Json) { $verdict | ConvertTo-Json -Depth 6 -Compress } else { Write-Verdict $verdict }
            $lastState = $verdict.state
        }
        Start-Sleep -Milliseconds ([int]($IntervalSeconds * 1000))
    }
}

$verdict = Get-LockVerdict -SampleCount $Samples
if ($Json) { $verdict | ConvertTo-Json -Depth 6 } else { Write-Verdict $verdict }
switch ($verdict.state) {
    'Locked'   { exit 1 }
    'Unlocked' { exit 0 }
    default    { exit 2 }
}
