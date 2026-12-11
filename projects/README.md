# projects 模块

> 项目组：组本身、联系人（由 `leader` 计算）、指导老师、入组申请、建组申请，以及项目资料的校验、上传与取件。
> 不做评审本身（轮次、任务、结论、评审回复与归档都在 `reviews`），不存任何联系人／账号成员身份
> （管理页手工添加的无账号姓名是唯一例外，见下，不构成身份）；
> `reviews`、`competitions`、`equipment`、`notices`、`accounts` 都来问它的 `permissions`／`selectors` 取口径。

**什么时候看**：改项目组成员关系、指导老师槽位、入组／建组申请流程，或回答「谁能看、谁能管这个项目组」时。

---

## 1. 明确不做什么

| 不做 | 落在哪 |
|---|---|
| 评审本身：送审轮次、初审／评审任务、结论、评审回复、归档 | `reviews`。本模块只在 `group_submit_review` 里转交 `reviews.services.submit_for_review`，详情页的评审区块由 `reviews.panels.group_detail_context` 装配 |
| 详情页上的「竞赛报名」区块（本组报了哪几场竞赛） | `competitions`。`projects.views.group_detail` 在函数体内局部 import `competitions.panels.group_detail_context` 装配它，与评审那一半同理 |
| 评审资格判定，以及「凭评审身份能不能看这个组」 | `reviews.permissions`（`has_review_claim`）。`can_view_group` 只委托这一次，不在本模块重写 |
| 教师账号、把指导老师关联成用户 | 不做：指导老师是纯文本姓名，没有可指向的账号 |
| 存联系人／成员身份（auth 用户组、独立 membership 表） | 不做：身份由 `ProjectGroup.leader` / `.members` 计算；后台只给只读名册，不给分配入口。唯一例外是管理页手工添加的无账号姓名（`ProjectGroupManualMember`）——只是名册文本，不是身份，也不指向任何用户 |
| 「谁算管理员」 | `core.permissions.is_admin`。`can_decide_group_create_requests` 只是业务语义名，函数体委托过去 |
| 受保护件的 HTTP 响应 | `core.downloads.serve_file`。本模块判权限后调用，并把 `group.sha256` 附上响应头 |
| 消息的呈现与去向 | `notices`。本模块只在服务里调 `notices.services` 写事件消息 |

## 2. 必须成立的断言

- **项目状态的赋值只在 `projects.lifecycle` 的两处**：`transition`（评审通过推进、
  管理员中止与解除中止，即 `terminate_group` / `resume_group`）与 `set_status`
  （管理员在后台下拉框直接指定）。两格（`status` / `status_before_termination`）
  别处不再赋值；后台表单因此**不含这两格**，只给一个状态下拉框——直接改字段会
  绕开迁移表并撞上那条 CHECK。
- **中止必须记下此刻的状态**：解除中止回到那一格而不是固定值，所以「已中止」是唯一
  同时写两格的状态。数据库 CHECK 兜住两种错法（中止了却没记原状态、没中止却残留旧状态），
  服务层再拒绝重复中止／重复解除，以及把状态设成当前那一格。
- **评审推进只向前走**：`待开题 → 进行中 → 已结题` 不回退。评审结论不会把已中止的
  项目拉回来，也不会把已结题的拨回去——推进在锁内复查允许的出发状态，不满足就跳过并留一条日志。
  后台的 `set_group_status` 是另一条规则：管理员显式选择时可以改到任意状态（含回退），
  审计记下前后两格。
- **冻结只挡「改这个组」**：`require_unfrozen` 是唯一口径，换人、换指导老师、改项目信息、
  申请入组、上传项目资料都问它；`reviews`（送审）、`competitions`（报名／改／放弃）、
  `defenses`（新建申请）各自在自己模块的判定里问 `group.is_frozen`。读、下载与既有答辩讨论不受影响。
  **两个刻意的例外**：冻结前已提交的入组申请**仍可拒绝**（批准被挡——否则联系人手里会留一条
  永远批不了的待审记录），冻结组**仍可被拒绝申请**而不能被批准；后台补录与后台的组字段编辑
  同样不受此限（与截止时间同口径，见 [`../competitions/README.md`](../competitions/README.md)）。
- **冻结判定必须落在写操作的事务内**：调用方传进来的 `group` 是取组那一刻的快照，
  管理员的中止可能正好落在「取组」与「写入」之间。所以 `apply_to_group`、`approve_join_request`、
  `submit_for_review`、`defenses.create_request` 都在**锁住组行之后**对锁住的那一行重判。
  改成「先判后锁」等于给已中止的组开出一轮评审／一条待审申请——审查时逐条核过。
- **后台换联系人会绕过「入组只能走审批」**：`ProjectGroupAdmin` 把 `leader` 指向组外的人时，
  `save()` 与 `sync_group_membership` 会把他直接补进成员名单。后台是补录路径（与截止时间同口径），
  但这条副作用值得知道：冻结组在后台换联系人，等于给它加了一个从未申请过的成员。
- **冻结是业务拒绝而不是越权**：竞赛报名与线下答辩入口给一句话再 302，不给联系人 403。
- **联系人恒为成员**——唯一一条靠代码而不是数据库约束保证的不变量：
  - `ProjectGroup.save()` 每次保存都 `members.add(leader_id)`，且**只增不减**。
  - 后台的 `filter_horizontal` 在 `save()` **之后**整份覆盖 `members`，所以 `ProjectGroupAdmin.save_related`
    末尾再调一次 `services.sync_group_membership()` 补回来。**任何新的「整份覆盖 members」的写入路径
    都必须保留这一步**。
  - 后果：`is_project_member` 认的联系人一定在同一张成员名单里，`selectors.groups_of_member`
    与后台名册的口径因此一致。
- **联系人只有一个写入来源**：`ProjectGroup.leader`。没有用户组、没有 membership 表；
  `contact_group_ids`／`member_group_ids`／`manageable_group_ids`／`groups_visible_to`
  与后台两个名册都从它派生。换归属只有两条业务路径：建组申请通过、组内转让。
- **同一申请人同时只有一条待审申请**：两类申请各靠一条部分唯一约束兜底（只限 `pending`），
  被拒后可重新申请；并发下服务层把 `IntegrityError` 翻成领域异常。
- **指导老师上限 3 位、只写一处**：`MAX_ADVISORS_PER_GROUP` 是唯一写法，模型两条约束、
  `ADVISOR_SLOT_CHOICES`、`_advisor_slots()`、`_advisor_names_or_raise()`、`ProjectAdvisorInline.max_num`
  都从它导出。但 `GroupCreateRequest.advisor_1..3` 是三个写死的列、两张表单也各自显式声明三个字段
  ——**把上限提到 3 以上要动迁移，不只是改常量**。
- **槽位无空洞**：`update_group_info` 按槽位升序处理——空槽位删行，其余名字向前收拢到 0..n-1。
  这是 `(group, sort_order)` 唯一约束在编辑时始终可满足的原因；保留空洞或乱序写入会撞约束。
- **申请状态只有一个写入点**：`services` 里那四个 `approve_*/reject_*` 函数，全部在事务内先
  `select_for_update()` 再复查 `pending`。后台对两张申请表是 `ReadOnlyAdminMixin`，只能看。
- **手工姓名不是成员身份**：`ProjectGroupManualMember` 只供名单展示；`members`、`is_project_member`、
  评审资格、竞赛报名成员候选、设备借用仍只认 `auth.User`。手工姓名不产生通知，也不能成为联系人。
- **手工姓名的增删只在管理页服务里**：`add_manual_member` / `remove_manual_member` 都在事务内
  锁住组行、复查 `require_unfrozen`；不查重（同组重名允许），也不与账号成员比对。移除按
  `(group, pk)` 取行，跨组或已删除的行不泄露存在性，只提示「已不在名单中」。
- **人数与名单同口径**：列表卡片的 `member_count`、详情页与管理页的人数都是「账号成员 + 手工姓名」；
  `search_groups` 也匹配手工姓名，页面上看得见就搜得着。
- **唯一真相源清单**：联系人身份 → `ProjectGroup.leader`；指导老师上限 → `MAX_ADVISORS_PER_GROUP`；
  手工姓名长度 → `MANUAL_MEMBER_NAME_MAX_LENGTH`；轮次与任务状态 → `reviews.lifecycle.transition()`
  （不属于本模块）。
- **锁的是申请行，不是组行**：两个人同时点通过，第二个在锁后复查到状态已变，得到「该申请已被处理」。
  入组与建组两条路都是这个形状（**真并发没有用例**，见下）。

## 3. 已知限制 / 当前不支持

- **冻结挡不住后台补录**：与截止时间同口径——`can_register_group` 拦的是前台三入口，
  `CompetitionRegistrationAdminForm` 不问冻结，后台仍能为已结题／已中止的组补录报名。
  这是有意的：报给主办方的档案要由人处理，别顺手在后台表单里「补齐」这道校验。
- **「改这个组」的范围是逐条列的**：换人、增删手工姓名、换指导老师、改项目信息（含介绍与项目资料）、
  申请入组、送审、竞赛报名、新建线下答辩申请。设备借用、发帖这类**不属于某个组**的动作
  不在冻结范围内——被移出组的人仍要能还设备，这条既有约定不受影响。
- **存量项目组的状态靠迁移回填**：`projects/0014` 按已通过的轮次**顺序**重放（立项类推到
  进行中、结题类推到已结题）。`review_type` 为空的老轮次不参与折算——那类轮次推不出状态，
  只能停在「待开题」由管理员在后台直接设置状态。
- **解除中止不会重放错过的推进**：中止期间落下的评审结论在那一刻被跳过（组不在允许的出发
  状态），解除后状态回到中止前那一格，那条结论不会再补推一次。要推进得重新走一轮。
- **可以同时向多个组各留一条待审申请**：唯一约束只按 `(组, 人)`，一个人手里同时压着三份
  「申请审核中」是允许的（页面在卡片上标状态，联系人也各自只看自己的组）。
- **`group_apply` 不判可见范围，是有意的**：列表已经列全部组，直接访问 `/member/projects/<id>/apply/`
  与从列表点进来是同一件事；那里唯一的门槛是「还不是该组的成员」。
- **列表卡片只显示项目状态**：最近一轮的评审进度不在列表出现；详情页那份完整历史
  仍按 `can_view_group` 收着。
- **列表卡片的详情链接与详情页门槛不是同一个函数**：`group_list` 里的 `can_view` 判的是
  「管理员或本组成员」，不是 `can_view_group`；评审人凭任务能打开详情页，但列表不会因此多出链接。
- **「联系人恒为成员」没有数据库约束**：只靠 `ProjectGroup.save()` 与后台 `sync_group_membership()`
  两处补偿。`QuerySet.update()`、直接 `members.remove(leader)`、或任何跳过 `save()` 的写入都会破坏它。
- **后台「项目组成员」名册只列账号成员**：手工姓名只能在管理页增删，后台没有编辑入口（管理员本来
  就能开管理页）。后台项目组列表的「成员数」仍是 `members.count()`，不把手工姓名算进去。
- **同组重名没有数据库约束**：这是刻意的，添加时不比对；重复行会并排列在名单里，逐条移除。
- **提高指导老师上限要动迁移**：`GroupCreateRequest.advisor_1..3` 是三个固定列，
  `GroupCreateRequestForm` / `GroupInfoForm` 也各自显式声明三个字段；常量之外这些地方都要跟着改。
- **详情页的「竞赛报名」区块不另判可见性**：能打开详情页的人就看得到本组报了哪些竞赛
  （是哪些人，读 `can_view_group`——这里不复述它的支路）。这是现状而非疏漏——「竞赛信息」页
  对全体成员列出每场竞赛的已报名项目组，所以这里不算额外暴露；**竞赛侧哪天收紧了口径，
  这里要跟着重新想**。
- **项目资料原文件名不留存**：落盘名是 uuid + 扩展名，页面展示与下载头里都是它——上传时的文件名
  （常带组名、人名）平台根本不保存。
- **500 MB 这个数字有两处主**：上限在 `projects/validators.MATERIALS_MAX_BYTES`（评审回复同档，在
  `reviews/validators.REPLY_MAX_BYTES`），而放行它的是 nginx 的 `client_max_body_size 520m`——与
  媒体库视频共用那一档。改上限要同时看 `deploy/nginx-club702.conf`（模板改了要「先 `deploy.sh`
  再 `install.sh`」才到线上）。超过 `FILE_UPLOAD_MAX_MEMORY_SIZE` 的上传走临时文件，不占内存，
  但落盘前会短暂占一份临时文件的空间。
- **建组申请发给全体管理员的那批消息不会被撤回**：任一管理员处理后，其余人的队列里那条申请消失了，
  消息却还在（点进去看不到东西）。这是现状，不是漏写；要改成撤回得在 `notices` 加一条清理路径。
- **并发只覆盖顺序的第二次提交**：建组申请的「两个管理员同时同意」靠服务层的行锁 + 复查挡住，
  **没有测试钉住真并发**。

## 4. 由来

- **为什么建组申请用三个固定列**（`advisor_1..3`）而不是子表：申请不是项目组，不为临时草稿建子表；
  代价是把上限提到 3 以上要动迁移。
- **为什么无账号姓名用子表，而不是塞进 `ProjectGroup` 的 JSON／文本**：删除要按行定位，JSON 列表
  删一个名字得整份重写，两人同时增删会互相覆盖；子表一行一个名字，URL 里也有稳定的行 ID。
  也不做成「人员模型 + M2M」：这些姓名不指向账号，没有可复用的身份。
