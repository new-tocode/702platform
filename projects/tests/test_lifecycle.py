"""项目组的生命周期：四个状态、迁移表、中止与解除中止，以及冻结范围。

三条主线，都是「写坏了不会报错、只会悄悄放过」的地方：

* **状态迁移表**：非法出发状态必须被拒，且 ``status`` 只有 ``transition`` 一个写入点；
* **两格状态的一致性**：已中止必须记着原状态，其余状态下那一格必须为空——数据库那条
  CHECK 之外，服务层也要拒绝重复中止／重复解除；
* **冻结范围**：已结题与已中止挡掉的写入口各不相同，逐个入口钉住，别让哪条路径漏网。
"""


from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from .. import lifecycle
from ..models import GroupJoinRequest, ProjectGroup
from ..services import (
    GroupManagementError,
    JoinRequestError,
    apply_to_group,
    approve_join_request,
    remove_group_member,
    resume_group,
    terminate_group,
    transfer_contact,
    update_group_description,
    update_group_info,
)


class LifecycleTests(TestCase):
    """迁移表本身：取值、合法出发状态、拒绝文案。"""

    def setUp(self):
        self.admin = self._user("lifecycle-admin", is_staff=True)
        self.leader = self._user("lifecycle-leader")
        self.member = self._user("lifecycle-member")
        self.group = ProjectGroup.objects.create(name="生命周期组", leader=self.leader)
        self.group.members.add(self.member)

    def _user(self, username, **flags):
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create_user(
            username=username, password="Password-123!"
        )
        user.must_change_password = False
        for name, value in flags.items():
            setattr(user, name, value)
        user.save()
        return user

    # --- 新建的组从「待开题」开始 -------------------------------------------

    def test_a_new_group_starts_awaiting_kickoff(self):
        self.assertEqual(self.group.status, lifecycle.PENDING_START)
        self.assertEqual(self.group.status_before_termination, "")
        self.assertFalse(self.group.is_frozen)

    def test_the_four_statuses_are_the_only_ones(self):
        self.assertEqual(
            [value for value, _label in lifecycle.STATUS_CHOICES],
            ["pending_start", "active", "finished", "terminated"],
        )

    # --- 向前推进 -----------------------------------------------------------

    def test_start_moves_a_pending_group_into_progress(self):
        lifecycle.transition(self.group, lifecycle.EVENT_START)

        self.assertEqual(self.group.status, lifecycle.ACTIVE)
        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.ACTIVE)

    def test_finish_moves_an_active_group_to_finished(self):
        lifecycle.transition(self.group, lifecycle.EVENT_START)
        lifecycle.transition(self.group, lifecycle.EVENT_FINISH)

        self.assertEqual(self.group.status, lifecycle.FINISHED)
        self.assertTrue(self.group.is_frozen)

    def test_start_is_refused_once_the_group_left_pending(self):
        lifecycle.transition(self.group, lifecycle.EVENT_START)

        reason = lifecycle.transition_refusal(self.group, lifecycle.EVENT_START)

        self.assertIsNotNone(reason)
        with self.assertRaises(lifecycle.IllegalTransition):
            lifecycle.transition(self.group, lifecycle.EVENT_START)

    def test_finish_is_refused_before_the_project_started(self):
        reason = lifecycle.transition_refusal(self.group, lifecycle.EVENT_FINISH)

        self.assertIn("进行中", str(reason))

    def test_the_status_never_goes_backwards(self):
        lifecycle.transition(self.group, lifecycle.EVENT_START)
        lifecycle.transition(self.group, lifecycle.EVENT_FINISH)

        self.assertIsNotNone(
            lifecycle.transition_refusal(self.group, lifecycle.EVENT_START)
        )
        self.assertIsNotNone(
            lifecycle.transition_refusal(self.group, lifecycle.EVENT_FINISH)
        )


class TerminationTests(TestCase):
    """中止与解除中止：回到中止前的那个状态，而不是某个固定值。"""

    def setUp(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        self.admin = User.objects.create_superuser(
            username="terminate-admin", password="Password-123!"
        )
        self.leader = User.objects.create_user(
            username="terminate-leader", password="Password-123!"
        )
        self.leader.must_change_password = False
        self.leader.save(update_fields=["must_change_password"])
        self.group = ProjectGroup.objects.create(name="中止组", leader=self.leader)

    def test_terminating_remembers_the_status_it_left(self):
        terminate_group(group=self.group, actor=self.admin)

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.TERMINATED)
        self.assertEqual(
            self.group.status_before_termination, lifecycle.PENDING_START
        )
        self.assertTrue(self.group.is_frozen)

    def test_resuming_restores_the_status_it_left(self):
        lifecycle.transition(self.group, lifecycle.EVENT_START)
        terminate_group(group=self.group, actor=self.admin)
        self.group.refresh_from_db()

        resume_group(group=self.group, actor=self.admin)

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.ACTIVE)
        self.assertEqual(self.group.status_before_termination, "")
        self.assertFalse(self.group.is_frozen)

    def test_terminating_a_finished_group_resumes_to_finished(self):
        lifecycle.transition(self.group, lifecycle.EVENT_START)
        lifecycle.transition(self.group, lifecycle.EVENT_FINISH)

        terminate_group(group=self.group, actor=self.admin)
        self.group.refresh_from_db()
        resume_group(group=self.group, actor=self.admin)

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.FINISHED)
        # 已结题本身就冻结，解除中止不会让它变得可写。
        self.assertTrue(self.group.is_frozen)

    def test_terminating_twice_is_refused(self):
        terminate_group(group=self.group, actor=self.admin)

        with self.assertRaises(GroupManagementError) as caught:
            terminate_group(group=self.group, actor=self.admin)

        self.assertIn("已中止", str(caught.exception))

    def test_resuming_a_group_that_is_not_terminated_is_refused(self):
        with self.assertRaises(GroupManagementError) as caught:
            resume_group(group=self.group, actor=self.admin)

        self.assertIn("已中止", str(caught.exception))
        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.PENDING_START)

    def test_the_database_refuses_a_terminated_group_without_its_previous_status(self):
        """两格的一致性落在 CHECK 上：绕过服务层直接写也拦得住。"""
        terminate_group(group=self.group, actor=self.admin)

        with self.assertRaises(IntegrityError), transaction.atomic():
            ProjectGroup.objects.filter(pk=self.group.pk).update(
                status_before_termination=""
            )

    def test_the_database_refuses_a_leftover_status_on_a_live_group(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProjectGroup.objects.filter(pk=self.group.pk).update(
                status_before_termination=lifecycle.ACTIVE
            )

    def test_terminating_and_resuming_leave_audit_records(self):
        from core.models import AuditLog

        terminate_group(group=self.group, actor=self.admin)
        resume_group(group=self.group, actor=self.admin)

        actions = list(
            AuditLog.objects.filter(target_id=str(self.group.pk))
            .order_by("id")
            .values_list("action", flat=True)
        )
        self.assertIn("projects.group.terminate", actions)
        self.assertIn("projects.group.resume", actions)

    # --- 后台入口 -----------------------------------------------------------

    def test_admin_sets_the_status_through_the_backend(self):
        self.client.force_login(self.admin)
        url = reverse("admin:projects_projectgroup_set_status", args=(self.group.pk,))

        response = self.client.post(url, {"status": lifecycle.TERMINATED})

        self.assertEqual(response.status_code, 302)
        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.TERMINATED)
        self.assertEqual(
            self.group.status_before_termination, lifecycle.PENDING_START
        )

        # 从「已中止」直接改到「进行中」：清空中止前那一格，不再回到旧值。
        self.client.post(url, {"status": lifecycle.ACTIVE})

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.ACTIVE)
        self.assertEqual(self.group.status_before_termination, "")

    def test_admin_can_move_a_finished_group_back_to_active(self):
        """下拉框允许回退——与评审推进的「状态只向前走」是两条规则。"""
        lifecycle.transition(self.group, lifecycle.EVENT_START)
        lifecycle.transition(self.group, lifecycle.EVENT_FINISH)
        self.client.force_login(self.admin)
        url = reverse("admin:projects_projectgroup_set_status", args=(self.group.pk,))

        self.client.post(url, {"status": lifecycle.ACTIVE})

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.ACTIVE)
        self.assertEqual(self.group.status_before_termination, "")

    def test_an_unknown_status_is_refused(self):
        self.client.force_login(self.admin)
        url = reverse("admin:projects_projectgroup_set_status", args=(self.group.pk,))

        response = self.client.post(url, {"status": "not-a-status"}, follow=True)

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.PENDING_START)
        self.assertContains(response, "未知的项目状态")

    def test_setting_the_current_status_is_refused(self):
        self.client.force_login(self.admin)
        url = reverse("admin:projects_projectgroup_set_status", args=(self.group.pk,))

        response = self.client.post(
            url, {"status": lifecycle.PENDING_START}, follow=True
        )

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.PENDING_START)
        self.assertContains(response, "已经处于「待开题」")

    def test_the_backend_never_gets_a_terminated_group_from_a_stale_page(self):
        """重复提交「已中止」：第二下得到一句话，而不是把原状态再写一遍。"""
        self.client.force_login(self.admin)
        url = reverse("admin:projects_projectgroup_set_status", args=(self.group.pk,))
        self.client.post(url, {"status": lifecycle.TERMINATED})

        response = self.client.post(
            url, {"status": lifecycle.TERMINATED}, follow=True
        )

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.TERMINATED)
        self.assertContains(response, "已经处于")

    def test_the_success_message_names_the_status_it_set(self):
        """提示必须说服务返回的那一格：拿调用方手里的旧对象写，会说成旧状态。"""
        lifecycle.transition(self.group, lifecycle.EVENT_START)
        terminate_group(group=self.group, actor=self.admin)
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("admin:projects_projectgroup_set_status", args=(self.group.pk,)),
            {"status": lifecycle.ACTIVE},
            follow=True,
        )

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.ACTIVE)
        self.assertContains(response, "已设为「进行中」")
        self.assertNotContains(response, "已设为「已中止」")

    def test_a_view_only_admin_account_sees_no_status_control(self):
        """只读账号看得到变更页却改不了：给一个点了吃 403 的控件是骗人。"""
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Permission

        viewer = get_user_model().objects.create_user(
            username="terminate-viewer", password="Password-123!", is_staff=True
        )
        viewer.must_change_password = False
        viewer.user_permissions.add(
            Permission.objects.get(codename="view_projectgroup")
        )
        viewer.save()
        self.client.force_login(viewer)

        response = self.client.get(
            reverse("admin:projects_projectgroup_change", args=(self.group.pk,))
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "项目状态操作：")
        self.assertNotContains(response, 'id="id_set_status"')

    def test_a_member_without_admin_rights_cannot_change_the_status(self):
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse("admin:projects_projectgroup_set_status", args=(self.group.pk,)),
            {"status": lifecycle.TERMINATED},
        )

        self.assertIn(response.status_code, (302, 403))
        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.PENDING_START)

    def test_the_lifecycle_fields_are_not_editable_in_the_backend_form(self):
        self.client.force_login(self.admin)

        response = self.client.get(
            reverse("admin:projects_projectgroup_change", args=(self.group.pk,))
        )

        self.assertEqual(response.status_code, 200)
        # 模型字段不在表单里（整行保存会覆盖并发状态）；状态只走独立的下拉操作。
        self.assertNotContains(response, 'id="id_status"')
        self.assertNotContains(response, 'name="status_before_termination"')
        self.assertContains(response, 'id="id_set_status"')
        for value, _label in lifecycle.STATUS_CHOICES:
            self.assertContains(response, f'value="{value}"')

    def test_an_admin_save_never_clobbers_a_concurrently_changed_status(self):
        """后台整行保存会带上请求开始那一刻的旧值；两格必须从库里取回，不能被写回去。"""
        from django.contrib import admin as django_admin
        from django.test import RequestFactory

        from ..models import ProjectGroup

        # 模拟「管理员打开变更页 → 评审推进 → 他点了保存」：手里那份 obj 仍停在旧状态。
        self.group.refresh_from_db()
        stale = ProjectGroup.objects.get(pk=self.group.pk)
        lifecycle.transition(self.group, lifecycle.EVENT_START)
        self.assertEqual(stale.status, lifecycle.PENDING_START)
        stale.description = "后台改的简介。"

        request = RequestFactory().post("/admin/")
        request.user = self.admin
        group_admin = django_admin.site._registry[ProjectGroup]
        # save_model 只把 obj 整行写回（表单对它没意义），正是这里要挡的覆盖。
        group_admin.save_model(request, stale, None, True)

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, lifecycle.ACTIVE)
        self.assertEqual(self.group.description, "后台改的简介。")


class FrozenGroupTests(TestCase):
    """冻结范围：已结题与已中止挡掉每一个「改这个组」的写入口。"""

    def setUp(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        self.admin = User.objects.create_superuser(
            username="frozen-admin", password="Password-123!"
        )
        self.leader = User.objects.create_user(
            username="frozen-leader", password="Password-123!"
        )
        self.leader.must_change_password = False
        self.leader.save(update_fields=["must_change_password"])
        self.member = User.objects.create_user(
            username="frozen-member", password="Password-123!"
        )
        self.member.must_change_password = False
        self.member.save(update_fields=["must_change_password"])
        self.applicant = User.objects.create_user(
            username="frozen-applicant", password="Password-123!"
        )
        self.applicant.must_change_password = False
        self.applicant.save(update_fields=["must_change_password"])
        self.group = ProjectGroup.objects.create(
            name="冻结组", leader=self.leader, college="计算机学院"
        )
        self.group.members.add(self.member)

    def _freeze(self, status):
        """把组摆到 ``status``：已结题走迁移表，已中止走服务。"""
        if status == lifecycle.FINISHED:
            lifecycle.transition(self.group, lifecycle.EVENT_START)
            lifecycle.transition(self.group, lifecycle.EVENT_FINISH)
        elif status == lifecycle.TERMINATED:
            terminate_group(group=self.group, actor=self.admin)
        self.group.refresh_from_db()

    # --- 服务层：每一条写路径都问同一处口径 --------------------------------

    def test_membership_applications_are_refused(self):
        for status in lifecycle.FROZEN_STATUSES:
            with self.subTest(status=status):
                self._freeze(status)

                with self.assertRaises(JoinRequestError) as caught:
                    apply_to_group(group=self.group, applicant=self.applicant)

                self.assertIn(self.group.get_status_display(), str(caught.exception))
                self.assertFalse(
                    GroupJoinRequest.objects.filter(group=self.group).exists()
                )

    def test_approving_a_pending_application_is_refused(self):
        """申请在冻结之前交上来、冻结之后才批：批准同样要拒。"""
        apply_to_group(group=self.group, applicant=self.applicant)
        join_request = GroupJoinRequest.objects.get(group=self.group)
        self._freeze(lifecycle.TERMINATED)

        with self.assertRaises(JoinRequestError):
            approve_join_request(
                join_request=join_request, actor=self.leader
            )

        self.assertFalse(self.group.members.filter(pk=self.applicant.pk).exists())

    def test_removing_a_member_is_refused(self):
        self._freeze(lifecycle.TERMINATED)

        with self.assertRaises(GroupManagementError):
            remove_group_member(
                group=self.group, member=self.member, actor=self.leader
            )

        self.assertTrue(self.group.members.filter(pk=self.member.pk).exists())

    def test_transferring_the_contact_is_refused(self):
        self._freeze(lifecycle.FINISHED)

        with self.assertRaises(GroupManagementError):
            transfer_contact(
                group=self.group, new_contact=self.member, actor=self.leader
            )

        self.group.refresh_from_db()
        self.assertEqual(self.group.leader_id, self.leader.pk)

    def test_changing_advisors_and_college_is_refused(self):
        self._freeze(lifecycle.TERMINATED)

        with self.assertRaises(GroupManagementError):
            update_group_info(
                group=self.group,
                college="物理学院",
                advisor_names=["王老师"],
                actor=self.leader,
            )

        self.group.refresh_from_db()
        self.assertEqual(self.group.college, "计算机学院")
        self.assertEqual(self.group.advisors.count(), 0)

    def test_changing_the_description_is_refused(self):
        self._freeze(lifecycle.FINISHED)

        with self.assertRaises(GroupManagementError):
            update_group_description(
                group=self.group, description="改过的介绍。", actor=self.leader
            )

        self.group.refresh_from_db()
        self.assertNotEqual(self.group.description, "改过的介绍。")

    def test_an_unfrozen_group_keeps_all_of_them_working(self):
        """对照组：不冻结时这些入口一个都不能被顺手挡掉。"""
        apply_to_group(group=self.group, applicant=self.applicant)
        join_request = GroupJoinRequest.objects.get(group=self.group)
        approve_join_request(join_request=join_request, actor=self.leader)
        transfer_contact(group=self.group, new_contact=self.member, actor=self.leader)
        update_group_info(
            group=self.group,
            college="物理学院",
            advisor_names=["王老师"],
            actor=self.leader,
        )
        update_group_description(
            group=self.group, description="新的介绍。", actor=self.leader
        )

        self.group.refresh_from_db()
        self.assertEqual(self.group.college, "物理学院")
        self.assertEqual(self.group.advisor_names, "王老师")
        self.assertEqual(self.group.description, "新的介绍。")
        self.assertTrue(self.group.members.filter(pk=self.applicant.pk).exists())

    # --- 视图层：冻结是业务拒绝，302 + 一句话 -------------------------------

    def test_uploading_materials_is_refused_with_a_message(self):
        from .base import materials_upload

        self._freeze(lifecycle.TERMINATED)
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse("projects:group_materials_update", args=(self.group.pk,)),
            {"materials": materials_upload()},
        )

        self.assertEqual(response.status_code, 302)
        self.group.refresh_from_db()
        self.assertFalse(self.group.materials)

    def test_applying_through_the_page_is_refused(self):
        self._freeze(lifecycle.TERMINATED)
        self.client.force_login(self.applicant)

        response = self.client.post(
            reverse("projects:group_apply", args=(self.group.pk,)),
            {"message": "想加入。"},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(GroupJoinRequest.objects.filter(group=self.group).exists())

    def test_the_apply_page_hands_out_no_form_for_a_frozen_group(self):
        """GET 也不能给一张注定被拒的表单：服务层只在 POST 时拒，页面这一层要自己挡。"""
        self._freeze(lifecycle.TERMINATED)
        self.client.force_login(self.applicant)

        response = self.client.get(
            reverse("projects:group_apply", args=(self.group.pk,)),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="message"')
        self.assertContains(response, "不再接受新成员")

    def test_an_unfrozen_group_still_hands_out_the_apply_form(self):
        """对照组：没冻结时申请表照常给。"""
        self.client.force_login(self.applicant)

        response = self.client.get(
            reverse("projects:group_apply", args=(self.group.pk,))
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="message"')

    def test_the_manage_page_hides_every_write_button_when_frozen(self):
        self._freeze(lifecycle.TERMINATED)
        self.client.force_login(self.leader)

        response = self.client.get(
            reverse("projects:group_manage", args=(self.group.pk,))
        )

        self.assertEqual(response.status_code, 200)
        for label in ("保存介绍", "保存学院与指导老师", "上传 / 更新项目资料", "转让"):
            with self.subTest(label=label):
                self.assertNotContains(response, f">{label}</button>")

    def test_the_group_list_offers_no_apply_button_for_a_frozen_group(self):
        self._freeze(lifecycle.FINISHED)
        self.client.force_login(self.applicant)

        response = self.client.get(reverse("projects:group_list"))

        self.assertContains(response, "不再接受新成员")
        self.assertNotContains(
            response, reverse("projects:group_apply", args=(self.group.pk,))
        )

    def test_the_detail_page_is_read_only_for_a_frozen_group(self):
        self._freeze(lifecycle.TERMINATED)
        self.client.force_login(self.leader)

        response = self.client.get(
            reverse("projects:group_detail", args=(self.group.pk,))
        )

        self.assertNotContains(response, "不再接受新成员")
        self.assertContains(response, "已中止")

    def test_a_frozen_group_still_serves_its_materials(self):
        """冻结挡写不挡读：项目资料照常能下载。"""
        from django.core.files.base import ContentFile

        from .base import MATERIALS_BYTES

        self.group.materials.save("materials.zip", ContentFile(MATERIALS_BYTES), save=True)
        self._freeze(lifecycle.TERMINATED)
        self.client.force_login(self.leader)

        response = self.client.get(
            reverse("projects:group_materials_download", args=(self.group.pk,))
        )

        self.assertEqual(response.status_code, 200)

    def test_the_contact_of_a_frozen_group_is_not_treated_as_an_intruder(self):
        """冻结不是越权：联系人照样打得开管理页，只是写不动。"""
        self._freeze(lifecycle.TERMINATED)
        self.client.force_login(self.leader)

        response = self.client.get(
            reverse("projects:group_manage", args=(self.group.pk,))
        )

        self.assertEqual(response.status_code, 200)

    def test_hand_posted_manage_actions_are_refused_for_a_frozen_group(self):
        """模板隐藏按钮只是展示：手工 POST 三个 action 都要被服务层挡下。"""
        self._freeze(lifecycle.TERMINATED)
        self.client.force_login(self.leader)

        for action, payload in (
            ("description", {"action": "description", "description": "偷改。"}),
            (
                "info",
                {
                    "action": "info",
                    "college": "物理学院",
                    "advisor_1": "王老师",
                    "advisor_2": "",
                    "advisor_3": "",
                },
            ),
            ("transfer", {"action": "transfer", "new_contact": self.member.pk}),
        ):
            with self.subTest(action=action):
                response = self.client.post(
                    reverse("projects:group_manage", args=(self.group.pk,)),
                    payload,
                    follow=True,
                )

                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "已中止")
        self.group.refresh_from_db()
        self.assertEqual(self.group.college, "计算机学院")
        self.assertEqual(self.group.leader_id, self.leader.pk)
        self.assertNotEqual(self.group.description, "偷改。")

    def test_a_pending_application_can_still_be_rejected_when_frozen(self):
        """冻结挡批准不挡拒绝：否则联系人手里会留一条永远批不了的待审记录。"""
        apply_to_group(group=self.group, applicant=self.applicant)
        join_request = GroupJoinRequest.objects.get(group=self.group)
        self._freeze(lifecycle.TERMINATED)
        self.client.force_login(self.leader)

        response = self.client.post(
            reverse(
                "projects:group_request_decide",
                args=(self.group.pk, join_request.pk, "reject"),
            ),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        join_request.refresh_from_db()
        self.assertEqual(join_request.status, GroupJoinRequest.REJECTED)

    def test_a_frozen_group_still_rejects_a_stranger(self):
        """对照组：冻结没有顺手放宽可见范围。"""
        self._freeze(lifecycle.TERMINATED)
        self.client.force_login(self.applicant)

        detail = self.client.get(
            reverse("projects:group_detail", args=(self.group.pk,))
        )
        manage = self.client.get(
            reverse("projects:group_manage", args=(self.group.pk,))
        )

        self.assertEqual(detail.status_code, 403)
        self.assertEqual(manage.status_code, 403)
