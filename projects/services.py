"""Transactional project-group operations shared by member views.

Domain rules that must not be duplicated live here (mirroring the style of
``equipment.services``): each function validates, mutates inside a transaction,
and writes an audit record.
"""

import logging

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.audit import record_audit
from notices import services as notices_services

from . import lifecycle
from .models import (
    MANUAL_MEMBER_NAME_MAX_LENGTH,
    MAX_ADVISORS_PER_GROUP,
    GroupCreateRequest,
    GroupJoinRequest,
    ProjectAdvisor,
    ProjectGroup,
    ProjectGroupManualMember,
)


logger = logging.getLogger(__name__)


class JoinRequestError(Exception):
    """The membership application cannot be created or decided."""


class GroupManagementError(Exception):
    """A group management action violates a business rule."""


class GroupCreateRequestError(Exception):
    """创建项目组的申请不能被提交或处理。"""


def _advisor_names_or_raise(names, error_cls):
    """归一化指导老师姓名，超过上限时抛 ``error_cls``。

    申请建组与维护组信息两处的归一化和上限文案逐字相同，只有异常类不同
    （各自服务自己的入口），所以由调用方指定该抛哪一种。
    """
    cleaned = [name.strip() for name in names if name.strip()]
    if len(cleaned) > MAX_ADVISORS_PER_GROUP:
        raise error_cls(
            _("指导老师最多 %(max)s 位。") % {"max": MAX_ADVISORS_PER_GROUP}
        )
    return cleaned


def _advisor_slots(names):
    """把已填写的指导老师姓名摊回三个固定槽位，空槽位写空串。"""
    return {
        f"advisor_{slot + 1}": (names[slot] if slot < len(names) else "")
        for slot in range(MAX_ADVISORS_PER_GROUP)
    }


def require_unfrozen(group, error_cls):
    """冻结状态下拒绝一切改组业务：已结题与已中止的项目组不再接受变动。

    冻结只挡「改这个组」，不挡读，也不挡把状态改回去（那是
    :func:`terminate_group`／:func:`resume_group`／:func:`set_group_status`
    自己的事）。项目资料的上传
    直接落在视图里（只有一个调用点的「保存 + 一条审计」），所以这一条对外公开，
    让那条路径也问同一处口径。
    """
    if group.is_frozen:
        raise error_cls(
            _("该项目组状态为「%(status)s」，不能再修改成员、指导老师与项目信息。")
            % {"status": group.get_status_display()}
        )


def apply_to_group(*, group, applicant, message="", request=None):
    """Create (or refresh) a pending application to join a group.

    冻结判定落在**事务内、锁住组行之后**：调用方传进来的 ``group`` 是取组那一刻的
    快照，管理员的中止可能正好落在「取组」与「写申请」之间——不重读就会在已中止的组上
    建出一条永远批不了的待审申请。形状与 :func:`approve_join_request` 一致。
    """
    if not applicant.is_authenticated:
        raise JoinRequestError(_("请先登录。"))
    if group.members.filter(pk=applicant.pk).exists():
        raise JoinRequestError(_("你已经是该项目组成员。"))
    try:
        with transaction.atomic():
            locked_group = ProjectGroup.objects.select_for_update().get(pk=group.pk)
            require_unfrozen(locked_group, JoinRequestError)
            join_request, created = GroupJoinRequest.objects.get_or_create(
                group=locked_group,
                applicant=applicant,
                status=GroupJoinRequest.PENDING,
                defaults={"message": message},
            )
            if not created and message:
                join_request.message = message
                join_request.save(update_fields=["message", "updated_at"])
            # 提醒归「我的消息」：联系人那里出现一条「待你审核」。
            notices_services.notify_join_request(join_request=join_request)
    except IntegrityError as exc:  # concurrent duplicate pending application
        raise JoinRequestError(_("你已经提交过申请，请等待联系人审核。")) from exc
    record_audit(
        action="projects.join.apply",
        user=applicant,
        target=join_request,
        detail={"group_id": group.pk},
        request=request,
    )
    logger.info(
        "project_group.join.apply group_id=%s applicant_id=%s created=%s",
        group.pk,
        applicant.pk,
        created,
        extra={"request_id": getattr(request, "request_id", "-")},
    )
    return join_request


def approve_join_request(*, join_request, actor, request=None):
    """Approve a pending application and add the applicant to the group.

    加锁顺序是**组 → 申请**，与 :func:`apply_to_group` 一致：两条路都会碰同一对行
    （组行与该组的申请行），顺序相反就是经典的死锁写法。原先只锁申请行、靠
    ``select_related`` 把组行一起带进 ``FOR UPDATE``——那依赖 join 的加锁语义，
    哪天为了性能去掉 ``select_related``，冻结复查会静默退化成锁外读。
    """
    with transaction.atomic():
        # 先锁组：冻结复查因此读的是当前值，中止与批准被排成先后两个状态。
        ProjectGroup.objects.select_for_update().get(pk=join_request.group_id)
        locked = (
            GroupJoinRequest.objects.select_for_update()
            .select_related("group")
            .get(pk=join_request.pk)
        )
        if locked.status != GroupJoinRequest.PENDING:
            raise JoinRequestError(_("该申请已被处理。"))
        # 申请提交之后组才被冻结的情况：批准会改成员名单，所以在这里复查一遍。
        require_unfrozen(locked.group, JoinRequestError)
        locked.status = GroupJoinRequest.APPROVED
        locked.decided_by = actor
        locked.decided_at = timezone.now()
        locked.save(update_fields=["status", "decided_by", "decided_at", "updated_at"])
        locked.group.members.add(locked.applicant_id)
        notices_services.notify_join_result(join_request=locked, actor=actor)
    record_audit(
        action="projects.join.approve",
        user=actor,
        target=locked,
        detail={"group_id": locked.group_id, "applicant_id": locked.applicant_id},
        request=request,
    )
    return locked


def reject_join_request(*, join_request, actor, request=None):
    """Reject a pending application; the applicant may apply again later."""
    with transaction.atomic():
        locked = GroupJoinRequest.objects.select_for_update().get(pk=join_request.pk)
        if locked.status != GroupJoinRequest.PENDING:
            raise JoinRequestError(_("该申请已被处理。"))
        locked.status = GroupJoinRequest.REJECTED
        locked.decided_by = actor
        locked.decided_at = timezone.now()
        locked.save(update_fields=["status", "decided_by", "decided_at", "updated_at"])
        notices_services.notify_join_result(join_request=locked, actor=actor)
    record_audit(
        action="projects.join.reject",
        user=actor,
        target=locked,
        detail={"group_id": locked.group_id, "applicant_id": locked.applicant_id},
        request=request,
    )
    return locked


def apply_to_create_group(
    *,
    applicant,
    name,
    description,
    college="",
    advisor_names=(),
    request=None,
):
    """Create (or refresh) the applicant's pending request to found a group.

    Any logged-in member may apply. Applying again while one is pending rewrites
    that same record rather than adding a second — the partial unique constraint
    on ``(applicant) WHERE status='pending'`` allows only one.
    """
    if not applicant.is_authenticated:
        raise GroupCreateRequestError(_("请先登录。"))
    names = _advisor_names_or_raise(advisor_names, GroupCreateRequestError)
    fields = {
        "name": name,
        "description": description,
        "college": college,
        **_advisor_slots(names),
    }
    try:
        with transaction.atomic():
            create_request, created = GroupCreateRequest.objects.get_or_create(
                applicant=applicant,
                status=GroupCreateRequest.PENDING,
                defaults=fields,
            )
            if not created:
                for field, value in fields.items():
                    setattr(create_request, field, value)
                create_request.save(update_fields=[*fields, "updated_at"])
            # 提醒归「我的消息」：全体管理员各出现一条（申请这一刻在册的）。
            notices_services.notify_create_request(create_request=create_request)
    except IntegrityError as exc:  # 并发提交撞上部分唯一约束
        raise GroupCreateRequestError(
            _("你已经提交过创建项目组的申请，请等待管理员审核。")
        ) from exc
    record_audit(
        action="projects.group.create.apply",
        user=applicant,
        target=create_request,
        detail={"name": name, "refreshed": not created},
        request=request,
    )
    logger.info(
        "project_group.create.apply applicant_id=%s create_request_id=%s created=%s",
        applicant.pk,
        create_request.pk,
        created,
        extra={"request_id": getattr(request, "request_id", "-")},
    )
    return create_request


def approve_create_request(*, create_request, actor, request=None):
    """Approve a pending creation request and found the project group.

    One administrator's approval is enough: the row is locked and its status
    re-checked inside the transaction, so a second administrator clicking at the
    same time is told the request is already handled instead of creating a
    duplicate group. The applicant becomes the new group's contact.
    """
    with transaction.atomic():
        locked = (
            GroupCreateRequest.objects.select_for_update()
            .select_related("applicant")
            .get(pk=create_request.pk)
        )
        if locked.status != GroupCreateRequest.PENDING:
            raise GroupCreateRequestError(_("该申请已被处理。"))
        group = ProjectGroup.objects.create(
            name=locked.name,
            leader=locked.applicant,
            description=locked.description,
            college=locked.college,
        )
        for slot, advisor_name in enumerate(locked.filled_advisor_names):
            ProjectAdvisor.objects.create(
                group=group,
                name=advisor_name,
                sort_order=slot,
            )
        locked.status = GroupCreateRequest.APPROVED
        locked.decided_by = actor
        locked.decided_at = timezone.now()
        locked.created_group = group
        locked.save(
            update_fields=[
                "status",
                "decided_by",
                "decided_at",
                "created_group",
                "updated_at",
            ]
        )
        notices_services.notify_create_result(create_request=locked, actor=actor)
    record_audit(
        action="projects.group.create.approve",
        user=actor,
        target=locked,
        detail={"group_id": group.pk, "applicant_id": locked.applicant_id},
        request=request,
    )
    logger.info(
        "project_group.create.approve create_request_id=%s group_id=%s actor_id=%s",
        locked.pk,
        group.pk,
        actor.pk,
        extra={"request_id": getattr(request, "request_id", "-")},
    )
    return locked


def reject_create_request(*, create_request, actor, request=None):
    """Reject a pending creation request; the applicant may apply again later."""
    with transaction.atomic():
        locked = GroupCreateRequest.objects.select_for_update().get(pk=create_request.pk)
        if locked.status != GroupCreateRequest.PENDING:
            raise GroupCreateRequestError(_("该申请已被处理。"))
        locked.status = GroupCreateRequest.REJECTED
        locked.decided_by = actor
        locked.decided_at = timezone.now()
        locked.save(update_fields=["status", "decided_by", "decided_at", "updated_at"])
        notices_services.notify_create_result(create_request=locked, actor=actor)
    record_audit(
        action="projects.group.create.reject",
        user=actor,
        target=locked,
        detail={"applicant_id": locked.applicant_id},
        request=request,
    )
    return locked


def sync_group_membership(*, group, created, actor, request=None):
    """后台保存项目组之后的收尾：补齐不变量，再留一条成员关系审计。

    后台的成员字段是个穿梭框，保存时把 ``members`` 整份覆盖；而
    ``ProjectGroup.save()`` 里那条「联系人恒为成员」的补偿跑在覆盖**之前**，
    所以管理员把联系人从成员框里去掉后，不变量就断了。这里必须再补一次。
    前台不经过这条路（成员变更走审批与移除的服务函数），所以只有后台调用。
    """
    if group.leader_id:
        group.members.add(group.leader_id)
    record_audit(
        action=(
            "projects.group.membership.create"
            if created
            else "projects.group.membership.update"
        ),
        user=actor,
        target=group,
        detail={
            "leader_id": group.leader_id,
            "member_ids": list(group.members.values_list("pk", flat=True)),
        },
        request=request,
    )


def remove_group_member(*, group, member, actor, request=None):
    """Remove a member; the current contact must be transferred first."""
    require_unfrozen(group, GroupManagementError)
    if group.leader_id == member.pk:
        raise GroupManagementError(_("不能移除项目组联系人，请先转让联系人。"))
    with transaction.atomic():
        group.members.remove(member)
    record_audit(
        action="projects.member.remove",
        user=actor,
        target=group,
        detail={"member_id": member.pk},
        request=request,
    )
    return group


def add_manual_member(*, group, name, actor, request=None):
    """Record a member by name only; no account is created or looked up.

    The name is deliberately not compared with existing members or with other
    manually added names: duplicates are allowed, and a person who later gets
    an account is not linked to this row.
    """
    name = (name or "").strip()
    if not name:
        raise GroupManagementError(_("请输入成员姓名。"))
    if len(name) > MANUAL_MEMBER_NAME_MAX_LENGTH:
        raise GroupManagementError(
            _("成员姓名最多 %(max)s 个字符。")
            % {"max": MANUAL_MEMBER_NAME_MAX_LENGTH}
        )
    with transaction.atomic():
        # 冻结判定必须在锁内重做：视图拿到的 group 只是快照，管理员的中止／
        # 结题可能正好落在「取组」与「写入」之间。
        locked = ProjectGroup.objects.select_for_update().get(pk=group.pk)
        require_unfrozen(locked, GroupManagementError)
        member = ProjectGroupManualMember.objects.create(group=locked, name=name)
    record_audit(
        action="projects.member.add_manual",
        user=actor,
        target=group,
        detail={"manual_member_id": member.pk, "name": name},
        request=request,
    )
    return member


def remove_manual_member(*, group, member, actor, request=None):
    """Remove one manually added name; the row must belong to ``group``."""
    with transaction.atomic():
        # 同上：在组行锁内复查冻结，避免刚被中止／结题的组还能删名单。
        locked = ProjectGroup.objects.select_for_update().get(pk=group.pk)
        require_unfrozen(locked, GroupManagementError)
        if member.group_id != locked.pk:
            raise GroupManagementError(_("该成员不属于此项目组。"))
        member_id = member.pk
        name = member.name
        deleted, _ = ProjectGroupManualMember.objects.filter(
            pk=member.pk, group=locked
        ).delete()
        if not deleted:
            raise GroupManagementError(_("该成员已不在名单中。"))
    record_audit(
        action="projects.member.remove_manual",
        user=actor,
        target=group,
        detail={"manual_member_id": member_id, "name": name},
        request=request,
    )
    return group


def transfer_contact(*, group, new_contact, actor, request=None):
    """Transfer the contact role to another member.

    The outgoing contact stays in the member list (``ProjectGroup.save`` only
    ever adds the contact, never removes one).
    """
    require_unfrozen(group, GroupManagementError)
    if not group.members.filter(pk=new_contact.pk).exists():
        raise GroupManagementError(_("新联系人必须是该项目组成员。"))
    previous_contact_id = group.leader_id
    with transaction.atomic():
        group.leader = new_contact
        group.save(update_fields=["leader", "updated_at"])
    record_audit(
        action="projects.contact.transfer",
        user=actor,
        target=group,
        detail={
            "previous_contact_id": previous_contact_id,
            "new_contact_id": new_contact.pk,
        },
        request=request,
    )
    return group


def update_group_info(*, group, college, advisor_names, actor, request=None):
    """Update a group's college and its advisors (at most ``MAX_ADVISORS_PER_GROUP``).

    Advisors map onto fixed slots, so editing a name keeps that row's identity
    instead of replacing every row on each save. A blank slot deletes the row
    it held, and the remaining names close up to slots 0..n-1 — which is what
    keeps the ``(group, sort_order)`` uniqueness constraint satisfiable.
    """
    require_unfrozen(group, GroupManagementError)
    names = _advisor_names_or_raise(advisor_names, GroupManagementError)
    with transaction.atomic():
        group.college = college
        group.save(update_fields=["college", "updated_at"])
        existing = {advisor.sort_order: advisor for advisor in group.advisors.all()}
        for slot in range(MAX_ADVISORS_PER_GROUP):
            name = names[slot] if slot < len(names) else ""
            advisor = existing.get(slot)
            if not name:
                if advisor:
                    advisor.delete()
            elif not advisor:
                ProjectAdvisor.objects.create(group=group, name=name, sort_order=slot)
            elif advisor.name != name:
                advisor.name = name
                advisor.save(update_fields=["name", "updated_at"])
    record_audit(
        action="projects.group.info.update",
        user=actor,
        target=group,
        detail={"college": college, "advisors": names},
        request=request,
    )
    return group


def update_group_description(*, group, description, actor, request=None):
    """Update a group's public description."""
    require_unfrozen(group, GroupManagementError)
    group.description = description
    group.save(update_fields=["description", "updated_at"])
    record_audit(
        action="projects.group.description.update",
        user=actor,
        target=group,
        detail={},
        request=request,
    )
    return group


def _set_lifecycle(group, event, *, actor, action, request):
    """在组行锁内做一次生命周期迁移，并留一条审计。

    锁住组行再读状态：两位管理员同时点中止／解除中止时，后一个在锁后复查到状态
    已变，得到「已经处于该状态」那句拒绝，而不是把同一格写两遍。
    """
    with transaction.atomic():
        locked = ProjectGroup.objects.select_for_update().get(pk=group.pk)
        reason = lifecycle.transition_refusal(locked, event)
        if reason:
            raise GroupManagementError(reason)
        previous_status = locked.status
        lifecycle.transition(locked, event)
    record_audit(
        action=action,
        user=actor,
        target=locked,
        detail={"previous_status": previous_status, "status": locked.status},
        request=request,
    )
    logger.info(
        "%s group_id=%s previous_status=%s status=%s actor_id=%s",
        action,
        locked.pk,
        previous_status,
        locked.status,
        actor.pk,
        extra={"request_id": getattr(request, "request_id", "-")},
    )
    return locked


def terminate_group(*, group, actor, request=None):
    """中止项目组：记下此刻的状态并转「已中止」，业务功能随即冻结。

    中止是管理员的兜底动作，任何可恢复状态都能中止；解除时回到这里记下的那个状态。
    """
    return _set_lifecycle(
        group,
        lifecycle.EVENT_TERMINATE,
        actor=actor,
        action="projects.group.terminate",
        request=request,
    )


def resume_group(*, group, actor, request=None):
    """解除中止：回到中止前记下的状态，业务功能随之恢复。"""
    return _set_lifecycle(
        group,
        lifecycle.EVENT_RESUME,
        actor=actor,
        action="projects.group.resume",
        request=request,
    )


def set_group_status(*, group, status, actor, request=None):
    """后台管理员把项目组置到四个状态之一。

    与评审推进的 :func:`terminate_group` / :func:`resume_group` 不同，这里允许
    回退——例如把已结题拨回进行中。它是显式的管理动作，审计里记下前后两格。
    锁住组行后重判，两位管理员同时提交时后者拿到「已经处于该状态」而不是按旧值再写。
    """
    if status not in {value for value, _label in lifecycle.STATUS_CHOICES}:
        raise GroupManagementError(_("未知的项目状态。"))
    with transaction.atomic():
        locked = ProjectGroup.objects.select_for_update().get(pk=group.pk)
        if locked.status == status:
            raise GroupManagementError(
                _("项目组已经处于「%(status)s」状态。")
                % {"status": locked.get_status_display()}
            )
        previous_status = locked.status
        lifecycle.set_status(locked, status)
    record_audit(
        action="projects.group.set_status",
        user=actor,
        target=locked,
        detail={"previous_status": previous_status, "status": locked.status},
        request=request,
    )
    logger.info(
        "projects.group.set_status group_id=%s previous_status=%s status=%s actor_id=%s",
        locked.pk,
        previous_status,
        locked.status,
        actor.pk,
        extra={"request_id": getattr(request, "request_id", "-")},
    )
    return locked
