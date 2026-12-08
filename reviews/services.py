"""Transactional project-materials review operations.

Reviewer assignment, verdict aggregation and archiving live here so the rules
"a round needs as many reviewers as its type demands" and "every reviewer must
approve" each have exactly one implementation.

A round has two stages, and both are :class:`~reviews.models.ReviewTask` rows
distinguished by ``stage``: one 初审人 gets the materials first, and their 通过
opens the review stage with the reviewers they named (:func:`_open_review_stage`).
Everything that is not stage-specific — who may hold a task, what a task may do
next, how a verdict is recorded — is therefore written once
(:func:`submit_verdict`) and parameterised by :data:`reviews.lifecycle.STAGES`.

本模块只放写命令（改状态、写任务、留审计）。候选名单与初审抽取在 :mod:`reviews.draw`，
只读的计数与策略在 :mod:`reviews.selectors`——它们过去都挤在这里，819 行里
真正写库的不到一半。
"""

import logging
import os
from typing import NamedTuple

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.audit import record_audit
from notices import services as notices_services
from projects import lifecycle as project_lifecycle
from projects.models import ProjectGroup

from . import lifecycle

# 候选名单与只读查询已分别搬到 draw / selectors，但各调用方（views、panels、
# forms、admin、accounts.signals 以及各测试模块）一直从本模块取这些名字，
# 所以照旧转出，import 路径不变。
from .draw import draw_tasks, eligible_holders, ensure_pool
from .exceptions import ReviewError
from .permissions import qualifies_for_stage
from .types import review_type_refusal
from .selectors import (
    # PendingTasks / pending_task_summary 在本模块内没用到，但**用例从这里导入**
    # （`reviews.tests` 的几个模块写的是 `from reviews.services import …`）——
    # 别当死 import 删掉，删了会让那三个测试模块整个收集失败。
    PendingTasks,
    can_override_review,
    override_blocker,
    pending_task_summary,
)

from .models import (
    LIFECYCLE_EVENT_ON_APPROVAL,
    REVIEWER_QUOTA,
    ArchivedReply,
    ReviewTask,
    ProjectSubmission,
)


logger = logging.getLogger(__name__)

User = get_user_model()


def _advance(submission, event, *, at=None):
    """把这一轮推到事件的落点；不允许时用事件自带的那句话拒绝。

    状态怎么走由 :mod:`reviews.lifecycle` 的迁移表说了算，这里只负责把「给用户
    看的话」翻译成 :class:`ReviewError`——lifecycle 不认识这个异常，两边互不 import。
    """
    reason = lifecycle.transition_refusal(submission, event)
    if reason:
        raise ReviewError(reason)
    return lifecycle.transition(submission, event, at=at)


def submit_for_review(*, group, submitter, review_type, message="", request=None):
    """Open a new review round and hand it to one 初审人.

    The round starts in 初审中 with no reviewers: the 初审人 specifies who
    reviews it when they pass it through (:func:`_open_review_stage`), so
    materials that are not ready never occupies the panel.

    The reviewers themselves are *not* reserved here, but the round is only
    opened if the pool could fill the quota right now. Otherwise a club that has
    not granted 评审资格 to enough accounts yet would open a round nobody can
    advance: the group cannot submit again (single-open-round rule) and the
    初审人 cannot pass it, leaving administrator intervention or a super
    reviewer's override as the only way out.
    """
    if review_type not in REVIEWER_QUOTA:
        raise ReviewError(_("请选择评审类型。"))
    if not group.materials:
        raise ReviewError(_("请先上传项目资料，再提交审核。"))

    with transaction.atomic():
        # Lock the group: without it, two submissions for the same group could
        # both pass the open-round check below and both compute the same next
        # round number, colliding on the (group, round) constraint.
        locked_group = ProjectGroup.objects.select_for_update().get(pk=group.pk)
        # 「这个组此刻能不能申请这一类」只有一处判定（reviews.types），但必须在**锁内**
        # 对锁住的那一行判：调用方传进来的 group 是锁之前取的，管理员的中止可能正好落在
        # 「取组」与「开轮」之间——锁后不重判就等于给已中止／已结题的组开出一轮评审。
        reason = review_type_refusal(locked_group, review_type)
        if reason:
            raise ReviewError(reason)
        open_round = (
            group.submissions.filter(status__in=ProjectSubmission.OPEN_STATUSES)
            .order_by("round")
            .first()
        )
        if open_round is not None:
            raise ReviewError(
                _("第 %(round)s 轮评审尚未结束，请等本轮出结论后再提交下一轮。")
                % {"round": open_round.round}
            )

        preliminary_reviewer = draw_tasks(
            stage=lifecycle.STAGE_PRELIMINARY,
            group=group,
            submitter=submitter,
            count=1,
        )[0]
        # Capacity check only — nothing is drawn yet. The round's own 初审人 is
        # excluded because the later draw excludes them too: a 初审人 who is
        # also a reviewer does not get to fill one of the round's seats.
        ensure_pool(
            candidates=eligible_holders(
                stage=lifecycle.STAGE_REVIEW, group=group, submitter=submitter
            ).exclude(pk=preliminary_reviewer.pk),
            count=REVIEWER_QUOTA[review_type],
            label=lifecycle.STAGES[lifecycle.STAGE_REVIEW].holder_label,
            stage=lifecycle.STAGE_REVIEW,
            hint=_("无法提交审核。"),
        )
        last = group.submissions.order_by("-round").first()
        round_number = (last.round + 1) if last else 1
        submission = ProjectSubmission.objects.create(
            group=group,
            round=round_number,
            review_type=review_type,
            message=message,
            submitted_by=submitter,
        )
        ReviewTask.objects.create(
            submission=submission,
            stage=ReviewTask.PRELIMINARY,
            reviewer=preliminary_reviewer,
        )
        # 提醒归「我的消息」：给初审人写一条待办消息（评审页只负责列任务）。
        notices_services.notify_preliminary_task(
            submission=submission, reviewer=preliminary_reviewer
        )

    record_audit(
        action="reviews.submission.create",
        user=submitter,
        target=submission,
        detail={
            "group_id": group.pk,
            "round": round_number,
            "review_type": review_type,
            "preliminary_reviewer_id": preliminary_reviewer.pk,
        },
        request=request,
    )
    logger.info(
        "reviews.submission.create group_id=%s submission_id=%s round=%s review_type=%s preliminary_reviewer=%s submitter=%s",
        group.pk,
        submission.pk,
        round_number,
        review_type,
        preliminary_reviewer.pk,
        submitter.get_username(),
        extra={"request_id": getattr(request, "request_id", "-")},
    )
    return submission


def _archive_replies(submission):
    """Copy every reply archive of an approved round into the archive.

    Reviewers who answered with text only leave no row: an archive entry
    without a file would carry no information. ``get_or_create`` plus the
    uniqueness on ``source_task`` keeps a retried aggregation idempotent.
    """
    replies = submission.tasks.filter(
        status=ReviewTask.COMPLETED,
        decision=ReviewTask.APPROVE,
    ).exclude(reply_file="")
    archived_count = 0
    for assignment in replies:
        archived, created = ArchivedReply.objects.get_or_create(
            source_task=assignment,
            defaults={"group": submission.group, "submission": submission},
        )
        if not created:
            continue
        archived.file.save(
            os.path.basename(assignment.reply_file.name),
            assignment.reply_file,
            save=True,
        )
        archived_count += 1
    if archived_count:
        logger.info(
            "reviews.reply.archive submission_id=%s group_id=%s count=%s",
            submission.pk,
            submission.group_id,
            archived_count,
        )


def _notify_result_if_settled(submission):
    """轮次一旦有结论，给项目组联系人写一条结果消息；还在进行中就不写。

    幂等由 ``notify_review_result`` 的 get_or_create 保证——同一轮不会攒出
    第二条结果。
    """
    if submission.status in (
        ProjectSubmission.APPROVED,
        ProjectSubmission.NEEDS_REVISION,
    ):
        notices_services.notify_review_result(submission=submission)


def _advance_project_status(submission):
    """一轮通过后，按送审类型推进项目组的生命周期状态。

    「哪一类通过推进一步」由 :data:`reviews.models.LIFECYCLE_EVENT_ON_APPROVAL`
    给出，「能不能推」仍归 :mod:`projects.lifecycle` 的迁移表。推进是顺路做的：
    此刻组已经不在允许的出发状态（被管理员中止，或这一段此前已经走过）就什么
    都不做——评审结论不该把已中止的项目拉回「进行中」，也不该把状态往回拨。

    锁住组行再读状态：管理员的中止／解除中止改的是同一格，交错执行会算出「按
    旧状态推进」的结果。锁顺序是 submission → task → group，与
    :func:`submit_for_review` 的 group → 新行不构成环（那边不锁既有轮次）。
    """
    event = LIFECYCLE_EVENT_ON_APPROVAL.get(submission.review_type)
    if event is None:
        return None
    group = ProjectGroup.objects.select_for_update().get(pk=submission.group_id)
    reason = project_lifecycle.transition_refusal(group, event)
    if reason:
        logger.info(
            "reviews.submission.project_status_kept submission_id=%s group_id=%s status=%s event=%s",
            submission.pk,
            group.pk,
            group.status,
            event,
        )
        return None
    previous_status = group.status
    project_lifecycle.transition(group, event)
    logger.info(
        "reviews.submission.project_status_advanced submission_id=%s group_id=%s event=%s previous_status=%s status=%s",
        submission.pk,
        group.pk,
        event,
        previous_status,
        group.status,
    )
    return group


def _settle_submission(submission):
    """Aggregate verdicts once every assignment is in, then archive if approved.

    The caller must already hold the submission row lock (see
    :func:`complete_review`): this reads the round's *other* assignments, so the
    parent row — not the reviewer's own assignment — is what serialises
    concurrent verdicts. A round that already reached a verdict is left alone,
    which also makes the archiving below idempotent — the guard that keeps a vote
    from being recorded on a decided round lives in :func:`complete_review`, so
    reaching here with anything but 评审中 means "nothing left to aggregate".
    """
    if submission.status != ProjectSubmission.PENDING:
        return submission
    if submission.tasks.filter(status=ReviewTask.PENDING).exists():
        return submission

    has_revision_request = submission.tasks.filter(
        decision=ReviewTask.REVISE
    ).exists()
    lifecycle.transition(
        submission,
        lifecycle.REVIEWS_REVISED if has_revision_request else lifecycle.REVIEWS_APPROVED,
    )

    if submission.status == ProjectSubmission.APPROVED:
        _archive_replies(submission)
        _advance_project_status(submission)
    return submission


def submit_verdict(
    *,
    task,
    reviewer,
    decision,
    comment,
    reply_file=None,
    reviewer_ids=None,
    request=None,
):
    """交一张任务卡：写下结论，并让这一轮该发生的后续发生。

    两道关共用这一条路径——「是不是分配给你的、结论合不合法、这张卡还能不能交、
    轮次还停不停止在这一关」这些校验、加锁顺序（submission → task）、审计与日志
    的形状全都相同，差别只在交完之后：

    * 初审**通过** → 用初审人指定的 ``reviewer_ids`` 建评审任务，轮次转入评审
      （:func:`_open_review_stage`）；
    * 初审**打回** → 本轮结束，项目组改稿后再送新一轮；
    * 评审**交卷** → 尝试汇总本轮（:func:`_settle_submission`），全员通过才算通过。

    评审回复只有评审阶段接收：初审给的是理由，不是稿子（表单也不给这个字段）。
    ``reviewer_ids`` 只在初审通过时有意义；评审那一侧传了也不读。
    """
    stage = task.stage
    rules = lifecycle.STAGES[stage]
    if task.reviewer_id != reviewer.pk:
        raise ReviewError(_("这不是分配给你的%(stage)s任务。") % {"stage": rules.label})
    if decision not in dict(ReviewTask.DECISION_CHOICES):
        raise ReviewError(_("请选择%(stage)s决定。") % {"stage": rules.label})

    with transaction.atomic():
        # Lock the parent row first. The aggregation in _settle_submission reads
        # the round's other tasks, so locking only this one would let two people
        # finishing at the same time each see the other as still pending — and
        # leave the round stuck at 评审中 forever. Lock order is always
        # submission → task.
        submission = ProjectSubmission.objects.select_for_update().get(
            pk=task.submission_id
        )
        locked = (
            ReviewTask.objects.select_for_update()
            .select_related("submission__group", "submission__submitted_by")
            .get(pk=task.pk)
        )
        # Any non-pending state is final: COMPLETED means this holder has already
        # answered, RELEASED means a super reviewer settled the round first.
        # Without this guard a released task could be revived into the record
        # after the round was decided.
        if locked.status != ReviewTask.PENDING:
            raise ReviewError(
                _("该%(stage)s任务已经处理过了，无法再次提交。") % {"stage": rules.label}
            )
        # 轮次必须还停在这道关上，否则这一票会写进一条已经走过的轮次。
        reason = lifecycle.open_stage_refusal(submission, stage)
        if reason:
            raise ReviewError(reason)

        now = timezone.now()
        locked.status = ReviewTask.COMPLETED
        locked.decision = decision
        locked.comment = comment
        locked.completed_at = now
        update_fields = ["status", "decision", "comment", "completed_at"]
        if stage == ReviewTask.REVIEW and reply_file is not None:
            locked.reply_file = reply_file
            update_fields.append("reply_file")
        locked.save(update_fields=update_fields)

        # 这张卡交掉了：对应的「待办」消息撤掉——消息只负责「有事等你」，
        # 历史归评审页（已完成／已释放都在那里列着）。
        notices_services.clear_review_task_messages(
            submission=submission, reviewer=reviewer
        )

        drawn = []
        if stage == ReviewTask.PRELIMINARY:
            if decision == ReviewTask.APPROVE:
                drawn = _open_review_stage(
                    submission, reviewer_ids=reviewer_ids
                )
            else:
                _advance(submission, lifecycle.PRELIMINARY_REVISED, at=now)
        else:
            _settle_submission(submission)
        _notify_result_if_settled(submission)

    record_audit(
        action=rules.submit_action,
        user=reviewer,
        target=locked,
        detail={
            "submission_id": locked.submission_id,
            "stage": stage,
            "decision": decision,
            "submission_status": submission.status,
            "reply": reply_file is not None,
            # 初审通过时一并记下指定的评审人（名单本身就是这一刻的结果）。
            "reviewer_ids": [user.pk for user in drawn],
        },
        request=request,
    )
    logger.info(
        "%s task_id=%s submission_id=%s stage=%s decision=%s submission_status=%s reply=%s reviewer=%s",
        rules.submit_action,
        locked.pk,
        locked.submission_id,
        stage,
        decision,
        submission.status,
        reply_file is not None,
        reviewer.get_username(),
        extra={"request_id": getattr(request, "request_id", "-")},
    )
    return locked


def _open_review_stage(submission, *, reviewer_ids=None):
    """初审通过：轮次转「评审中」，并给初审人指定的评审人建任务。

    名单与抽签共用 :func:`reviews.draw.eligible_holders`：资格、接单开关、利益
    冲突与「一人一轮一席」都在同一个地方排除，指定因此绕不过任何一条既有规则。
    校验与状态迁移在同一事务里：只要有一个名字不合格就整次回滚——结论不落库、
    初审任务仍待处理，初审人可以在补齐人数后原地重试。
    """
    required = submission.required_reviewers
    try:
        ids = list(dict.fromkeys(int(pk) for pk in (reviewer_ids or ())))
    except (TypeError, ValueError):
        raise ReviewError(_("所选评审人无效，请重新指定。"))
    # 主键是 64 位有符号整数：超出范围的值会让数据库绑定层直接抛 OverflowError／
    # DataError（500），而不是像「查不到」那样走到下面的候选复核。
    if any(pk < 1 or pk > 2**63 - 1 for pk in ids):
        raise ReviewError(_("所选评审人无效，请重新指定。"))
    pool = eligible_holders(
        stage=lifecycle.STAGE_REVIEW,
        group=submission.group,
        submitter=submission.submitted_by,
        submission=submission,
    )
    ensure_pool(
        candidates=pool,
        count=required,
        label=lifecycle.STAGES[lifecycle.STAGE_REVIEW].holder_label,
        stage=lifecycle.STAGE_REVIEW,
        hint=_("无法通过初审，请稍后重试或联系管理员补充评审人。"),
    )
    if len(ids) != required:
        raise ReviewError(_("请指定 %(count)s 名评审人。") % {"count": required})
    candidates = {
        user.pk: user for user in pool.filter(pk__in=ids)
    }
    if len(candidates) != required:
        raise ReviewError(
            _(
                "所选评审人中有不可用的人选"
                "（可能没有资格、已暂停接单，或已在本轮持有任务）。"
            )
        )
    _advance(submission, lifecycle.PRELIMINARY_APPROVED)
    reviewers = [candidates[pk] for pk in ids]
    for reviewer_user in reviewers:
        ReviewTask.objects.create(
            submission=submission,
            stage=ReviewTask.REVIEW,
            reviewer=reviewer_user,
        )
        notices_services.notify_review_task(
            submission=submission, reviewer=reviewer_user
        )
    return reviewers


def override_review(
    *,
    submission,
    super_reviewer,
    decision,
    comment,
    reply_file=None,
    request=None,
):
    """Settle a round outright with a super reviewer's single vote.

    This deliberately does **not** go through :func:`_settle_submission`. That
    aggregation answers "did every reviewer approve?", so an earlier 需修改 from
    an ordinary reviewer would overrule the super reviewer — which is precisely
    the decision this path exists to make. The verdict is written directly and
    the reviewers still waiting are released.
    """
    if decision not in dict(ReviewTask.DECISION_CHOICES):
        raise ReviewError(_("请选择评审决定。"))

    with transaction.atomic():
        locked = ProjectSubmission.objects.select_for_update().get(pk=submission.pk)
        blocker = override_blocker(submission=locked, user=super_reviewer)
        if blocker:
            raise ReviewError(_("无法行使超级评审权：%(reason)s。") % {"reason": blocker})

        now = timezone.now()
        ReviewTask.objects.create(
            submission=locked,
            stage=ReviewTask.REVIEW,
            reviewer=super_reviewer,
            status=ReviewTask.COMPLETED,
            decision=decision,
            comment=comment,
            reply_file=reply_file or "",
            completed_at=now,
            is_override=True,
        )
        # 等待中的所有任务一起放掉——两道关都算，本轮不再需要它们。已完成的行
        # 原样保留：它们的结论是历史。（在初审中敲定时，等待的只有那一条初审。）
        released = locked.tasks.filter(status=ReviewTask.PENDING).update(
            status=ReviewTask.RELEASED
        )

        lifecycle.transition(
            locked,
            lifecycle.OVERRIDE_APPROVED
            if decision == ReviewTask.APPROVE
            else lifecycle.OVERRIDE_REVISED,
            at=now,
        )

        if locked.status == ProjectSubmission.APPROVED:
            _archive_replies(locked)
            _advance_project_status(locked)

        # 一票定论：等待中的任务刚被释放，他们的「待办」消息一并撤掉；
        # 结论给项目组联系人写一条结果。
        notices_services.clear_review_task_messages(submission=locked)
        notices_services.notify_review_result(submission=locked)

    record_audit(
        action="reviews.submission.override",
        user=super_reviewer,
        target=locked,
        detail={
            "submission_id": locked.pk,
            "decision": decision,
            "released": released,
        },
        request=request,
    )
    logger.info(
        "reviews.submission.override submission_id=%s decision=%s released=%s actor=%s",
        locked.pk,
        decision,
        released,
        super_reviewer.get_username(),
        extra={"request_id": getattr(request, "request_id", "-")},
    )
    return locked


def reassign_task(*, task, new_reviewer, actor, request=None):
    """把一张还没交的任务卡换个人——管理员侧的补救路径。

    两道关共用这一条：规则完全相同（原地换人、一轮一人一席、不重新判结论、不触碰
    归档），只有措辞按阶段从 :data:`lifecycle.STAGES` 取。这是评审人／初审人失联，
    或事后发现其与本项目组有利益冲突时**唯一**的补救路径——没有它，该轮会永久停在
    「评审中」或「初审中」。

    Only a pending task on a round that has not moved past its stage may be
    swapped. Once the round moves on, the row records who decided — swapping the
    holder would re-attribute that decision (and its comment and reply archive)
    to somebody who never made it.
    """
    rules = lifecycle.STAGES[task.stage]
    with transaction.atomic():
        # Same lock order as submit_verdict (submission → task): someone
        # answering concurrently would settle the round, after which reassigning
        # it would no longer be sound.
        submission = ProjectSubmission.objects.select_for_update().get(
            pk=task.submission_id
        )
        locked = (
            ReviewTask.objects.select_for_update()
            .select_related("submission__group", "submission__submitted_by")
            .get(pk=task.pk)
        )
        if locked.status != ReviewTask.PENDING:
            raise ReviewError(rules.swap_not_pending)
        if not lifecycle.stage_is_open(submission, locked.stage):
            raise ReviewError(rules.swap_phase)
        if locked.reviewer_id == new_reviewer.pk:
            raise ReviewError(_("%(role)s没有变化。") % {"role": rules.holder_label})
        # The admin form limits the choices already; these checks are what make
        # the rule hold for any other caller too.
        if new_reviewer.pk == submission.submitted_by_id:
            raise ReviewError(_("提交人不能%(stage)s自己的项目资料。") % {"stage": rules.label})
        if submission.group.members.filter(pk=new_reviewer.pk).exists():
            raise ReviewError(_("该项目组成员不能%(stage)s本组的项目资料。") % {"stage": rules.label})
        # 一人一轮一席：他要是已经持有本轮的（任何一条）任务，换过去就破了这条
        # 不变式——同一条检查对两道关都成立，文案取自 StageRules。
        if (
            submission.tasks.filter(reviewer=new_reviewer)
            .exclude(pk=locked.pk)
            .exists()
        ):
            raise ReviewError(rules.swap_holds)
        if not eligible_holders(
            stage=locked.stage,
            group=submission.group,
            submitter=submission.submitted_by,
            submission=submission,
        ).filter(pk=new_reviewer.pk).exists():
            raise ReviewError(
                _(
                    "该账号当前不能接手本轮的%(stage)s"
                    "（可能没有资格、关掉了接单开关，或已在本轮持有任务）。"
                )
                % {"stage": rules.label}
            )

        previous_reviewer = locked.reviewer
        previous_reviewer_id = locked.reviewer_id
        locked.reviewer = new_reviewer
        locked.save(update_fields=["reviewer"])

        # 任务换了人：原持有人的「待办」消息撤掉，给新持有人写一条对应的
        # （改派回来的场景由 _create_task_message 的 get_or_create 兜住）。
        notices_services.clear_review_task_messages(
            submission=submission, reviewer=previous_reviewer
        )
        if locked.stage == ReviewTask.PRELIMINARY:
            notices_services.notify_preliminary_task(
                submission=submission, reviewer=new_reviewer
            )
        else:
            notices_services.notify_review_task(
                submission=submission, reviewer=new_reviewer
            )

    record_audit(
        action=rules.reassign_action,
        user=actor,
        target=locked,
        detail={
            "submission_id": locked.submission_id,
            "stage": locked.stage,
            "from_reviewer_id": previous_reviewer_id,
            "to_reviewer_id": new_reviewer.pk,
        },
        request=request,
    )
    logger.info(
        "%s task_id=%s submission_id=%s stage=%s from_reviewer_id=%s to_reviewer_id=%s actor=%s",
        rules.reassign_action,
        locked.pk,
        locked.submission_id,
        locked.stage,
        previous_reviewer_id,
        new_reviewer.pk,
        actor.get_username(),
        extra={"request_id": getattr(request, "request_id", "-")},
    )
    return locked


def set_reviewer_availability(*, reviewer, stage, receives, actor, request=None):
    """打开／关闭某一道关的「接单开关」，返回是否真的改动了。

    开关与资格是两件事：关掉它不撤资格、不影响手上已有的任务，只是这个人不再出现在
    初审抽取、评审人指定与改派候选里（见 :func:`reviews.draw.eligible_holders`）。

    两条规则：

    * **手上还有这一道关的未完成任务时关不掉**——先交掉，或让管理员改派走。这条
      只在「关」的方向上判；打开任何时候都可以。
    * 取值本来就一样时是 **no-op**，不留审计（与 ``accounts.services.set_qualification``
      同款口径：审计记的是「谁真正动过什么」）。

    ``actor`` 是本人或代做的管理员（谁能替谁做由调用方把关：成员中心只给自己开，
    后台动作限 ``change`` 权限）。跨应用调用方请看本模块的 README。

    What it does *not* do: 不写 ``ReviewTask``、不碰 ``is_reviewer`` /
    ``is_preliminary_reviewer``。两条都不需要「恢复」——开关一直存在，随时可以
    再打开。
    """
    rules = lifecycle.STAGES.get(stage)
    if rules is None:
        raise ReviewError(_("不认识的评审环节：%(stage)s。") % {"stage": stage})
    if not qualifies_for_stage(reviewer, stage):
        raise ReviewError(
            _("该账号没有%(role)s资格，没有可开关的接单状态。")
            % {"role": rules.holder_label}
        )

    pending = ReviewTask.objects.filter(
        reviewer=reviewer, stage=stage, status=ReviewTask.PENDING
    ).count()
    if not receives and pending:
        raise ReviewError(
            _("手上还有 %(count)s 件未完成的%(stage)s任务，交掉或改派走之后才能关闭。")
            % {"count": pending, "stage": rules.label}
        )

    field = rules.receives
    with transaction.atomic():
        locked = User.objects.select_for_update().get(pk=reviewer.pk)
        if getattr(locked, field) == receives:
            return False
        setattr(locked, field, receives)
        locked.save(update_fields=[field])

    record_audit(
        action="reviews.availability.open" if receives else "reviews.availability.close",
        user=actor,
        target=reviewer,
        detail={"reviewer_id": reviewer.pk, "stage": stage, "pending_tasks": pending},
        request=request,
    )
    logger.info(
        "reviews.availability.set reviewer_id=%s stage=%s receives=%s pending=%s actor=%s",
        reviewer.pk,
        stage,
        receives,
        pending,
        actor.get_username(),
        extra={"request_id": getattr(request, "request_id", "-")},
    )
    return True


class AvailabilityBatchResult(NamedTuple):
    """一次批量开关的结果，**按人计数、五种结局互斥**——同一个人只出现在一格。

    逐环节的结果（改了／被挡下／本来就是）会落在同一个人身上，堆成「已改 N 人」
    加「M 人未暂停」两句就会自相矛盾（那个人确实关掉了一关）。所以粒度收到人：
    改了一部分的人单独报，不混进任何一个极端。
    """

    changed: int = 0  # 该关／该开的环节都改成了
    partly: int = 0  # 改了一部分：另一些环节因手上有未完成任务没改成
    blocked: int = 0  # 一个环节也没改成，全因手上有未完成任务
    unchanged: int = 0  # 本来就是目标状态（重复点一次批量动作会落到这里）
    skipped: int = 0  # 没有这两道关的资格，什么也没做


def set_availability_for_users(*, users, receives, actor, request=None):
    """后台批量动作：替一批人开关两道关的接单状态。

    逐人逐环节调用 :func:`set_reviewer_availability`（审计因此仍是每人每条各一行），
    再把结果按**人**收成 :class:`AvailabilityBatchResult`——调用方据此给人一句不会
    自相矛盾的汇总，也不会把「没有资格、跳过」的人悄悄咽掉。
    """
    counts = {field: 0 for field in AvailabilityBatchResult._fields}
    for user in users:
        stages = [s for s in lifecycle.STAGES if qualifies_for_stage(user, s)]
        if not stages:
            counts["skipped"] += 1
            continue
        changed = refused = 0
        for stage in stages:
            try:
                if set_reviewer_availability(
                    reviewer=user,
                    stage=stage,
                    receives=receives,
                    actor=actor,
                    request=request,
                ):
                    changed += 1
            except ReviewError:
                refused += 1
        if changed and refused:
            counts["partly"] += 1
        elif refused:
            counts["blocked"] += 1
        elif changed:
            counts["changed"] += 1
        else:
            counts["unchanged"] += 1
    return AvailabilityBatchResult(**counts)
