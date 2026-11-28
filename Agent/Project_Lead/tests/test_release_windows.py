import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from Agent.Project_Lead import release_windows as win


class ReleaseWindowsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.rows = {role: {"Role": role, "Pid": n, "Workers": 1, "StartMs": 20,
                            "SocketMs": 21, "Status": "connected"}
                     for n, role in enumerate(win.ROLES, 10)}
        self.starts = []
        self.missing_receipt = None
        self.saved = None
        self.settings = self.root / "Agent/Project_Lead/settings.toml"
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text("approved = true", encoding="utf-8")

    def workers(self, root, *args):
        if args and args[0] == "-RestartRole":
            role = args[1]
            row = self.rows[role]
            if row["Pid"] == int(args[3]) and row["StartMs"] == int(args[5]):
                self.starts.append(role)
                now = int(args[7]) + 1
                row.update(Pid=row["Pid"] + 100, StartMs=now, SocketMs=now + 1)
            if self.missing_receipt == role:
                self.missing_receipt = None
                raise OSError("interrupted before saving restart receipt")
            return {role: row}
        return self.rows

    def checkpoint(self, state):
        self.saved = json.loads(json.dumps(state))

    def test_resume_does_not_repeat_a_completed_restart_or_a_lost_receipt(self):
        with patch.object(win, "_workers", self.workers):
            state = win.capture(self.root)
            self.missing_receipt = win.ROLES[2]
            with self.assertRaises(OSError):
                win.restart_verify(self.root, state, self.checkpoint)
            results = win.restart_verify(self.root, self.saved, self.checkpoint)
        self.assertEqual(self.starts, list(win.ROLES))
        self.assertEqual(len(results), 8)
        self.assertTrue(all(row["connected"] and row["workers"] == 1 for row in results))
        self.assertEqual(results[-1]["role"], "Project_Lead")

    def test_change_to_protected_files_stops_before_any_restart(self):
        with patch.object(win, "_workers", self.workers):
            state = win.capture(self.root)
            self.settings.write_text("approved = false", encoding="utf-8")
            with self.assertRaisesRegex(win.ReleaseWindowsError, "설정"):
                win.restart_verify(self.root, state, self.checkpoint)
        self.assertFalse(self.starts)

    def test_duplicate_and_stale_socket_are_not_success(self):
        with patch.object(win, "_workers", self.workers):
            self.rows[win.ROLES[0]]["Workers"] = 2
            with self.assertRaisesRegex(win.ReleaseWindowsError, "중복"):
                win.capture(self.root)
        row = dict(self.rows[win.ROLES[0]], Workers=1, StartMs=100, SocketMs=98)
        state = {"deployed_after_ms": 90, "at_deploy": {win.ROLES[0]: {"pid": 1, "start_ms": 3}}}
        with self.assertRaisesRegex(win.ReleaseWindowsError, "재연결"):
            win._verified(win.ROLES[0], row, state)

    @unittest.skipUnless(os.name == "nt" and shutil.which("pwsh.exe"), "requires Windows PowerShell 7")
    def test_powershell_keeps_replacement_when_restart_receipt_was_lost(self):
        # A fixture PID, CIM provider and role launcher exercise the actual lock and
        # compare-and-restart path, without looking up or starting any real workers.
        common = self.root / "Agent/Common"
        common.mkdir()
        source = Path(win.__file__).resolve().parents[1] / "Common/Start-Workers.ps1"
        shutil.copyfile(source, common / source.name)
        role = common.parent / "Project_Lead"
        runtime = role / ".runtime"
        runtime.mkdir()
        (runtime / "worker.pid").write_text("20", encoding="ascii")
        (role / "manage.ps1").write_text(
            '''param($Action)
if ($Action -ne 'Restart') { throw 'Unexpected action' }
Add-Content -LiteralPath "$PSScriptRoot/actions.txt" $Action
Set-Content -LiteralPath "$PSScriptRoot/.runtime/worker.pid" 30
''', encoding="utf-8")
        driver = self.root / "probe.ps1"
        driver.write_text('''
$ErrorActionPreference = 'Stop'
$roleDir = Join-Path $PSScriptRoot 'Agent/Project_Lead'
$whenOld = [datetime]::Now.AddMinutes(-2)
$whenNew = [datetime]::Now.AddMinutes(-1)
$oldMs = ([DateTimeOffset]$whenOld).ToUnixTimeMilliseconds()
$newMs = ([DateTimeOffset]$whenNew).ToUnixTimeMilliseconds()
function Get-CimInstance {
    param($ClassName,$Filter)
    $rolePid = [int](Get-Content -LiteralPath "$roleDir/.runtime/worker.pid")
    [pscustomobject]@{ CommandLine = ('"{0}" serve' -f (Join-Path $roleDir 'main.py'))
        ProcessId = $rolePid; ParentProcessId = 1
        CreationDate = if ($rolePid -eq 20) { $whenOld } else { $whenNew } }
}
$stamp = $whenNew.AddSeconds(1).ToString('yyyy-MM-dd HH:mm:ss,fff')
Set-Content -LiteralPath "$roleDir/.runtime/agent.log" -Value "$stamp INFO Socket Mode 연결 완료" -Encoding UTF8
$script = Join-Path $PSScriptRoot 'Agent/Common/Start-Workers.ps1'
$opt = @{RestartRole='Project_Lead'; ExpectedProcessId=20; ExpectedStartMs=$oldMs
         DeployedAfterMs=$newMs; AsJson=$true}
& $script @opt
& $script @opt
''', encoding="utf-8")
        result = subprocess.run([shutil.which("pwsh.exe"), "-NoProfile", "-NonInteractive", "-File", str(driver)],
                                capture_output=True, timeout=110, check=True)
        records = [json.loads(line)[0] for line in result.stdout.decode("utf-8-sig").splitlines() if line]
        self.assertEqual([r["Pid"] for r in records], [30, 30])
        self.assertEqual([r["Status"] for r in records], ["connected", "connected"])
        self.assertEqual((role / "actions.txt").read_text().splitlines(), ["Restart"])
