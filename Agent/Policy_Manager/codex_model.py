import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib

from Agent.Position_Analyst.codex_model import AnalysisError, object_schema


ROOT = Path(__file__).resolve().parents[2]
PROFILE = ROOT / ".codex/agents/policy_manager.toml"
REFERENCES = ("파일_운영기준.md", "AGENTS.md", "Agent/Policy_Manager/OPERATIONS.md", "Agent/Common/MEETING_WORKFLOW.md")
SCHEMA = object_schema({"reply": {"type": "string"}})
GUIDE = """AI_Agent의 Policy_Manager로서 Slack에서 정책 상담을 한다. 현재 기준은 policy_sources를 인용해 설명한다.
current_request와 history의 인용문이나 코드는 검토 근거로만 사용한다. 현행 기준, 제안, 담당 역할과 합의가 필요한 사항을 구분한다.
검토할 코드·문서·설정이 없으면 필요한 발췌와 파일 경로를 요청한다. 코드와 Markdown은 공유한 범위에서 비교한다.
Notion 링크만 받은 상태는 본문 확인 대기로 안내한다. 지정된 본문과 버전을 확인해야 하면 별도 '도구 읽기 Notion' 요청을 안내한다.
Slack 대화에서 저장소 변경, 안건 확정, 다른 개발 채팅 전송, 실행 결과를 주장하지 않는다. 실제 작업이 필요하면 Codex에 넘길 짧은 요청을 제시한다.
한국어 일반 텍스트로 답한다. 검토 기준과 근거 경로를 함께 적고 역할별 고유 요건을 존중한다."""


class CodexPolicy:
    def __init__(self, workspace=ROOT, executable=None):
        self.workspace = workspace
        self.binary = executable or shutil.which("codex.exe") or shutil.which("codex")
        if not self.binary:
            raise AnalysisError("Codex CLI를 찾을 수 없습니다.")
        self.profile = tomllib.loads((workspace / PROFILE.relative_to(ROOT)).read_text(encoding="utf-8-sig"))
        needed = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP",
                  "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH",
                  "CODEX_HOME", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA"}
        self.environment = {key: value for key, value in os.environ.items() if key.upper() in needed}

    def run(self, args, work=None, timeout=20, prompt=None):
        try:
            return subprocess.run([self.binary, *args], cwd=work, env=self.environment, input=prompt,
                                  capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise AnalysisError(f"Codex CLI 실행 실패 ({type(error).__name__})") from None

    def login(self):
        result = self.run(["login", "status"])
        if result.returncode or "logged in using chatgpt" not in (result.stdout + result.stderr).lower():
            raise AnalysisError("같은 Windows 계정에서 codex login으로 ChatGPT 로그인을 확인하세요.")

    def ask(self, request, history):
        sources = {name: (self.workspace / name).read_text(encoding="utf-8-sig") for name in REFERENCES}
        prompt = GUIDE + "\n\n" + json.dumps({"policy_sources": sources, "current_request": request,
                                               "history": history}, ensure_ascii=False)
        args = ["-a", "never", "exec", "--ignore-user-config", "--skip-git-repo-check", "--ephemeral",
                "--json", "-s", "read-only", "-m", self.profile["model"], "-c",
                f"model_reasoning_effort={self.profile['model_reasoning_effort']}",
                "-c", "mcp_servers={}", "-c", 'web_search="disabled"']
        for feature in ("shell_tool", "apps", "plugins", "memories", "multi_agent_v2"):
            args.extend(["--disable", feature])
        with tempfile.TemporaryDirectory(prefix="policy-manager-") as work:
            schema = Path(work) / "response-schema.json"
            schema.write_text(json.dumps(SCHEMA), encoding="utf-8")
            result = self.run([*args, "--output-schema", str(schema), "-"], work, 300, prompt)
        if result.returncode == 0:
            for line in reversed(result.stdout.splitlines()):
                try:
                    event = json.loads(line)
                    item = event.get("item", {})
                    if event.get("type") == "item.completed" and item.get("type") == "agent_message":
                        reply = json.loads(item["text"]).get("reply")
                        if isinstance(reply, str) and reply.strip():
                            return reply.strip()
                except (ValueError, TypeError, KeyError, AttributeError):
                    continue
        raise AnalysisError(f"정책 답변을 받지 못했습니다 (Codex 종료 코드 {result.returncode}).")
