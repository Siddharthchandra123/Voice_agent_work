from enum import Enum
from pathlib import Path
from datetime import datetime, timezone
import json
import threading

from app.config import settings


class PermissionDecision(str, Enum):
    ALLOW = "allow"
    APPROVAL_REQUIRED = "approval_required"
    DENY = "deny"


class PermissionEngine:

    VALID_RISKS = {
        "low", "controlled", "high", "restricted"
    }

    def __init__(self):
        self.controlled_allowlist = {
            x.strip()
            for x in settings.agent_controlled_tool_allowlist.split(",")
            if x.strip()
        }

    def evaluate(self, tool):

        if tool.risk_level not in self.VALID_RISKS:
            return PermissionDecision.DENY

        if tool.risk_level == "restricted":
            return PermissionDecision.DENY

        if tool.risk_level == "high" or tool.requires_approval:
            return PermissionDecision.APPROVAL_REQUIRED

        if tool.risk_level == "controlled":
            if tool.name not in self.controlled_allowlist:
                return PermissionDecision.APPROVAL_REQUIRED

        return PermissionDecision.ALLOW

    def visible_to_model(self, tool):
        return tool.risk_level != "restricted"


class AuditLogger:

    def __init__(self):
        self.path = Path(settings.agent_audit_log_path).expanduser()

        if not self.path.is_absolute():
            self.path = Path.cwd() / self.path

        self.lock = threading.Lock()

    def record(self, event, **fields):

        entry = {
            "timestamp_utc": datetime.now(
                timezone.utc
            ).isoformat(),
            "event": event,
            **fields
        }

        self.path.parent.mkdir(parents=True, exist_ok=True)

        with self.lock:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, default=str) + "\n")
