"""Restart the deployed roles with their existing Windows launchers."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time


# Keep the receiving bot available while the other seven reconnect.
ROLES = ("Agent_Builder", "Project_Manager", "Position_Analyst", "Project_Coach",
         "Application_Writer", "Policy_Manager", "Records_Coordinator", "Project_Lead")


class ReleaseWindowsError(RuntimeError):
    """An operator-readable failure without process output or credentials."""


def _settings(root):
    paths = {root / ".codex/config.toml"}
    for role in ROLES:
        directory = root / "Agent" / role
        paths.update((directory / "settings.toml", directory / "settings.json"))
        runtime = directory / ".runtime"
        for folder in (runtime, runtime / "slack"):
            for pattern in ("settings.json", "slack-defaults.json", "slack-manifest.json", "google-key-path.txt",
                            "*.dpapi", "*.dpapi.json", "*.clixml"):
                paths.update(folder.glob(pattern))
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(paths) if path.is_file()}


def _workers(root, *options):
    shell = shutil.which("pwsh.exe") or str(
        Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe")
    # Each role loads its own credentials. Do not pass the receiving Slack bot's
    # process environment, including its Slack tokens, on to the other roles.
    allowed = {"ALLUSERSPROFILE", "APPDATA", "COMPUTERNAME", "COMSPEC", "HOMEDRIVE",
               "HOMEPATH", "LOCALAPPDATA", "OS", "PATH", "PATHEXT", "PROCESSOR_ARCHITECTURE",
               "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
               "PUBLIC", "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "TMP", "USERDOMAIN",
               "USERNAME", "USERPROFILE", "WINDIR", "CODEX_HOME", "PSMODULEPATH",
               "GOOGLE_APPLICATION_CREDENTIALS"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    args = [shell, "-NoProfile", "-NoLogo", "-NonInteractive", "-File",
            str(root / "Agent/Common/Start-Workers.ps1"), "-AsJson", *options]
    try:
        result = subprocess.run(args, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=subprocess.CREATE_NO_WINDOW, timeout=1200, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ReleaseWindowsError("Windows 작업자 관리 명령의 실행 상태를 확인해 주세요.") from error
    if result.returncode != 0:
        target = options[1] if options[:1] == ("-RestartRole",) else "전체"
        raise ReleaseWindowsError(f"{target} Windows 작업자 명령을 마치지 못했습니다. 실행 로그를 확인해 주세요.")
    try:
        rows = json.loads(result.stdout.decode("utf-8-sig", errors="replace").strip().splitlines()[-1])
        return {row["Role"]: row for row in rows}
    except (IndexError, KeyError, ValueError, TypeError) as error:
        raise ReleaseWindowsError("Windows 작업자 확인 결과를 읽을 수 없습니다.") from error


def _snapshot(root):
    rows = _workers(root, "-InspectOnly")
    if rows.keys() != set(ROLES):
        raise ReleaseWindowsError("여덟 역할의 Windows 작업자 목록을 확인해 주세요.")
    snapshot = {}
    for role, row in rows.items():
        if row["Workers"] > 1 or (row["Workers"] == 1 and not (row["Pid"] and row["StartMs"])):
            raise ReleaseWindowsError(f"{role} 기존 작업자의 중복 또는 PID 연결을 확인해 주세요.")
        snapshot[role] = {"pid": row["Pid"] or 0, "start_ms": row["StartMs"]}
    return snapshot


def capture(root):
    root = Path(root).resolve()
    return {"settings": _settings(root), "before": _snapshot(root), "finished": []}


def _check_settings(root, baseline):
    if _settings(root) != baseline["settings"]:
        raise ReleaseWindowsError("기존 Windows 운영 설정 또는 보호된 자격 증명 파일이 변경됐습니다.")


def _verified(role, row, baseline):
    prior = baseline["at_deploy"][role]
    if (row["Workers"] != 1 or row["Status"] != "connected" or not row["Pid"]
            or row["SocketMs"] < row["StartMs"] or row["StartMs"] < baseline["deployed_after_ms"]
            or (row["Pid"], row["StartMs"]) == (prior["pid"], prior["start_ms"])):
        raise ReleaseWindowsError(f"{role}의 배포 후 새 작업자 한 개와 Slack 재연결을 확인할 수 없습니다.")
    return {"role": role, "workers": 1, "pid": row["Pid"], "connected": True,
            "start_ms": row["StartMs"], "socket_ms": row["SocketMs"]}


def restart_verify(root, baseline, checkpoint):
    """Checkpoint JSON-serializable state across interruption, including Lead's own restart."""
    root = Path(root).resolve()
    _check_settings(root, baseline)
    if "at_deploy" not in baseline:
        baseline["deployed_after_ms"] = time.time_ns() // 1_000_000
        baseline["at_deploy"] = _snapshot(root)
        checkpoint(baseline)
    for role in ROLES:
        if role in baseline["finished"]:
            continue
        _check_settings(root, baseline)
        prior = baseline["at_deploy"][role]
        rows = _workers(root, "-RestartRole", role, "-ExpectedProcessId", str(prior["pid"]),
                        "-ExpectedStartMs", str(prior["start_ms"]),
                        "-DeployedAfterMs", str(baseline["deployed_after_ms"]))
        if role not in rows:
            raise ReleaseWindowsError(f"{role}의 재시작 결과가 없습니다.")
        _verified(role, rows[role], baseline)
        baseline["finished"].append(role)
        checkpoint(baseline)
    rows = _workers(root)
    if rows.keys() != set(ROLES):
        raise ReleaseWindowsError("복구 명령에서 여덟 역할의 최종 상태를 확인할 수 없습니다.")
    result = [_verified(role, rows[role], baseline) for role in ROLES]
    _check_settings(root, baseline)
    return result
