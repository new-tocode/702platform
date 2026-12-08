"""状态决定可申请的评审类型，以及评审通过把项目推进到下一阶段。

两件事都在这里钉住，因为它们共用同一张表（``reviews.types.REQUIRED_STATUS``）：

* **能申请什么**：待开题只给立项类，进行中只给过程类，已结题／已中止一类都不给；
  竞赛类再叠一条「报过名」。表单下拉框与送审服务问的是同一处判定。
* **通过之后**：立项类通过把「待开题」推到「进行中」，结题类通过把「进行中」推到
  「已结题」；汇总通过与超级评审一票敲定走的是同一条推进路径。
"""

from django.urls import reverse

from projects import lifecycle as project_lifecycle
from projects.models import ProjectGroup

from ..forms import SubmissionForm
from ..models import (
    REVIEW_TYPE_COMPETITION_NATIONAL,
    REVIEW_TYPE_COMPETITION_PROJECT,
    REVIEW_TYPE_COMPETITION_PROVINCIAL,
    REVIEW_TYPE_INNOVATION_FINAL,
    REVIEW_TYPE_INNOVATION_MIDTERM,
    REVIEW_TYPE_INNOVATION_START,
    ReviewTask,
    ProjectSubmission,
)
from ..services import ReviewError, override_review, submit_for_review
from ..types import allowed_review_type_values, review_type_refusal
from .base import (
    TWO_REVIEWER_TYPE,
    ReviewTestCase,
)
from .factories import (
    group_ready_for,
    make_group,
    make_preliminary_reviewer,
    make_reviewer,
    make_super_reviewer,
    make_user,
    register_for_competition,
)


class AllowedReviewTypeTests(ReviewTestCase):
    """状态 × 是否报名竞赛 → 可申请的评审类型。"""

    def setUp(self):
        self.contact = make_user("types-contact")
        self.member = make_user("types-member")
        self.reviewer_one = make_reviewer("types-reviewer-one")
        self.reviewer_two = make_reviewer("types-reviewer-two")
        self.reviewer_three = make_reviewer("types-reviewer-three")
        self.preliminary = make_preliminary_reviewer("types-preliminary")
        self.group = make_group("类型项目组", leader=self.contact, members=[self.member])

    def _set_status(self, status):
        while self.group.status != status:
            event = (
                project_lifecycle.EVENT_START
                if self.group.status == project_lifecycle.PENDING_START
                else project_lifecycle.EVENT_FINISH
            )
            project_lifecycle.transition(self.group, event)
        self.group.refresh_from_db()

    # --- 表本身 -------------------------------------------------------------

    def test_pending_start_allows_only_the_kickoff_types(self):
        register_for_competition(self.group)

        self.assertEqual(
            allowed_review_type_values(self.group),
            [REVIEW_TYPE_COMPETITION_PROJECT, REVIEW_TYPE_INNOVATION_START],
        )

    def test_pending_start_without_a_registration_allows_only_innovation_start(self):
        """没报名任何竞赛时，竞赛立项不在其中。"""
        self.assertEqual(
            allowed_review_type_values(self.group),
            [REVIEW_TYPE_INNOVATION_START],
        )
        self.assertFalse(self.group.competition_registrations.exists())

    def test_active_allows_only_the_process_types(self):
        self._set_status(project_lifecycle.ACTIVE)
        register_for_competition(self.group)

        self.assertEqual(
            allowed_review_type_values(self.group),
            [
                REVIEW_TYPE_COMPETITION_PROVINCIAL,
                REVIEW_TYPE_COMPETITION_NATIONAL,
                REVIEW_TYPE_INNOVATION_MIDTERM,
                REVIEW_TYPE_INNOVATION_FINAL,
            ],
        )

    def test_active_without_a_registration_keeps_only_the_innovation_types(self):
        self._set_status(project_lifecycle.ACTIVE)

        self.assertEqual(
            allowed_review_type_values(self.group),
            [REVIEW_TYPE_INNOVATION_MIDTERM, REVIEW_TYPE_INNOVATION_FINAL],
        )

    def test_finished_and_terminated_allow_nothing(self):
        for status in (project_lifecycle.FINISHED, project_lifecycle.TERMINATED):
            with self.subTest(status=status):
                self.group.status = project_lifecycle.PENDING_START
                self.group.status_before_termination = ""
                self.group.save(update_fields=["status", "status_before_termination"])
                if status == project_lifecycle.FINISHED:
                    self._set_status(status)
                else:
                    project_lifecycle.transition(self.group, project_lifecycle.EVENT_TERMINATE)
                    self.group.refresh_from_db()
                register_for_competition(self.group)

                self.assertEqual(allowed_review_type_values(self.group), [])

    def test_every_type_names_the_status_it_needs(self):
        """六种类型都落在表里——加类型漏了表项，这条会红。"""
        from ..models import REVIEW_TYPE_CHOICES
        from ..types import REQUIRED_STATUS

        for value, _label in REVIEW_TYPE_CHOICES:
            with self.subTest(review_type=value):
                self.assertIn(value, REQUIRED_STATUS)

    # --- 拒绝文案：三种拒绝各有各的话 ---------------------------------------

    def test_the_refusal_names_the_status_when_the_type_belongs_to_another_stage(self):
        reason = review_type_refusal(self.group, REVIEW_TYPE_INNOVATION_MIDTERM)

        self.assertIn("待开题", str(reason))
        self.assertIn("竞赛立项", str(reason))

    def test_the_refusal_names_the_registration_when_only_that_is_missing(self):
        reason = review_type_refusal(self.group, REVIEW_TYPE_COMPETITION_PROJECT)

        self.assertIn("没有报名任何竞赛", str(reason))

    def test_the_refusal_says_the_group_is_frozen(self):
        self._set_status(project_lifecycle.FINISHED)

        reason = review_type_refusal(self.group, REVIEW_TYPE_INNOVATION_START)

        self.assertIn("已结题", str(reason))

    def test_no_refusal_when_the_type_fits(self):
        register_for_competition(self.group)

        self.assertIsNone(
            review_type_refusal(self.group, REVIEW_TYPE_COMPETITION_PROJECT)
        )

    # --- 送审服务：门槛在服务层，表单只是收窄下拉框 ------------------------

    def test_the_service_refuses_a_type_from_another_stage(self):
        with self.assertRaises(ReviewError) as caught:
            self._submit_directly(review_type=REVIEW_TYPE_INNOVATION_MIDTERM)

        self.assertIn("待开题", str(caught.exception))
        self.assertFalse(ProjectSubmission.objects.exists())

    def test_the_service_refuses_every_type_once_the_group_is_frozen(self):
        project_lifecycle.transition(self.group, project_lifecycle.EVENT_TERMINATE)

        for review_type in (
            REVIEW_TYPE_COMPETITION_PROJECT,
            REVIEW_TYPE_INNOVATION_START,
        ):
            with self.subTest(review_type=review_type):
                with self.assertRaises(ReviewError) as caught:
                    self._submit_directly(review_type=review_type)

                self.assertIn("已中止", str(caught.exception))
        self.assertFalse(ProjectSubmission.objects.exists())

    def test_the_service_refuses_a_competition_type_without_a_registration(self):
        with self.assertRaises(ReviewError) as caught:
            self._submit_directly(review_type=REVIEW_TYPE_COMPETITION_PROJECT)

        self.assertIn("没有报名任何竞赛", str(caught.exception))

    def test_the_service_rejudges_a_group_that_was_frozen_after_it_was_fetched(self):
        """调用方手里的组是快照：中止落在「取组」之后时，锁内重判要挡住。

        这条挡住的是真实可达的交错——联系人拿着管理页点提交、管理员同时在后台中止。
        先判后锁（锁后不重判）会让已中止的组拿到一轮「初审中」评审、给初审人发待办消息、
        占掉「同组同时只有一个未结束轮次」的名额。
        """
        stale_group = ProjectGroup.objects.get(pk=self.group.pk)
        project_lifecycle.transition(self.group, project_lifecycle.EVENT_TERMINATE)
        self.assertEqual(stale_group.status, project_lifecycle.PENDING_START)

        with self.assertRaises(ReviewError) as caught:
            submit_for_review(
                group=stale_group,
                submitter=self.contact,
                review_type=REVIEW_TYPE_INNOVATION_START,
                message="申请立项。",
            )

        self.assertIn("已中止", str(caught.exception))
        self.assertFalse(ProjectSubmission.objects.exists())

    def test_the_service_accepts_the_kickoff_type_a_pending_group_may_use(self):
        submission = self._submit_directly(review_type=REVIEW_TYPE_INNOVATION_START)

        self.assertEqual(submission.review_type, REVIEW_TYPE_INNOVATION_START)

    def test_the_form_only_offers_the_types_the_group_may_use(self):
        register_for_competition(self.group)

        form = SubmissionForm(group=self.group)

        self.assertEqual(
            [value for value, _label in form.fields["review_type"].choices],
            [REVIEW_TYPE_COMPETITION_PROJECT, REVIEW_TYPE_INNOVATION_START],
        )

    def test_the_form_offers_nothing_for_a_frozen_group(self):
        self._set_status(project_lifecycle.FINISHED)

        form = SubmissionForm(group=self.group)

        self.assertEqual(list(form.fields["review_type"].choices), [])

    def test_the_form_without_a_group_still_lists_every_type(self):
        """没有组上下文时（校验类用例）不收窄，免得连「没选类型」都测不出来。"""
        form = SubmissionForm()

        self.assertEqual(len(form.fields["review_type"].choices), 6)

    def test_the_manage_page_lists_only_the_types_the_group_may_use(self):
        register_for_competition(self.group)
        self.client.force_login(self.contact)

        response = self.client.get(
            reverse("projects:group_manage", args=(self.group.pk,))
        )

        choices = response.context["submit_form"].fields["review_type"].choices
        self.assertEqual(
            [value for value, _label in choices],
            [REVIEW_TYPE_COMPETITION_PROJECT, REVIEW_TYPE_INNOVATION_START],
        )

    def test_the_manage_page_hides_the_submit_form_for_a_frozen_group(self):
        self._set_status(project_lifecycle.FINISHED)
        self.client.force_login(self.contact)

        response = self.client.get(
            reverse("projects:group_manage", args=(self.group.pk,))
        )

        self.assertContains(response, "不能再申请任何评审")
        self.assertNotContains(
            response, reverse("projects:group_submit_review", args=(self.group.pk,))
        )

    def test_submitting_through_the_view_is_refused_for_the_wrong_stage(self):
        """收窄的下拉框不是门槛：手工 POST 一个此刻不能申请的类型照样被拒。"""
        self.client.force_login(self.contact)

        response = self.client.post(
            reverse("projects:group_submit_review", args=(self.group.pk,)),
            {"review_type": REVIEW_TYPE_INNOVATION_MIDTERM, "message": "越级申请。"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(ProjectSubmission.objects.exists())


class StatusAdvancementTests(ReviewTestCase):
    """一轮通过后按送审类型推进项目状态。"""

    def setUp(self):
        self.contact = make_user("advance-contact")
        self.member = make_user("advance-member")
        self.reviewer_one = make_reviewer("advance-reviewer-one")
        self.reviewer_two = make_reviewer("advance-reviewer-two")
        self.preliminary = make_preliminary_reviewer("advance-preliminary")
        self.group = make_group("推进项目组", leader=self.contact, members=[self.member])

    def _approve(self, review_type):
        """送审一轮并让全员通过，返回那一轮。"""
        submission = self._open_round(review_type=review_type)
        self._pass_preliminary(submission)
        submission.refresh_from_db()
        self._approve_round(submission)
        submission.refresh_from_db()
        self.group.refresh_from_db()
        return submission

    # --- 立项类 → 进行中 ----------------------------------------------------

    def test_innovation_start_approval_moves_the_project_into_progress(self):
        submission = self._approve(REVIEW_TYPE_INNOVATION_START)

        self.assertEqual(submission.status, ProjectSubmission.APPROVED)
        self.assertEqual(self.group.status, project_lifecycle.ACTIVE)

    def test_competition_project_approval_moves_the_project_into_progress(self):
        register_for_competition(self.group)
        make_reviewer("advance-reviewer-three")

        self._approve(REVIEW_TYPE_COMPETITION_PROJECT)

        self.assertEqual(self.group.status, project_lifecycle.ACTIVE)

    # --- 结题类 → 已结题 ----------------------------------------------------

    def test_innovation_final_approval_finishes_the_project(self):
        group_ready_for(self.group, REVIEW_TYPE_INNOVATION_FINAL)

        self._approve(REVIEW_TYPE_INNOVATION_FINAL)

        self.assertEqual(self.group.status, project_lifecycle.FINISHED)
        self.assertTrue(self.group.is_frozen)

    def test_competition_national_approval_finishes_the_project(self):
        register_for_competition(self.group)
        make_reviewer("advance-reviewer-three")
        group_ready_for(self.group, REVIEW_TYPE_COMPETITION_NATIONAL)

        self._approve(REVIEW_TYPE_COMPETITION_NATIONAL)

        self.assertEqual(self.group.status, project_lifecycle.FINISHED)

    # --- 中间环节不动状态 ---------------------------------------------------

    def test_a_midterm_round_leaves_the_status_alone(self):
        group_ready_for(self.group, REVIEW_TYPE_INNOVATION_MIDTERM)

        self._approve(REVIEW_TYPE_INNOVATION_MIDTERM)

        self.assertEqual(self.group.status, project_lifecycle.ACTIVE)

    def test_a_provincial_round_leaves_the_status_alone(self):
        register_for_competition(self.group)
        make_reviewer("advance-reviewer-three")
        group_ready_for(self.group, REVIEW_TYPE_COMPETITION_PROVINCIAL)

        self._approve(REVIEW_TYPE_COMPETITION_PROVINCIAL)

        self.assertEqual(self.group.status, project_lifecycle.ACTIVE)

    # --- 没通过就不动 -------------------------------------------------------

    def test_a_revision_request_advances_nothing(self):
        submission = self._open_round(review_type=REVIEW_TYPE_INNOVATION_START)
        self._pass_preliminary(submission)
        submission.refresh_from_db()
        for assignment in self.review_tasks(submission).all():
            from ..services import submit_verdict

            submit_verdict(
                task=assignment,
                reviewer=assignment.reviewer,
                decision=ReviewTask.REVISE,
                comment="请补数据。",
            )

        submission.refresh_from_db()
        self.group.refresh_from_db()
        self.assertEqual(submission.status, ProjectSubmission.NEEDS_REVISION)
        self.assertEqual(self.group.status, project_lifecycle.PENDING_START)

    def test_a_preliminary_bounce_advances_nothing(self):
        submission = self._open_round(review_type=REVIEW_TYPE_INNOVATION_START)
        self._pass_preliminary(
            submission, decision=ReviewTask.REVISE, comment="材料不全。"
        )

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, project_lifecycle.PENDING_START)

    # --- 一票敲定走同一条推进路径 -------------------------------------------

    def test_a_super_reviewer_override_also_advances_the_project(self):
        submission = self._open_round(review_type=REVIEW_TYPE_INNOVATION_START)
        super_reviewer = make_super_reviewer("advance-super")

        override_review(
            submission=submission,
            super_reviewer=super_reviewer,
            decision=ReviewTask.APPROVE,
            comment="直接通过。",
        )

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, project_lifecycle.ACTIVE)

    def test_a_super_reviewer_rejection_advances_nothing(self):
        submission = self._open_round(review_type=REVIEW_TYPE_INNOVATION_START)
        super_reviewer = make_super_reviewer("advance-super-reject")

        override_review(
            submission=submission,
            super_reviewer=super_reviewer,
            decision=ReviewTask.REVISE,
            comment="还不行。",
        )

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, project_lifecycle.PENDING_START)

    # --- 已中止的项目不会被结论拉回来 ---------------------------------------

    def test_a_verdict_never_revives_a_terminated_project(self):
        """管理员中止之后才出结论：状态留在「已中止」，不回「进行中」。"""
        submission = self._open_round(review_type=REVIEW_TYPE_INNOVATION_START)
        self._pass_preliminary(submission)
        submission.refresh_from_db()
        project_lifecycle.transition(self.group, project_lifecycle.EVENT_TERMINATE)

        self._approve_round(submission)

        submission.refresh_from_db()
        self.group.refresh_from_db()
        self.assertEqual(submission.status, ProjectSubmission.APPROVED)
        self.assertEqual(self.group.status, project_lifecycle.TERMINATED)
        self.assertEqual(
            self.group.status_before_termination, project_lifecycle.PENDING_START
        )

    def test_a_verdict_never_pulls_a_finished_project_back(self):
        """结题类通过后，同一轮之外的立项类结论不会把状态往回拨。

        真实的可达路径是：管理员先中止（记下「进行中」），结题类轮次此时还在评审中
        —— 结论落下时组已经不在「进行中」，推进被拒；解除中止后组回到「进行中」，
        而不是被拉回「待开题」。
        """
        submission = self._open_round(review_type=REVIEW_TYPE_INNOVATION_FINAL)
        self._pass_preliminary(submission)
        submission.refresh_from_db()
        project_lifecycle.transition(self.group, project_lifecycle.EVENT_TERMINATE)

        self._approve_round(submission)

        self.group.refresh_from_db()
        self.assertEqual(self.group.status, project_lifecycle.TERMINATED)
        self.assertEqual(
            self.group.status_before_termination, project_lifecycle.ACTIVE
        )
        # 解除中止回到「进行中」，没有被这轮结题结论推到「已结题」——结论落下的那一刻
        # 组不在允许的出发状态，推进被跳过且不可重放。
        project_lifecycle.transition(self.group, project_lifecycle.EVENT_RESUME)
        self.assertEqual(self.group.status, project_lifecycle.ACTIVE)

    def test_a_full_run_walks_the_whole_lifecycle(self):
        """立项 → 中期 → 结题，三轮走完四个状态里的三个。"""
        self._approve(REVIEW_TYPE_INNOVATION_START)
        self.assertEqual(self.group.status, project_lifecycle.ACTIVE)

        self._approve(REVIEW_TYPE_INNOVATION_MIDTERM)
        self.assertEqual(self.group.status, project_lifecycle.ACTIVE)

        self._approve(REVIEW_TYPE_INNOVATION_FINAL)
        self.assertEqual(self.group.status, project_lifecycle.FINISHED)

        # 结题之后一类也申请不了（直调服务：基类那条辅助会先试着把状态推回去）。
        with self.assertRaises(ReviewError) as caught:
            self._submit_directly(review_type=REVIEW_TYPE_INNOVATION_MIDTERM)
        self.assertIn("已结题", str(caught.exception))

    def test_advancing_logs_which_event_it_applied(self):
        """推进与「推不动」都留日志：排查时看得出结论有没有影响项目状态。"""
        with self.assertLogs("reviews.services", level="INFO") as logs:
            self._approve(REVIEW_TYPE_INNOVATION_START)

        self.assertTrue(
            any("project_status_advanced" in line for line in logs.output),
            logs.output,
        )

    def test_a_blocked_advancement_logs_that_it_kept_the_status(self):
        submission = self._open_round(review_type=REVIEW_TYPE_INNOVATION_START)
        self._pass_preliminary(submission)
        submission.refresh_from_db()
        project_lifecycle.transition(self.group, project_lifecycle.EVENT_TERMINATE)

        with self.assertLogs("reviews.services", level="INFO") as logs:
            self._approve_round(submission)

        self.assertTrue(
            any("project_status_kept" in line for line in logs.output),
            logs.output,
        )
