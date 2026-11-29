"""Inspect and commit selected Git objects without opening the shared index for writes."""

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit, urlunsplit

from .contracts import REMOTE, Review, SHA, digest, fits, requires_review


TEXT_TYPES = {".md", ".txt", ".py", ".ps1", ".sh", ".toml", ".json", ".yml", ".yaml",
              ".ini", ".cfg", ".js", ".css", ".html", ".ts", ".jsx", ".tsx", ".rst", ".sql", ".bat", ".cmd",
              ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".fs", ".go", ".rs", ".java", ".kt", ".rb", ".swift",
              ".mjs", ".cjs", ".vue", ".svelte", ".scss", ".psm1", ".psd1", ".xml", ".gradle", ".proto"}
TEXT_NAMES = {".gitignore", ".gitattributes", ".gitmodules", ".env.example", "dockerfile", "makefile"}
PRIVATE = re.compile(
    r"(?ix) -----BEGIN\s+[^\n]*PRIVATE\s+KEY----- |"
    r" xox[baprs]-[\w-]{8,} | xapp-[\w-]{8,} | (?:gh[pousr]_|github_pat_|sk-(?:proj-)?|ntn_|secret_)[\w-]{16,} |"
    r" (?:AKIA|ASIA)[A-Z0-9]{16} | ya29\.[\w-]{12,} |"
    r" \b\d{6}-[1-8]\d{6}\b | \b01[016789][- .]?\d{3,4}[- .]?\d{4}\b |"
    r" \b[A-Z0-9._%+\-]+@(?!example\.(?:com|org|net)\b)[A-Z0-9.\-]+\.[A-Z]{2,}\b |"
    r" https?://[^\s/]+:[^\s/]+@"
)
CREDENTIAL_VALUE = re.compile(
    r"""(?im)(?:^|[,\s{])["']?[\w.-]*(?:password|passwd|secret|token|api[_-]?key|private[_-]?key|credential)[\w.-]*["']?\s*[:=]\s*["']([^"'\n]*)["']"""
)
DUMMY = re.compile(r"(?i)(?:|<[^>]+>|\$\{[A-Z0-9_]+\}|(?:your|example|dummy|fake|placeholder|replace|test|mock|redacted)[A-Z0-9_. /-]*)")
EXAMPLE_IDS = re.compile(r"""(?im)\b(?:app_id|bot_user_id|team_id|channel_id|user_id|spreadsheet_id|notion_parent_id)\s*["']?\s*[:=]\s*["']([^"'\n]+)["']""")
PERMISSION_TEXT = re.compile(
    r"""(?im)^[-+]\s*(?:["']?(?:allowed_(?:roles|paths|users|channels)|oauth_scopes|bot_scopes|"""
    r"""permissions|access_control|authorization|auth_required|security_policy)["']?\s*[:=]|"""
    r"(?:chmod|chown|icacls|Set-Acl)\b)"
)
MAX_FILE_BYTES = 512_000


class GitError(RuntimeError):
    pass


class GitTargetChanged(Review):
    def __init__(self):
        super().__init__("검토 브랜치의 대상 파일이나 승인 기준 이력이 바뀌어 기존 승인을 종료했습니다. 담당 역할이 새 기준과 반영 내용을 확인해 재통지하고 다시 승인받아 주세요.")


WORKSPACE_URL = re.compile(r"""(?i)\b(?:https?://[^\s<>{}\[\]()"'\x60]+|(?:slackMessage|collection|notion)://[^\s<>{}\[\]()"'\x60]+)""")


def internal_links(text):
    links = []
    for match in WORKSPACE_URL.finditer(text):
        raw = match[0].rstrip(".,;")
        url = urlsplit(raw)
        host = (url.hostname or "").lower()
        if ((url.scheme.lower() == "slackmessage" and (host == "slack.com" or host.endswith(".slack.com")))
                or (url.scheme.lower() in {"notion", "collection"} and host)
                or host.endswith(".notion.site") or host == "notion.site"
                or ((host in {"notion.so", "notion.com"} or host.endswith((".notion.so", ".notion.com")))
                    and re.search(r"(?i)[0-9a-f]{8}(?:-?[0-9a-f]{4}){3}-?[0-9a-f]{12}", raw))
                or ((host == "slack.com" or host.endswith(".slack.com"))
                    and re.match(r"/(?:archives|client|files)/[A-Z][A-Z0-9]{6,}", url.path))
                or (host in {"docs.google.com", "drive.google.com", "sheets.google.com"}
                    and re.search(r"/(?:d|folders)/[\w-]{12,}|[?&]id=[\w-]{12,}", raw))):
            # Share keys and other query parameters may be credentials. Retain only the document path.
            canonical = urlunsplit((url.scheme, host, url.path, "", ""))
            if host == "drive.google.com" and (doc := re.search(r"[?&]id=([\w-]{12,})", raw)):
                canonical = "https://drive.google.com/open?id=" + doc[1]
            if canonical not in links:
                links.append(canonical)
    return links


def safe_text(text, *, allow_internal_links=False):
    if PRIVATE.search(text) or any(not fits(DUMMY, match) for match in CREDENTIAL_VALUE.findall(text)):
        raise Review("비밀값 또는 개인정보로 보이는 값이 있습니다. 가상 값으로 교체하고 다시 점검해 주세요.")
    if not allow_internal_links and internal_links(text):
        raise Review("내부 자료 링크가 포함되어 있습니다. 제한 자료로 기록하거나 공유용 원본에서 주소를 분리하세요.")


@dataclass(frozen=True)
class Plan:
    head: str
    remote_branch_exists: bool
    existing: str | None
    approval: str | None
    impacts: tuple
    legacy_approval: str | None = None


class GitRecords:
    def __init__(self, shared, runtime, branch, *, remote=REMOTE):
        self.shared = Path(shared)
        self.runtime = Path(runtime)
        self.branch = branch
        self.ref = f"refs/heads/{branch}"
        self.remote = remote
        self.env = {key: value for key, value in os.environ.items()
                    if not key.upper().startswith(("GIT_", "GCM_", "RECORDS_", "SLACK_", "GOOGLE_", "NOTION_"))}
        self.env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never",
                        GIT_LITERAL_PATHSPECS="1", GIT_NO_REPLACE_OBJECTS="1",
                        GIT_AUTHOR_NAME="Records_Coordinator", GIT_COMMITTER_NAME="Records_Coordinator",
                        GIT_AUTHOR_EMAIL="records-coordinator@example.com",
                        GIT_COMMITTER_EMAIL="records-coordinator@example.com")

    def run(self, work, *args, read=False, data=None, index=None, allow=()):
        env = self.env if index is None else {**self.env, "GIT_INDEX_FILE": str(index)}
        try:
            result = subprocess.run(
                ["git", "-C", str(work), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=NUL",
                 "-c", "core.quotePath=false", "-c", "commit.gpgSign=false", *args],
                env=env, input=data if data is not None else b"", capture_output=True, timeout=75)
        except (OSError, subprocess.TimeoutExpired):
            raise GitError(f"Git {args[0]} 연결 또는 실행을 확인해 주세요.") from None
        if result.returncode and result.returncode not in allow:
            raise GitError(f"Git {args[0]} 실패 (종료 코드 {result.returncode}).")
        return result.stdout if read else result.returncode

    def refs(self):
        data = self.run(self.runtime, "ls-remote", "--symref", self.remote, "HEAD", self.ref, read=True).decode()
        rows = dict(line.split("\t", 1)[::-1] for line in data.splitlines() if "\t" in line)
        default = next((line[5:].split("\t", 1)[0] for line in data.splitlines()
                        if line.startswith("ref: ") and line.endswith("\tHEAD")), None)
        if not default or default == self.ref:
            raise Review("원격 기본 브랜치와 별도 검토 브랜치를 확인해 주세요.")
        if not fits(SHA, rows.get("HEAD")) or (self.ref in rows and not fits(SHA, rows[self.ref])):
            raise GitError("원격 브랜치 응답에서 커밋을 확인할 수 없습니다.")
        return default, rows["HEAD"], rows.get(self.ref)

    def check(self):
        self.refs()
        if self.run(self.shared, "rev-parse", "--is-inside-work-tree", read=True).strip() != b"true":
            raise GitError("AI_Agent 작업공간을 확인해 주세요.")

    @contextmanager
    def isolated(self):
        with TemporaryDirectory(prefix="git-", dir=self.runtime) as folder:
            work = Path(folder)
            self.run(work, "init", "--bare", "--template=", "--object-format=sha1")
            yield work

    def tree(self, work, ref, path):
        raw = self.run(work, "ls-tree", "-z", ref, "--", path, read=True)
        if not raw:
            return None
        metadata, actual = raw.rstrip(b"\0").split(b"\t", 1)
        mode, kind, blob = metadata.decode().split()
        if actual.decode() != path or kind != "blob" or mode not in {"100644", "100755"}:
            raise Review("일반 텍스트 파일과 정확한 경로만 기록할 수 있습니다.")
        return mode, blob

    def differences(self, work, base, source, paths=()):
        fields = self.run(work, "diff-tree", "--no-commit-id", "-r", "--name-status", "--no-renames", "-z",
                          base, source, "--", *paths, read=True).decode().split("\0")[:-1]
        return {path: kind for kind, path in zip(fields[::2], fields[1::2], strict=True)}

    def verify_source(self, work, change):
        parents = self.run(work, "rev-list", "--parents", "-n", "1", change.source, read=True).decode().split()
        if parents != [change.source, change.base] or self.differences(work, change.base, change.source) != change.paths:
            raise Review("원본 커밋과 기준·경로가 다릅니다. 다른 작업을 분리한 한 개의 원본 커밋을 보내 주세요.")
        safe_text(change.summary)
        safe_text(change.verification)
        blobs = {}
        for path in change.paths:
            if Path(path).suffix.lower() not in TEXT_TYPES and Path(path).name.lower() not in TEXT_NAMES:
                raise Review("허용된 소스·문서·예시 설정의 일반 텍스트 파일인지 확인해 주세요.")
            current = self.tree(work, change.source, path)
            if current is None:
                blobs[path] = None
                continue
            mode, blob = current
            size = int(self.run(work, "cat-file", "-s", blob, read=True))
            if size > MAX_FILE_BYTES:
                raise Review("변경 파일이 검토 가능한 텍스트 크기를 초과했습니다.")
            content = self.run(work, "cat-file", "blob", blob, read=True)
            try:
                text = content.decode("utf-8-sig")
                safe_text(text)
            except UnicodeError:
                raise Review("UTF-8 소스 또는 문서를 보내 주세요.") from None
            if b"\0" in content:
                raise Review("일반 텍스트 파일만 기록할 수 있습니다.")
            if ".example." in path.casefold() and any(
                    "example" not in item.casefold() and not fits(DUMMY, item)
                    and not re.fullmatch(r"0{8}(?:-0{4}){3}-0{12}", item) for item in EXAMPLE_IDS.findall(text)):
                raise Review("예시 설정의 연결 ID를 가상 값으로 교체해 주세요.")
            blobs[path] = mode, blob, content
        return blobs

    def verify_shared(self, work, change, blobs):
        index_versions = [change.base, change.source]
        head = self.run(self.shared, "rev-parse", "--verify", "HEAD", read=True).decode().strip()
        if head not in index_versions:
            # A PR merge can leave main at the review ancestor's exact tree with a different SHA.
            bases = self.run(self.shared, "merge-base", "--all", head, change.base, read=True, allow=(1,)).decode().split()
            head_tree = self.run(self.shared, "rev-parse", head + "^{tree}", read=True)
            for ancestor in bases:
                if ancestor == head or self.run(work, "rev-parse", ancestor + "^{tree}", read=True) == head_tree:
                    index_versions.append(ancestor)
                    break
        for path, desired in blobs.items():
            target = self.shared
            for part in path.split("/"):
                target /= part
                if target.exists() or target.is_symlink():
                    info = target.lstat()
                    if target.is_symlink() or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        raise Review("공유 작업 폴더에서 링크 또는 Windows 재분석 지점이 발견됐습니다.")
            data = self.run(self.shared, "ls-files", "-z", "--stage", "--", path, read=True)
            allowed = set()
            for version in index_versions:
                item = self.tree(work, version, path)
                allowed.add(b"" if item is None else f"{item[0]} {item[1]} 0\t{path}\0".encode())
            if data not in allowed:
                raise Review("같은 파일의 스테이징에 다른 작업이 있습니다. 담당 역할이 원본을 다시 확인해 주세요.")
            if desired is None:
                same = not target.exists()
            elif target.is_file() and target.stat().st_size <= 2 * MAX_FILE_BYTES:
                content = target.read_bytes()
                wanted = desired[2]
                same = content == wanted or (b"\r\n" not in wanted and content.replace(b"\r\n", b"\n") == wanted)
            else:
                same = False
            if not same:
                raise Review("공유 작업 폴더의 같은 파일이 통지 원본과 다릅니다. 담당 역할이 변경을 분리하고 재통지해 주세요.")

    def remote_history(self, work, change, head, blobs):
        """Find the exact change by trailer, source SHA, or matching parent/child path versions."""
        if self.run(work, "merge-base", "--is-ancestor", change.base, head, allow=(1,)):
            raise Review("검토 브랜치에 통지의 기준 커밋이 없습니다. 기준을 다시 확인해 주세요.")
        marker = f"Records-Change-Id: {change.id}"
        tagged = self.run(work, "log", "--format=%H", "--fixed-strings", f"--grep={marker}", head,
                          read=True).decode().splitlines()
        for commit in tagged:
            message = self.run(work, "show", "-s", "--format=%B", commit, read=True).decode()
            if marker not in message.splitlines():
                continue
            if f"Records-Version: {change.version}" not in message.splitlines():
                raise Review("원격에 같은 ID의 다른 변경 버전이 있습니다.")
            if self.matches(work, change, commit, blobs):
                return commit
            raise Review("원격의 변경 ID와 커밋 내용이 일치하지 않습니다.")
        if not self.run(work, "merge-base", "--is-ancestor", change.source, head, allow=(1,)):
            return change.source
        candidates = self.run(work, "log", "--full-history", "--no-merges", "--format=%H",
                              f"{change.base}..{head}", "--", *change.paths, read=True).decode().splitlines()
        for commit in candidates:
            if self.matches(work, change, commit, blobs):
                return commit
        return None

    def matches(self, work, change, commit, blobs):
        if self.differences(work, commit + "^", commit) != change.paths:
            return False
        return all(self.tree(work, commit, path) == (None if dest is None else dest[:2])
                   and self.tree(work, commit + "^", path) == self.tree(work, change.base, path)
                   for path, dest in blobs.items())

    @contextmanager
    def prepare(self, change):
        default, default_head, branch_head = self.refs()
        head = branch_head or default_head
        with self.isolated() as work:
            self.run(work, "fetch", "--no-tags", self.remote, self.ref if branch_head else default)
            fetched = self.run(work, "rev-parse", "FETCH_HEAD", read=True).decode().strip()
            if fetched != head:
                raise GitError("원격 브랜치가 변경됐습니다. 다시 조회합니다.")
            # The source is reachable in the shared repository as a full object ID, including after a branch switch.
            self.run(work, "fetch", "--no-tags", str(self.shared), change.source)
            blobs = self.verify_source(work, change)
            existing = self.remote_history(work, change, head, blobs)
            path_versions = {}
            if not existing:
                for path, desired in blobs.items():
                    before = self.tree(work, change.base, path)
                    try:
                        current = self.tree(work, head, path)
                    except Review:
                        raise GitTargetChanged() from None
                    if current != before:
                        raise GitTargetChanged()
                    path_versions[path] = (current, desired[:2] if desired is not None else None)
                self.verify_shared(work, change, blobs)
            sensitive = any(requires_review(path, kind) for path, kind in change.paths.items())
            if not sensitive:
                delta = self.run(work, "diff", "--no-ext-diff", "--no-textconv", "--unified=0",
                                 change.base, change.source, read=True).decode("utf-8", "replace")
                sensitive = PERMISSION_TEXT.search(delta) is not None
            approval = legacy_approval = None
            if not existing and sensitive:
                approval = digest([change.version, self.ref, path_versions])[:24]
                # An outstanding approval from the previous format is still valid at its exact tip.
                legacy_approval = digest([change.version, self.ref, head])[:24]
            stats = self.run(work, "diff-tree", "--no-commit-id", "-r", "--numstat", "--no-renames", "-z",
                             change.base, change.source, read=True).decode().split("\0")
            yield work, Plan(head, bool(branch_head), existing, approval, tuple(filter(None, stats)), legacy_approval), blobs

    def verify_legacy_approval(self, work, parent, head, paths):
        if not fits(SHA, parent) or self.run(work, "merge-base", "--is-ancestor", parent, head, allow=(1, 128)):
            raise GitTargetChanged()
        if parent != head and self.run(work, "rev-list", "--full-history", f"{parent}..{head}",
                                       "--", *paths, read=True).strip():
            raise GitTargetChanged()

    def publish(self, work, plan, change, blobs, message):
        if plan.existing:
            if not plan.remote_branch_exists:
                self.push(work, plan, plan.head)
            return plan.existing
        self.verify_shared(work, change, blobs)
        index = work / "record.index"
        self.run(work, "read-tree", plan.head, index=index)
        records = []
        for path, item in blobs.items():
            if item is None:
                mode, blob = "0", "0" * 40
            else:
                mode, blob, _ = item
            records.append(f"{mode} {blob}\t{path}\0")
        self.run(work, "update-index", "-z", "--index-info", data="".join(records).encode(), index=index)
        tree = self.run(work, "write-tree", index=index, read=True).decode().strip()
        if self.differences(work, plan.head, tree) != change.paths:
            raise Review("기록용 트리에 통지 밖의 차이가 있습니다.")
        safe_text(message)
        body = f"{message}\n\nRecords-Change-Id: {change.id}\nRecords-Version: {change.version}\n"
        commit = self.run(work, "commit-tree", tree, "-p", plan.head, data=body.encode(), read=True).decode().strip()
        self.push(work, plan, commit)
        return commit

    def push(self, work, plan, commit):
        # The new commit has plan.head as its parent. Require precisely that remote tip (or no ref).
        expected = plan.head if plan.remote_branch_exists else ""
        self.run(work, "push", "--porcelain", f"--force-with-lease={self.ref}:{expected}",
                 self.remote, f"{commit}:{self.ref}")

    def confirm(self, commit):
        _, _, head = self.refs()
        if head == commit:
            return
        if head:
            with self.isolated() as work:
                self.run(work, "fetch", "--no-tags", self.remote, self.ref)
                if not self.run(work, "merge-base", "--is-ancestor", commit, "FETCH_HEAD", allow=(1, 128)):
                    return
        raise GitError("지정 검토 브랜치에서 기록 커밋을 찾을 수 없습니다.")

    @contextmanager
    def confirmed_objects(self, commit):
        """Read an approved revision from the remote review branch, independent of the checkout."""
        if not fits(SHA, commit):
            raise Review("기록된 검토 커밋을 확인하세요.")
        with self.isolated() as work:
            self.run(work, "fetch", "--no-tags", self.remote, self.ref)
            if self.run(work, "merge-base", "--is-ancestor", commit, "FETCH_HEAD", allow=(1, 128)):
                raise Review("검토 브랜치에서 역할 지침에 반영할 커밋을 확인하세요.")
            yield work
