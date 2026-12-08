"""Acceptance tests for competitions and object-level group registration."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from projects.models import ProjectGroup

from .models import Competition, CompetitionRegistration


User = get_user_model()


class CompetitionAcceptanceTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="competition-admin",
            password="Admin-Password-123!",
        )
        self.leader = User.objects.create_user(
            username="competition-leader",
            password="Leader-Password-123!",
        )
        self.leader.must_change_password = False
        self.leader.save(update_fields=["must_change_password"])
        self.member = User.objects.create_user(
            username="competition-member",
            password="Member-Password-123!",
        )
        self.member.must_change_password = False
        self.member.save(update_fields=["must_change_password"])
        self.other_leader = User.objects.create_user(
            username="other-leader",
            password="Other-Leader-123!",
        )
        self.other_leader.must_change_password = False
        self.other_leader.save(update_fields=["must_change_password"])
        self.other_member = User.objects.create_user(
            username="other-member",
            password="Other-Member-123!",
        )
        self.other_member.must_change_password = False
        self.other_member.save(update_fields=["must_change_password"])

        self.group = ProjectGroup.objects.create(
            name="主项目组",
            leader=self.leader,
        )
        self.group.members.add(self.member)
        self.other_group = ProjectGroup.objects.create(
            name="其他项目组",
            leader=self.other_leader,
        )
        self.other_group.members.add(self.other_member)
        self.competition = Competition.objects.create(
            title="全国大学生竞赛",
            description="请项目组按要求准备报名材料。",
            deadline=timezone.now() + timedelta(days=7),
            team_size="2-5 人",
            is_open=True,
            published_by=self.admin,
        )

    def _register(self):
        registration = CompetitionRegistration.objects.create(
            competition=self.competition,
            group=self.group,
            registered_by=self.leader,
            team_leader=self.leader,
        )
        registration.members.set([self.leader, self.member])
        return registration

    def test_contact_can_view_competitions_and_registration_entry(self):
        self.client.force_login(self.leader)

        response = self.client.get(reverse("competitions:list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.competition.title)
        self.assertContains(
            response,
            reverse("competitions:register", args=(self.competition.pk,)),
        )

    def test_registration_form_shows_profile_names_and_checkboxes(self):
        self.leader.profile.full_name = "竞赛组长姓名"
        self.leader.profile.save(update_fields=["full_name"])
        self.member.profile.full_name = "参赛成员姓名"
        self.member.profile.save(update_fields=["full_name"])
        self.client.force_login(self.leader)

        response = self.client.get(
            reverse("competitions:register", args=(self.competition.pk,))
        )

        self.assertEqual(response.status_code, 200)
        members_html = str(response.context["form"]["members"])
        leader_html = str(response.context["form"]["team_leader"])
        self.assertIn("checkbox-list", members_html)
        self.assertIn('type="checkbox"', members_html)
        self.assertIn("参赛成员姓名", members_html)
        self.assertNotIn(self.member.username, members_html)
        self.assertIn("竞赛组长姓名", leader_html)
        self.assertNotIn(self.leader.username, leader_html)

    def test_list_shows_member_advisor_and_group_link(self):
        registration = self._register()
        registration.advisor = "王老师"
        registration.save(update_fields=["advisor"])
        self.leader.profile.full_name = "竞赛组长姓名"
        self.leader.profile.save(update_fields=["full_name"])
        self.member.profile.full_name = "参赛成员姓名"
        self.member.profile.save(update_fields=["full_name"])
        self.client.force_login(self.member)

        response = self.client.get(reverse("competitions:list"))

        self.assertContains(response, "竞赛组长姓名")
        self.assertContains(response, "参赛成员姓名")
        self.assertContains(response, "王老师")
        self.assertContains(
            response,
            reverse("projects:group_detail", args=(self.group.pk,)),
        )

    def test_regular_member_can_view_competitions_without_register_entry(self):
        self.client.force_login(self.member)

        response = self.client.get(reverse("competitions:list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.competition.title)
        self.assertNotContains(
            response,
            reverse("competitions:register", args=(self.competition.pk,)),
        )

    def test_competition_entry_is_visible_in_member_center_for_all_members(self):
        self.client.force_login(self.member)

        response = self.client.get(reverse("accounts:member_home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'href="/member/competitions/"')
        self.assertContains(response, "竞赛信息")

    def test_competition_entry_is_not_shown_in_top_navigation(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse("accounts:home"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'href="/member/competitions/"')
        self.assertNotContains(response, "竞赛信息")

    def test_anonymous_redirected_and_member_may_view_but_not_register(self):
        anonymous_response = self.client.get(reverse("competitions:list"))
        self.assertEqual(anonymous_response.status_code, 302)
        self.assertIn(reverse("accounts:login"), anonymous_response["Location"])

        self.client.force_login(self.member)
        self.assertEqual(
            self.client.get(reverse("competitions:list")).status_code,
            200,
        )
        register_response = self.client.get(
            reverse("competitions:register", args=(self.competition.pk,))
        )
        self.assertEqual(register_response.status_code, 403)

    def test_contact_can_register_own_group_with_group_members(self):
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse("competitions:register", args=(self.competition.pk,)),
            {
                "group": self.group.pk,
                "members": [self.leader.pk, self.member.pk],
                "team_leader": self.leader.pk,
                "advisor": "张老师",
                "remark": "按计划参赛。",
            },
        )

        self.assertEqual(response.status_code, 302)
        registration = CompetitionRegistration.objects.get(
            competition=self.competition,
            group=self.group,
        )
        self.assertEqual(registration.registered_by, self.leader)
        self.assertEqual(registration.team_leader, self.leader)
        self.assertEqual(registration.advisor, "张老师")
        self.assertEqual(
            set(registration.members.values_list("pk", flat=True)),
            {self.leader.pk, self.member.pk},
        )

    def test_contact_cannot_register_another_group(self):
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse("competitions:register", args=(self.competition.pk,)),
            {
                "group": self.other_group.pk,
                "members": [self.other_leader.pk, self.other_member.pk],
                "team_leader": self.other_leader.pk,
                "remark": "越权尝试。",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors["group"])
        self.assertFalse(
            CompetitionRegistration.objects.filter(group=self.other_group).exists()
        )

    def test_non_group_member_cannot_be_selected_for_registration(self):
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse("competitions:register", args=(self.competition.pk,)),
            {
                "group": self.group.pk,
                "members": [self.leader.pk, self.other_member.pk],
                "team_leader": self.leader.pk,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors["members"])
        self.assertFalse(CompetitionRegistration.objects.exists())

    def test_team_leader_must_be_a_group_member(self):
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse("competitions:register", args=(self.competition.pk,)),
            {
                "group": self.group.pk,
                "members": [self.leader.pk],
                "team_leader": self.other_member.pk,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors["team_leader"])
        self.assertFalse(CompetitionRegistration.objects.exists())

    def test_team_leader_must_be_among_selected_members(self):
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse("competitions:register", args=(self.competition.pk,)),
            {
                "group": self.group.pk,
                "members": [self.member.pk],
                "team_leader": self.leader.pk,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors["team_leader"])
        self.assertFalse(CompetitionRegistration.objects.exists())

    def test_same_group_cannot_register_twice(self):
        self.client.force_login(self.leader)
        data = {
            "group": self.group.pk,
            "members": [self.leader.pk, self.member.pk],
            "team_leader": self.leader.pk,
        }

        first_response = self.client.post(
            reverse("competitions:register", args=(self.competition.pk,)),
            data,
        )
        second_response = self.client.post(
            reverse("competitions:register", args=(self.competition.pk,)),
            data,
        )

        self.assertEqual(first_response.status_code, 302)
        self.assertEqual(second_response.status_code, 200)
        self.assertContains(second_response, "已经登记过这场竞赛")
        self.assertEqual(CompetitionRegistration.objects.count(), 1)

    def test_closed_or_expired_competition_cannot_accept_registration(self):
        self.competition.is_open = False
        self.competition.save(update_fields=["is_open"])
        self.client.force_login(self.leader)

        response = self.client.get(
            reverse("competitions:register", args=(self.competition.pk,))
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("competitions:list"))
        self.assertFalse(CompetitionRegistration.objects.exists())

        self.competition.is_open = True
        self.competition.deadline = timezone.now() - timedelta(minutes=1)
        self.competition.save(update_fields=["is_open", "deadline"])
        response = self.client.post(
            reverse("competitions:register", args=(self.competition.pk,)),
            {
                "group": self.group.pk,
                "members": [self.leader.pk],
                "team_leader": self.leader.pk,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(CompetitionRegistration.objects.exists())

    def test_contact_can_edit_registration(self):
        registration = self._register()
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse("competitions:registration_edit", args=(registration.pk,)),
            {
                "group": self.group.pk,
                "members": [self.member.pk],
                "team_leader": self.member.pk,
                "advisor": "李老师",
                "remark": "更换参赛成员。",
            },
        )

        self.assertEqual(response.status_code, 302)
        registration.refresh_from_db()
        self.assertEqual(registration.team_leader, self.member)
        self.assertEqual(registration.advisor, "李老师")
        self.assertEqual(registration.registered_by, self.leader)
        self.assertEqual(
            set(registration.members.values_list("pk", flat=True)),
            {self.member.pk},
        )

    def test_other_contact_cannot_edit_registration(self):
        registration = self._register()
        self.client.force_login(self.other_leader)

        response = self.client.get(
            reverse("competitions:registration_edit", args=(registration.pk,))
        )

        self.assertEqual(response.status_code, 403)

    def test_contact_can_withdraw_registration(self):
        registration = self._register()
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse("competitions:registration_withdraw", args=(registration.pk,))
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            CompetitionRegistration.objects.filter(pk=registration.pk).exists()
        )

    def test_contact_sees_registration_actions_in_list(self):
        registration = self._register()
        self.client.force_login(self.leader)

        response = self.client.get(reverse("competitions:list"))

        self.assertContains(
            response,
            reverse("competitions:registration_edit", args=(registration.pk,)),
        )
        self.assertContains(
            response,
            reverse("competitions:registration_withdraw", args=(registration.pk,)),
        )

    def _register_other_group(self):
        registration = CompetitionRegistration.objects.create(
            competition=self.competition,
            group=self.other_group,
            registered_by=self.other_leader,
            team_leader=self.other_leader,
        )
        registration.members.set([self.other_leader, self.other_member])
        return registration

    def test_member_without_any_group_sees_the_whole_roster(self):
        """报名名单对全体登录成员可见，即使这个人不管理任何项目组。

        这是有意的：项目组列表本来就列着全部组、成员与指导老师，谁报了哪场
        竞赛不再算额外暴露（与 projects 列表上的评审状态同一口径）。可见与可改
        是两件事——**一个操作入口都不该漏出去**。
        """
        own = self._register()
        other = self._register_other_group()
        outsider = User.objects.create_user(
            username="competition-outsider",
            password="Outsider-Password-123!",
        )
        outsider.must_change_password = False
        outsider.save(update_fields=["must_change_password"])
        self.client.force_login(outsider)

        response = self.client.get(reverse("competitions:list"))

        self.assertContains(response, self.group.name)
        self.assertContains(response, self.other_group.name)
        # 名单公开不等于详情页公开：看不了详情的人只看到组名，不该点到 403。
        self.assertNotContains(
            response,
            reverse("projects:group_detail", args=(self.group.pk,)),
        )
        self.assertNotContains(
            response,
            reverse("projects:group_detail", args=(self.other_group.pk,)),
        )
        for registration in (own, other):
            self.assertNotContains(
                response,
                reverse("competitions:registration_edit", args=(registration.pk,)),
            )
            self.assertNotContains(
                response,
                reverse("competitions:registration_withdraw", args=(registration.pk,)),
            )

    def test_contact_sees_other_groups_row_but_no_actions_on_it(self):
        own = self._register()
        other = self._register_other_group()
        self.client.force_login(self.leader)

        response = self.client.get(reverse("competitions:list"))

        self.assertContains(response, self.other_group.name)
        self.assertContains(
            response,
            reverse("competitions:registration_edit", args=(own.pk,)),
        )
        self.assertNotContains(
            response,
            reverse("competitions:registration_edit", args=(other.pk,)),
        )
        self.assertNotContains(
            response,
            reverse("competitions:registration_withdraw", args=(other.pk,)),
        )

    def test_admin_can_act_on_every_registration_row(self):
        other = self._register_other_group()
        self.client.force_login(self.admin)

        response = self.client.get(reverse("competitions:list"))

        self.assertContains(
            response,
            reverse("competitions:registration_edit", args=(other.pk,)),
        )
        self.assertContains(
            response,
            reverse("competitions:registration_withdraw", args=(other.pk,)),
        )

    def test_list_offers_no_action_before_registration_opens(self):
        """未开放（is_open=False）与已截止是两种状态，行内文案要分开说。

        这条路径只在后台补录过、或竞赛先开放后被关掉时才看得到，但它和已截止共用
        「操作」那一格，写成一岔就会把「从未开放」说成「已截止」。
        """
        closed = Competition.objects.create(
            title="还没开放的竞赛",
            description="说明",
            deadline=timezone.now() + timedelta(days=7),
            is_open=False,
            published_by=self.admin,
        )
        registration = CompetitionRegistration.objects.create(
            competition=closed,
            group=self.group,
            registered_by=self.leader,
            team_leader=self.leader,
        )
        registration.members.set([self.leader])
        self.client.force_login(self.leader)

        response = self.client.get(reverse("competitions:list"))

        self.assertContains(response, "报名未开放，无法修改")
        self.assertNotContains(response, "已截止，无法修改")
        self.assertNotContains(
            response,
            reverse("competitions:registration_edit", args=(registration.pk,)),
        )
        self.assertNotContains(
            response,
            reverse("competitions:registration_withdraw", args=(registration.pk,)),
        )

    def test_admin_can_register_any_group(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("competitions:register", args=(self.competition.pk,)),
            {
                "group": self.other_group.pk,
                "members": [self.other_leader.pk, self.other_member.pk],
                "team_leader": self.other_member.pk,
            },
        )

        self.assertEqual(response.status_code, 302)
        registration = CompetitionRegistration.objects.get(group=self.other_group)
        self.assertEqual(registration.registered_by, self.admin)
        self.assertEqual(registration.team_leader, self.other_member)

    def test_admin_can_publish_competition_and_publisher_is_recorded(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("admin:competitions_competition_add"),
            {
                "title": "校级创新赛",
                "description": "校级赛事说明。",
                "deadline_0": "2030-01-01",
                "deadline_1": "12:00:00",
                "team_size": "3 人",
                "is_open": "on",
                "_save": "保存",
            },
        )

        self.assertEqual(response.status_code, 302)
        competition = Competition.objects.get(title="校级创新赛")
        self.assertEqual(competition.published_by, self.admin)
        self.assertTrue(competition.is_open)

    def test_admin_and_member_project_routes_have_expected_access(self):
        self.client.force_login(self.admin)
        admin_response = self.client.get("/admin/competitions/competition/")
        self.assertEqual(admin_response.status_code, 200)

        self.client.force_login(self.member)
        member_response = self.client.get("/admin/competitions/competition/")
        self.assertEqual(member_response.status_code, 302)


class RegistrationDeadlineAcceptanceTests(TestCase):
    """报名、修改、放弃三件事都受截止时间约束。

    放弃原本没有这道校验：截止之后（甚至名单已经报给主办方之后）联系人仍能删掉
    记录，真实后果是平台记录与已上报名单对不上，要等对账时才发现。三条路走的是
    同一个 `Competition.is_registration_open`，这里一并钉住。
    """

    def setUp(self):
        self.leader = User.objects.create_user(
            username="deadline-leader",
            password="Leader-Password-123!",
        )
        self.leader.must_change_password = False
        self.leader.save(update_fields=["must_change_password"])
        self.group = ProjectGroup.objects.create(name="截止测试组", leader=self.leader)
        self.competition = Competition.objects.create(
            title="已截止的竞赛",
            description="说明",
            deadline=timezone.now() - timedelta(days=1),
            published_by=self.leader,
        )
        self.registration = CompetitionRegistration.objects.create(
            competition=self.competition,
            group=self.group,
            team_leader=self.leader,
            registered_by=self.leader,
        )
        self.client.force_login(self.leader)

    def test_list_offers_no_action_on_an_expired_competition(self):
        """截止之后，连能管这个组的人那一行也不该出现修改／放弃的入口。

        名单这一轮改成对全体成员可见，逐行判权限的那两层 `{% if %}`（可管 → 是否
        开放）写反了会让按钮在截止后重新冒出来，所以这里从页面这一侧钉一遍。
        """
        response = self.client.get(reverse("competitions:list"))

        self.assertContains(response, "已截止，无法修改")
        self.assertNotContains(
            response,
            reverse("competitions:registration_edit", args=(self.registration.pk,)),
        )
        self.assertNotContains(
            response,
            reverse("competitions:registration_withdraw", args=(self.registration.pk,)),
        )

    def test_withdraw_is_refused_after_the_deadline(self):
        response = self.client.post(
            reverse("competitions:registration_withdraw", args=(self.registration.pk,))
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            CompetitionRegistration.objects.filter(pk=self.registration.pk).exists(),
            "截止之后报名记录仍然被删掉了",
        )

    def test_edit_is_refused_after_the_deadline(self):
        response = self.client.get(
            reverse("competitions:registration_edit", args=(self.registration.pk,))
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            CompetitionRegistration.objects.filter(pk=self.registration.pk).exists()
        )

    def test_withdraw_still_works_while_the_competition_is_open(self):
        self.competition.deadline = timezone.now() + timedelta(days=1)
        self.competition.save(update_fields=["deadline"])

        self.client.post(
            reverse("competitions:registration_withdraw", args=(self.registration.pk,))
        )

        self.assertFalse(
            CompetitionRegistration.objects.filter(pk=self.registration.pk).exists()
        )


class AdminDeadlineOverrideAcceptanceTests(TestCase):
    """截止时间只约束前台；后台是补录与纠错的唯一入口。

    `deadline` 可以填任意时间（含已经过去的）；已截止的竞赛要加项目组，只能在
    后台加。前台的三个入口（报名、修改、放弃）由上面两个测试类钉住，这里钉后台
    两条。后台这条最容易被误伤：谁在 admin 表单里顺手加上与前台一致的截止校验，
    都不会有测试变红，要等到真需要补录时才发现。
    """

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="deadline-admin",
            password="Admin-Password-123!",
        )
        self.leader = User.objects.create_user(
            username="override-leader",
            password="Leader-Password-123!",
        )
        self.leader.must_change_password = False
        self.leader.save(update_fields=["must_change_password"])
        self.group = ProjectGroup.objects.create(name="补录项目组", leader=self.leader)
        self.group.members.add(self.leader)
        self.expired = Competition.objects.create(
            title="已截止的竞赛",
            description="说明",
            deadline=timezone.now() - timedelta(days=3),
            published_by=self.admin,
        )
        self.client.force_login(self.admin)

    def test_admin_can_publish_competition_with_past_deadline(self):
        response = self.client.post(
            reverse("admin:competitions_competition_add"),
            {
                "title": "补录的历史竞赛",
                "description": "说明",
                "deadline_0": "2020-01-01",
                "deadline_1": "12:00:00",
                "team_size": "",
                "is_open": "on",
                "_save": "保存",
            },
        )

        self.assertEqual(response.status_code, 302)
        competition = Competition.objects.get(title="补录的历史竞赛")
        self.assertEqual(competition.published_by, self.admin)
        self.assertFalse(
            competition.is_registration_open,
            "过去的截止时间应当照常保存，只是前台不再开放报名",
        )

    def test_admin_can_register_group_into_expired_competition(self):
        response = self.client.post(
            reverse("admin:competitions_competitionregistration_add"),
            {
                "competition": self.expired.pk,
                "group": self.group.pk,
                "team_leader": self.leader.pk,
                "members": [self.leader.pk],
                "remark": "截止后补录。",
                "_save": "保存",
            },
        )

        self.assertEqual(response.status_code, 302)
        registration = CompetitionRegistration.objects.get(competition=self.expired)
        self.assertEqual(registration.group, self.group)
        self.assertEqual(registration.registered_by, self.admin)
        self.assertEqual(
            set(registration.members.values_list("pk", flat=True)),
            {self.leader.pk},
        )

    def test_admin_can_edit_registration_after_the_deadline(self):
        registration = CompetitionRegistration.objects.create(
            competition=self.expired,
            group=self.group,
            registered_by=self.leader,
            team_leader=self.leader,
        )
        registration.members.set([self.leader])

        response = self.client.post(
            reverse(
                "admin:competitions_competitionregistration_change",
                args=(registration.pk,),
            ),
            {
                "competition": self.expired.pk,
                "group": self.group.pk,
                "team_leader": self.leader.pk,
                "members": [self.leader.pk],
                "remark": "截止后改的备注。",
                "_save": "保存",
            },
        )

        self.assertEqual(response.status_code, 302)
        registration.refresh_from_db()
        self.assertEqual(registration.remark, "截止后改的备注。")


class FrozenGroupRegistrationTests(TestCase):
    """已结题／已中止的项目组：前台三个写入口都拒，后台补录不受限。"""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="frozen-competition-admin", password="Admin-Password-123!"
        )
        self.leader = User.objects.create_user(
            username="frozen-competition-leader", password="Leader-Password-123!"
        )
        self.leader.must_change_password = False
        self.leader.save(update_fields=["must_change_password"])
        self.member = User.objects.create_user(
            username="frozen-competition-member", password="Member-Password-123!"
        )
        self.member.must_change_password = False
        self.member.save(update_fields=["must_change_password"])
        self.group = ProjectGroup.objects.create(name="冻结报名组", leader=self.leader)
        self.group.members.add(self.member)
        self.competition = Competition.objects.create(
            title="冻结测试竞赛",
            description="用于冻结口径。",
            deadline=timezone.now() + timedelta(days=7),
            team_size="2-5 人",
            is_open=True,
            published_by=self.admin,
        )

    def _freeze(self):
        from projects import lifecycle as project_lifecycle

        project_lifecycle.transition(self.group, project_lifecycle.EVENT_TERMINATE)
        self.group.refresh_from_db()

    def _payload(self):
        return {
            "group": self.group.pk,
            "members": [self.leader.pk, self.member.pk],
            "team_leader": self.leader.pk,
            "advisor": "张老师",
            "remark": "冻结后尝试。",
        }

    def test_registering_a_frozen_group_is_a_business_refusal_not_a_form_error(self):
        """新建报名入口：冻结的组不在下拉框里，表单只会报「不是有效选项」并渲染 200。

        另两个入口给的都是一句话 + 302，这一入口要同形——否则同一件事三种说法。
        """
        self._freeze()
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse("competitions:register", args=(self.competition.pk,)),
            self._payload(),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "已中止")
        self.assertNotContains(response, "不是一个有效的选项")
        self.assertFalse(
            CompetitionRegistration.objects.filter(group=self.group).exists()
        )

    def test_editing_a_registration_of_a_frozen_group_is_refused(self):
        registration = CompetitionRegistration.objects.create(
            competition=self.competition,
            group=self.group,
            registered_by=self.leader,
            team_leader=self.leader,
        )
        registration.members.set([self.leader])
        self._freeze()
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse("competitions:registration_edit", args=(registration.pk,)),
            self._payload(),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "已中止")
        registration.refresh_from_db()
        self.assertEqual(registration.advisor, "")

    def test_withdrawing_a_registration_of_a_frozen_group_is_refused(self):
        registration = CompetitionRegistration.objects.create(
            competition=self.competition,
            group=self.group,
            registered_by=self.leader,
            team_leader=self.leader,
        )
        self._freeze()
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse("competitions:registration_withdraw", args=(registration.pk,)),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "已中止")
        self.assertTrue(CompetitionRegistration.objects.filter(pk=registration.pk).exists())

    def test_the_list_page_says_why_a_frozen_group_cannot_be_changed(self):
        registration = CompetitionRegistration.objects.create(
            competition=self.competition,
            group=self.group,
            registered_by=self.leader,
            team_leader=self.leader,
        )
        self._freeze()
        self.client.force_login(self.leader)

        response = self.client.get(reverse("competitions:list"))

        self.assertContains(response, "无法修改")
        self.assertNotContains(
            response,
            reverse("competitions:registration_edit", args=(registration.pk,)),
        )

    def test_an_unfrozen_group_can_still_register(self):
        """对照组：不冻结时三个入口照常。"""
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse("competitions:register", args=(self.competition.pk,)),
            self._payload(),
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            CompetitionRegistration.objects.filter(group=self.group).exists()
        )

    def test_the_backend_can_still_record_a_registration_for_a_frozen_group(self):
        """后台是冻结后唯一还能补录的入口——与截止时间同口径，是有意设计。"""
        self._freeze()
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("admin:competitions_competitionregistration_add"),
            {
                "competition": self.competition.pk,
                "group": self.group.pk,
                "registered_by": self.leader.pk,
                "team_leader": self.leader.pk,
                "members": [self.leader.pk],
                "advisor": "",
                "remark": "后台补录。",
                "_save": "保存",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            CompetitionRegistration.objects.filter(group=self.group).exists()
        )
