"""Deploy the exact reviewed pull request without replacing local settings or edits."""

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from Agent.Records_Coordinator.contracts import REMOTE, Review, excluded, repo_path


REPOSITORY = "SeokSim/AI_Agent"
BRANCH = "codex/records-review"
MAIN = "refs/heads/main"
SHA = re.compile(r"[0-9a-f]{40}")
ZERO = "0" * 40


class ReleaseError(RuntimeError):
    """A message suitable for the operator. Never include credentials or API responses."""


class ReleaseUnavailable(ReleaseError):
    """Temporary transport or remote service failure."""


def checked_sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value) or value == ZERO:
        raise ReleaseError("배포 대상의 정확한 Git 커밋을 확인해 주세요.")
    return value


def git_executable():
    executable = shutil.which("git.exe" if os.name == "nt" else "git")
    if executable:
        return executable
    if os.name == "nt":
        standard = Path(os.environ["ProgramFiles"], "Git/cmd/git.exe")
        if standard.is_file():
            return str(standard)
        # A worker launched at Windows logon may lack the desktop app's Git on PATH.
        shell = Path(os.environ["SystemRoot"], "System32/WindowsPowerShell/v1.0/powershell.exe")
        query = ("(Get-AppxPackage -Name 'OpenAI.CodexPrimaryRuntime*' | "
                 "Sort-Object Version -Descending | Select-Object -First 1).InstallLocation")
        try:
            location = subprocess.check_output([str(shell), "-NoProfile", "-NonInteractive", "-Command", query],
                                               stderr=subprocess.DEVNULL, timeout=20).decode().strip()
        except (OSError, UnicodeError, subprocess.SubprocessError):
            location = ""
        bundled = Path(location, "dependencies/native/git/cmd/git.exe")
        if location and bundled.is_absolute() and bundled.is_file():
            return str(bundled)
    raise ReleaseError("Windows 운영 계정의 Git 실행 파일을 확인해 주세요.")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ReleaseGit:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.binary = git_executable()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.upper().startswith(("GIT_", "GCM_"))
                    and not k.upper().endswith(("_TOKEN", "_SECRET", "_PASSWORD"))}
        self.env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_LITERAL_PATHSPECS="1",
                        GIT_NO_REPLACE_OBJECTS="1", PATH=str(Path(self.binary).parent) + os.pathsep
                        + os.environ.get("PATH", ""))
        self.prepared = None

    def _command(self, *args, data=None, allow=(0,)):
        cmd = [self.binary, "-C", str(self.root), "-c", "core.fsmonitor=false", "-c",
               f"core.hooksPath={os.devnull}", "-c", "core.quotePath=false", *args]
        try:
            result = subprocess.run(cmd, env=self.env, input=data or b"", capture_output=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired):
            raise ReleaseUnavailable("Git 실행 또는 원격 저장소 연결을 확인해 주세요.") from None
        if result.returncode not in allow:
            operation = "credential" if "credential" in args else args[0]
            failure = ReleaseUnavailable if operation in ("fetch", "ls-remote") else ReleaseError
            raise failure(f"Git {operation} 작업이 중단되었습니다 (종료 코드 {result.returncode}).")
        return result

    def _run(self, *args, data=None):
        return self._command(*args, data=data).stdout

    def _ancestor(self, older, newer):
        return self._command("merge-base", "--is-ancestor", older, newer, allow=(0, 1)).returncode == 0

    def _ref(self, ref):
        return checked_sha(self._run("rev-parse", "--verify", ref).decode().strip())

    def _origin(self):
        actual = self._run("remote", "get-url", "--all", "origin").decode().splitlines()
        if actual not in ([REMOTE], [REMOTE.removesuffix(".git")]):
            raise ReleaseError("운영 작업공간의 origin이 지정된 비공개 저장소와 다릅니다.")

    def _api(self, method, number, payload=None):
        if type(number) is not int or number < 1 or number > 999999999:
            raise ReleaseError("유효한 PR 번호를 확인해 주세요.")
        suffix = "/merge" if method == "PUT" else ""
        return self._request(method, f"pulls/{number}{suffix}", payload)

    def open_review_pr(self):
        self._origin()
        rows = self._request("GET", "pulls?state=open&base=main&head=SeokSim%3Acodex%2Frecords-review&per_page=2")
        if not isinstance(rows, list) or len(rows) > 1:
            raise ReleaseError("열린 검토 PR을 하나로 특정할 수 없습니다.")
        if not rows or rows[0].get("draft"):
            return None
        number = rows[0]["number"]
        return number, self.inspect(number)

    def actions_get(self, relative):
        if not re.fullmatch(r"[a-zA-Z0-9_.%/?=&-]+", relative) or ".." in relative or relative.startswith("/"):
            raise ReleaseError("시험 결과의 조회 경로를 확인해 주세요.")
        self._origin()
        return self._request("GET", "actions/" + relative)

    def _request(self, method, route, payload=None):
        # Credential Manager returns the secret to this process only, never in argv or a log.
        # Reset any inherited helper list, then select the installed Windows manager.
        helper_setting = "credential.helper"
        fields = self._run("-c", f"{helper_setting}=", "-c", f"{helper_setting}=manager", "credential", "fill",
                           data=b"protocol=https\nhost=github.com\npath=SeokSim/AI_Agent.git\nusername=SeokSim\n\n")
        creds = dict(line.split(b"=", 1) for line in fields.splitlines() if b"=" in line)
        token = creds.get(b"password", b"")
        if not token or b"\r" in token or b"\n" in token:
            raise ReleaseError("이 Windows 계정의 GitHub 저장소 인증을 확인해 주세요.")
        url = f"https://api.github.com/repos/{REPOSITORY}/{route}"
        request = Request(url, method=method, data=json.dumps(payload).encode() if payload is not None else None,
                          headers={"Authorization": "Bearer " + token.decode("ascii"),
                                   "Content-Type": "application/json", "Accept": "application/vnd.github+json",
                                   "User-Agent": "AI-Agent-Project-Lead"})
        try:
            with build_opener(NoRedirect()).open(request, timeout=25) as reply:
                return json.load(reply)
        except HTTPError as error:
            failure = ReleaseUnavailable if error.code in (408, 429, 500, 502, 503, 504) else ReleaseError
            raise failure(f"GitHub가 PR 요청을 처리하지 않았습니다 (HTTP {error.code}).") from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise ReleaseUnavailable("GitHub 응답을 확인할 수 없습니다. 원래 PR의 상태를 다시 확인해 주세요.") from None

    def inspect(self, pr_number):
        self._origin()
        info = self._api("GET", pr_number)
        base, head = info.get("base") or {}, info.get("head") or {}
        if (info.get("number") != pr_number or base.get("ref") != "main" or head.get("ref") != BRANCH
                or any((ref.get("repo") or {}).get("full_name") != REPOSITORY for ref in (base, head))):
            raise ReleaseError("같은 저장소의 검토 브랜치에서 main으로 제안한 PR만 반영할 수 있습니다.")
        merged = info.get("merged") is True
        if not merged and (info.get("state") != "open" or info.get("draft") or info.get("mergeable") is False):
            raise ReleaseError("PR이 병합 가능한 열린 검토 상태인지 확인해 주세요.")
        return {"head": checked_sha(head.get("sha")), "base": checked_sha(base.get("sha")),
                "mergeable_state": info.get("mergeable_state"),
                "state": info["state"], "merged": merged, "title": info.get("title") or f"PR #{pr_number}",
                "updated_at": info["updated_at"],
                "merge_sha": checked_sha(info.get("merge_commit_sha")) if merged else None}

    def _fetch(self, *, review):
        self._origin()
        refs = [f"{MAIN}:refs/remotes/origin/main"]
        if review:
            refs.append(f"refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}")
        self._run("fetch", "--no-tags", "--no-recurse-submodules", "origin",
                  *refs)

    def _local(self):
        if (self._run("symbolic-ref", "--quiet", "HEAD").strip() != MAIN.encode()
                or Path(os.fsdecode(self._run("rev-parse", "--show-toplevel").strip())).resolve() != self.root):
            raise ReleaseError("운영 작업공간의 main 체크아웃을 확인해 주세요.")
        dotgit = Path(os.fsdecode(self._run("rev-parse", "--absolute-git-dir").strip()))
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge",
                     "sequencer", "index.lock"):
            if (dotgit / name).exists():
                raise ReleaseError("진행 중인 로컬 Git 작업이 있어 배포를 보류합니다.")
        return self._ref("HEAD")

    def _changed(self, local, target):
        parts = self._run("diff-tree", "--raw", "--no-commit-id", "-r", "--no-renames", "--no-abbrev",
                          "-z", local, target).split(b"\0")[:-1]
        changes = {}
        for metadata, path_bytes in zip(parts[::2], parts[1::2], strict=True):
            oldmode, newmode, oldoid, newoid, _ = metadata.removeprefix(b":").decode().split()
            try:
                path = repo_path(path_bytes.decode())
            except (Review, UnicodeError):
                raise ReleaseError("검토 브랜치에 배포할 수 없는 경로가 있습니다.") from None
            if excluded(path) or {oldmode, newmode} - {"000000", "100644", "100755"}:
                raise ReleaseError("운영 전용 파일 또는 링크가 있는 PR입니다. 배포를 보류합니다.")
            changes[path] = ((oldmode, oldoid), (newmode, newoid))
        return changes

    def _work_blob(self, path):
        item = self.root
        for part in path.split("/"):
            item /= part
            try:
                info = item.lstat()
            except FileNotFoundError:
                return ZERO
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ReleaseError("운영 작업공간의 파일 경로에 링크가 있습니다.")
        if not item.is_file():
            raise ReleaseError("대상 파일 경로에 로컬 폴더가 있습니다.")
        return checked_sha(self._run("hash-object", "--", path).decode().strip())

    def _plan(self, local, target):
        changes = self._changed(local, target)
        # Seed only entries changed by this release. Git's fast-forward keeps unrelated
        # worktree and index edits in place; conflicting stages block the operation.
        index = {}
        for entry in self._run("ls-files", "--stage", "-z").split(b"\0"):
            if entry:
                metadata, path = entry.split(b"\t", 1)
                mode, oid, stage = metadata.decode().split()
                if stage != "0":
                    raise ReleaseError("로컬 Git 충돌을 먼저 확인해 주세요.")
                index[path.decode()] = (mode, oid)
        prep = bytearray()
        for path, (old, new) in changes.items():
            indexed = index.get(path, ("000000", ZERO))
            work = self._work_blob(path)
            if indexed not in (old, new) or work not in (old[1], new[1]) or (indexed == new and work != new[1]):
                raise ReleaseError(f"승인 버전과 다른 로컬 편집이 있어 보존했습니다 ({path}).")
            if work == new[1] and indexed != new:
                prep.extend(f"{new[0]} {new[1]}\t{path}\0".encode())
        return bytes(prep)

    def preflight(self, head, base):
        checked_sha(head)
        checked_sha(base)
        self._fetch(review=True)
        local = self._local()
        if (self._ref("refs/remotes/origin/main") != base
                or self._ref(f"refs/remotes/origin/{BRANCH}") != head
                or not self._ancestor(local, base)):
            raise ReleaseError("검토한 원격 커밋이나 로컬 main의 기준이 바뀌었습니다.")
        tree = checked_sha(self._run("merge-tree", "--write-tree", base, head).decode().splitlines()[0])
        self._plan(local, tree)
        self.prepared = (head, base)
        return tree

    def tested_tree(self, head, base):
        tree = self.preflight(head, base)
        if tree != self._ref(head + "^{tree}"):
            raise ReleaseError("병합될 파일이 시험 대상과 다릅니다. 검토 브랜치에 최신 main을 반영해 주세요.")
        return tree

    def verify_merge_tree(self, merge_sha, base, head, tree):
        self._fetch(review=False)
        parents = self._run("rev-list", "-1", "--parents", checked_sha(merge_sha)).decode().split()
        if parents != [merge_sha, checked_sha(base), checked_sha(head)] or self._ref(merge_sha + "^{tree}") != checked_sha(tree):
            raise ReleaseError("실제 병합 부모 또는 파일이 시험한 버전과 다릅니다. Windows 반영을 보류합니다.")

    def merge(self, pr_number, head):
        checked_sha(head)
        info = self.inspect(pr_number)
        if info["head"] != head:
            raise ReleaseError("승인받은 뒤 PR 내용이 바뀌었습니다. 새 버전을 확인해 주세요.")
        if info["merged"]:
            return info["merge_sha"]
        if self.prepared and self.prepared != (head, info["base"]):
            raise ReleaseError("사전 점검 후 원격 main이 바뀌어 병합을 보류합니다.")
        self.preflight(head, info["base"])
        try:
            self._api("PUT", pr_number, {"sha": head, "merge_method": "merge"})
        except ReleaseError:
            # GitHub may have processed the request even if the response never arrived.
            recovered = self.inspect(pr_number)
            if recovered["head"] == head and recovered["merged"]:
                return recovered["merge_sha"]
            raise
        verified = self.inspect(pr_number)
        if not verified["merged"] or verified["head"] != head:
            raise ReleaseError("원격 PR에서 승인한 커밋의 병합을 확인할 수 없습니다.")
        return verified["merge_sha"]

    def sync(self, merge_sha, head):
        checked_sha(merge_sha)
        checked_sha(head)
        self._fetch(review=False)
        local = self._local()
        parents = self._run("rev-list", "-1", "--parents", merge_sha).decode().split()
        if (self._ref("refs/remotes/origin/main") != merge_sha or len(parents) != 3
                or parents[2] != head or not self._ancestor(local, merge_sha)):
            raise ReleaseError("원격 main과 승인된 PR의 병합 커밋이 일치하는지 확인해 주세요.")
        if local != merge_sha:
            prepare = self._plan(local, merge_sha)
            if prepare:
                # The current working bytes already match these blobs, including untracked
                # additions. Seed only their exact approved index entries before Git's FF.
                self._run("update-index", "-z", "--index-info", data=prepare)
            self._run("merge", "--ff-only", "--no-overwrite-ignore", merge_sha)
        return self.verify(merge_sha, head)

    def verify(self, merge_sha, head):
        """Read back local files and the upstream ref without fetching or changing the checkout."""
        checked_sha(merge_sha)
        checked_sha(head)
        self._origin()
        parents = self._run("rev-list", "-1", "--parents", merge_sha).decode().split()
        if self._local() != merge_sha or len(parents) != 3 or parents[2] != head:
            raise ReleaseError("로컬 main과 승인된 PR 병합 커밋의 관계를 확인해 주세요.")
        changes = self._changed(parents[1], merge_sha)
        if ((changes and self._run("diff", "--cached", "--name-only", "-z", merge_sha, "--", *changes))
                or any(self._work_blob(path) != new[1] for path, (_, new) in changes.items())):
            raise ReleaseError("로컬 main의 커밋·파일 대조를 마치지 못했습니다.")
        upstream = self._run("ls-remote", "--exit-code", "origin", MAIN).split()
        if upstream != [merge_sha.encode(), MAIN.encode()]:
            raise ReleaseError("로컬 반영 중 원격 main이 바뀌었습니다.")
        return merge_sha
