"""按已通过的评审轮次回填存量项目组的项目状态。

新字段默认「待开题」，但升级前就存在的项目组多半已经走过立项甚至结题评审——
那些结论躺在 ``reviews.ProjectSubmission`` 里，得把它们折算成状态，否则所有老组
都会停在「待开题」，既不能送审也不符合事实。

折算口径与运行时的迁移表一致（``projects.lifecycle``）：**按轮次顺序重放**——
立项类（竞赛立项／大创立项）通过把「待开题」推到「进行中」，结题类（竞赛国赛／
大创结题）通过把「进行中」推到「已结题」。顺序是必要的：只看「有没有结题类通过」
会把从没立项的组直接判成已结题。

刻意不用运行时模型与迁移表：迁移要冻结写下它这一天的行为，而
``projects.lifecycle`` 会随代码演进。轮次类型取字面量正是为此。

``review_type`` 为空的老轮次（送审类型出现之前）不参与折算——它们推不出状态。
反向迁移把两格清回「待开题」，因为那时这两格即将被移除。
"""

from django.db import migrations


#: 与 reviews.models.REVIEW_TYPE_* 逐字相同；改类型取值时要一并核对这里。
START_TYPES = ("competition_project", "innovation_start")
FINISH_TYPES = ("competition_national", "innovation_final")

PENDING_START = "pending_start"
ACTIVE = "active"
FINISHED = "finished"


def backfill_status(apps, schema_editor):
    ProjectGroup = apps.get_model("projects", "ProjectGroup")
    ProjectSubmission = apps.get_model("reviews", "ProjectSubmission")

    approved = (
        ProjectSubmission.objects.filter(status="approved", review_type__gt="")
        .values_list("group_id", "review_type")
        .order_by("group_id", "round", "id")
    )
    statuses = {}
    for group_id, review_type in approved:
        status = statuses.get(group_id, PENDING_START)
        if status == PENDING_START and review_type in START_TYPES:
            statuses[group_id] = ACTIVE
        elif status == ACTIVE and review_type in FINISH_TYPES:
            statuses[group_id] = FINISHED

    for group_id, status in statuses.items():
        ProjectGroup.objects.filter(pk=group_id).update(status=status)


def reset_status(apps, schema_editor):
    ProjectGroup = apps.get_model("projects", "ProjectGroup")
    ProjectGroup.objects.update(status=PENDING_START, status_before_termination="")


class Migration(migrations.Migration):

    dependencies = [
        ("projects", "0013_projectgroup_status_and_more"),
        ("reviews", "0015_drop_stale_archived_proposal_permissions"),
    ]

    operations = [
        migrations.RunPython(backfill_status, reset_status),
    ]
