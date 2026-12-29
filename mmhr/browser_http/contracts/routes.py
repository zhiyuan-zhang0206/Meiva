# meiva:note
# The browser HTTP route vocabulary: path templates and methods owned once here. The FastAPI
# routers import these constants, the frontend receives the same paths through
# `dump_frontend_constants.py`, and the route-inventory test compares the mounted app to
# `BROWSER_ROUTES` in both directions.
# meiva:link docs/conventions/architecture/wire-contracts.md

from __future__ import annotations

from base.api_contracts.host.transport.external_bridge import (
    BRIDGE_ACK,
    BRIDGE_ATTACHMENT_READ,
    BRIDGE_BINDINGS,
    BRIDGE_EVENTS,
    BRIDGE_HINTS,
    BRIDGE_PULL,
)

API = "/api"

AUTH_LOGIN = f"{API}/auth/login"
AUTH_CHECK = f"{API}/auth/check"
AUTH_LOGOUT = f"{API}/auth/logout"

AGENTS = f"{API}/agents"
AGENT_CREATE_OPTIONS = f"{AGENTS}/create-options"
AGENT_TIMELINE = f"{AGENTS}/{{agent}}/timeline"
AGENT_ACTIVITY = f"{AGENTS}/{{agent}}/activity"
AGENT_STREAM = f"{AGENTS}/{{agent}}/stream"
AGENT_WORKSPACE_DOCUMENT = f"{AGENTS}/{{agent}}/workspace/{{kind}}"
AGENT_QUESTIONS = f"{AGENTS}/{{agent}}/questions"
AGENT_QUESTION_ANSWERS = f"{AGENTS}/{{agent}}/questions/answers"
AGENT_STEPS = f"{AGENTS}/{{agent}}/steps"
AGENT_COMMANDS = f"{AGENTS}/{{agent}}/commands"
AGENT_FILES = f"{AGENTS}/{{agent}}/files/{{mode}}"
# The file's own bytes, for `<video src>`, `<img src>` and downloads.
AGENT_FILE_MEDIA = f"{AGENTS}/{{agent}}/files/media"
AGENT_PREVIEW_TOKEN = f"{AGENTS}/{{agent}}/files/preview-token"
PREVIEW_ROOT = f"{API}/preview"
PREVIEW_FILE = f"{PREVIEW_ROOT}/{{token}}/{{rel_path:path}}"
AGENT_ATTACHMENT_PARTS = f"{AGENTS}/{{agent}}/attachments/{{attachment}}/parts"
AGENT_ATTACHMENT = f"{AGENTS}/{{agent}}/attachments/{{attachment}}"
AGENT_ATTACHMENT_DISCARD = f"{AGENTS}/{{agent}}/attachments/{{attachment}}/discard"
AGENT_CANCEL = f"{AGENTS}/{{agent}}/turns/{{turn_id}}/cancel"
AGENT_LABEL = f"{AGENTS}/{{agent}}/label"
AGENT_NEST = f"{AGENTS}/{{agent}}/nest"
AGENT_FORK = f"{AGENTS}/{{agent}}/fork"
AGENT_INBOX = f"{AGENTS}/{{agent}}/inbox"
AGENT_VIEW = f"{AGENTS}/{{agent}}/view"

COMMANDS = f"{API}/commands"
CHAT_LIVE_AGENTS_STREAM = f"{API}/chat/live/agents/stream"
NOTIFICATIONS = f"{API}/notifications"
ATTENTION_FOCUS = f"{API}/attention/focus"

STATUS_USAGE = f"{API}/status/usage"
STATUS_BALANCES = f"{API}/status/balances"
STATUS_BALANCES_REFRESH = f"{STATUS_BALANCES}/refresh"

SCHEDULES = f"{API}/schedules"
SCHEDULES_ITEM = f"{SCHEDULES}/item"
SCHEDULES_START = f"{SCHEDULES}/start"
SCHEDULES_STOP = f"{SCHEDULES}/stop"
SCHEDULES_RUN_NOW = f"{SCHEDULES}/run-now"
SCHEDULES_DELETE = f"{SCHEDULES}/delete"
SCHEDULES_RUNS = f"{SCHEDULES}/runs"
SCHEDULES_LOGS = f"{SCHEDULES}/logs"

FLEET_ACTIVITY = f"{API}/fleet/activity"

HEALTHZ = "/healthz"

OAUTH_RESOURCE = "/.well-known/oauth-protected-resource"
OAUTH_SERVER = "/.well-known/oauth-authorization-server"
OAUTH_REGISTER = "/oauth/register"
OAUTH_AUTHORIZE = "/oauth/authorize"
OAUTH_EXCHANGE = "/oauth/token"
MCP = "/mcp"
MCP_LOCAL = f"{MCP}/local"
BRIDGE_ADMIN_REVOKE = "/bridge/admin/revoke"
OAUTH_SCOPED_RESOURCE = OAUTH_RESOURCE + "/{resource_path:path}"


BROWSER_API_ROUTES: tuple[tuple[str, str], ...] = (
    ("POST", AUTH_LOGIN),
    ("GET", AUTH_CHECK),
    ("POST", AUTH_LOGOUT),
    ("GET", AGENTS),
    ("POST", AGENTS),
    ("GET", AGENT_CREATE_OPTIONS),
    ("GET", AGENT_TIMELINE),
    ("GET", AGENT_ACTIVITY),
    ("GET", AGENT_STREAM),
    ("GET", AGENT_WORKSPACE_DOCUMENT),
    ("GET", AGENT_QUESTIONS),
    ("POST", AGENT_QUESTION_ANSWERS),
    ("GET", AGENT_STEPS),
    ("GET", AGENT_COMMANDS),
    ("GET", AGENT_FILE_MEDIA),
    ("POST", AGENT_PREVIEW_TOKEN),
    ("GET", PREVIEW_FILE),
    ("GET", AGENT_FILES),
    ("POST", AGENT_ATTACHMENT_PARTS),
    ("GET", AGENT_ATTACHMENT),
    ("POST", AGENT_ATTACHMENT_DISCARD),
    ("POST", AGENT_CANCEL),
    ("POST", AGENT_LABEL),
    ("POST", AGENT_NEST),
    ("POST", AGENT_FORK),
    ("POST", AGENT_INBOX),
    ("POST", AGENT_VIEW),
    ("GET", COMMANDS),
    ("GET", CHAT_LIVE_AGENTS_STREAM),
    ("GET", NOTIFICATIONS),
    ("POST", ATTENTION_FOCUS),
    ("GET", STATUS_USAGE),
    ("GET", STATUS_BALANCES),
    ("POST", STATUS_BALANCES_REFRESH),
    ("GET", SCHEDULES),
    ("GET", SCHEDULES_ITEM),
    ("POST", SCHEDULES_START),
    ("POST", SCHEDULES_STOP),
    ("POST", SCHEDULES_RUN_NOW),
    ("POST", SCHEDULES_DELETE),
    ("GET", SCHEDULES_RUNS),
    ("GET", SCHEDULES_LOGS),
    ("POST", FLEET_ACTIVITY),
    ("GET", HEALTHZ),
)

BROWSER_ROUTES = (
    *BROWSER_API_ROUTES,
    ("OPTIONS", MCP),
    ("POST", MCP),
    ("GET", MCP),
    ("DELETE", MCP),
    ("POST", MCP_LOCAL),
    ("POST", BRIDGE_ADMIN_REVOKE),
    ("POST", BRIDGE_PULL),
    ("POST", BRIDGE_ACK),
    ("POST", BRIDGE_EVENTS),
    ("POST", BRIDGE_ATTACHMENT_READ),
    ("GET", BRIDGE_HINTS),
    ("GET", BRIDGE_BINDINGS),
    ("GET", OAUTH_RESOURCE),
    ("GET", OAUTH_SCOPED_RESOURCE),
    ("GET", OAUTH_SERVER),
    ("POST", OAUTH_REGISTER),
    ("GET", OAUTH_AUTHORIZE),
    ("POST", OAUTH_AUTHORIZE),
    ("POST", OAUTH_EXCHANGE),
)

# Routes for programs on this computer only, each with a token of its own.
LOCAL_ONLY_ROUTES = frozenset(
    {
        MCP_LOCAL,
        BRIDGE_ADMIN_REVOKE,
        BRIDGE_PULL,
        BRIDGE_ACK,
        BRIDGE_EVENTS,
        BRIDGE_ATTACHMENT_READ,
        BRIDGE_HINTS,
        BRIDGE_BINDINGS,
    }
)
