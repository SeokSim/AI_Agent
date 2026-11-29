"""Block Kit approval prompts and the small, explicit subset of Slack click evidence we retain."""

import re

from .contracts import TS, digest, fits


ACTION_ID = "records.approve_change.v1"
KEY = r"[0-9a-f]{24}"
AUTO_LINK = re.compile(r"<(https?://[^\s<>|]+)(?:\|([^<>\r\n]+))?>")
SLACK_ENTITY = re.compile(r"&(amp|lt|gt);")
SLACK_CHAR = {"amp": "&", "lt": "<", "gt": ">"}


def button_block(prompt_key):
    return {"type": "actions", "block_id": "records_approval_" + prompt_key, "elements": [{
        "type": "button", "action_id": ACTION_ID, "value": prompt_key, "style": "primary",
        "text": {"type": "plain_text", "text": "이 변경 승인"},
    }]}


def button_event_id(scope_version, history_version, channel, thread, prompt_key, user):
    return "Button" + digest([scope_version, history_version, channel, thread, prompt_key, user])


def button_receipt_key(event_id):
    return digest(["button-receipt", event_id])[:24]


def prompt_fingerprint(message, *, normalize_slack=False):
    """Hash the prompt, with a narrow comparison mode for Slack's automatic formatting."""
    if not isinstance(message, dict) or not isinstance(message.get("text"), str):
        return None
    blocks = message.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        return None

    def normalize(node):
        if isinstance(node, list):
            return [normalize(child) for child in node]
        if not isinstance(node, dict):
            return node
        result = dict(node)
        if result.get("type") == "rich_text":
            result.pop("block_id", None)
        if result.get("type") == "plain_text":
            result.pop("emoji", None)
        result = {key: normalize(value) for key, value in result.items()}
        if not normalize_slack:
            return result
        kind = result.get("type")
        if kind in ("text", "link") and result.get("style") == {}:
            result.pop("style")
        if kind == "link" and result.get("text") == result.get("url"):
            result.pop("text", None)
        if kind == "rich_text_section" and isinstance(result.get("elements"), list):
            elements = []
            for item in result["elements"]:
                if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                    if set(item) <= {"type", "text", "style"} and not item["text"]:
                        continue
                    if (elements and isinstance(elements[-1], dict)
                            and isinstance(elements[-1].get("text"), str)
                            and {k: v for k, v in elements[-1].items() if k != "text"}
                            == {k: v for k, v in item.items() if k != "text"}):
                        elements[-1]["text"] += item["text"]
                        continue
                elements.append(item)
            result["elements"] = elements
        return result

    text = message["text"]
    if normalize_slack:
        # Slack's text fallback can escape the three special characters and wrap bare URLs.
        text = SLACK_ENTITY.sub(lambda m: SLACK_CHAR[m[1]], text)
        text = AUTO_LINK.sub(lambda m: m[1] if m[2] in (None, m[1]) else m[0], text)
    return digest([text, normalize(blocks)])


def interaction(payload, config, channel_id, bot):
    if not isinstance(payload, dict) or payload.get("type") != "block_actions":
        return None
    names = ("team", "user", "channel", "container", "message")
    if not all(isinstance(payload.get(key), dict) for key in names):
        return None
    team, user, channel, container, message = (payload[key] for key in names)
    if (payload.get("api_app_id") != config["app_id"] or team.get("id") != config["team_id"]
            or user.get("id") != config["user_id"] or channel.get("id") != channel_id
            or container.get("type") != "message" or container.get("channel_id") != channel_id
            or container.get("is_ephemeral") or message.get("bot_id") != bot
            or message.get("hidden") or message.get("type") != "message"
            or message.get("app_id", config["app_id"]) != config["app_id"]):
        return None
    stamp, thread = message.get("ts"), message.get("thread_ts")
    actions = payload.get("actions")
    if (not fits(TS, stamp) or not fits(TS, thread) or not thread < stamp
            or container.get("message_ts") != stamp or container.get("thread_ts", thread) != thread
            or not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict)):
        return None
    action = actions[0]
    key, clicked = action.get("value"), action.get("action_ts")
    if (action.get("type") != "button" or action.get("action_id") != ACTION_ID or not fits(KEY, key)
            or action.get("block_id") != "records_approval_" + key or not fits(TS, clicked) or clicked <= stamp):
        return None
    return key, thread, stamp, clicked
