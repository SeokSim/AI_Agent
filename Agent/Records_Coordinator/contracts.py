"""Validate the data that can authorize writes."""

from dataclasses import dataclass, field
from hashlib import sha256
import json
import re
from uuid import UUID


CHANGE = "records_change_v1"
QUESTION = "records_meeting_question_v1"
TS = re.compile(r"[0-9]{10}\.[0-9]{6}")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
SHA = re.compile(r"[0-9a-f]{40}")
REMOTE = "https://github.com/SeokSim/AI_Agent.git"
COMMIT_URL = "https://github.com/SeokSim/AI_Agent/commit/"


class Review(ValueError):
    """A change needs a correction or an explicit decision."""


class Uncertain(RuntimeError):
    """A remote write may have succeeded. Reconcile before repeating it."""


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def fits(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def line(value, maximum):
    return (isinstance(value, str) and 0 < len(value.strip()) <= maximum
            and not any(ord(char) < 32 for char in value))


def repo_path(value):
    if not isinstance(value, str) or len(value) > 240:
        raise Review("저장소 상대 경로를 다시 보내 주세요.")
    parts = value.split("/")
    if any(not part or part in {".", ".."} or part.endswith((".", " "))
           or re.search(r'[\\:<>|?*"\x00-\x1f\x7f]', part)
           or re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\..*)?", part)
           for part in parts):
        raise Review("Windows에서 사용할 수 있는 저장소 상대 경로가 필요합니다.")
    return value


def excluded(path):
    parts = path.casefold().split("/")
    name = parts[-1]
    example = re.search(r"(?:^|[._-])example(?:[._-]|$)", name)
    live_config = (not example and re.search(r"(?:^|[._-])(?:settings|config|configuration)(?:[._-]|$)", name)
                   and name.endswith((".toml", ".json", ".yaml", ".yml", ".ini", ".cfg")))
    return (parts[0] == "project"
            or any(part in {".git", ".runtime", ".venv", ".aws", ".ssh", "__pycache__",
                            "logs", "private", "secrets", "local", "personal"} for part in parts)
            or any(part.startswith(".env") and part != ".env.example" for part in parts)
            or live_config
            or name in {"id_rsa", "id_ed25519",
                        "에이전트_구축점검.md"}
            or name.endswith((".pem", ".key", ".pfx", ".p12", ".clixml", ".log", ".sqlite",
                              ".sqlite3", ".db", ".pyc", ".dpapi", ".csv", ".tsv"))
            or re.search(r"(credential|token|secret|service[-_]?account|dpapi|개인정보).*\.(json|toml|txt|yaml|yml)$", name))


def requires_review(path, kind):
    parts = path.casefold().split("/")
    return (kind != "A" and kind != "M"
            or parts[0] in {".codex", ".github"} or parts[:2] in [["agent", "common"], ["agent", "policy_manager"]]
            or parts[-1] in {"agents.md", "파일_운영기준.md", "에이전트_설계기준.md",
                             "에이전트_파일점검.md", "operations.md", ".gitignore", ".gitattributes",
                             ".gitmodules", "main.py", "__main__.py", "manage.ps1", "slack_runtime.py",
                             "slack-manifest.json", "desktop_mcp.py", "requirements.txt",
                             "pyproject.toml", "package.json", "setup.py", "setup.cfg", "contracts.py",
                             "settings.example.toml", "config.example.toml",
                             "makefile", "dockerfile"}
            or parts[-1].endswith((".ps1", ".psm1", ".psd1", ".bat", ".cmd", ".sh", ".exe", ".dll"))
            or bool(re.search(r"(permission|access[_-]?control|auth|entry[_-]?point|bootstrap|policy)", parts[-1])))


@dataclass(frozen=True)
class Sender:
    role: str
    paths: tuple = ()
    app_id: str | None = None

    def permits(self, path):
        return any(path == item or (item.endswith("/") and path.startswith(item)) for item in self.paths)


def read_senders(values, *, require_app=False):
    if not isinstance(values, dict):
        raise ValueError("발신 봇 목록을 확인해 주세요.")
    senders, roles = {}, set()
    for bot, item in values.items():
        if not isinstance(item, dict):
            raise ValueError("발신 봇의 역할 및 허용 경로를 확인해 주세요.")
        role, paths, app = item.get("role"), item.get("paths", []), item.get("app_id")
        if not fits(r"B[A-Z0-9]+", bot) or not fits(IDENTIFIER, role) or role.casefold() in roles:
            raise ValueError("등록된 발신 봇 ID와 역할 표시명을 확인해 주세요.")
        if (require_app or app is not None) and not fits(r"A[A-Z0-9]+", app):
            raise ValueError("등록된 발신 봇의 앱 ID를 확인해 주세요.")
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            raise ValueError("발신 역할의 허용 경로 목록을 확인해 주세요.")
        for path in paths:
            repo_path(path.removesuffix("/"))
            if excluded(path.removesuffix("/")):
                raise ValueError("허용 경로에 제외 대상이 있습니다.")
        senders[bot] = Sender(role, tuple(paths), app)
        roles.add(role.casefold())
    return senders


@dataclass(frozen=True)
class ChangeHistory:
    channel: str
    name: str
    senders: dict
    notion_data_source_id: str | None = None
    handbook_data_source_id: str | None = None

    @property
    def version(self):
        return digest([self.channel, self.name, {bot: vars(sender) for bot, sender in self.senders.items()}])

    @classmethod
    def read(cls, item):
        if (not isinstance(item, dict) or not fits(r"[CG][A-Z0-9]+", item.get("channel_id"))
                or not fits(r"[a-z0-9_-]+", item.get("channel_name"))):
            raise ValueError("변경 전용 Slack 채널의 ID와 이름을 확인하세요.")
        senders = read_senders(item.get("senders"), require_app=True)
        if not senders:
            raise ValueError("변경 전용 채널의 허용 발신 봇을 확인하세요.")
        if any(sender.role.casefold() == "records_coordinator" for sender in senders.values()):
            raise ValueError("변경 전용 채널에는 기록 담당 외의 발신 역할을 등록하세요.")
        source = item.get("notion_data_source_id")
        handbook = item.get("handbook_data_source_id")
        uuid_pattern = r"[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}"
        if any(value is not None and not fits(uuid_pattern, value) for value in (source, handbook)):
            raise ValueError("역할 지침 보드와 변경 이력의 Notion 데이터 원본 ID를 확인하세요.")
        if handbook and (not source or UUID(handbook) == UUID(source)):
            raise ValueError("역할 지침 보드와 변경 이력은 각각의 데이터 원본을 지정하세요.")
        return cls(item["channel_id"], item["channel_name"], senders,
                   str(UUID(source)) if source else None, str(UUID(handbook)) if handbook else None)


def valid_lead_identity(binding, senders):
    return (isinstance(binding, dict) and fits(r"A[A-Z0-9]+", binding.get("lead_app_id"))
            and fits(r"[UW][A-Z0-9]+", binding.get("lead_user_id"))
            and fits(r"B[A-Z0-9]+", binding.get("lead_bot_id"))
            and binding["lead_bot_id"] in senders and senders[binding["lead_bot_id"]].role == "Project_Lead")


@dataclass(frozen=True)
class Scope:
    slack: dict
    senders: dict
    review_branch: str
    spreadsheet: str
    tab: str
    notion_parent: str
    approved: bool
    lead_projects: dict = field(default_factory=dict)
    lead_approval: dict | None = None
    change_history: ChangeHistory | None = None
    meeting_data_source_id: str | None = None
    legacy_channel_retired: bool = False

    @property
    def version(self):
        return digest([self.slack, {key: [sender.role, sender.paths] for key, sender in self.senders.items()},
                       self.review_branch, self.spreadsheet, self.tab, self.notion_parent, self.approved])

    @classmethod
    def read(cls, values, *, app_required=True):
        slack = values["slack"]
        for key, pattern in {"team_id": r"T[A-Z0-9]+", "app_id": r"A[A-Z0-9]+",
                             "channel_id": r"[CG][A-Z0-9]+", "user_id": r"[UW][A-Z0-9]+",
                             "channel_name": r"[a-z0-9_-]+"}.items():
            if key == "app_id" and not app_required and key not in slack:
                continue
            if not fits(pattern, slack.get(key)):
                raise ValueError(f"[slack] {key}의 실제 값을 확인하세요.")
        records = values["records"]
        branch = records["review_branch"]
        if not fits(r"(?:[A-Za-z0-9][A-Za-z0-9_-]*/)*[A-Za-z0-9][A-Za-z0-9_-]*", branch):
            raise ValueError("검토 브랜치 이름을 확인하세요.")
        if branch.casefold() in {"main", "master"}:
            raise ValueError("별도 검토 브랜치가 필요합니다.")
        sheet, tab, parent = (records[key] for key in ("spreadsheet_id", "sheet_tab", "notion_parent_id"))
        if not fits(r"[A-Za-z0-9_-]{20,}", sheet) or not line(tab, 80):
            raise ValueError("전용 Sheets ID와 탭을 확인하세요.")
        if not fits(r"(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})", parent):
            raise ValueError("Notion 상위 페이지 ID를 확인하세요.")
        catalog = records.get("meeting_data_source_id")
        if catalog is not None:
            if not fits(r"(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})", catalog):
                raise ValueError("홈 회의록 표의 Notion 데이터 원본 ID를 확인하세요.")
            catalog = str(UUID(catalog))
        senders = read_senders(values.get("senders", {}))
        projects = values.get("lead_projects", {})
        if not isinstance(projects, dict):
            raise ValueError("회의 기록에 승인한 프로젝트 연결을 확인하세요.")
        channel_ids = set()
        for identifier, project in projects.items():
            if (not fits(IDENTIFIER, identifier) or not valid_lead_identity(project, senders)
                    or not fits(r"[CG][A-Z0-9]+", project.get("channel_id"))
                    or project["channel_id"] == slack["channel_id"] or project["channel_id"] in channel_ids):
                raise ValueError("승인된 프로젝트 채널과 Project_Lead의 Slack 신원을 확인하세요.")
            channel_ids.add(project["channel_id"])
        approval = values.get("lead_approval")
        if approval is not None and (not valid_lead_identity(approval, senders)
                or not fits(r"[CG][A-Z0-9]+", approval.get("hub_channel_id"))
                or approval["hub_channel_id"] in channel_ids | {slack["channel_id"]}):
            raise ValueError("Project_Lead 착수 승인 채널과 Slack 신원을 확인하세요.")
        history = ChangeHistory.read(values["change_history"]) if "change_history" in values else None
        if history and history.channel in channel_ids | {slack["channel_id"], (approval or {}).get("hub_channel_id")}:
            raise ValueError("변경 전용 채널은 회의·승인 채널과 다른 채널이어야 합니다.")
        if history and any(sender.app_id == slack.get("app_id") for sender in history.senders.values()):
            raise ValueError("변경 전용 채널에는 기록 담당 외의 발신 앱을 등록하세요.")
        if catalog and (catalog == str(UUID(parent)) or
                        history and catalog in {history.notion_data_source_id, history.handbook_data_source_id}):
            raise ValueError("회의록에는 자료 목록 전용 데이터 원본을 사용하세요.")
        retired = records.get("legacy_channel_retired", False)
        if type(retired) is not bool or (retired and (records.get("approved") is not True
                or not history or history.name != "code-history")):
            raise ValueError("기존 기록 채널을 종료하려면 승인된 정식 모드와 별도 #code-history가 필요합니다.")
        return cls(slack, senders, branch, sheet, tab, parent, records.get("approved") is True,
                   projects, approval, history, catalog, retired)


@dataclass(frozen=True)
class Change:
    source: str
    base: str
    id: str
    paths: dict
    role: str
    summary: str
    verification: str
    test: bool

    @property
    def version(self):
        return digest(vars(self))

    @classmethod
    def parse(cls, data, sender):
        if isinstance(data, dict) and data.get("destination") == "restricted":
            return RestrictedChange.parse(data, sender)
        fields = {"id", "role", "base", "source", "paths", "summary", "verification", "reviewed_for_private_data"}
        if not isinstance(data, dict) or fields - data.keys() or data.keys() - fields - {"test", "thread_ts"}:
            raise Review("변경 ID, 역할, 기준·원본 커밋, 경로, 요약, 검증과 개인정보 점검 여부를 확인해 주세요.")
        if "thread_ts" in data and not fits(TS, data["thread_ts"]):
            raise Review("통지에 기록된 Slack 스레드 시각을 확인해 주세요.")
        if data["role"] != sender.role:
            raise Review("등록된 발신 역할과 통지의 역할이 다릅니다.")
        if not fits(IDENTIFIER, data["id"]) or not all(fits(SHA, data[key]) for key in ("source", "base")):
            raise Review("변경 ID와 기준·원본의 40자리 전체 커밋 SHA를 확인해 주세요.")
        if not line(data["summary"], 400) or not line(data["verification"], 600):
            raise Review("요약은 한두 문장으로, 검증은 결과를 짧게 적어 주세요.")
        if data["reviewed_for_private_data"] is not True or not isinstance(data.get("test", False), bool):
            raise Review("원본의 비밀값·개인정보 점검 여부와 시험 표시를 확인해 주세요.")
        paths = {}
        entries = data["paths"]
        if not isinstance(entries, list) or not 1 <= len(entries) <= 40:
            raise Review("변경 경로를 1~40개로 보내 주세요.")
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"path", "kind"}:
                raise Review("각 변경 경로에 path와 kind가 필요합니다.")
            path = repo_path(entry["path"])
            kind = entry["kind"]
            if kind not in ("A", "M", "D") or path.casefold() in {key.casefold() for key in paths}:
                raise Review("변경 종류 A/M/D와 중복 경로를 확인해 주세요.")
            if excluded(path) or not sender.permits(path):
                raise Review("등록된 허용 경로 및 Git 제외 기준을 확인해 주세요.")
            paths[path] = kind
        return cls(data["source"], data["base"], data["id"], paths, data["role"], data["summary"],
                   data["verification"], data.get("test", False))


@dataclass(frozen=True)
class RestrictedChange:
    """Slack only carries a receipt; file identities and resource links stay in the local manifest."""

    id: str
    role: str
    summary: str
    verification: str
    manifest_hash: str
    test: bool = False

    @property
    def version(self):
        return digest(vars(self))

    @classmethod
    def parse(cls, data, sender):
        fields = {"id", "role", "summary", "verification", "manifest_hash", "destination", "reviewed_for_private_data"}
        if (set(data) != fields or data["role"] != sender.role or data["reviewed_for_private_data"] is not True
                or not fits(r"[0-9a-f]{64}", data["manifest_hash"])
                or data["id"] != f"{sender.role}-{data['manifest_hash'][:24]}"
                or not line(data["summary"], 400) or not line(data["verification"], 600)):
            raise Review("제한 자료 통지의 발신 역할, 변경 번호, 요약 및 로컬 인계를 확인하세요.")
        return cls(data["id"], sender.role, data["summary"], data["verification"], data["manifest_hash"])
