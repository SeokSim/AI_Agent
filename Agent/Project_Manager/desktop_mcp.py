import re
import tomllib
from typing import TypedDict
from uuid import UUID

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from codex_model import ModelError
from evidence import SECTIONS
from main import HERE, ROOT, RUNTIME, application, desktop_turn, load_google_path
from manager import Manager, compact
from sheets import Sheets
from storage import Store, describe_request_status


server = FastMCP("Project_Manager", instructions="Local Project_Manager workflow for the AI_Agent workspace.")
manager = None


class RequestResult(TypedDict):
    reply: str
    session_id: str


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def project_manager_info() -> dict:
    """Read the Project_Manager display name, archive fields, and operating instructions."""
    return {"name": "project_manager", "display_name": "Project_Manager", "archive_fields": list(SECTIONS),
            "instructions": (HERE / "OPERATIONS.md").read_text(encoding="utf-8")}


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
def project_manager_status(target: str = "") -> dict:
    """Read indexed status by an optional project ID or name. A blank target lists projects."""
    settings = tomllib.loads((HERE / "settings.toml").read_text(encoding="utf-8"))
    listing = {}
    try:
        load_google_path()
        listing = {record["id"]: record for record in Sheets(settings["google"]["spreadsheet_id"]).index()}
    except Exception:
        pass
    if (RUNTIME / "state.sqlite3").exists():
        store = Store(RUNTIME / "state.sqlite3", initialize=False)
        context = Manager(ROOT, store, None, None)
        index = {**context.candidates(), **listing, **store.unpublished()}
        registered = {item.get("folder", "").replace("\\", "/").casefold() for key, item in index.items()
                      if not key.startswith("folder-")}
        index = {key: item for key, item in index.items()
                 if not key.startswith("folder-") or item["folder"].casefold() not in registered}
    else:
        index = listing
    if not target:
        records = list(index.values())
    elif target.upper() in index:
        records = [index[target.upper()]]
    else:
        term = compact(target)
        exact = [item for item in index.values() if term and term == compact(item["name"])]
        records = exact or [item for item in index.values() if term and term in compact(item["name"])]
    return {"projects": [{"id": "미등록" if item["id"].startswith("folder-") else item["id"],
                          "name": item["name"], "status": item.get("status") or "미확인",
                          "material": item.get("material") or "미확인"} for item in records],
            "ambiguous": bool(target and len(records) > 1)}


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def project_manager_request_status(session_id: str = "", slack_thread_ts: str = "") -> dict:
    """Read the last persisted stage for one PM session ID or known Slack root timestamp."""
    if bool(session_id) == bool(slack_thread_ts):
        return {"found": False, "reply": "확인할 PM 세션 ID 또는 Slack 스레드 하나를 지정해 주세요."}
    if session_id:
        try:
            session = "desktop:" + str(UUID(session_id))
        except ValueError:
            return {"found": False, "reply": "PM 세션 ID의 형식을 확인해 주세요."}
    elif re.fullmatch(r"[0-9]+\.[0-9]{6}", slack_thread_ts):
        settings = tomllib.loads((HERE / "settings.toml").read_text(encoding="utf-8"))["slack"]
        session = f"slack:{settings['team_id']}:{settings['channel_id']}:{slack_thread_ts}"
    else:
        return {"found": False, "reply": "Slack 스레드 식별자의 형식을 확인해 주세요."}
    path = RUNTIME / "state.sqlite3"
    status = Store(path, initialize=False).request_status(session) if path.exists() else None
    return {"found": status is not None, "reply": describe_request_status(status)}


@server.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=True))
def project_manager_request(message: str, session_id: str = "", event_id: str = "") -> RequestResult:
    """Process the user's project request using the same Python workflow as Slack.

    Reuse session_id for follow-ups. For a transport retry, reuse its original event_id.
    """
    global manager
    try:
        if manager is None:
            RUNTIME.mkdir(exist_ok=True)
            _, manager = application()
        reply, session = desktop_turn(manager, message, session_id, event_id)
    except ModelError as error:
        return {"reply": str(error), "session_id": session_id}
    except ValueError:
        return {"reply": "요청과 PM 세션 ID 형식을 확인해 주세요.", "session_id": session_id}
    return {"reply": reply, "session_id": session}


if __name__ == "__main__":
    server.run(transport="stdio")
