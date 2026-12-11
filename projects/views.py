"""Member-facing project group views: browse, detail, apply, and manage."""

import logging
import os

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _, ngettext
from django.views.decorators.http import require_POST

from core.audit import record_audit
from core.downloads import serve_file
from core.permissions import is_admin, require

from .forms import (
    ContactTransferForm,
    GroupCreateRequestForm,
    GroupDescriptionForm,
    GroupInfoForm,
    GroupJoinRequestForm,
    GroupMaterialsForm,
    ManualMemberForm,
)
from .models import (
    GroupCreateRequest,
    GroupJoinRequest,
    ProjectGroup,
    ProjectGroupManualMember,
)
from .permissions import (
    can_decide_group_create_requests,
    can_manage_group,
    can_view_group,
    groups_visible_to,
    manageable_group_ids,
    member_group_ids,
)
from .selectors import annotate_member_count, search_groups
from .services import (
    GroupCreateRequestError,
    GroupManagementError,
    JoinRequestError,
    add_manual_member,
    apply_to_create_group,
    apply_to_group,
    approve_create_request,
    approve_join_request,
    reject_create_request,
    reject_join_request,
    remove_group_member,
    remove_manual_member,
    require_unfrozen,
    transfer_contact,
    update_group_description,
    update_group_info,
)


logger = logging.getLogger(__name__)
User = get_user_model()


def _require_group_manager(request, group):
    require(
        request,
        can_manage_group(request.user, group),
        "project_group.permission.denied",
        group_id=group.pk,
    )


def _submit_message(submission):
    """送审成功的回执。名额可能只有 1 名（大创立项），所以按单复数取句子。"""
    required = submission.required_reviewers
    return ngettext(
        "已提交第 %(round)s 轮评审（%(type)s），"
        "等待初审人初审；初审通过后将由初审人指定 1 名评审人。",
        "已提交第 %(round)s 轮评审（%(type)s），"
        "等待初审人初审；初审通过后将由初审人指定 %(count)s 名评审人。",
        required,
    ) % {
        "round": submission.round,
        "type": submission.get_review_type_display(),
        "count": required,
    }


@login_required
def group_list(request):
    keyword = request.GET.get("q", "").strip()
    mine_only = request.GET.get("mine") == "1"
    manageable_ids = set(manageable_group_ids(request.user))
    member_ids = set(member_group_ids(request.user))

    # 搜索跨 members/advisors 过滤会 JOIN 出重复行，所以卡片上的人数不能直接
    # Count("members")——那会数到过滤后剩下的那几个人。用子查询数真实人数，
    # 数字与同屏的名单一致（见 selectors.annotate_member_count）。
    groups = search_groups(groups_visible_to(request.user), query=keyword)
    if mine_only:
        # 「我的项目组」= 自己作为联系人/组员的组。联系人一定在成员名单里
        # （ProjectGroup.save 保证），所以成员那一侧就是并集，口径与
        # permissions.member_group_ids 一致。
        groups = groups.filter(pk__in=member_ids)
    groups = (
        annotate_member_count(groups)
        .select_related("leader__profile")
        .prefetch_related("members__profile", "manual_members")
        .prefetch_related("advisors")
        .order_by("name", "id")
    )
    pending_ids = set(
        GroupJoinRequest.objects.filter(
            applicant=request.user,
            status=GroupJoinRequest.PENDING,
        ).values_list("group_id", flat=True)
    )
    group_rows = []
    for group in groups:
        group_rows.append(
            {
                "group": group,
                "can_manage": group.pk in manageable_ids,
                "is_member": group.pk in member_ids,
                "has_pending": group.pk in pending_ids,
                "can_view": is_admin(request.user) or group.pk in member_ids,
            }
        )
    # 申请人自己看得到那条待审申请的状态；审核入口在管理员的「评审」页，
    # 不在这一页（见 reviews.panels.pending_create_requests）。
    my_create_request = GroupCreateRequest.objects.filter(
        applicant=request.user,
        status=GroupCreateRequest.PENDING,
    ).first()
    logger.info(
        "project_group.list.view count=%s query=%s mine=%s user=%s",
        len(group_rows),
        keyword,
        mine_only,
        request.user.get_username(),
        extra={"request_id": getattr(request, "request_id", "-")},
    )
    return render(
        request,
        "projects/group_list.html",
        {
            "group_rows": group_rows,
            "keyword": keyword,
            "mine_only": mine_only,
            "my_create_request": my_create_request,
        },
    )


@login_required
def group_detail(request, pk):
    # 局部导入：让 projects 不在模块加载期就依赖 reviews、competitions 与 defenses
    # （三处都是「对方的页面区块」由对方自己装配）。
    from competitions.panels import group_detail_context as competition_panel
    from defenses.selectors import requests_for_group
    from notices.panels import direct_compose_context
    from reviews.panels import group_detail_context

    group = get_object_or_404(
        ProjectGroup.objects.select_related("leader__profile").prefetch_related(
            "members__profile", "manual_members", "advisors"
        ),
        pk=pk,
    )
    if not can_view_group(request.user, group):
        logger.warning(
            "project_group.detail.denied username=%s group_id=%s",
            request.user.get_username(),
            group.pk,
            extra={"request_id": getattr(request, "request_id", "-")},
        )
        raise PermissionDenied

    submissions = list(
        group.submissions.select_related("submitted_by__profile")
        .prefetch_related("tasks__reviewer__profile")
        .order_by("-round", "-id")
    )
    manual_members = list(group.manual_members.all())
    context = {
        "group": group,
        "manual_members": manual_members,
        "member_total": len(group.members.all()) + len(manual_members),
        "submissions": submissions,
        "latest_submission": submissions[0] if submissions else None,
        "archived_replies": group.archived_replies.select_related("submission"),
        "can_manage": can_manage_group(request.user, group),
        "defense_requests": requests_for_group(group),
    }
    # 评审那一半（我的任务、可行使的超级评审、三个表单）由评审应用自己装配；
    # 竞赛报名那块（本组报了哪些竞赛）由竞赛应用自己装配。
    context.update(
        group_detail_context(submissions=submissions, user=request.user)
    )
    context.update(competition_panel(group=group))
    # 申请人在评审记录里能看到初审人姓名，并可直接发私信——浮动窗需要这只空表单。
    context.update(direct_compose_context())
    return render(request, "projects/group_detail.html", context)


@login_required
@require_POST
def group_materials_update(request, pk):
    group = get_object_or_404(ProjectGroup, pk=pk)
    _require_group_manager(request, group)
    try:
        require_unfrozen(group, GroupManagementError)
    except GroupManagementError as exc:
        messages.error(request, str(exc))
        return redirect("projects:group_manage", pk=group.pk)

    form = GroupMaterialsForm(request.POST, request.FILES, instance=group)
    if form.is_valid():
        form.save()
        record_audit(
            # 字段早就改叫 materials 了，这个 action 字符串**故意**还写着 proposal：
            # 审计 action 一旦发布就不再改（见 docs/更新维护/模块与关系.md §3），
            # 改掉会把同一件事在后台的 action 过滤里劈成两半，也让按老字符串翻日志
            # 的人再也搜不到新行。projects/tests/test_group_management.py 钉着它。
            action="projects.group.proposal.update",
            user=request.user,
            target=group,
            detail={},
            request=request,
        )
        messages.success(request, _("项目资料已上传/更新。"))
    else:
        for error in form.errors.get("materials", []):
            messages.error(request, error)
    return redirect("projects:group_manage", pk=group.pk)


@login_required
@require_POST
def group_submit_review(request, pk):
    from reviews.forms import SubmissionForm
    from reviews.services import ReviewError, submit_for_review
    from reviews.types import review_type_refusal

    group = get_object_or_404(ProjectGroup, pk=pk)
    _require_group_manager(request, group)

    # 冻结先于表单校验：冻结的组下拉框是空的，手工 POST（或浏览器里留着冻结前的页面）
    # 会让 ChoiceField 报「不是一个有效的选项」并把内部取值 innovation_start 露给用户，
    # 而真正的原因是「这个组已经结束」。先说清楚那一句。
    if group.is_frozen:
        messages.error(
            request,
            _("该项目组状态为「%(status)s」，不能再申请任何评审。")
            % {"status": group.get_status_display()},
        )
        return redirect("projects:group_detail", pk=group.pk)

    form = SubmissionForm(request.POST, group=group)
    if not form.is_valid():
        # 收窄后的下拉框拒绝了此刻不能申请的类型：那句「不是一个有效的选项」同样露内部
        # 取值、也没说清原因，所以换成 reviews.types 的那句业务话（与送审服务同一个判定）。
        reason = review_type_refusal(group, request.POST.get("review_type", ""))
        if reason:
            messages.error(request, str(reason))
        else:
            for field_errors in form.errors.values():
                for error in field_errors:
                    messages.error(request, error)
        return redirect("projects:group_detail", pk=group.pk)

    try:
        submission = submit_for_review(
            group=group,
            submitter=request.user,
            review_type=form.cleaned_data["review_type"],
            message=form.cleaned_data["message"],
            request=request,
        )
    except ReviewError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            _submit_message(submission),
        )
    return redirect("projects:group_detail", pk=group.pk)


@login_required
def group_materials_download(request, pk):
    group = get_object_or_404(ProjectGroup, pk=pk)
    if not can_view_group(request.user, group):
        raise PermissionDenied
    if not group.materials:
        raise Http404(_("该项目组尚未上传项目资料。"))
    return serve_file(
        group.materials,
        # 落盘名已被换成 uuid（见 core/storage.py），下到的就是这个中性名字。
        download_name=os.path.basename(group.materials.name),
        as_attachment=True,
        sha256=group.sha256,
    )


@login_required
def group_apply(request, pk):
    """申请加入任意项目组：**唯一门槛是「还不是它的成员」**。

    不按身份设限——普通成员、联系人、评审人、管理员都走这一条（管理员也常以
    个人身份入组）。所以这里**不判可见范围**：列表已经列全部组，直接访问这个
    地址与从列表点进来是同一件事。联系人恒在成员名单里（``ProjectGroup.save``
    保证），「已是成员（含联系人）」因此由下面这一个判断兜住。
    """
    group = get_object_or_404(
        ProjectGroup.objects.select_related("leader__profile"),
        pk=pk,
    )
    if group.members.filter(pk=request.user.pk).exists():
        messages.info(request, _("你已经是该项目组成员。"))
        return redirect("projects:group_list")
    # 冻结的组不发申请表：服务层只在 POST 时拒，GET 给一张注定被拒的表单就是让人白填。
    # 与列表卡片上的「不再接受新成员」同一句话，两处口径一致。
    if group.is_frozen:
        messages.error(
            request,
            _("该项目组状态为「%(status)s」，不再接受新成员。")
            % {"status": group.get_status_display()},
        )
        return redirect("projects:group_list")

    form = GroupJoinRequestForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            apply_to_group(
                group=group,
                applicant=request.user,
                message=form.cleaned_data.get("message", ""),
                request=request,
            )
        except JoinRequestError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(
                request,
                _("已提交加入「%(name)s」的申请，请等待联系人审核。") % {"name": group.name},
            )
        return redirect("projects:group_list")

    return render(
        request,
        "projects/group_apply.html",
        {"group": group, "form": form},
    )


@login_required
def group_create_request(request):
    """Any logged-in member — whatever their role — may apply to found a group."""
    pending_request = GroupCreateRequest.objects.filter(
        applicant=request.user,
        status=GroupCreateRequest.PENDING,
    ).first()
    # 已有一条待审申请时用它的内容作初值：再进来是改，不是从头再填一遍。
    form = GroupCreateRequestForm(request.POST or None, instance=pending_request)
    if request.method == "POST" and form.is_valid():
        try:
            apply_to_create_group(
                applicant=request.user,
                name=form.cleaned_data["name"],
                description=form.cleaned_data["description"],
                college=form.cleaned_data["college"],
                advisor_names=form.advisor_names(),
                request=request,
            )
        except GroupCreateRequestError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(
                request,
                _("已提交创建项目组的申请，等待管理员审核；任一管理员同意后项目组即刻建立，你成为项目组联系人。"),
            )
        return redirect("projects:group_list")
    return render(
        request,
        "projects/group_create_request.html",
        {"form": form, "pending_request": pending_request},
    )


@login_required
@require_POST
def group_create_decide(request, req_pk, action):
    """Settle a creation request; the first administrator to act decides it."""
    if not can_decide_group_create_requests(request.user):
        logger.warning(
            "project_group.create.decide.denied username=%s create_request_id=%s",
            request.user.get_username(),
            req_pk,
            extra={"request_id": getattr(request, "request_id", "-")},
        )
        raise PermissionDenied
    create_request = get_object_or_404(GroupCreateRequest, pk=req_pk)
    try:
        if action == "approve":
            approved = approve_create_request(
                create_request=create_request,
                actor=request.user,
                request=request,
            )
            messages.success(
                request,
                _("已通过创建申请，项目组「%(name)s」已建立并出现在项目组列表中。")
                % {"name": approved.name},
            )
        elif action == "reject":
            rejected = reject_create_request(
                create_request=create_request,
                actor=request.user,
                request=request,
            )
            messages.success(request, _("已拒绝创建「%(name)s」的申请。") % {"name": rejected.name})
        else:
            raise Http404(_("未知操作"))
    except GroupCreateRequestError as exc:
        messages.error(request, str(exc))
    # 处理入口在「评审」页，处理完回到那里继续看待办。
    return redirect("reviews:queue")


@login_required
def group_manage(request, pk):
    from reviews.forms import SubmissionForm

    group = get_object_or_404(
        ProjectGroup.objects.select_related("leader__profile"),
        pk=pk,
    )
    _require_group_manager(request, group)

    description_form = GroupDescriptionForm(instance=group)
    transfer_form = ContactTransferForm(group)
    info_form = GroupInfoForm(instance=group)
    manual_member_form = ManualMemberForm()

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "manual_member_add":
            manual_member_form = ManualMemberForm(request.POST)
            if manual_member_form.is_valid():
                name = manual_member_form.cleaned_data["name"]
                try:
                    add_manual_member(
                        group=group,
                        name=name,
                        actor=request.user,
                        request=request,
                    )
                except GroupManagementError as exc:
                    messages.error(request, str(exc))
                else:
                    messages.success(
                        request, _("已添加成员「%(name)s」。") % {"name": name}
                    )
                    return redirect("projects:group_manage", pk=group.pk)
        elif action == "info":
            info_form = GroupInfoForm(request.POST, instance=group)
            if info_form.is_valid():
                try:
                    update_group_info(
                        group=group,
                        college=info_form.cleaned_data["college"],
                        advisor_names=info_form.advisor_names(),
                        actor=request.user,
                        request=request,
                    )
                except GroupManagementError as exc:
                    messages.error(request, str(exc))
                else:
                    messages.success(request, _("学院与指导老师已更新。"))
                    return redirect("projects:group_manage", pk=group.pk)
        elif action == "description":
            description_form = GroupDescriptionForm(request.POST, instance=group)
            if description_form.is_valid():
                try:
                    update_group_description(
                        group=group,
                        description=description_form.cleaned_data["description"],
                        actor=request.user,
                        request=request,
                    )
                except GroupManagementError as exc:
                    messages.error(request, str(exc))
                else:
                    messages.success(request, _("项目组介绍已更新。"))
                    return redirect("projects:group_manage", pk=group.pk)
        elif action == "transfer":
            transfer_form = ContactTransferForm(group, request.POST)
            if transfer_form.is_valid():
                try:
                    transfer_contact(
                        group=group,
                        new_contact=transfer_form.cleaned_data["new_contact"],
                        actor=request.user,
                        request=request,
                    )
                except GroupManagementError as exc:
                    messages.error(request, str(exc))
                else:
                    messages.success(request, _("已转让项目组联系人。"))
                    return redirect("projects:group_manage", pk=group.pk)

    join_requests = (
        group.join_requests.filter(status=GroupJoinRequest.PENDING)
        .select_related("applicant__profile")
        .order_by("created_at", "id")
    )
    members = list(group.members.select_related("profile").order_by("username"))
    manual_members = list(group.manual_members.all())
    latest_submission = (
        group.submissions.select_related("submitted_by").order_by("-round", "-id").first()
    )

    return render(
        request,
        "projects/group_manage.html",
        {
            "group": group,
            "members": members,
            "manual_members": manual_members,
            "member_total": len(members) + len(manual_members),
            "manual_member_form": manual_member_form,
            "join_requests": join_requests,
            "description_form": description_form,
            "transfer_form": transfer_form,
            "info_form": info_form,
            "materials_form": GroupMaterialsForm(instance=group),
            "submit_form": SubmissionForm(group=group),
            "latest_submission": latest_submission,
        },
    )


@login_required
@require_POST
def group_request_decide(request, pk, req_pk, action):
    group = get_object_or_404(ProjectGroup, pk=pk)
    _require_group_manager(request, group)
    join_request = get_object_or_404(GroupJoinRequest, pk=req_pk, group=group)

    try:
        if action == "approve":
            approve_join_request(
                join_request=join_request,
                actor=request.user,
                request=request,
            )
            messages.success(request, _("已通过该入组申请。"))
        elif action == "reject":
            reject_join_request(
                join_request=join_request,
                actor=request.user,
                request=request,
            )
            messages.success(request, _("已拒绝该入组申请。"))
        else:
            raise Http404(_("未知操作"))
    except JoinRequestError as exc:
        messages.error(request, str(exc))
    return redirect("projects:group_manage", pk=group.pk)


@login_required
@require_POST
def group_member_remove(request, pk, user_pk):
    group = get_object_or_404(ProjectGroup, pk=pk)
    _require_group_manager(request, group)
    member = get_object_or_404(User, pk=user_pk)

    try:
        remove_group_member(
            group=group,
            member=member,
            actor=request.user,
            request=request,
        )
        messages.success(request, _("已将 %(name)s 移出项目组。") % {"name": member.get_username()})
    except GroupManagementError as exc:
        messages.error(request, str(exc))
    return redirect("projects:group_manage", pk=group.pk)


@login_required
@require_POST
def group_manual_member_remove(request, pk, member_pk):
    group = get_object_or_404(ProjectGroup, pk=pk)
    _require_group_manager(request, group)
    member = ProjectGroupManualMember.objects.filter(
        pk=member_pk, group=group
    ).first()
    if member is None:
        # 双击或另一位管理员已删掉同一行：回到名单，不送 404 页。
        messages.info(request, _("该成员已不在名单中。"))
        return redirect("projects:group_manage", pk=group.pk)
    name = member.name

    try:
        remove_manual_member(
            group=group,
            member=member,
            actor=request.user,
            request=request,
        )
        messages.success(request, _("已将「%(name)s」移出项目组。") % {"name": name})
    except GroupManagementError as exc:
        messages.error(request, str(exc))
    return redirect("projects:group_manage", pk=group.pk)
