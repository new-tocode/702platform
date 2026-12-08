"""Permission helpers for project-group competition registration.

The contact judgment itself lives in ``projects.permissions``; these helpers add
the competition-specific verb on top of it so call sites do not query
``ProjectGroup`` directly.
"""

from core.permissions import is_admin
from projects.permissions import can_manage_group, is_project_contact


def is_competition_manager(user):
    """Return whether a user is an administrator or a project-group contact."""
    return bool(
        user
        and user.is_authenticated
        and (is_admin(user) or is_project_contact(user))
    )


def can_register_group(user, group):
    """Administrators may register any group; contacts only their own.

    已结题／已中止的项目组不在其中：报名、改报名、放弃都是「改这个组」的业务动作，
    与换人、换指导老师同一档冻结范围。**后台补录不受此限**——与截止时间同口径，
    后台是冻结后唯一还能动这条记录的地方。
    """
    return can_manage_group(user, group) and not group.is_frozen
