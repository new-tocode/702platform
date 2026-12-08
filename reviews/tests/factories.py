"""Building blocks for the review tests: users, project groups and uploads.

These are the nouns every test module needs, spelled once. Nothing here asserts
anything and nothing here touches a URL — a factory creates the object it
returns and stops.
"""

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile

from projects import lifecycle as project_lifecycle
from projects.models import ProjectGroup

from ..types import REQUIRED_STATUS


User = get_user_model()

#: 所有测试账号共用的密码；需要真正走登录流程的用例（如登录提醒）用它。
DEFAULT_PASSWORD = "Password-123!"

#: 项目资料内容无关紧要，只要是能通过校验的 zip 即可（开头四个字节是 zip 的文件头）。
MATERIALS_BYTES = b"PK\x03\x04test materials"


def qualify(user, **flags):
    """Give an existing account qualifications, and switch off the forced reset.

    ``must_change_password`` is cleared because most tests never go through the
    forced-change redirect; the ones that care set it back themselves.
    """
    for name, value in flags.items():
        setattr(user, name, value)
    user.must_change_password = False
    user.save(update_fields=[*flags, "must_change_password"])
    return user


def make_user(username, **flags):
    """An account with the given flags (``is_reviewer`` 等) and no forced reset."""
    return qualify(
        User.objects.create_user(username=username, password=DEFAULT_PASSWORD), **flags
    )


def make_reviewer(username, **flags):
    """Holds 评审资格。"""
    return make_user(username, is_reviewer=True, **flags)


def make_preliminary_reviewer(username, **flags):
    """Holds 初审资格。"""
    return make_user(username, is_preliminary_reviewer=True, **flags)


def make_super_reviewer(username, **flags):
    """Holds 超级评审资格（默认不再给评审资格，模拟只有一票敲定权的账号）。"""
    return make_user(username, is_super_reviewer=True, **flags)


def make_admin(username, **flags):
    """A 后台管理员。superuser 自带全部模型权限，可以直接改派与删整轮。"""
    return User.objects.create_superuser(
        username=username, password=DEFAULT_PASSWORD, **flags
    )


def make_group(name, *, leader, members=(), write_materials=True, status=None):
    """A project group with its materials attached.

    ``write_materials=False`` 只记下项目资料的文件名、不写字节：给那些只需要
    「这个组有项目资料」这个事实、从不读它的用例（送审要求项目资料存在，但不校验内容）。

    ``status`` 留空即「待开题」（模型默认值）。送审类型要求组处在对应的生命周期
    状态（``reviews.types.REQUIRED_STATUS``），所以直接 ``objects.create(status=…)``
    之外的路可以用 :func:`group_ready_for` 把组摆到那个状态。
    """
    group = ProjectGroup.objects.create(name=name, leader=leader)
    if members:
        group.members.add(*members)
    if write_materials:
        group.materials.save("materials.zip", ContentFile(MATERIALS_BYTES), save=True)
    else:
        group.materials.name = "project_proposals/existing.zip"
        group.save(update_fields=["materials"])
    if status is not None:
        group.status = status
        group.save(update_fields=["status", "updated_at"])
    return group


def group_ready_for(group, review_type):
    """把项目组向前推进到能申请 ``review_type`` 的生命周期状态。

    夹具用它满足「状态决定可申请类型」这条规则，而不是在每个 ``setUp`` 里各写一个
    状态字面量——后者迟早与 ``reviews.types.REQUIRED_STATUS`` 走岔。走的是
    ``projects.lifecycle.transition``（与评审通过时同一条路），所以夹具造出来的组
    与真实推进出来的组在两格状态上完全一致。

    **只向前推**：状态不能倒退，要回到更早的阶段由用例自己摆（例如按类型轮询配额
    的用例每轮把组重置回「待开题」）。推不到就抛错——那说明夹具与规则已经走岔，
    悄悄放过会让整批用例失去意义。
    """
    required = REQUIRED_STATUS[review_type]
    if group.status == required:
        return group
    if required == project_lifecycle.ACTIVE and group.status == project_lifecycle.PENDING_START:
        return project_lifecycle.transition(group, project_lifecycle.EVENT_START)
    raise AssertionError(
        f"{review_type} 要求项目组处于 {required}，而它已在 {group.status}，推不过去。"
    )


def materials_upload(name="reply.zip"):
    """A file that passes the reply validator (zip, non-empty)."""
    return SimpleUploadedFile(name, MATERIALS_BYTES, content_type="application/zip")


def register_for_competition(group, *, title="测试竞赛"):
    """Give a group a competition registration.

    竞赛类送审要求项目组至少报名一项竞赛；这里只造报名记录本身，不关心竞赛
    在不在报名期（那条规则属于 competitions 自己的写入口）。
    """
    from datetime import timedelta

    from django.utils import timezone

    from competitions.models import Competition, CompetitionRegistration

    competition = Competition.objects.create(
        title=title,
        description="测试用竞赛。",
        deadline=timezone.now() + timedelta(days=30),
        published_by=group.leader,
    )
    CompetitionRegistration.objects.create(
        competition=competition,
        group=group,
        registered_by=group.leader,
    )
    return competition
