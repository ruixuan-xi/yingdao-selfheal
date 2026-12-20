<#
.SYNOPSIS
    确保屏幕已点亮且已解锁；锁屏时调用影刀「屏幕解锁」应用。

.DESCRIPTION
    流程：
      1. 读取显示器电源状态（GUID_CONSOLE_DISPLAY_STATE：0=灭、1=亮、2=变暗）。
      2. 请求 Windows 保持显示器点亮（SetThreadExecutionState）。
      3. 屏幕亮且未锁屏 -> 直接返回 ready=true，不运行解锁应用。
      4. 已锁屏 -> 通过 xbot-cli task run 运行影刀已发布应用「屏幕解锁」。
      5. 确认“未锁屏 + 屏幕亮”后才返回 ready=true。

    退出码：0 = 屏幕已亮且已解锁；1 = 超时或失败。

.PARAMETER Json
    输出 JSON（方便其他脚本 / DSH 读取）。

.PARAMETER AppId
    本地已发布的影刀「屏幕解锁」应用 UUID。不传时读环境变量 SCREEN_UNLOCK_YINGDAO_APP_UUID，
    再读运行目录 .env 的同名配置；不再硬编码任何机器的本地 UUID。

.PARAMETER TimeoutSeconds
    整个流程的最长等待秒数，默认 90。

.PARAMETER PollMilliseconds
    轮询间隔毫秒，默认 500。

.PARAMETER MaxUnlockAttempts
    最多调用「屏幕解锁」应用的次数，默认 2。

.NOTES
    本程序只调用本机已配置好的影刀「屏幕解锁」应用，不保存或输出密码。
    依赖同目录的 Test-LockState.ps1 和本机 xbot-cli。
#>
[CmdletBinding()]
param(
    [string]$AppId = '',
    [switch]$Json,
    [ValidateRange(10, 300)][int]$TimeoutSeconds = 90,
    [ValidateRange(200, 5000)][int]$PollMilliseconds = 500,
    [ValidateRange(1, 5)][int]$MaxUnlockAttempts = 2
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { }

function Get-ConfiguredUnlockAppId {
    if ($env:SCREEN_UNLOCK_YINGDAO_APP_UUID -and $env:SCREEN_UNLOCK_YINGDAO_APP_UUID.Trim()) {
        return $env:SCREEN_UNLOCK_YINGDAO_APP_UUID.Trim()
    }
    if ($env:YINGDAO_SELFHEAL_HOME -and $env:YINGDAO_SELFHEAL_HOME.Trim()) {
        $runtimeHome = $env:YINGDAO_SELFHEAL_HOME.Trim()
    } elseif ($env:LOCALAPPDATA) {
        $runtimeHome = Join-Path $env:LOCALAPPDATA 'yingdao-selfheal'
    } else {
        $runtimeHome = Join-Path $HOME '.local/share/yingdao-selfheal'
    }
    $envFile = Join-Path $runtimeHome '.env'
    if (Test-Path -LiteralPath $envFile) {
        foreach ($line in Get-Content -LiteralPath $envFile -Encoding UTF8 -ErrorAction SilentlyContinue) {
            if ($line -match '^\s*SCREEN_UNLOCK_YINGDAO_APP_UUID\s*=\s*(.*)$') {
                return $Matches[1].Trim().Trim('"').Trim("'")
            }
        }
    }
    return ''
}

$script:AppId = if ($AppId.Trim()) { $AppId.Trim() } else { Get-ConfiguredUnlockAppId }
$script:Dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$script:LockScript = Join-Path $script:Dir 'Test-LockState.ps1'
$script:Probe = $null

if (-not ('ScreenReady.DisplayProbe' -as [type])) {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -ReferencedAssemblies System.Windows.Forms -TypeDefinition @'
using System;
using System.Windows.Forms;
using System.Runtime.InteropServices;

namespace ScreenReady
{
    public sealed class DisplayProbe : NativeWindow
    {
        [StructLayout(LayoutKind.Sequential)]
        struct POWERBROADCAST_SETTING { public Guid PowerSetting; public uint DataLength; public uint Data; }

        [DllImport("user32.dll", SetLastError = true)]
        static extern IntPtr RegisterPowerSettingNotification(IntPtr hRecipient, ref Guid PowerSettingGuid, uint Flags);

        [DllImport("user32.dll", SetLastError = true)]
        static extern bool UnregisterPowerSettingNotification(IntPtr handle);

        static readonly Guid GUID_CONSOLE_DISPLAY_STATE = new Guid("6FE69556-704A-47A0-8F24-C28D936FDA47");
        IntPtr registration = IntPtr.Zero;
        public int State = -1;

        public DisplayProbe()
        {
            CreateHandle(new CreateParams());
            Guid g = GUID_CONSOLE_DISPLAY_STATE;
            registration = RegisterPowerSettingNotification(this.Handle, ref g, 0);
        }

        protected override void WndProc(ref Message m)
        {
            if (m.Msg == 0x0218 && m.WParam.ToInt32() == 0x8013)
            {
                var pbs = (POWERBROADCAST_SETTING)Marshal.PtrToStructure(m.LParam, typeof(POWERBROADCAST_SETTING));
                if (pbs.PowerSetting == GUID_CONSOLE_DISPLAY_STATE) State = (int)pbs.Data;
            }
            base.WndProc(ref m);
        }

        public void Close()
        {
            if (registration != IntPtr.Zero)
            {
                UnregisterPowerSettingNotification(registration);
                registration = IntPtr.Zero;
            }
            if (this.Handle != IntPtr.Zero) DestroyHandle();
        }
    }

    public static class ExecutionState
    {
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern uint SetThreadExecutionState(uint esFlags);

        // ES_CONTINUOUS | ES_DISPLAY_REQUIRED：在调用进程存活期间保持显示器点亮
        public static bool KeepDisplayOn() { return SetThreadExecutionState(0x80000000u | 0x00000002u) != 0; }

        // 清除本线程的执行状态请求，恢复系统正常息屏策略
        public static void Release() { SetThreadExecutionState(0x80000000u); }
    }
}
'@
}

function Initialize-DisplayProbe {
    $probe = New-Object ScreenReady.DisplayProbe
    $until = (Get-Date).AddSeconds(2)
    do {
        [System.Windows.Forms.Application]::DoEvents()
        Start-Sleep -Milliseconds 30
    } while ($probe.State -lt 0 -and (Get-Date) -lt $until)
    return $probe
}

function Update-DisplayState {
    # 处理隐藏窗口消息队列，让 RegistryPowerSettingNotification 的初值与变化消息进来
    for ($i = 0; $i -lt 4; $i++) {
        [System.Windows.Forms.Application]::DoEvents()
        Start-Sleep -Milliseconds 25
    }
    return $script:Probe.State
}

function Convert-DisplayCode {
    param([int]$Code)
    switch ($Code) {
        0 { return 'Off' }
        1 { return 'On' }
        2 { return 'Dim' }
        default { return 'Unknown' }
    }
}

function Get-LockState {
    # 复用已验证的 Test-LockState.ps1；Samples=1 作为快速采样
    $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $lines = & $ps -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $script:LockScript -Json -Samples 1 2>$null
    $code = $LASTEXITCODE
    try {
        $obj = (($lines | Out-String) | ConvertFrom-Json)
        return [pscustomobject]@{ State = [string]$obj.state; Detail = [string]$obj.detail; ExitCode = $code }
    } catch {
        return [pscustomobject]@{ State = 'Unknown'; Detail = "lock state output unreadable (exit=$code)"; ExitCode = $code }
    }
}

function Invoke-UnlockApp {
    param([int]$TaskTimeoutSeconds = 60)

    $cliCmd = Join-Path $env:APPDATA 'npm\xbot-cli.cmd'
    if (-not (Test-Path -LiteralPath $cliCmd)) {
        throw "xbot-cli.cmd not found: $cliCmd"
    }

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $env:ComSpec
    $psi.Arguments = '/d /c ""' + $cliCmd + '" task run ' + $script:AppId + ' --timeout ' + $TaskTimeoutSeconds + ' --json"'
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8

    $p = [System.Diagnostics.Process]::Start($psi)
    $outTask = $p.StandardOutput.ReadToEndAsync()
    $errTask = $p.StandardError.ReadToEndAsync()
    $waitMs = ($TaskTimeoutSeconds + 15) * 1000
    if (-not $p.WaitForExit($waitMs)) {
        try { $p.Kill() } catch { }
        return [pscustomobject]@{ ExitCode = -1; TaskId = $null; Ok = $false; Status = 'timeout'; Detail = 'xbot-cli task run did not exit in time' }
    }
    $stdout = $outTask.Result
    $stderr = $errTask.Result

    $obj = $null
    try { $obj = $stdout.Trim() | ConvertFrom-Json } catch {
        $a = $stdout.IndexOf('{'); $b = $stdout.LastIndexOf('}')
        if ($a -ge 0 -and $b -gt $a) { try { $obj = $stdout.Substring($a, $b - $a + 1) | ConvertFrom-Json } catch { } }
    }

    $taskId = $null; $ok = $null; $status = $null
    if ($obj) {
        try { $taskId = [string]$obj.task_id } catch { }
        try { $ok = [bool]$obj.ok } catch { }
        try { $status = [string]$obj.data.status.statusName } catch { }
    }
    $detail = ''
    if (-not $obj) { $detail = (($stdout + ' ' + $stderr).Trim() -replace '\s+', ' ') }
    if ($detail.Length -gt 400) { $detail = $detail.Substring(0, 400) }
    return [pscustomobject]@{ ExitCode = $p.ExitCode; TaskId = $taskId; Ok = $ok; Status = $status; Detail = $detail }
}

if (-not (Test-Path -LiteralPath $script:LockScript)) {
    throw "Test-LockState.ps1 not found: $($script:LockScript)"
}

$start = Get-Date
$deadline = $start.AddSeconds($TimeoutSeconds)
$result = [ordered]@{
    time           = $start.ToString('yyyy-MM-dd HH:mm:ss zzz')
    ready          = $false
    summary        = ''
    displayBefore  = 'Unknown'
    displayNow     = 'Unknown'
    lockBefore     = 'Unknown'
    lockNow        = 'Unknown'
    wakeRequested  = $false
    unlockAppRan   = $false
    unlockAttempts = 0
    unlockTasks    = @()
    elapsedSeconds = 0
}

try {
    $script:Probe = Initialize-DisplayProbe
    $result.displayBefore = Convert-DisplayCode $script:Probe.State

    # 无论初始亮灭都保持显示器点亮直到本程序结束；若先前是灭的，这也会重置空闲计时并点亮它
    $result.wakeRequested = [ScreenReady.ExecutionState]::KeepDisplayOn()

    $lastLock = $null
    $firstCheck = $true

    while ($true) {
        $displayCode = Update-DisplayState
        $lock = Get-LockState
        $lastLock = $lock
        if ($firstCheck) { $result.lockBefore = $lock.State; $firstCheck = $false }
        $displayOn = ($displayCode -eq 1 -or $displayCode -eq 2)

        if ($lock.State -eq 'Unlocked' -and $displayOn) {
            $result.ready = $true
            $result.displayNow = Convert-DisplayCode $displayCode
            $result.lockNow = $lock.State
            break
        }

        $remaining = ($deadline - (Get-Date)).TotalSeconds
        if ($remaining -le 0) {
            $result.displayNow = Convert-DisplayCode $displayCode
            $result.lockNow = $lock.State
            break
        }

        if ($lock.State -eq 'Locked' -and $displayOn) {
            if (-not $script:AppId) {
                $result.displayNow = Convert-DisplayCode $displayCode
                $result.lockNow = $lock.State
                $result.summary = '电脑已锁屏，但未配置 SCREEN_UNLOCK_YINGDAO_APP_UUID，无法自动解锁'
                break
            }
            if ($result.unlockAttempts -lt $MaxUnlockAttempts) {
                $result.unlockAttempts++
                $result.unlockAppRan = $true
                $taskTimeout = [int][Math]::Max(10, [Math]::Min(60, $remaining))
                $task = Invoke-UnlockApp -TaskTimeoutSeconds $taskTimeout
                $result.unlockTasks += $task
                # 给系统一点时间应用解锁结果，再重新检查
                Start-Sleep -Milliseconds ([Math]::Min(500, [Math]::Max(200, $PollMilliseconds)))
                continue
            }
        }

        Start-Sleep -Milliseconds ([Math]::Min($PollMilliseconds, [Math]::Max(50, [int]($remaining * 1000))))
    }

    if ($result.ready) {
        if ($result.unlockAppRan) {
            $result.summary = '已调用「屏幕解锁」应用，屏幕已亮且未锁屏'
        } else {
            $result.summary = '屏幕已亮且未锁屏，无需运行解锁应用'
        }
    } elseif (-not $result.summary) {
        $result.summary = '屏幕未能进入“亮屏 + 未锁屏”状态（超时或失败）'
    }
} catch {
    $result.summary = "执行异常: $($_.Exception.Message)"
} finally {
    if ($script:Probe) {
        try { [ScreenReady.ExecutionState]::Release() } catch { }
        try { $script:Probe.Close() } catch { }
    }
    $result.elapsedSeconds = [Math]::Round(((Get-Date) - $start).TotalSeconds, 1)
}

if ($Json) {
    [pscustomobject]$result | ConvertTo-Json -Depth 6
} else {
    Write-Output ("[{0}] {1}" -f $result.time, $result.summary)
    Write-Output ("  显示器: 之前 {0} -> 现在 {1}；锁屏: 之前 {2} -> 现在 {3}" -f $result.displayBefore, $result.displayNow, $result.lockBefore, $result.lockNow)
    Write-Output ("  解锁应用: 运行={0}，调用次数={1}，耗时={2}s" -f $result.unlockAppRan, $result.unlockAttempts, $result.elapsedSeconds)
    foreach ($t in $result.unlockTasks) {
        Write-Output ("  task: id={0} ok={1} status={2} exit={3}" -f $t.TaskId, $t.Ok, $t.Status, $t.ExitCode)
    }
}

if ($result.ready) { exit 0 } else { exit 1 }
