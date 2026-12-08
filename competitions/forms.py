"""Forms for administrator-published competitions and registrations."""

from django import forms
from django.contrib.auth import get_user_model
from django.utils.translation import gettext_lazy as _

from projects import lifecycle as project_lifecycle
from projects.models import ProjectGroup
from projects.permissions import manageable_group_ids

from .models import CompetitionRegistration
from .permissions import can_register_group


User = get_user_model()


def _display_name(user):
    """姓名优先、没填回落账号，与项目组名单的显示口径一致。"""
    profile = getattr(user, "profile", None)
    full_name = profile.full_name.strip() if profile else ""
    return full_name or user.get_username()


class CompetitionRegistrationForm(forms.Form):
    group = forms.ModelChoiceField(label=_("项目组"), queryset=ProjectGroup.objects.none())
    members = forms.ModelMultipleChoiceField(
        label=_("参赛成员"),
        queryset=User.objects.none(),
        widget=forms.CheckboxSelectMultiple(attrs={"class": "checkbox-list"}),
        help_text=_("点击成员即可选中，再点一次取消选择；只能选择所选项目组中的成员。"),
    )
    team_leader = forms.ModelChoiceField(
        label=_("竞赛组长"),
        queryset=User.objects.none(),
        help_text=_("从所选项目组成员中指定，可以是联系人本人。"),
    )
    advisor = forms.CharField(
        max_length=128,
        label=_("指导老师"),
        required=False,
        help_text=_("填写参与本次竞赛的指导老师姓名。"),
    )
    remark = forms.CharField(
        max_length=2000,
        label=_("备注"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 4}),
    )

    def __init__(self, user, competition, instance=None, *args, **kwargs):
        self.user = user
        self.competition = competition
        self.instance = instance
        super().__init__(*args, **kwargs)

        # 冻结的组不出现在下拉框里（也进不了报名记录）；改一条已有的报名时那个组
        # 已经被冻结的情况由 clean 拦下——视图先一步给了同样那句话。
        self.available_groups = (
            ProjectGroup.objects.filter(pk__in=manageable_group_ids(user))
            .exclude(status__in=project_lifecycle.FROZEN_STATUSES)
            .select_related("leader")
            .order_by("name", "id")
        )
        self.fields["group"].queryset = self.available_groups

        member_queryset = (
            User.objects.filter(project_groups__in=self.available_groups)
            .distinct()
            .select_related("profile")
            .order_by("username")
        )
        self.fields["members"].queryset = member_queryset
        self.fields["team_leader"].queryset = member_queryset
        # 多选框与下拉框都按姓名显示，不把账号名暴露给填表的人。
        self.fields["members"].label_from_instance = _display_name
        self.fields["team_leader"].label_from_instance = _display_name

        if instance is not None:
            self.fields["group"].initial = instance.group_id
            self.fields["members"].initial = instance.members.values_list("pk", flat=True)
            self.fields["team_leader"].initial = instance.team_leader_id
            self.fields["advisor"].initial = instance.advisor
            self.fields["remark"].initial = instance.remark
        else:
            # Default the competition team leader to the contact registering it.
            self.fields["team_leader"].initial = user.pk

    def clean(self):
        cleaned_data = super().clean()
        group = cleaned_data.get("group")
        members = cleaned_data.get("members")
        team_leader = cleaned_data.get("team_leader")

        if not self.competition.is_registration_open:
            self.add_error(None, _("该竞赛已关闭报名或已超过报名截止时间。"))
        if group and not can_register_group(self.user, group):
            # 冻结与「无权」是两种拒绝：联系人管得了自己的组，只是这个组已经结题
            # 或中止，句子得说清楚是哪一种。
            if group.is_frozen:
                self.add_error(
                    "group",
                    _("该项目组状态为「%(status)s」，不能再报名或修改报名。")
                    % {"status": group.get_status_display()},
                )
            else:
                self.add_error("group", _("你无权为这个项目组登记报名。"))

        if group:
            duplicate = CompetitionRegistration.objects.filter(
                competition=self.competition,
                group=group,
            )
            if self.instance is not None:
                duplicate = duplicate.exclude(pk=self.instance.pk)
            if duplicate.exists():
                self.add_error("group", _("该项目组已经登记过这场竞赛，不能重复报名。"))

        if group and members:
            allowed_ids = set(group.members.values_list("pk", flat=True))
            if any(member.pk not in allowed_ids for member in members):
                self.add_error("members", _("参赛成员必须属于所选项目组。"))
            if team_leader and team_leader.pk not in allowed_ids:
                self.add_error("team_leader", _("竞赛组长必须属于所选项目组。"))
            elif team_leader and team_leader.pk not in {member.pk for member in members}:
                self.add_error("team_leader", _("竞赛组长必须是参赛成员之一。"))
        return cleaned_data


class CompetitionRegistrationAdminForm(forms.ModelForm):
    """后台登记表单：刻意不校验报名截止时间。

    已截止的竞赛要补录项目组，后台是唯一入口（前台三个入口都受截止时间约束），
    所以这里连 `is_registration_open` 都不看——只有成员必须属于项目组这类与时间
    无关的约束留在这里。
    """

    class Meta:
        model = CompetitionRegistration
        fields = "__all__"

    def clean(self):
        cleaned_data = super().clean()
        group = cleaned_data.get("group")
        members = cleaned_data.get("members")
        team_leader = cleaned_data.get("team_leader")
        if group and members:
            allowed_ids = set(group.members.values_list("pk", flat=True))
            if any(member.pk not in allowed_ids for member in members):
                self.add_error("members", _("参赛成员必须属于所选项目组。"))
            if team_leader and team_leader.pk not in allowed_ids:
                self.add_error("team_leader", _("竞赛组长必须属于所选项目组。"))
        return cleaned_data
