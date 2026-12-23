let monitorAbort;
let monitorTimer;

function stopMonitor() {
  clearTimeout(monitorTimer);
  monitorAbort?.abort();
}

function startMonitor(view) {
  const controller = monitorAbort = new AbortController();
  const signal = controller.signal;
  const stamp = view.parentNode.querySelector(".content-date");
  const refresh = document.createElement("button");
  refresh.type = "button";
  refresh.className = "button ghost small";
  refresh.textContent = "刷新";
  stamp.replaceChildren(refresh);
  let busy = false;
  async function poll() {
    if (busy || signal.aborted || !view.isConnected) return;
    clearTimeout(monitorTimer);
    busy = true;
    refresh.disabled = true;
    let again = true;
    try {
      const data = await api("/api/admin/cluster", { signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]), cache: "no-store" });
      if (signal.aborted) return;
      if (data.mode !== "cluster") {
        view.innerHTML = emptyState("当前为单机模式", "请使用「启动分布式.bat」并通过网关地址登录。", "info");
        again = false;
      } else {
        view.innerHTML = monitorPanel(data);
      }
    } catch (e) {
      if (signal.aborted) return;
      if (e.status === 401) return showLogin("请重新登录");
      if (e.status === 403) again = false;
      view.innerHTML = '<div class="card" role="alert">监控数据不可用 · ' + esc(e.message) + (again ? '，3 秒后重试' : '') + '</div>';
    } finally {
      busy = false;
      refresh.disabled = false;
      if (again && !signal.aborted && view.isConnected) monitorTimer = setTimeout(poll, 3000);
    }
  }
  refresh.onclick = poll;
  poll();
}

function monitorPanel(data) {
  const {nodes, workers, services, queue, hits, misses} = data;
  const num = value => value == null ? "—" : value.toLocaleString("zh-CN");
  const flag = ok => '<span class="mon-flag ' + (ok ? 'up">在线' : 'down">离线') + '</span>';
  const total = services.Redis ? nodes.reduce((a, b) => a + b.requests, 0) : null;
  const online = nodes.filter(n => n.online).length;
  const healthy = online === nodes.length && workers.every(w => w.online) && Object.values(services).every(Boolean);
  const stats = [
    statCard("在线应用节点", online, "/ " + nodes.length, "本次响应 · " + esc(data.current), "activity"),
    statCard("累计 API 请求", num(total), "次", "不含健康检查与监控轮询", "send", "teal"),
    statCard("成绩缓存命中率", hits + misses ? (100 * hits / (hits + misses)).toFixed(1) + "%" : "—", "",
      !services.Redis ? "缓存暂不可用" : hits + misses ? "命中 " + num(hits) + " 次，共查询 " + num(hits + misses) + " 次" : "尚未读取已发布成绩", "grade", "violet"),
    statCard("待发送通知", num(queue.pending || 0), "条", "成绩发布 · 异步处理", "bell", "amber")
  ].join("");
  const bars = nodes.map((node, i) => {
    const pct = total ? (node.requests * 100 / total).toFixed(1) : 0;
    return `<div class="mon-bar">
      <div class="mon-row"><b>Flask 0${i+1} ${flag(node.online)}</b><strong>${num(node.requests)} 次 · ${total ? pct+"%" : "—"}</strong></div>
      <progress class="mon-track" max="100" value="${pct}" aria-label="Flask 0${i+1} 请求占比"></progress>
      <div class="mon-row subtle"><span>平均处理时间 ${num(node.ms)} ms</span><span>5xx 错误 ${num(node.errors)} 次</span></div>
    </div>`;
  }).join("");
  const captions = { PostgreSQL: "业务数据库", Redis: "缓存与计数", RustFS: "成果文件存储" };
  const rows = Object.entries(services).map(([name, ok]) =>
    `<div class="mon-row mon-service"><b>${esc(name)}</b><span class="subtle">${captions[name]}</span>${flag(ok)}</div>`).join("");
  const counts = [["pending","待处理"],["done","已完成"],["failed","失败"],["cancelled","已取消"]]
    .map(([key,label]) => `<div><span class="subtle">${label}</span><strong>${num(queue[key] || 0)}</strong></div>`).join("");
  const consumers = workers.map((w,i) =>
    `<div class="mon-row mon-service"><b>Worker 0${i+1}</b><span class="subtle">已发送 ${num(w.completed)} 条</span>${flag(w.online)}</div>`).join("");
  return `<div class="mon-row mon-time" role="status"><b class="${healthy ? "" : "warn"}">${healthy ? "服务运行正常" : "部分服务离线"}</b>
    <span>每 3 秒刷新 · 更新于 ${new Date().toLocaleTimeString("zh-CN", {hour12:false})}</span></div>
    <div class="mon-stats">${stats}</div>
    <div class="mon-grid">
      <section class="card"><h2>请求分布</h2><p class="subtle">按应用节点统计，Redis 重启后重新计数</p>${bars}</section>
      <section class="card"><h2>基础服务</h2><p class="subtle">从当前应用节点检测连接状态</p>${rows}</section>
      <section class="card"><h2>成绩通知队列</h2><p class="subtle">按收件人统计，任务记录保存在 PostgreSQL</p><div class="mon-counts">${counts}</div></section>
      <section class="card"><h2>后台任务节点</h2><p class="subtle">超过 5 秒未收到心跳即标记离线</p>${consumers}</section>
    </div>`;
}
