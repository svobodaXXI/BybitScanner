"""Demand-start the registered diagnostic task; never control trading runtime."""
import argparse
import os
from pathlib import Path
import subprocess

_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
try {
    $task = Get-ScheduledTask -TaskName 'BybitScanner-Palantir-PC' -TaskPath '\' -ErrorAction Stop
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $owner = $task.Principal.UserId
    if ($owner -ne $identity.User.Value) {
        $account = New-Object System.Security.Principal.NTAccount -ArgumentList $owner
        $ownerSid = $account.Translate([System.Security.Principal.SecurityIdentifier])
        if ($ownerSid.Value -ne $identity.User.Value) { throw 'owner' }
    }
    if ($task.Principal.LogonType -notin @('Interactive','InteractiveToken')) { throw 'logon' }
    if ($task.Principal.RunLevel -notin @('Limited','LeastPrivilege')) { throw 'privilege' }
    if ($task.Settings.MultipleInstances -ne 'IgnoreNew') { throw 'instances' }
    if (@($task.Triggers | Where-Object { $null -ne $_ }).Count -ne 0) { throw 'trigger' }
    $actions = @($task.Actions)
    if ($actions.Count -ne 1) { throw 'actions' }
    $action = $actions[0]
    $root = Join-Path $env:LOCALAPPDATA 'BybitScanner-Palantir-PC'
    $expected = '-E -s -m tools.windows_palantir_poller --state-root "' + $root + '" --serve'
    if ($action.Arguments -ine $expected -or
        [IO.Path]::GetFileName($action.Execute) -ine 'pythonw.exe' -or
        -not [IO.Path]::IsPathRooted($action.Execute) -or
        -not [IO.Path]::IsPathRooted($action.WorkingDirectory) -or
        -not (Test-Path -LiteralPath $action.Execute -PathType Leaf) -or
        -not (Test-Path -LiteralPath (Join-Path $action.WorkingDirectory 'tools\windows_palantir_poller.py') -PathType Leaf)) { throw 'action' }
    if ($task.State -eq 'Running') { Write-Output 'TASK_RUNNING'; exit 0 }
    if ($task.State -ne 'Ready') { throw 'state' }
    if ($start) {
        Start-ScheduledTask -InputObject $task -ErrorAction Stop
        Write-Output 'TASK_START_REQUESTED'
    } else {
        Write-Output 'TASK_READY'
    }
    exit 0
} catch {
    Write-Output 'TASK_UNPROVEN'
    exit 2
}
"""


def ensure(*, start=True, runner=subprocess.run, platform=None, env=None):
    if (os.name if platform is None else platform) != "nt":
        return "NOT_APPLICABLE"
    env = os.environ if env is None else env
    root = env.get("SystemRoot", "")
    if not root or not env.get("LOCALAPPDATA"):
        return "TASK_UNPROVEN"
    executable = str(Path(root) / "System32/WindowsPowerShell/v1.0/powershell.exe")
    clean = {key: env[key] for key in ("SystemRoot", "WINDIR", "LOCALAPPDATA",
             "USERPROFILE", "TEMP", "TMP", "ProgramFiles", "ProgramData") if key in env}
    try:
        result = runner([executable, "-NoProfile", "-NonInteractive", "-Command",
                         ("$start = $true\n" if start else "$start = $false\n") + _SCRIPT],
                        env=clean, stdin=subprocess.DEVNULL, capture_output=True,
                        text=True, errors="replace", timeout=10,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False)
        status = result.stdout.strip()
        allowed = {"TASK_RUNNING", "TASK_START_REQUESTED"} if start else {"TASK_RUNNING", "TASK_READY"}
        return status if result.returncode == 0 and status in allowed else "TASK_UNPROVEN"
    except Exception:
        return "TASK_UNPROVEN"


def report_after_start(*, out=print, control=ensure):
    """Best-effort sidecar; no failure may change a completed trading result."""
    try:
        result = control()
        if result != "NOT_APPLICABLE":
            out("PALANTIR_TASK=" + result)
    except Exception:
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()
    state = ensure(start=not args.status)
    print("PALANTIR_TASK=" + state)
    return 0 if state in {"TASK_RUNNING", "TASK_START_REQUESTED", "TASK_READY"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
