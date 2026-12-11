"""项目组的生命周期：四个状态、迁移表，以及「哪些状态算冻结」。

与 :mod:`reviews.lifecycle` 同一个形状：取值、choices、语气色、迁移表与拒绝文案
只在这里写一份，模型上的同名常量是别名。``ProjectGroup.status`` 的写入点只有
:func:`transition`（评审推进、管理员中止与解除中止）与 :func:`set_status`
（管理员在后台直接指定）——别处不再直接赋值。

为什么要有「中止前的状态」这一格：中止随时可以解除，而解除要回到**中止之前**那个
状态，不是回到某个固定值——那个值只能记下来，不能靠猜（项目可能中止于待开题、
进行中或已结题）。所以「已中止」是唯一会同时写两格的状态，见模型上那条 CHECK。
"""

from typing import NamedTuple

from django.utils.translation import gettext_lazy as _


# --- 状态 -------------------------------------------------------------------

PENDING_START = "pending_start"
ACTIVE = "active"
FINISHED = "finished"
TERMINATED = "terminated"

STATUS_CHOICES = (
    (PENDING_START, _("待开题")),
    (ACTIVE, _("进行中")),
    (FINISHED, _("已结题")),
    (TERMINATED, _("已中止")),
)

#: 中止之前可能处在的状态——也是解除中止后能回到的那些。
RESUMABLE_STATUSES = (PENDING_START, ACTIVE, FINISHED)

#: 业务功能被冻结的状态：不能申请任何评审，也不能换人、换指导老师、改项目信息、
#: 申请入组。「已结题」与「已中止」并列，因为两者对项目组来说都是「这一段结束了」。
FROZEN_STATUSES = (FINISHED, TERMINATED)

#: 模板语气（``chip-{{ tone }}``／``.v.{{ tone }}``）：待开题是尚未开始（灰），
#: 进行中是当前（蓝），已结题是完成（青），已中止是危险（红）。
STATUS_TONES = {
    PENDING_START: "off",
    ACTIVE: "on",
    FINISHED: "ok",
    TERMINATED: "danger",
}


def is_frozen(status):
    """这个状态下项目组的业务功能是否被冻结。"""
    return status in FROZEN_STATUSES


# --- 迁移表 -----------------------------------------------------------------

class IllegalTransition(RuntimeError):
    """代码走到了不该走的分支——给用户看的话由 :func:`transition_refusal` 提供。"""


class Transition(NamedTuple):
    """一次迁移：落到哪个状态、可以从哪儿出发、不能出发时怎么解释。"""

    to: str
    allowed_from: tuple
    refused: str


#: 评审通过把项目组推进到「进行中」；``RESUMABLE_STATUSES`` 里的状态都能被中止；
#: 解除中止回到记下来的那个状态（落点由那一格决定，所以这里的 ``to`` 只是占位）。
EVENT_START = "start"
EVENT_FINISH = "finish"
EVENT_TERMINATE = "terminate"
EVENT_RESUME = "resume"

TRANSITIONS = {
    EVENT_START: Transition(
        ACTIVE,
        (PENDING_START,),
        _("该项目组不处于「待开题」状态，不能按立项通过推进。"),
    ),
    EVENT_FINISH: Transition(
        FINISHED,
        (ACTIVE,),
        _("该项目组不处于「进行中」状态，不能按结题通过推进。"),
    ),
    EVENT_TERMINATE: Transition(
        TERMINATED,
        RESUMABLE_STATUSES,
        _("该项目组已经处于「已中止」状态。"),
    ),
    EVENT_RESUME: Transition(
        "",
        (TERMINATED,),
        _("该项目组没有处于「已中止」状态，无法解除中止。"),
    ),
}


def transition_refusal(group, event):
    """这次迁移不允许时返回给用户看的那句话；允许时返回 ``None``。"""
    rule = TRANSITIONS[event]
    if group.status in rule.allowed_from:
        return None
    return rule.refused


def transition(group, event):
    """给 ``ProjectGroup.status`` 赋值的写入点之一，用于评审推进与中止／解除中止。

    调用方先用 :func:`transition_refusal` 把话说清楚，再走到这里；真从非法状态
    撞进来属于代码错误，抛 :class:`IllegalTransition`。

    状态只向前走：立项把「待开题」推到「进行中」，结题把「进行中」推到「已结题」，
    已经走过的状态不会被评审结论拉回去（评审侧因此只在适用时才发起迁移）。
    """
    rule = TRANSITIONS[event]
    if group.status not in rule.allowed_from:
        raise IllegalTransition(f"{event} 不能从 {group.status} 出发。")
    if event == EVENT_TERMINATE:
        group.status_before_termination = group.status
        group.status = rule.to
    elif event == EVENT_RESUME:
        group.status = group.status_before_termination
        group.status_before_termination = ""
    else:
        group.status = rule.to
    group.save(update_fields=["status", "status_before_termination", "updated_at"])
    return group


def set_status(group, status):
    """给 ``ProjectGroup.status`` 赋值的另一个写入点：管理员在后台直接指定状态。

    与 :func:`transition` 不同，这里**不排出发状态**——后台下拉框允许改到任意一格，
    包括把已结题拨回进行中。选择「已中止」时记下此刻的状态；选择其余三种状态时
    清空「中止前的状态」，两格因此始终满足模型上的 CHECK。
    """
    if status not in RESUMABLE_STATUSES and status != TERMINATED:
        raise IllegalTransition(f"未知的项目状态：{status}。")
    if status == TERMINATED:
        if group.status == TERMINATED:
            raise IllegalTransition("已经处于「已中止」状态。")
        group.status_before_termination = group.status
    else:
        group.status_before_termination = ""
    group.status = status
    group.save(update_fields=["status", "status_before_termination", "updated_at"])
    return group
