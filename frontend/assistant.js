// Conversation state belongs to one logged-in user and one selected project.
const courseAssistant = (() => {
  let scope, turns = [], active;
  function leave() {
    active?.abort();
    active = null;
  }
  function reset() {
    leave();
    scope = null;
    turns = [];
  }
  function open(root) {
    const user = state.data.current_user;
    const pid = state.data.active_project_id;
    const key = JSON.stringify([user.id, user.role, pid]);
    if (scope !== key) reset();
    scope = key;
    const suggestions = user.role === "student"
      ? ["我还要完成哪些任务？", "我的成绩发布了吗？", "我现在能上传成果吗？"]
      : ["各轮迭代还有哪些团队缺交？", "匿名互评的进度如何？",
         user.role === "assistant" ? "如何进行过程检查？" : "整理团队总分和平均分，说明是否已发布。"];
    root.innerHTML = '<section class="ai-panel"><header class="ai-head"><strong>' + icon("assistant")
      + 'DeepSeek <small>本地模型 · 只读</small></strong><button type="button" class="button ghost small" id="ai-clear">清空对话</button></header>'
      + '<div class="ai-thread" role="log" aria-live="polite"></div>'
      + '<form class="ai-form"><div class="ai-suggest"></div><div class="ai-compose">'
      + '<textarea maxlength="500" rows="2" id="ai-question" aria-label="向课程助手提问" placeholder="输入问题，Enter 发送，Shift + Enter 换行"></textarea>'
      + '<button class="button" id="ai-send" type="submit">发送</button></div>'
      + '<small>每次提问读取当前项目。回答仅供参考，请核对数据依据。切换项目或退出会清空对话。</small></form></section>';
    const thread = root.querySelector(".ai-thread");
    const form = root.querySelector("form");
    const input = form.querySelector("textarea");
    const submit = form.querySelector("#ai-send");
    const add = (kind, text) => {
      const item = document.createElement("article");
      item.className = "ai-" + kind;
      item.textContent = text;
      thread.append(item);
      thread.scrollTop = thread.scrollHeight;
      return item;
    };
    function answer(turn) {
      const message = add("reply", turn.a);
      if (turn.restriction) {
        const note = document.createElement("aside");
        note.textContent = "系统规则 · " + turn.restriction;
        message.append(note);
      }
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = "查看数据依据 · " + turn.facts.查询时间;
      const list = document.createElement("dl");
      for (const [field, value] of Object.entries(turn.facts)) {
        const label = document.createElement("dt");
        const detail = document.createElement("dd");
        label.textContent = field;
        detail.textContent = describe(value);
        list.append(label, detail);
      }
      details.append(summary, list);
      message.append(details);
      thread.scrollTop = thread.scrollHeight;
    }
    if (!turns.length) {
      const welcome = document.createElement("div");
      welcome.className = "ai-welcome";
      welcome.innerHTML = icon("assistant") + "<h2>想了解项目的哪一部分？</h2><p></p>";
      welcome.querySelector("p").textContent = (project()?.title || "暂无项目，可询问平台操作") + " · " + roleName(user.role);
      thread.append(welcome);
    }
    for (const turn of turns) {
      add("question", turn.q);
      answer(turn);
    }
    suggestions.forEach(q => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = q;
      btn.onclick = () => {
        if (!active) { input.value = q; form.requestSubmit(); }
      };
      form.querySelector(".ai-suggest").append(btn);
    });
    root.querySelector("#ai-clear").onclick = () => { reset(); open(root); };
    input.onkeydown = e => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        form.requestSubmit();
      }
    };
    form.onsubmit = async e => {
      e.preventDefault();
      const q = input.value.trim();
      if (!q || active) return;
      const controller = active = new AbortController();
      thread.querySelector(".ai-welcome")?.remove();
      add("question", q);
      const pending = add("pending", "正在核对项目数据并生成回答…");
      input.value = "";
      submit.disabled = true;
      try {
        const result = await api("/api/assistant/ask", {
          method: "POST", signal: controller.signal,
          body: JSON.stringify({ project_id: pid, question: q, history: turns.slice(-3).map(({q, a}) => ({q, a})) })
        });
        if (controller.signal.aborted || !root.isConnected) return;
        pending.remove();
        const turn = { q, a: result.answer, facts: result.facts, restriction: result.restriction };
        turns.push(turn);
        answer(turn);
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error.status === 401) return showLogin("请重新登录");
        pending.textContent = error.message;
        if (!input.value) input.value = q;
      } finally {
        if (active === controller) { active = null; submit.disabled = false; input.focus(); }
      }
    };
  }
  function describe(value) {
    if (value == null) return "未设置";
    if (typeof value === "boolean") return value ? "是" : "否";
    if (Array.isArray(value)) return value.map(describe).join("\n") || "无";
    if (typeof value === "object") return Object.entries(value).map(([k,v]) => k + " " + describe(v)).join(" · ");
    return String(value);
  }
  return {open, leave, reset};
})();
