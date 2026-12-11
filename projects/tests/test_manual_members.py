"""项目组管理页：手工添加无账号成员姓名，以及移除这些姓名。"""

from django.urls import reverse

from core.models import AuditLog

from .. import lifecycle
from ..models import ProjectGroupManualMember
from .base import ProjectViewTestCase


class ManualMemberViewTests(ProjectViewTestCase):
    def _add(self, name, *, pk=None, user=None):
        self.client.force_login(user or self.leader)
        return self.client.post(
            reverse("projects:group_manage", args=(pk or self.group.pk,)),
            {"action": "manual_member_add", "name": name},
        )

    def _remove(self, member, *, user=None):
        self.client.force_login(user or self.leader)
        return self.client.post(
            reverse(
                "projects:group_manual_member_remove",
                args=(self.group.pk, member.pk),
            )
        )

    def test_contact_adds_and_removes_a_name(self):
        response = self._add("  王五  ")

        self.assertEqual(response.status_code, 302)
        member = ProjectGroupManualMember.objects.get(group=self.group)
        self.assertEqual(member.name, "王五")
        self.assertTrue(
            AuditLog.objects.filter(
                action="projects.member.add_manual",
                target_id=str(self.group.pk),
            ).exists()
        )

        page = self.client.get(reverse("projects:group_manage", args=(self.group.pk,)))
        self.assertEqual(page.context["member_total"], 3)
        self.assertContains(page, "王五")
        self.assertContains(page, "成员（无账号）")
        self.assertContains(page, "添加非社团成员组员姓名：")
        self.assertContains(page, "添加成员")

        response = self._remove(member)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            ProjectGroupManualMember.objects.filter(pk=member.pk).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                action="projects.member.remove_manual",
                target_id=str(self.group.pk),
            ).exists()
        )

    def test_duplicate_names_are_allowed(self):
        self._add("王五")
        self._add("王五")

        self.assertEqual(
            ProjectGroupManualMember.objects.filter(
                group=self.group, name="王五"
            ).count(),
            2,
        )

    def test_admin_can_add_to_another_contacts_group(self):
        response = self._add("赵六", user=self.admin)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            ProjectGroupManualMember.objects.filter(
                group=self.group, name="赵六"
            ).exists()
        )

    def test_regular_member_cannot_add_or_remove(self):
        response = self._add("王五", user=self.member)
        self.assertEqual(response.status_code, 403)

        member = ProjectGroupManualMember.objects.create(
            group=self.group, name="王五"
        )
        response = self._remove(member, user=self.member)

        self.assertEqual(response.status_code, 403)
        self.assertTrue(ProjectGroupManualMember.objects.filter(pk=member.pk).exists())

    def test_remove_is_scoped_to_the_group(self):
        other = ProjectGroupManualMember.objects.create(
            group=self.other_group, name="别组的人"
        )

        response = self._remove(other)

        # 既不删别组的行，也不告诉对方这一行是否存在。
        self.assertEqual(response.status_code, 302)
        self.assertTrue(ProjectGroupManualMember.objects.filter(pk=other.pk).exists())

    def test_removing_an_already_deleted_row_is_idempotent(self):
        member = ProjectGroupManualMember.objects.create(
            group=self.group, name="王五"
        )
        member_pk = member.pk
        member.delete()

        self.client.force_login(self.leader)
        response = self.client.post(
            reverse(
                "projects:group_manual_member_remove",
                args=(self.group.pk, member_pk),
            )
        )

        self.assertEqual(response.status_code, 302)

    def test_empty_and_overlong_names_are_rejected(self):
        response = self._add("   ")

        self.assertEqual(response.status_code, 200)
        self.assertFalse(ProjectGroupManualMember.objects.exists())

        response = self._add("名" * 129)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(ProjectGroupManualMember.objects.exists())

    def test_frozen_group_refuses_add_and_remove(self):
        member = ProjectGroupManualMember.objects.create(
            group=self.group, name="王五"
        )
        lifecycle.set_status(self.group, lifecycle.FINISHED)

        response = self._add("赵六")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            ProjectGroupManualMember.objects.filter(
                group=self.group, name="赵六"
            ).exists()
        )
        self.assertNotContains(response, "添加成员")
        self.assertEqual(response.context["member_total"], 3)

        response = self._remove(member)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(ProjectGroupManualMember.objects.filter(pk=member.pk).exists())

    def test_detail_and_list_include_manual_members_and_counts(self):
        ProjectGroupManualMember.objects.create(group=self.group, name="王五")
        self.client.force_login(self.member)

        detail = self.client.get(
            reverse("projects:group_detail", args=(self.group.pk,))
        )

        self.assertEqual(detail.context["member_total"], 3)
        self.assertContains(detail, "王五")

        listing = self.client.get(reverse("projects:group_list"), {"q": "王五"})

        rows = listing.context["group_rows"]
        self.assertEqual([row["group"].name for row in rows], ["机器人组"])
        self.assertEqual(rows[0]["group"].member_count, 3)
        # 带 q 的页面会把关键字回显在搜索框里，所以另发一个不带 q 的请求，
        # 只认成员名单里的那一行。
        listing = self.client.get(reverse("projects:group_list"))
        self.assertContains(listing, '<span class="member">王五</span>', html=False)
