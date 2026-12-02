import json
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

_home_env = os.environ.get("LARKX_HOME") or str(Path.home() / ".larkx")
DATA_DIR = Path(os.path.expanduser(_home_env))
CREDENTIALS_PATH = DATA_DIR / "credentials.json"
DB_DEFAULT_PATH = DATA_DIR / "messages.db"
# 经 lark send / daemon reply_fn 发出的消息 id 台账: 守护进程据此识别
# 「owner 账号自己发出的 bot 回声」, 防止无前缀续聊路径自回环。
SENT_IDS_PATH = DATA_DIR / "sent-ids.log"


def record_sent_id(msg_id) -> None:
    if not msg_id:
        return
    try:
        with open(SENT_IDS_PATH, "a", encoding="utf-8") as f:
            f.write(f"{msg_id}\n")
    except Exception:
        pass


def load_sent_ids() -> set:
    try:
        return set(SENT_IDS_PATH.read_text(encoding="utf-8").split())
    except Exception:
        return set()


DEFAULTS = {
    "region": "feishu",
    "storage_url": f"sqlite:///{DB_DEFAULT_PATH}",
    "context_scope": "anchor",
    "agent_backend": "claude",
    "system_prompt": "",
    "mark_read": True,
    "ack_emoji": "OK",
    "reply_mode": "auto",
    # 已活跃会话内, owner 本人的无前缀后续消息也放行给同一 agent 会话续聊
    "followup_prefixless": True,
    # 续聊窗口(秒): 距该会话最近一次本人消息/agent 活动超过此值则仍需前缀
    "followup_window": 1800,
    "triggers": {
        "prefix": "",
        "chat_types": [],
        "include_chats": [],
        "exclude_chats": [],
        "include_senders": [],
        "keywords": [],
        "group_at_only": False,
    },
}

TRIGGER_ENV = {
    "prefix": "LARKX_TRIGGER_PREFIX",
    "chat_types": "LARKX_TRIGGER_CHAT_TYPES",
    "include_chats": "LARKX_TRIGGER_INCLUDE_CHATS",
    "exclude_chats": "LARKX_TRIGGER_EXCLUDE_CHATS",
    "include_senders": "LARKX_TRIGGER_INCLUDE_SENDERS",
    "keywords": "LARKX_TRIGGER_KEYWORDS",
    "group_at_only": "LARKX_TRIGGER_GROUP_AT_ONLY",
}


def _as_list(v: str):
    v = v.strip()
    if v.startswith("["):
        try:
            return json.loads(v)
        except Exception:
            return []
    return [x.strip() for x in v.split(",") if x.strip()]


def _as_bool(v: str):
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    for key in cfg:
        if key == "triggers":
            continue
        v = os.environ.get("LARKX_" + key.upper())
        if v:
            cfg[key] = v
    if isinstance(cfg.get("mark_read"), str):
        cfg["mark_read"] = cfg["mark_read"].strip().lower() in ("1", "true", "yes", "on")
    if isinstance(cfg.get("followup_prefixless"), str):
        cfg["followup_prefixless"] = _as_bool(cfg["followup_prefixless"])
    if isinstance(cfg.get("followup_window"), str):
        try:
            cfg["followup_window"] = max(30, int(cfg["followup_window"]))
        except Exception:
            cfg["followup_window"] = DEFAULTS["followup_window"]
    triggers = dict(DEFAULTS["triggers"])
    for key, env_name in TRIGGER_ENV.items():
        v = os.environ.get(env_name)
        if v is None:
            continue
        if key == "group_at_only":
            triggers[key] = _as_bool(v)
        elif isinstance(DEFAULTS["triggers"][key], list):
            triggers[key] = _as_list(v)
        else:
            triggers[key] = v
    cfg["triggers"] = triggers
    return cfg
