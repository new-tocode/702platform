"""Member-facing competition listing and project-group registration."""

from collections import defaultdict
import logging

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from core.permissions import require
from projects.models import ProjectGroup
from projects.permissions import (
    can_manage_group,
    can_view_group,
    manageable_group_ids,
)

from .forms import CompetitionRegistrationForm
from .models import Competition, CompetitionRegistration
from .permissions import is_competition_manager
from .services import (
    DuplicateRegistration,
    RegistrationClosed,
    save_registration,
    withdraw_registration,
)


logger = logging.getLogger(__name__)
User = get_user_model()


def _require_competition_manager(request):
    require(
        request,
        is_competition_manager(request.user),
        "competition.permission.denied",
    )


def _member_group_map(form):
    """Map each selectable member to the group ids they belong to.

    The browser uses this to filter options by the chosen group; server-side
    form validation remains authoritative.
    """
    group_ids = list(form.available_groups.values_list("pk", flat=True))
    if not group_ids:
        return {}

    through_model = ProjectGroup.members.through
    memberships = through_model.objects.filter(
        projectgroup_id__in=group_ids,
    ).values_list("user_id", "projectgroup_id")
    mapping = defaultdict(set)
    for user_id, group_id in memberships:
        mapping[str(user_id)].add(str(group_id))

    member_ids = form.fields["members"].queryset.values_list("pk", flat=True)
    return {
        str(member_id): sorted(mapping.get(str(member_id), set()))
        for member_id in member_ids
    }


@login_required
def competition_list(request):
    competitions = Competition.objects.select_related("published_by").all()

    # Every member sees which groups are registered for each competition (the
    # roster is public to logged-in members, like the project-group list). The
    # rows a viewer may edit or withdraw are picked per row in the template
    # against ``manageable_group_ids`` -- visibility and the write permission
    # are deliberately not the same question. Fetched once and grouped to avoid
    # per-row queries.
    registrations = (
        CompetitionRegistration.objects.select_related("group", "team_leader__profile")
        .prefetch_related("members__profile")
        .order_by("group__name", "id")
    )
    by_competition = defaultdict(list)
    for registration in registrations:
        by_competition[registration.competition_id].append(registration)

    # 名单对全体成员可见，但项目组详情另有门槛。不能点进去的人只显示组名，
    # 不给一个必然 403 的链接；判定仍走 projects.permissions.can_view_group。
    groups = {registration.group_id: registration.group for registration in registrations}
    viewable_group_ids = {
        group_id
        for group_id, group in groups.items()
        if can_view_group(request.user, group)
    }

    competition_rows = [
        {
            "competition": competition,
            "registrations": by_competition.get(competition.pk, []),
        }
        for competition in competitions
    ]
    logger.info(
        "competition.list.view count=%s username=%s",
        len(competition_rows),
        request.user.get_username(),
        extra={"request_id": getattr(request, "request_id", "-")},
    )
    return render(
        request,
        "competitions/list.html",
        {
            "competition_rows": competition_rows,
            "manageable_group_ids": manageable_group_ids(request.user),
            "viewable_group_ids": viewable_group_ids,
        },
    )


def _frozen_group_in(request, form):
    """POST 里点名的那个项目组若已冻结就返回它，否则 ``None``。

    冻结的组不在表单的组下拉框里，所以按主键直接查——表单校验给不出「冻结」这个原因。
    查不到（没选组、主键不合法、组不存在）一律返回 ``None``，交回表单按它自己的口径报错。
    """
    if request.method != "POST":
        return None
    raw = (request.POST.get("group") or "").strip()
    if not raw.isdigit():
        return None
    group = ProjectGroup.objects.filter(pk=int(raw)).first()
    return group if group is not None and group.is_frozen else None


@login_required
def competition_register(request, pk):
    _require_competition_manager(request)
    competition = get_object_or_404(
        Competition.objects.select_related("published_by"),
        pk=pk,
    )

    if not competition.is_registration_open:
        logger.warning(
            "competition.registration.rejected competition_id=%s username=%s reason=closed_or_expired",
            competition.pk,
            request.user.get_username(),
            extra={"request_id": getattr(request, "request_id", "-")},
        )
        messages.error(request, _("该竞赛已关闭报名或已超过报名截止时间。"))
        return redirect("competitions:list")

    form = CompetitionRegistrationForm(
        user=request.user,
        competition=competition,
        data=request.POST or None,
    )
    # 冻结的组已被排除出表单的组下拉框，所以表单校验只会报「不是一个有效的选项」并把
    # 页面重渲染成 200——而真正的原因是「这个组已经结束」。另两个入口（修改／放弃）给的
    # 都是一句话 + 302，这一入口要同形，否则同一件事有三种说法。
    frozen_group = _frozen_group_in(request, form)
    if frozen_group is not None:
        messages.error(
            request,
            _("该项目组状态为「%(status)s」，不能再报名或修改报名。")
            % {"status": frozen_group.get_status_display()},
        )
        return redirect("competitions:list")

    context = {
        "competition": competition,
        "form": form,
        "member_group_map": _member_group_map(form),
        "is_edit": False,
    }

    if request.method == "POST":
        if form.is_valid():
            try:
                registration = save_registration(
                    competition=competition,
                    group=form.cleaned_data["group"],
                    members=form.cleaned_data["members"],
                    team_leader=form.cleaned_data["team_leader"],
                    advisor=form.cleaned_data.get("advisor", ""),
                    remark=form.cleaned_data.get("remark", ""),
                    actor=request.user,
                    request=request,
                )
            except DuplicateRegistration:
                form.add_error("group", _("该项目组已经登记过这场竞赛，不能重复报名。"))
                logger.warning(
                    "competition.registration.failure competition_id=%s username=%s reason=duplicate",
                    competition.pk,
                    request.user.get_username(),
                    extra={"request_id": getattr(request, "request_id", "-")},
                )
            else:
                logger.info(
                    "competition.registration.success registration_id=%s competition_id=%s group_id=%s username=%s",
                    registration.pk,
                    competition.pk,
                    registration.group_id,
                    request.user.get_username(),
                    extra={"request_id": getattr(request, "request_id", "-")},
                )
                messages.success(request, _("竞赛报名登记成功。"))
                return redirect("competitions:list")
        else:
            logger.warning(
                "competition.registration.failure competition_id=%s username=%s errors=%s",
                competition.pk,
                request.user.get_username(),
                form.errors.as_json(),
                extra={"request_id": getattr(request, "request_id", "-")},
            )

    return render(request, "competitions/register.html", context)


@login_required
def competition_registration_edit(request, pk):
    registration = get_object_or_404(
        CompetitionRegistration.objects.select_related("competition", "group"),
        pk=pk,
    )
    if not can_manage_group(request.user, registration.group):
        logger.warning(
            "competition.registration.edit.denied username=%s registration_id=%s",
            request.user.get_username(),
            registration.pk,
            extra={"request_id": getattr(request, "request_id", "-")},
        )
        raise PermissionDenied

    competition = registration.competition
    if not competition.is_registration_open:
        messages.error(request, _("该竞赛已关闭报名或已超过报名截止时间，无法修改。"))
        return redirect("competitions:list")
    # 冻结是业务拒绝而不是越权：与截止时间同一种形态——一句话 + 302，不是 403。
    if registration.group.is_frozen:
        messages.error(
            request,
            _("该项目组状态为「%(status)s」，不能再报名或修改报名。")
            % {"status": registration.group.get_status_display()},
        )
        return redirect("competitions:list")

    form = CompetitionRegistrationForm(
        user=request.user,
        competition=competition,
        instance=registration,
        data=request.POST or None,
    )
    context = {
        "competition": competition,
        "registration": registration,
        "form": form,
        "member_group_map": _member_group_map(form),
        "is_edit": True,
    }

    if request.method == "POST":
        if form.is_valid():
            try:
                save_registration(
                    competition=competition,
                    group=form.cleaned_data["group"],
                    members=form.cleaned_data["members"],
                    team_leader=form.cleaned_data["team_leader"],
                    advisor=form.cleaned_data.get("advisor", ""),
                    remark=form.cleaned_data.get("remark", ""),
                    actor=request.user,
                    instance=registration,
                    request=request,
                )
            except DuplicateRegistration:
                form.add_error("group", _("该项目组已经登记过这场竞赛，不能重复报名。"))
            else:
                messages.success(request, _("报名信息已更新。"))
                return redirect("competitions:list")

    return render(request, "competitions/register.html", context)


@login_required
@require_POST
def competition_registration_withdraw(request, pk):
    registration = get_object_or_404(
        CompetitionRegistration.objects.select_related("competition", "group"),
        pk=pk,
    )
    if not can_manage_group(request.user, registration.group):
        logger.warning(
            "competition.registration.withdraw.denied username=%s registration_id=%s",
            request.user.get_username(),
            registration.pk,
            extra={"request_id": getattr(request, "request_id", "-")},
        )
        raise PermissionDenied

    # 放弃也是「改这条登记」，所以冻结与截止时间一样拦在前面（见 competitions/permissions）。
    if registration.group.is_frozen:
        messages.error(
            request,
            _("该项目组状态为「%(status)s」，不能再报名或修改报名。")
            % {"status": registration.group.get_status_display()},
        )
        return redirect("competitions:list")

    try:
        withdraw_registration(
            registration=registration,
            actor=request.user,
            request=request,
        )
    except RegistrationClosed as exc:
        # 与报名、修改用同一句话：三件事都受截止时间约束。
        messages.error(request, str(exc))
        logger.warning(
            "competition.registration.withdraw.rejected registration_id=%s username=%s reason=closed_or_expired",
            registration.pk,
            request.user.get_username(),
            extra={"request_id": getattr(request, "request_id", "-")},
        )
    else:
        messages.success(request, _("已放弃该竞赛报名。"))
    return redirect("competitions:list")
