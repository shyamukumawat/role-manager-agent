"""Roles and capabilities. The single source of truth for "who may do what" in rolemgr.

Roles are cumulative: viewer ⊂ admin ⊂ super_admin. Endpoints check *capabilities*, never role
names, so custom roles can be added later without touching endpoint code.
"""

from typing import Final

VIEWER: Final = "viewer"
ADMIN: Final = "admin"
SUPER_ADMIN: Final = "super_admin"
ROLES: Final = (VIEWER, ADMIN, SUPER_ADMIN)

ROLE_RANK: Final[dict[str, int]] = {VIEWER: 10, ADMIN: 20, SUPER_ADMIN: 30}

# --- capability strings -------------------------------------------------------------
ACCESS_READ: Final = "access.read"            # ask "who can do what" (Phase 2 agent)
PEOPLE_READ: Final = "people.read"
INVENTORY_READ: Final = "inventory.read"      # connections list, accounts, environments, principals
JOBS_READ: Final = "jobs.read"
CHAT_USE: Final = "chat.use"                  # use the chat agent (Phase 2)

INVENTORY_REFRESH: Final = "inventory.refresh"  # trigger snapshot refresh of an account
AUDIT_READ: Final = "audit.read"                # own events only
PLAN_CREATE: Final = "plan.create"
PLAN_APPROVE: Final = "plan.approve"
AWS_USER_CREATE: Final = "aws.user.create"
AWS_USER_OFFBOARD: Final = "aws.user.offboard"
AWS_GRANT: Final = "aws.grant"
AWS_REVOKE: Final = "aws.revoke"
AWS_KEY_MANAGE: Final = "aws.key.manage"
AWS_SERVICE_ROLE_CREATE: Final = "aws.service_role.create"

AWS_GRANT_HIGH_RISK: Final = "aws.grant.high_risk"
APP_USER_MANAGE: Final = "app.user.manage"      # create/modify rolemgr users
CONNECTION_MANAGE: Final = "connection.manage"  # register/rotate/disable 3P connections
INVENTORY_MANAGE: Final = "inventory.manage"    # environments, rules, manual account env
CATALOG_MANAGE: Final = "catalog.manage"
AUDIT_READ_ALL: Final = "audit.read_all"
SETTINGS_MANAGE: Final = "settings.manage"

_VIEWER_CAPS = frozenset({ACCESS_READ, PEOPLE_READ, INVENTORY_READ, JOBS_READ, CHAT_USE})
_ADMIN_CAPS = _VIEWER_CAPS | {
    INVENTORY_REFRESH, AUDIT_READ, PLAN_CREATE, PLAN_APPROVE, AWS_USER_CREATE,
    AWS_USER_OFFBOARD, AWS_GRANT, AWS_REVOKE, AWS_KEY_MANAGE, AWS_SERVICE_ROLE_CREATE,
}
_SUPER_ADMIN_CAPS = _ADMIN_CAPS | {
    AWS_GRANT_HIGH_RISK, APP_USER_MANAGE, CONNECTION_MANAGE, INVENTORY_MANAGE,
    CATALOG_MANAGE, AUDIT_READ_ALL, SETTINGS_MANAGE,
}

ROLE_CAPABILITIES: Final[dict[str, frozenset[str]]] = {
    VIEWER: _VIEWER_CAPS,
    ADMIN: frozenset(_ADMIN_CAPS),
    SUPER_ADMIN: frozenset(_SUPER_ADMIN_CAPS),
}


def capabilities_for(role: str | None) -> frozenset[str]:
    return ROLE_CAPABILITIES.get(role or "", frozenset())
