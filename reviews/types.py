"""项目组此刻能申请哪些评审类型——状态与竞赛报名共同决定。

唯一判定点：送审服务拿它做门槛，送审表单拿它收窄下拉框，页面拿它说明「为什么
现在只能送这几类」。三处问同一处，别处不再各写一份。

规则按项目组的生命周期状态分段（``projects.lifecycle``）：

* **待开题**：只能申请立项类（竞赛立项、大创立项）；没报名任何竞赛时只剩大创立项。
* **进行中**：只能申请过程类（竞赛省赛、竞赛国赛、大创中期、大创结题）；没报名
  任何竞赛时只剩大创中期、大创结题。
* **已结题／已中止**：一类也不能申请（业务功能整体冻结）。

「有没有报名竞赛」只看 ``competition_registrations`` 有没有行，与竞赛是否还在报名期
无关——与送审原本那条校验同口径。
"""

from django.utils.translation import gettext_lazy as _

from projects import lifecycle as project_lifecycle

from .models import (
    COMPETITION_REVIEW_TYPES,
    REVIEW_TYPE_CHOICES,
    REVIEW_TYPE_COMPETITION_NATIONAL,
    REVIEW_TYPE_COMPETITION_PROJECT,
    REVIEW_TYPE_COMPETITION_PROVINCIAL,
    REVIEW_TYPE_INNOVATION_FINAL,
    REVIEW_TYPE_INNOVATION_MIDTERM,
    REVIEW_TYPE_INNOVATION_START,
)


#: 每种送审类型要求项目组处在哪个生命周期状态。**类型与项目阶段因此一一对应**，
#: 「哪些状态能申请哪些类型」是这张表的一个视图（:data:`_TYPES_BY_STATUS`），
#: 送审表单、页面与测试夹具都从这里取，不会各写一份规则。
REQUIRED_STATUS = {
    REVIEW_TYPE_COMPETITION_PROJECT: project_lifecycle.PENDING_START,
    REVIEW_TYPE_INNOVATION_START: project_lifecycle.PENDING_START,
    REVIEW_TYPE_COMPETITION_PROVINCIAL: project_lifecycle.ACTIVE,
    REVIEW_TYPE_COMPETITION_NATIONAL: project_lifecycle.ACTIVE,
    REVIEW_TYPE_INNOVATION_MIDTERM: project_lifecycle.ACTIVE,
    REVIEW_TYPE_INNOVATION_FINAL: project_lifecycle.ACTIVE,
}

#: 每个状态下允许申请的评审类型，由 :data:`REQUIRED_STATUS` 导出；顺序沿用
#: ``REVIEW_TYPE_CHOICES``。未列出的状态（已结题／已中止）没有可申请的类型。
_TYPES_BY_STATUS = {
    status: tuple(
        value
        for value, _label in REVIEW_TYPE_CHOICES
        if REQUIRED_STATUS[value] == status
    )
    for status in (project_lifecycle.PENDING_START, project_lifecycle.ACTIVE)
}


def _labels(review_types):
    """类型取值 → ``(取值, 标签)``，顺序沿用 ``REVIEW_TYPE_CHOICES``。"""
    allowed = set(review_types)
    return [
        (value, label) for value, label in REVIEW_TYPE_CHOICES if value in allowed
    ]


def type_list_text(review_types):
    """把几个评审类型的名字拼成一句话里的列表，**分隔符跟着界面语言走**。

    标签是惰性译文、``join`` 要的是 str，而分隔符本身也是文案：中文用顿号「、」，
    英文用 ``", "``——写死顿号会让英文页面上出现 ``A、B、C`` 这种中文标点。
    分隔符自己过一遍 ``gettext``，译文写在 ``.po`` 里；在函数体内取值，语言已经定了
    （见 ``docs/术语表.md`` 的「惰性译文」）。
    """
    return str(_("、")).join(
        str(label) for _value, label in _labels(review_types)
    )


def allowed_review_types(group):
    """这个项目组此刻能申请的评审类型：``[(取值, 标签), …]``，按 choices 的顺序。

    冻结状态下返回空列表——页面与表单因此不需要再各判一次「是不是已结题／已中止」。
    """
    allowed = _TYPES_BY_STATUS.get(group.status, ())
    if not allowed:
        return []
    if not group.competition_registrations.exists():
        allowed = [value for value in allowed if value not in COMPETITION_REVIEW_TYPES]
    return _labels(allowed)


def allowed_review_type_values(group):
    """:func:`allowed_review_types` 的取值部分，给校验与表单用。"""
    return [value for value, _label in allowed_review_types(group)]


def review_type_refusal(group, review_type):
    """这个项目组此刻不能申请该类型时给用户看的那句话；可以则返回 ``None``。

    三种拒绝各有各的话：状态已冻结、状态与类型不匹配、竞赛类但没报名。
    """
    if group.is_frozen:
        return _("该项目组状态为「%(status)s」，不能再申请任何评审。") % {
            "status": group.get_status_display()
        }
    by_status = _TYPES_BY_STATUS.get(group.status, ())
    if review_type not in by_status:
        return _(
            "项目状态为「%(status)s」时只能申请：%(types)s。"
        ) % {
            "status": group.get_status_display(),
            "types": type_list_text(by_status),
        }
    if (
        review_type in COMPETITION_REVIEW_TYPES
        and not group.competition_registrations.exists()
    ):
        return _("本组还没有报名任何竞赛，不能提交竞赛类评审；请先在竞赛页报名后再提交。")
    return None
