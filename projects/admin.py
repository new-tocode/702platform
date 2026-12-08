"""Admin management for project groups."""

import logging

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse

from core.admin import ProfileNameMixin, ReadOnlyAdminMixin, RoleRosterAdmin
from core.audit import record_audit

from . import lifecycle
from .models import (
    MAX_ADVISORS_PER_GROUP,
    GroupCreateRequest,
    GroupJoinRequest,
    ProjectAdvisor,
    ProjectContact,
    ProjectGroup,
    ProjectMember,
)
from .services import (
    GroupManagementError,
    resume_group,
    sync_group_membership,
    terminate_group,
)


logger = logging.getLogger(__name__)


class ProjectAdvisorInline(admin.TabularInline):
    """指导老师随项目组一起编辑。

    槽位选单里只有「第 1/2 位」「第 3 位」，加上 ``max_num`` 的封顶，
    后台无法为同一项目组排出第 4 位；重复选同一槽位会撞上模型的唯一约束。
    """

    model = ProjectAdvisor
    extra = 0
    max_num = MAX_ADVISORS_PER_GROUP
    fields = ("sort_order", "name")
    ordering = ("sort_order",)


@admin.register(ProjectGroup)
class ProjectGroupAdmin(admin.ModelAdmin):
    """项目组后台：生命周期两格只读，中止与解除中止走各自的地址。

    「项目状态」与「中止前的状态」**不在表单里**：这两格只能由
    ``projects.lifecycle.transition`` 写，后台直接改字段会绕开迁移表（把「已中止」
    改成「进行中」而没清掉记下的原状态，就撞上数据库那条 CHECK）。
    所以后台给的是两个动作按钮，而不是两个下拉框。
    """

    inlines = (ProjectAdvisorInline,)
    change_form_template = "admin/projects/projectgroup/change_form.html"
    list_display = (
        "name",
        "leader",
        "college",
        "lifecycle",
        "member_count",
        "created_at",
        "updated_at",
    )
    search_fields = (
        "name",
        "description",
        "college",
        "leader__username",
        "leader__profile__full_name",
        "members__username",
        "members__profile__full_name",
        "advisors__name",
    )
    list_filter = ("status", "created_at", "updated_at")
    filter_horizontal = ("members",)
    list_select_related = ("leader",)
    # 生命周期两格不进表单（见类 docstring），只以只读方式显示在下面。
    exclude = ("status", "status_before_termination")
    # sha256 是 editable=False 的自动字段，不进表单——要在这里列出来才看得到。
    readonly_fields = (
        "lifecycle",
        "created_at",
        "updated_at",
        "sha256",
    )
    ordering = ("name", "id")

    @admin.display(description="成员数")
    def member_count(self, obj):
        return obj.members.count()

    @admin.display(description="项目状态", ordering="status")
    def lifecycle(self, obj):
        if obj.status == lifecycle.TERMINATED:
            return f"{obj.get_status_display()}（中止前：{obj.get_status_before_termination_display()}）"
        return obj.get_status_display()

    def get_urls(self):
        from django.urls import path

        return [
            path(
                "<int:object_id>/terminate/",
                self.admin_site.admin_view(self.terminate_view),
                name="projects_projectgroup_terminate",
            ),
            path(
                "<int:object_id>/resume/",
                self.admin_site.admin_view(self.resume_view),
                name="projects_projectgroup_resume",
            ),
        ] + super().get_urls()

    def _lifecycle_view(self, request, object_id, *, service, done):
        """中止／解除中止的共同形状：按变更权限设防，调服务，再回到变更页。

        提示文案用**服务返回的那一行**，不是这里取的那份：服务在组行锁内重新取组并改状态，
        调用方手里的对象仍停在旧状态——解除中止时照着它写提示，会说成「恢复为已中止」。
        """
        if not self.has_change_permission(request):
            raise PermissionDenied
        group = get_object_or_404(ProjectGroup, pk=object_id)
        if request.method != "POST":
            return redirect(
                reverse("admin:projects_projectgroup_change", args=(group.pk,))
            )
        try:
            updated = service(group=group, actor=request.user, request=request)
        except GroupManagementError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.message_user(request, done(updated), messages.SUCCESS)
        return redirect(
            reverse("admin:projects_projectgroup_change", args=(group.pk,))
        )

    def terminate_view(self, request, object_id):
        return self._lifecycle_view(
            request,
            object_id,
            service=terminate_group,
            done=lambda group: f"已中止「{group.name}」，业务功能随之冻结。",
        )

    def resume_view(self, request, object_id):
        return self._lifecycle_view(
            request,
            object_id,
            service=resume_group,
            done=lambda group: (
                f"已解除中止，「{group.name}」恢复为「{group.get_status_display()}」。"
            ),
        )

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        sync_group_membership(
            group=form.instance,
            created=not change,
            actor=request.user,
            request=request,
        )

    def save_model(self, request, obj, form, change):
        # 生命周期两格不在表单里（见类 docstring），所以后台保存**不该**把它们写回去：
        # 整行 save 会带上请求开始那一刻读到的旧值，把并发的中止／解除中止／评审推进
        # 静默覆盖掉。保存前从库里取回当前值，等于让这两格只由 lifecycle.transition 写。
        if change:
            current = (
                ProjectGroup.objects.filter(pk=obj.pk)
                .values("status", "status_before_termination")
                .first()
            )
            if current is not None:
                obj.status = current["status"]
                obj.status_before_termination = current["status_before_termination"]
        super().save_model(request, obj, form, change)
        record_audit(
            action="projects.group.create" if not change else "projects.group.update",
            user=request.user,
            target=obj,
            detail={"leader_id": obj.leader_id},
            request=request,
        )
        logger.info(
            "admin.project_group.save operator=%s group_id=%s name=%s leader_id=%s created=%s",
            request.user.get_username(),
            obj.pk,
            obj.name,
            obj.leader_id,
            not change,
            extra={"request_id": getattr(request, "request_id", "-")},
        )


@admin.register(ProjectContact)
class ProjectContactAdmin(ProfileNameMixin, RoleRosterAdmin):
    """身份名册：项目组联系人，行里列出他负责的组。

    身份来自 ``ProjectGroup.leader``，所以名册只读——想换人，去那个组的页面
    走转让（前台管理页）或直接改组的联系人字段。
    """

    role_key = "project_contact"
    list_display = ("username", "profile_name", "contact_groups", "is_active")
    search_fields = ("username", "profile__full_name", "led_project_groups__name")
    ordering = ("username",)
    list_select_related = ("profile",)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .filter(led_project_groups__isnull=False)
            .distinct()
            .select_related("profile")
            .prefetch_related("led_project_groups")
        )

    @admin.display(description="负责的项目组")
    def contact_groups(self, obj):
        names = [group.name for group in obj.led_project_groups.all()]
        return "、".join(names) or "—"


@admin.register(ProjectMember)
class ProjectMemberAdmin(ProfileNameMixin, RoleRosterAdmin):
    """身份名册：项目组成员，行里标出在各组中的身份。

    成员身份来自 ``ProjectGroup.members``，同样只读——变更走入组审批或
    项目组页面的成员字段。
    """

    role_key = "project_member"
    list_display = ("username", "profile_name", "memberships", "is_active")
    search_fields = ("username", "profile__full_name", "project_groups__name")
    ordering = ("username",)
    list_select_related = ("profile",)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .filter(project_groups__isnull=False)
            .distinct()
            .select_related("profile")
            .prefetch_related("project_groups")
        )

    @admin.display(description="所在项目组（组内身份）")
    def memberships(self, obj):
        rows = [
            f"{group.name}（{'联系人' if group.leader_id == obj.pk else '成员'}）"
            for group in obj.project_groups.all()
        ]
        return "、".join(rows) or "—"


@admin.register(GroupCreateRequest)
class GroupCreateRequestAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    """Oversight list for project-group creation applications.

    Requests are decided from the **review queue** (``reviews:queue``, where any
    one administrator settles it — the view redirects back there), so the
    backend keeps this list read-only and offers no decision buttons.
    """

    list_display = (
        "name",
        "applicant",
        "college",
        "status",
        "created_at",
        "decided_by",
        "decided_at",
    )
    list_filter = ("status", "created_at")
    search_fields = (
        "name",
        "description",
        "college",
        "applicant__username",
        "applicant__profile__full_name",
    )
    list_select_related = ("applicant", "decided_by")
    readonly_fields = (
        "name",
        "description",
        "college",
        "advisor_1",
        "advisor_2",
        "advisor_3",
        "applicant",
        "status",
        "decided_by",
        "decided_at",
        "created_group",
        "created_at",
        "updated_at",
    )
    date_hierarchy = "created_at"


@admin.register(GroupJoinRequest)
class GroupJoinRequestAdmin(ReadOnlyAdminMixin, admin.ModelAdmin):
    """Oversight list for membership applications reviewed by contacts."""

    list_display = ("group", "applicant", "status", "created_at", "decided_by", "decided_at")
    list_filter = ("status", "created_at")
    search_fields = ("group__name", "applicant__username", "applicant__profile__full_name")
    list_select_related = ("group", "applicant", "decided_by")
    readonly_fields = (
        "group",
        "applicant",
        "message",
        "status",
        "decided_by",
        "decided_at",
        "created_at",
        "updated_at",
    )
    date_hierarchy = "created_at"
