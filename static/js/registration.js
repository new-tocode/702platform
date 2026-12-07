// 竞赛报名：切换项目组后，把「参赛成员」与「竞赛组长」过滤为该组成员；
// 竞赛组长只能从当前已勾选的参赛成员里选。
//
// 参赛成员是复选列表而不是多选下拉：手机上没有 Ctrl/Shift，多选下拉在原生
// 选择器里几乎不可用；复选框点一次选中、再点一次取消，触屏与鼠标一致。
//
// 只做渐进增强：没有这段脚本，复选列表照常列出全部成员，组长下拉也列出全部
// 成员，只是不随项目组收窄——服务端提交时仍会校验（选错人、组长不在参赛成员
// 内都会被表单拒绝），所以它坏掉的后果是「多选了几个人然后被拒」，不是
// 「错误的数据进了库」。
//
// 元素 id 由模板用 data 属性带下来：表单字段的 id 带前缀，脚本不该去猜。
(() => {
  const form = document.querySelector("[data-registration-form]");
  if (!form) return;

  const mapElement = document.getElementById(form.dataset.groupMap);
  const groupSelect = document.getElementById(form.dataset.groupField);
  const membersField = document.getElementById(form.dataset.membersField);
  const leaderSelect = document.getElementById(form.dataset.leaderField);
  if (!mapElement || !groupSelect || !membersField || !leaderSelect) return;

  // 「成员 → 他所属的全部项目组」，由模板序列化。
  const memberGroups = JSON.parse(mapElement.textContent);

  const memberInputs = () =>
    Array.from(membersField.querySelectorAll('input[type="checkbox"]'));

  const isInGroup = (value) => {
    const groups = memberGroups[value] || [];
    return !groupSelect.value || groups.includes(groupSelect.value);
  };

  const hideMember = (input, visible) => {
    const label = input.closest("label");
    if (!label) {
      input.hidden = !visible;
      return;
    }
    label.hidden = !visible;
    const wrapper = label.parentElement;
    if (wrapper && wrapper !== membersField) wrapper.hidden = !visible;
  };

  const filterMembers = () => {
    memberInputs().forEach((input) => {
      const visible = isInGroup(input.value);
      hideMember(input, visible);
      // 被藏起来的成员不能留在选中状态：表单提交的是「选了什么」，
      // 不是「看得见什么」，留着等于悄悄带上一个不属于本组的人。
      if (!visible && input.checked) input.checked = false;
    });
  };

  // 组长下拉只随项目组收窄，**不**按当前勾选的参赛成员收窄：要不要选一个
  // 没被勾进参赛名单的人，交给服务端表单校验（「竞赛组长必须是参赛成员之一」）。
  const blankLeaderOption = leaderSelect.querySelector('option[value=""]');
  const leaderOptions = new Map(
    Array.from(leaderSelect.options)
      .filter((option) => option.value)
      .map((option) => [option.value, option])
  );

  const filterLeader = () => {
    const keep = leaderSelect.value;
    const visibleOptions = Array.from(leaderOptions.values()).filter((option) =>
      isInGroup(option.value)
    );

    leaderSelect.replaceChildren(blankLeaderOption, ...visibleOptions);
    if (visibleOptions.some((option) => option.value === keep)) {
      leaderSelect.value = keep;
    } else {
      leaderSelect.value = "";
    }
  };

  const filterAll = () => {
    filterMembers();
    filterLeader();
  };

  groupSelect.addEventListener("change", filterAll);
  filterAll();
})();
