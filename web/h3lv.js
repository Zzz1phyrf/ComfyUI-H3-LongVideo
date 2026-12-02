import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";
import {alignProjectNode, projectLabel, renameProject} from './node_ui.js';
import { materialEditor } from "./materials.js";
import { createTimeline, pcmWavePeaks, cutRange } from "./timeline.js";
import { generationOutputs } from "./video_outputs.js";
import { syncHiddenWidgetConnections } from "./widget_visibility.js";
import {busy, progressText, canvasProgressText, seedText} from "./progress.js?v=seed-reroll-20261111";
import {setTalkingStatus as setWorkflowProgress} from "./talking_progress.js";

function canvasProgress(node, text) {
  if (!node || node.comfyClass !== 'H3LVUnified') return;
  setWorkflowProgress(node,text);
}
import { downloadErrorLog, reportUiError, withUiLogging, renderFailure, showAsrFailure } from "./diagnostics.js";

if (!document.querySelector("link[data-h3lv-style]")) {
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = new URL("./h3lv.css", import.meta.url).href;
  link.dataset.h3lvStyle = "1";
  document.head.append(link);
}

async function request(path, body) {
  const response = await api.fetchApi(path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
  });
  let result;
  try { result = await response.json(); }
  catch { throw new Error(`请求失败（HTTP ${response.status}）：服务返回了非 JSON 响应。`); }
  if (!response.ok) {
    const error = new Error(result.error || JSON.stringify(result));
    error.diagnostic = result.error_info;
    throw error;
  }
  return result;
}

function element(tag, text, parent, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  if (parent) parent.append(node);
  return node;
}

function actionButton(parent, label, action, className = "") {
  const node = element("button", label, parent, `h3lv-button ${className}`.trim());
  node.type = "button";
  node.onclick = async () => {
    node.disabled = true;
    const originalLabel=node.textContent;
    node.textContent='处理中…';
    try { await action(); } catch (error) {
      void reportUiError(error, {source: "h3lv", action: label});
      if (error.diagnostic) {
        const host = node.closest(".h3lv-project-manager-shade") ? null : document.querySelector("#h3lv-panel .h3lv-error-card");
        if (host) renderFailure(host, error.diagnostic);
        else await messageDialog({title: "操作失败", message: `${error.message}\n${error.diagnostic.action}`, tone: "error"});
      } else await messageDialog({title: "操作失败", message: error.message || String(error), tone: "error"});
    }
    finally { node.disabled = node.dataset.busy==='true'; if (node.textContent==='处理中…') node.textContent=originalLabel; }
  };
  return node;
}

function confirmDialog({title, message, confirmText = "确认", cancelText = "取消",
                        confirmClass = "primary", secondaryText = "", secondaryClass = "", tone = ""}) {
  return new Promise(resolve => {
    const shade = element("div", undefined, document.body,
      "h3lv-shade h3lv-settings-shade h3lv-confirm-shade");
    const panel = element("div", undefined, shade,
      `h3lv-settings-panel h3lv-confirm-panel ${tone ? `h3lv-dialog-${tone}` : ""}`.trim());
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    panel.setAttribute("aria-label", title);
    element("h2", title, panel);
    element("p", message, panel, "h3lv-confirm-copy");
    const buttons = element("div", undefined, panel, "h3lv-actions h3lv-confirm-actions");
    let finished = false;
    const finish = value => {
      if (finished) return;
      finished = true;
      window.removeEventListener("keydown", onKeyDown);
      shade.remove();
      resolve(value);
    };
    if (cancelText) actionButton(buttons, cancelText, () => finish(false));
    if (secondaryText) actionButton(buttons, secondaryText, () => finish("secondary"), secondaryClass);
    const confirm = actionButton(buttons, confirmText, () => finish(true), confirmClass);
    const onKeyDown = event => {
      if (event.key === "Escape") finish(false);
      if (event.key === "Enter" && !buttons.contains(document.activeElement)) {
        event.preventDefault();
        finish(true);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    shade.onclick = event => { if (event.target === shade) finish(false); };
    queueMicrotask(() => confirm.focus());
  });
}

function messageDialog({title, message, buttonText = "知道了", tone = ""}) {
  return confirmDialog({title, message, confirmText: buttonText, cancelText: null, tone});
}

function toast(summary, detail = "", severity = "info") {
  app.extensionManager?.toast?.add({severity, summary, detail, life: 3000});
}

function formatBytes(value) {
  let size = Math.max(0, Number(value) || 0);
  const units = ["B", "KB", "MB", "GB", "TB"];
  let index = 0;
  while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
  return `${size >= 10 || index === 0 ? size.toFixed(0) : size.toFixed(1)} ${units[index]}`;
}

function projectStatusLabel(value) {
  return ({draft:"草稿", running:"生成中", pausing:"暂停中", paused:"已暂停",
    stopping:"停止中", stopped:"已停止", merging:"合成中", completed:"已完成",
    failed:"失败", generated:"待合并"})[value] || value;
}

async function projectManagerDialog(currentId, basePath="/h3lv") {
  const projects = await request(`${basePath}/projects/manage`);
  const kind=basePath==='/h3talk' ? '口播' : '分析';
  const contents=basePath==='/h3talk' ? '原声、切分记录、参考图、提示词草稿和分段视频' : '分析音频、切分记录、参考图、扩写缓存和分段视频';
  return new Promise(resolve => {
    const shade = element("div", undefined, document.body,
      "h3lv-shade h3lv-settings-shade h3lv-project-manager-shade");
    const panel = element("div", undefined, shade,
      "h3lv-settings-panel h3lv-project-manager-panel");
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    const heading=basePath==='/h3talk' ? '管理口播项目' : '管理分析项目';
    panel.setAttribute("aria-label", heading);
    const title = element("div", undefined, panel, "h3lv-title-row");
    element("h2", heading, title);
    const close = actionButton(title, "关闭", () => finish(null));
    element("p", basePath==='/h3talk' ? '删除项目会清理原声、切分记录、参考图、提示词草稿和分段视频；最终合成视频默认保留。' : "删除项目会清理分析音频、切分记录、参考图、扩写缓存和分段视频；最终合成视频默认保留。",
      panel, "h3lv-help h3lv-project-manager-help");
    const toolbar = element("div", undefined, panel, "h3lv-project-manager-toolbar");
    const filterLabel = element("label", "显示", toolbar);
    const filter = element("select", undefined, filterLabel);
    for (const [value, label] of [["all", "全部"], ["draft", "草稿"],
      ["completed", "已完成"], ["failed", "失败"]]) {
      const option = element("option", label, filter); option.value = value;
    }
    const selectAllLabel = element("label", undefined, toolbar, "h3lv-project-manager-select-all");
    const selectAll = element("input", undefined, selectAllLabel); selectAll.type = "checkbox";
    element("span", "全选当前筛选", selectAllLabel);
    const list = element("div", undefined, panel, "h3lv-project-manager-list");
    const empty = element("p", "没有符合当前筛选的项目。", list, "h3lv-project-manager-empty");
    const selected = new Set();
    const footer = element("div", undefined, panel, "h3lv-project-manager-footer");
    const summary = element("strong", "尚未选择项目", footer, "h3lv-project-manager-summary");
    const includeFinalLabel = element("label", undefined, footer, "h3lv-delete-final-option");
    const includeFinal = element("input", undefined, includeFinalLabel); includeFinal.type = "checkbox";
    element("span", "同时删除最终合成视频", includeFinalLabel);
    const actions = element("div", undefined, footer, "h3lv-actions h3lv-project-manager-actions");
    actionButton(actions, "取消", () => finish(null));
    const remove = actionButton(actions, "删除所选项目", async () => {
      const chosen = projects.filter(item => selected.has(item.id));
      if (!chosen.length) return;
      const projectSize = chosen.reduce((sum, item) => sum + item.project_bytes, 0);
      const finalSize = includeFinal.checked ? chosen.reduce((sum, item) => sum + item.final_bytes, 0) : 0;
      const finalCopy = includeFinal.checked ? "同时删除这些项目关联的最终合成视频。" : "最终合成视频将保留。";
      if (!await confirmDialog({
        title: `删除 ${chosen.length} 个${kind}项目？`,
        message: `将永久删除所选项目的${contents}，预计释放 ${formatBytes(projectSize + finalSize)}。\n\n${finalCopy}`,
        confirmText: "确认删除", confirmClass: "stop", tone: "warning",
      })) return;
      const result = await request(`${basePath}/projects/delete`,
        {ids:chosen.map(item => item.id), delete_final:includeFinal.checked});
      toast(`${kind}项目已删除`, `已释放约 ${formatBytes(result.reclaimed_bytes)}。`);
      finish(result);
    }, "stop");
    remove.disabled = true;

    let finished = false;
    let renamed = false;
    function finish(value) {
      if (finished) return;
      finished = true;
      window.removeEventListener("keydown", onKeyDown);
      shade.remove();
      resolve(renamed ? {...(value || {deleted:[]}), renamed:true} : value);
    }
    function updateSummary() {
      const chosen = projects.filter(item => selected.has(item.id));
      const projectSize = chosen.reduce((sum, item) => sum + item.project_bytes, 0);
      const finalSize = includeFinal.checked ? chosen.reduce((sum, item) => sum + item.final_bytes, 0) : 0;
      summary.textContent = chosen.length ? `已选择 ${chosen.length} 个项目 · 预计释放 ${formatBytes(projectSize + finalSize)}` : "尚未选择项目";
      remove.disabled = chosen.length === 0;
      const selectable = projects.filter(item => !item.active &&
        (filter.value === "all" || item.status === filter.value));
      const selectedCount = selectable.filter(item => selected.has(item.id)).length;
      selectAll.checked = selectable.length > 0 && selectedCount === selectable.length;
      selectAll.indeterminate = selectedCount > 0 && selectedCount < selectable.length;
      selectAll.disabled = selectable.length === 0;
    }
    function render() {
      list.querySelectorAll(".h3lv-project-manager-item").forEach(item => item.remove());
      const visible = projects.filter(item => filter.value === "all" || item.status === filter.value);
      empty.hidden = visible.length > 0;
      for (const project of visible) {
        const row = element("label", undefined, list,
          `h3lv-project-manager-item${project.id === currentId ? " is-current" : ""}${project.active ? " is-active" : ""}`);
        const checkbox = element("input", undefined, row); checkbox.type = "checkbox";
        checkbox.checked = selected.has(project.id); checkbox.disabled = project.active;
        checkbox.onchange = () => {
          if (checkbox.checked) selected.add(project.id); else selected.delete(project.id);
          updateSummary();
        };
        const copy = element("div", undefined, row, "h3lv-project-manager-copy");
        const heading = element("div", undefined, copy, "h3lv-project-manager-heading");
        const mode = project.mode === "speaking" ? "口播" : "唱歌";
        element("strong", projectLabel(project, `${new Date(project.created*1000).toLocaleString()} · ${mode} · ${project.duration.toFixed(2)}s · ${project.count}段`), heading);
        const rename = actionButton(heading, "重命名", async () => {
          if (await renameProject(project, basePath, request)) { renamed = true; render(); }
        });
        rename.disabled = project.active;
        if (project.id === currentId) element("span", "当前", heading, "h3lv-manager-current");
        element("span", project.id.slice(0,8), copy, "h3lv-project-manager-id");
        const state = element("span", project.active ? "正在运行" : projectStatusLabel(project.status), row,
          `h3lv-project-manager-state state-${project.status}`);
        if (project.active) state.title = "请等待生成或合成任务结束后再删除";
        const storage = element("div", undefined, row, "h3lv-project-manager-storage");
        element("strong", formatBytes(project.project_bytes), storage);
        element("span", project.has_final ? `成片 ${formatBytes(project.final_bytes)}（默认保留）` : "无最终成片", storage);
      }
      updateSummary();
    }
    filter.onchange = render;
    selectAll.onchange = () => {
      const selectable = projects.filter(item => !item.active &&
        (filter.value === "all" || item.status === filter.value));
      for (const project of selectable) {
        if (selectAll.checked) selected.add(project.id); else selected.delete(project.id);
      }
      render();
    };
    includeFinal.onchange = updateSummary;
    const onKeyDown = event => { if (event.key === "Escape") finish(null); };
    window.addEventListener("keydown", onKeyDown);
    shade.onclick = event => { if (event.target === shade) finish(null); };
    render(); queueMicrotask(() => close.focus());
  });
}

// Both node panels use this plugin-owned dialog without importing an extension twice.
app.h3lvProjectManager=projectManagerDialog;
app.h3lvMessageDialog=messageDialog;
app.h3lvConfirmDialog=confirmDialog;

function chooseVideoOutput(outputs) {
  return new Promise(resolve => {
    const shade = element("div", undefined, document.body, "h3lv-shade h3lv-settings-shade");
    const panel = element("div", undefined, shade, "h3lv-settings-panel h3lv-confirm-panel");
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    element("h2", "选择本次分段保存节点", panel);
    element("p", "检测到多个视频输出。顺序生成只执行选中的保存分支。", panel, "h3lv-help");
    const select = element("select", undefined, panel);
    select.setAttribute("aria-label", "分段保存节点");
    for (const [id, node] of outputs) {
      const name = node.class_type === "SaveVideo" ? "原生保存视频" : "VHS Video Combine";
      element("option", `${name} · #${id}`, select).value = id;
    }
    select.value = (outputs.find(([, node]) => node.class_type === "SaveVideo") || outputs[0])[0];
    const finish = value => {
      window.removeEventListener("keydown", onKeyDown);
      shade.remove(); resolve(value);
    };
    const onKeyDown = event => {if (event.key === "Escape") finish(null);};
    window.addEventListener("keydown", onKeyDown);
    const buttons = element("div", undefined, panel, "h3lv-actions");
    actionButton(buttons, "取消", () => finish(null));
    actionButton(buttons, "使用此输出", () => finish(select.value), "primary");
    shade.onclick = event => {if (event.target === shade) finish(null);};
    queueMicrotask(() => select.focus());
  });
}

async function buildGenerationPayload() {
  const snapshot = await app.graphToPrompt();
  const owners = Object.entries(snapshot.output).filter(([, node]) => node.class_type === "H3LVUnified");
  if (owners.length === 1 && owners[0][1].inputs?.backend === "RunningHub") {
    const videos = Object.entries(snapshot.output).filter(([, node]) =>
      ["SaveVideo", "VHS_VideoCombine"].includes(node.class_type));
    const videoId = videos.length === 1 ? videos[0][0] :
      (videos.length ? await chooseVideoOutput(videos) : "");
    if (videos.length && !videoId) throw new Error("已取消选择视频输出；没有提交生成任务。");
    return {prompt:snapshot.output, workflow:snapshot.workflow,
      loader_id:owners[0][0], video_id:videoId, client_id:api.clientId || ""};
  }
  const {loaderId, outputs} = generationOutputs(snapshot.output);
  const videoId = outputs.length === 1 ? outputs[0][0] : await chooseVideoOutput(outputs);
  if (!videoId) throw new Error("已取消选择视频输出；没有提交生成任务。");
  return {prompt: snapshot.output, workflow: snapshot.workflow,
    loader_id: loaderId, video_id: videoId, client_id: api.clientId || ""};
}

const startingProjects = new Set();

async function startApprovedSequence(owner, plan) {
  if (startingProjects.has(plan.id)) {
    toast("顺序生成正在启动", "本次点击没有重复提交任务。");
    return;
  }
  if (plan.controller_active !== false && ["running", "pausing", "stopping", "merging"].includes(plan.run_status)) {
    toast("顺序生成正在进行", "本次点击没有重复提交任务。");
    return;
  }
  startingProjects.add(plan.id);
  try {
    const payload = await buildGenerationPayload();
    const failedIndex = plan.segments.findIndex(row => row.job?.status === "failed");
    if (failedIndex >= 0) {
      const failedRow = plan.segments[failedIndex];
      const failureReason = String(failedRow.job?.error || "上一次任务被停止，或节点没有生成可用视频。");
      const decision = await confirmDialog({
        title: `第 ${failedIndex + 1} 段上次没有生成完成`,
        message: `原因：${failureReason}\n\n将重新生成第 ${failedIndex + 1} 段；成功后自动继续后续分段。`,
        confirmText: `重跑第 ${failedIndex + 1} 段并继续`,
        secondaryText: "重新分析分段",
      });
      if (decision === "secondary") {
        await reanalyzeProject(owner, {ask: false});
        return;
      }
      if (!decision) return;
      const audioMode = payload.prompt[payload.loader_id].inputs.audio_processing;
      await request(`/h3lv/project/${plan.id}/retry`, {index:failedIndex, ...(audioMode ? {audio_processing:audioMode} : {})});
      payload.replace_snapshot = true;
    }
    await request(`/h3lv/project/${plan.id}/run`, payload);
    clearVideoNodePreview(payload.video_id);
    toast("已开始顺序生成", payload.prompt[payload.loader_id].inputs.backend === "RunningHub" ?
      "已选择 RH 生成，任务进度及逐段预览可在审核面板查看。" : "已选择本地生成，分段进度可在审核面板或 ComfyUI 任务队列查看。");
  } finally {
    startingProjects.delete(plan.id);
  }
}

async function checkRunningHub() {
  const payload = await buildGenerationPayload();
  const result = await request("/h3lv/rh-check", payload);
  const sources = {expansion: "MV Prompt Expander", segment_prompt: "本段手写提示词", literal: "Ref2VA固定文本"};
  await messageDialog({title: "RH配置检查通过", message:
    `工作流 ${result.workflow_id} 可读取，MV模板连线检查通过。\n云端 seed：${result.seed}；提示词来源：${sources[result.prompt_source] || result.prompt_source}。\n本次没有上传素材或提交生成。模型是否可加载、额度及实际画面效果仍需真实运行验证。`});
}

async function analyzeOnly(owner) {
  if (owner.widgets?.find(item => item.name === "mode")?.value === "speaking") {
    throw new Error("此旧工作流使用口播模式。请改用 MiniMax H3 · Talking Avatar；原项目和视频保留。");
  }
  const snapshot = await app.graphToPrompt();
  const promptNode = snapshot.output?.[String(owner.id)];
  if (!promptNode) throw new Error("没有在执行图中找到 MV Generator 节点。");
  promptNode.inputs.project_id = "";
  promptNode.inputs.segment_index = 0;
  await api.queuePrompt(0, snapshot, {partialExecutionTargets: [String(owner.id)]});
}

async function reanalyzeProject(owner, {ask = true} = {}) {
  const projectId = String(owner.properties?.h3lv_project || "").trim();
  if (projectId) {
    try {
      const current = await request(`/h3lv/project/${projectId}`);
      if (["running", "pausing", "stopping", "merging"].includes(current.run_status)) {
        throw new Error("生成任务正在运行，不能重新分析。");
      }
    } catch (error) {
      if (String(error?.message || error).includes("生成任务正在运行")) throw error;
    }
  }
  if (ask && !await confirmDialog({
    title: "重新分析并分段？",
    message: "将按节点当前设置创建一个新的分段项目；现有项目和已生成文件不会删除。",
    confirmText: "重新分析并分段",
  })) return false;
  owner.properties = {...owner.properties, h3lv_project: ""};
  const projectWidget = owner.widgets?.find(item => item.name === "project_id");
  if (projectWidget) projectWidget.value = "";
  const previous = document.getElementById("h3lv-panel");
  previous?.querySelector("canvas")?.disposeTimeline?.();
  previous?.remove();
  await analyzeOnly(owner);
  return true;
}

async function openDirectorRules(owner) {
  const selectedMode = "singing";
  const modeLabel = "MV";
  document.getElementById("h3lv-rules")?.remove();
  const shade = element("div", undefined, document.body, "h3lv-shade h3lv-settings-shade");
  shade.id = "h3lv-rules";
  const panel = element("div", undefined, shade, "h3lv-settings-panel h3lv-rules-panel");
  const title = element("div", undefined, panel, "h3lv-title-row");
  element("h2", `${modeLabel}运镜规则`, title);
  actionButton(title, "关闭", () => shade.remove(), "h3lv-close");
  const explanation = "歌曲视频的景别由 allowed_framings 控制，运镜由各能量级别的 energy_movements 控制。这里也可以调整机位角度及相邻运动关系。";
  element("p", `${explanation} 规则不判断图片内容，也不决定音频被切成几段；保存后只用于重新分析的新项目。`, panel, "h3lv-help");
  const rules = await request("/h3lv/rules");
  let fullConfig = JSON.parse(rules.config_text);
  const location = element("p", `当前模式：${modeLabel} · 保存位置：${rules.directory}`, panel, "h3lv-notice");
  const form = element("div", undefined, panel, "h3lv-settings-form");
  const configLabel = element("label", `${modeLabel}运镜配置（JSON）`, form);
  const config = element("textarea", undefined, configLabel, "h3lv-rule-editor h3lv-rule-config");
  config.value = JSON.stringify(fullConfig[selectedMode], null, 2);
  config.rows = 28;
  const buttons = element("div", undefined, panel, "h3lv-actions");
  actionButton(buttons, "保存并校验", async () => {
    try {
      fullConfig[selectedMode] = JSON.parse(config.value);
    } catch (_error) {
      throw new Error(`${modeLabel}规则不是有效的 JSON。`);
    }
    const saved = await request("/h3lv/rules", {
      config_text: JSON.stringify(fullConfig),
    });
    fullConfig = JSON.parse(saved.config_text);
    config.value = JSON.stringify(fullConfig[selectedMode], null, 2);
    location.textContent = `当前模式：${modeLabel} · 保存位置：${saved.directory} · 版本 ${saved.revision}`;
    await messageDialog({title: `${modeLabel}规则已保存`, message: "重新分析音频后，新项目会使用这套MV规则。"});
  }, "primary");
  actionButton(buttons, `恢复${modeLabel}默认规则`, async () => {
    if (!await confirmDialog({
      title: `恢复${modeLabel}默认规则？`,
      message: "恢复MV默认规则，已经生成的项目保留原规则。",
      confirmText: "恢复默认",
      tone: "warning",
    })) return;
    const reset = await request("/h3lv/rules/reset", {mode: selectedMode});
    fullConfig = JSON.parse(reset.config_text);
    config.value = JSON.stringify(fullConfig[selectedMode], null, 2);
    location.textContent = `当前模式：${modeLabel} · 保存位置：${reset.directory} · 版本 ${reset.revision}`;
  });
  shade.onclick = event => { if (event.target === shade) shade.remove(); };
}

const originalWidgetComputeSize = new WeakMap();

function setWidgetHidden(widget, hidden) {
  if (!widget) return;
  if (!originalWidgetComputeSize.has(widget)) originalWidgetComputeSize.set(widget, widget.computeSize);
  widget.hidden = hidden;
  widget.computeSize = hidden ? (() => [0, -4]) : originalWidgetComputeSize.get(widget);
}

function resizeNodeToVisibleWidgets(node) {
  const computed = node.computeSize?.();
  if (computed) node.setSize?.([Math.max(node.size?.[0] || 0, computed[0]), computed[1]]);
  node.setDirtyCanvas?.(true, true);
}

function confidenceClass(value, kind) {
  if (kind === "endpoint") return "neutral";
  if (value === null || value === undefined || value < .5) return "risk";
  return value >= .8 ? "safe" : "review";
}

function needsReplacement(row) {
  return Boolean(row.needs_regeneration && row.job?.status === "completed" && row.job?.video);
}

function segmentStatus(row) {
  if (needsReplacement(row)) return '待重做';
  return {completed:'已完成',failed:'生成失败',rejected:'提交被拒绝',creating_unknown:'创建结果未知',
    submitted:'已提交，待获取结果',queued:'排队中',running:'正在生成',creating:'正在提交'}[row.job?.status] || '待生成';
}

function recoveryRows(plan) {
  return plan.segments.filter(row=>row.job?.backend==='runninghub' && row.job.status==='creating_unknown');
}

function outputPreviewUrl(preview) {
  const query = new URLSearchParams({
    filename: preview.filename,
    subfolder: preview.subfolder || "",
    type: preview.type || "output",
  });
  return api.apiURL(`/view?${query.toString()}`);
}

function referenceSlotLimit() {
  let limit = 0;
  for (const node of app.graph?._nodes || []) {
    if (node.comfyClass !== "MiniMaxH3ReferenceToVideo") continue;
    limit = Math.max(limit, (node.inputs || []).filter(input =>
      /^ref_images\.ref_image_\d+$/.test(String(input.name || "")) && input.link != null).length);
  }
  return limit;
}

function referencePreviewUrl(projectId, name) {
  return api.apiURL(`/h3lv/project/${encodeURIComponent(projectId)}/refs/${encodeURIComponent(name)}`);
}

async function uploadReferenceImage(projectId, index, file) {
  const form = new FormData();
  form.append("index", String(index));
  form.append("image", file, file.name);
  const response = await api.fetchApi(
    `/h3lv/project/${encodeURIComponent(projectId)}/refs`, {method: "POST", body: form});
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(result.error || "参考图上传失败。");
  return result.name;
}

async function removeReferenceImage(projectId, name) {
  try {
    await request(`/h3lv/project/${encodeURIComponent(projectId)}/refs/remove`, {name});
  } catch {}
}

function showFinalOnVideoNode(preview, projectId, videoId) {
  if (!preview?.filename) return false;
  const nodes = app.graph?._nodes || [];
  const owners = nodes.filter(node => node.comfyClass === "H3LVUnified");
  const ownerProjects = owners.map(node => String(
    node.properties?.h3lv_project || node.widgets?.find(item => item.name === "project_id")?.value || ""
  ).trim()).filter(Boolean);
  if (!projectId || !ownerProjects.includes(String(projectId))) return false;
  const videos = nodes.filter(node => ["VHS_VideoCombine", "SaveVideo"].includes(node.comfyClass)
    && (!videoId || String(node.id) === String(videoId)));
  if (videos.length !== 1) return false;
  const key = `${preview.subfolder || ""}/${preview.filename}`;
  if (videos[0].__h3lvFinalPreview === key) return true;
  if (videos[0].comfyClass === "SaveVideo") {
    api.dispatchCustomEvent("executed", {
      node: String(videos[0].id), display_node: String(videos[0].id),
      output: {images: [{filename: preview.filename, subfolder: preview.subfolder || "",
        type: preview.type || "output"}], animated: [true]},
    });
  } else if (typeof videos[0].updateParameters === "function") {
    videos[0].updateParameters(preview, true);
  } else return false;
  videos[0].__h3lvFinalPreview = key;
  return true;
}

function clearVideoNodePreview(videoId) {
  const videos = (app.graph?._nodes || []).filter(node =>
    ["VHS_VideoCombine", "SaveVideo"].includes(node.comfyClass)
    && (!videoId || String(node.id) === String(videoId)));
  if (videos.length !== 1) return false;
  const node = videos[0];
  delete node.__h3lvFinalPreview;
  if (node.comfyClass === "SaveVideo") {
    api.dispatchCustomEvent("executed", {node: String(node.id), display_node: String(node.id),
      output: {images: [], animated: [true]}});
    return true;
  }
  const preview = node.widgets?.find(widget => widget.name === "videopreview");
  if (!preview) return false;
  preview.videoEl?.pause();
  preview.videoEl?.removeAttribute("src");
  preview.videoEl?.load();
  if (preview.videoEl) preview.videoEl.hidden = true;
  preview.imgEl?.removeAttribute("src");
  if (preview.imgEl) preview.imgEl.hidden = true;
  if (preview.parentEl) preview.parentEl.hidden = true;
  if (preview.value && typeof preview.value === "object") preview.value.params = {};
  preview.aspectRatio = null;
  node.setDirtyCanvas?.(true, true);
  return true;
}

function showProjectVideoPreview(plan) {
  // A state request can finish after the user switches workflow tabs.
  const bound=(app.graph?._nodes || []).some(node=>node.comfyClass==='H3LVUnified' &&
    String(node.properties?.h3lv_project || node.widgets?.find(w=>w.name==='project_id')?.value || '')===String(plan.id));
  if(!bound)return false;
  const latest=[...(plan.segments || [])].reverse().find(row=>
    row.job?.status==='completed' && !needsReplacement(row) && row.video_preview?.filename);
  const preview=!plan.final_stale && plan.final_preview?.filename ? plan.final_preview : latest?.video_preview;
  return showFinalOnVideoNode(preview,plan.id,plan.video_output_id);
}

async function restoreFinalVideoPreview() {
  const owners = (app.graph?._nodes || []).filter(node => node.comfyClass === "H3LVUnified");
  const projectIds = [...new Set(owners.map(node => String(
    node.properties?.h3lv_project || node.widgets?.find(item => item.name === "project_id")?.value || ""
  ).trim()).filter(Boolean))];
  for (const projectId of projectIds) {
    try {
      const plan = await request(`/h3lv/project/${encodeURIComponent(projectId)}`);
      showProjectVideoPreview(plan);
    } catch {}
  }
}

function statusText(plan) {
  const completed = plan.segments.filter(row => row.job?.status === "completed" && !needsReplacement(row)).length;
  const stale = plan.segments.filter(needsReplacement).length;
  const state = {draft:"待确认", running:"生成中", completed:"已完成", failed:"失败", paused:"已暂停",
    stopped:"已停止", pausing:"等待当前段完成后暂停", stopping:"等待当前段完成后停止", merging:"合并中"}[plan.run_status] || plan.run_status;
  return `状态：${state} · ${plan.approved ? "方案已确认" : "待确认"} · ${completed}/${plan.segments.length} 段可用`+
    `${stale ? ` · ${stale}段待重生成` : ""}${plan.final_stale ? " · 当前成片为旧版" : ""}${plan.error ? ` · ${plan.error_info?.summary || "操作失败，请查看下方原因"}` : ""}`+
    (progressText(plan) ? `\n${progressText(plan)}` : '');
}

async function openReview(owner) {
  let dirty = false;
  let canvas;
  const previous = document.getElementById("h3lv-panel");
  previous?.querySelector("canvas")?.disposeTimeline?.();
  previous?.remove();
  const shade = element("div", undefined, document.body, "h3lv-shade");
  shade.id = "h3lv-panel";
  shade.setAttribute("role", "dialog");
  shade.setAttribute("aria-modal", "true");
  shade.setAttribute("aria-label", "MiniMax H3 · MV Generator");
  const panel = element("div", undefined, shade, "h3lv-panel");
  const header = element("header", undefined, panel, "h3lv-header");
  const titleRow = element("div", undefined, header, "h3lv-title-row");
  element("h2", "MiniMax H3 · MV Generator", titleRow);
  actionButton(titleRow, "关闭", async () => {
    if (dirty) {
      const decision = await confirmDialog({
        title: "保存修改后关闭？",
        message: "切点、画面类型、导演简报或素材设置还有未保存的修改。可以保存并确认分段后关闭；参考图是否齐全会在开始生成时检查。",
        confirmText: "保存并确认后关闭",
        secondaryText: "不保存并关闭",
        secondaryClass: "stop",
        tone: "warning",
      });
      if (!decision) return;
      if (decision !== "secondary") await saveAndApprove();
    }
    canvas?.disposeTimeline?.();
    shade.remove();
  }, "h3lv-close");
  const projectRow = element("div", undefined, header, "h3lv-project-row");
  const selectLabel = element("label", "分析项目", projectRow);
  const select = element("select", undefined, selectLabel);
  async function initialError(error) {
    canvas?.disposeTimeline?.();
    shade.remove();
    await messageDialog({title:"项目加载失败", message:error.message || String(error), tone:"error"});
  }
  let projects;
  try { projects = await request("/h3lv/projects"); }
  catch (error) { if (shade.isConnected) await initialError(error); return; }
  if (!shade.isConnected) return;
  function populateProjects(preferredId = select.value) {
    select.replaceChildren();
    for (const project of projects) {
      const mode = project.mode === "speaking" ? "口播" : "唱歌";
      const option = element("option", projectLabel(project, `${new Date(project.created*1000).toLocaleString()} · ${mode} · ${project.duration.toFixed(2)}s · ${project.count}段 · ${project.id.slice(0,8)}`), select);
      option.value = project.id;
    }
    if (projects.some(project => project.id === preferredId)) select.value = preferredId;
  }
  const widget = owner.widgets?.find(item => item.name === "project_id");
  const preferred = owner.properties?.h3lv_project || widget?.value;
  populateProjects(preferred);
  actionButton(projectRow, "重命名", async () => {
    if (await renameProject(projects.find(item => item.id === select.value), "/h3lv", request)) populateProjects();
  });
  actionButton(projectRow, "管理项目", async () => {
    if (dirty) throw new Error("请先保存当前修改，或关闭面板放弃修改后再管理项目。");
    const currentId = select.value;
    const result = await projectManagerDialog(currentId);
    if (!result?.deleted?.length && !result?.renamed) return;
    if (result.deleted.includes(currentId)) {
      if (widget) widget.value = "";
      owner.properties = {...owner.properties, h3lv_project:""};
      owner.setDirtyCanvas?.(true, true);
      clearVideoNodePreview();
      canvas.disposeTimeline?.();
      shade.remove();
      toast("当前分析项目已删除", "请重新分析音频，或再次打开面板选择其他项目。");
      return;
    }
    projects = await request("/h3lv/projects");
    populateProjects(currentId);
    await load();
  }, "project-manager");
  const defaultRow = element("label", "默认参考图张数", projectRow, "h3lv-default-references");
  const defaultSelect = element("select", undefined, defaultRow);
  defaultSelect.onchange = () => { if (plan) markDirty(); };

  function syncDefaultReferenceControl() {
    const available = referenceSlotLimit();
    const current = plan?.reference_default_count;
    const highest = Math.max(available, Number.isInteger(current) ? current : 0);
    defaultSelect.replaceChildren();
    const fallback = element("option", "全部（沿用画布）", defaultSelect);
    fallback.value = "all";
    for (let count = 0; count <= highest; count += 1) {
      const item = element("option", String(count), defaultSelect);
      item.value = String(count);
    }
    defaultSelect.value = current === null || current === undefined ? "all" : String(current);
    defaultRow.hidden = Boolean(plan?.materials_version) || available === 0;
  }

  function defaultReferenceText() {
    const value = plan?.reference_default_count;
    if (value === null || value === undefined) return "画布上全部已接出的图片";
    if (!value) return "不使用参考图";
    return `画布上的前 ${value} 张`;
  }

  const status = element("div", "", header, "h3lv-status");
  const errorCard = element("section", undefined, header, "h3lv-error-card");
  errorCard.hidden = true;
  const controls = element("div", undefined, header, "h3lv-actions");
  const content = element("main", undefined, panel, "h3lv-content");
  const overview = element("section", undefined, content, "h3lv-overview");
  element("p", "先看整曲切点和风险，再逐段试听。调整完成后保存并确认；在生成工作流中点击绿色按钮启动完整循环。", overview, "h3lv-help");
  const notice = element("div", "", overview, "h3lv-notice");
  canvas = element("canvas", undefined, overview, "h3lv-timeline");
  canvas.tabIndex = 0;
  canvas.setAttribute("role", "img");
  canvas.setAttribute("aria-label", "整首歌原曲和人声波形；内部切点可用鼠标或触控拖动，键盘用户可使用下方结束时间输入框");
  let selectedTrack = "original";
  const selectedBar = element("div", undefined, overview, "h3lv-selected-bar");
  const selectedInfo = element("div", undefined, selectedBar, "h3lv-selected-info");
  const trackSwitch = element("div", undefined, selectedInfo, "h3lv-track-switch");
  const trackButtons = {};
  for (const [value, label] of [["original", "原曲"], ["vocals", "人声"]]) {
    const button = element("button", label, trackSwitch, "h3lv-track-button");
    button.type = "button";
    button.onclick = () => selectTrack(value);
    trackButtons[value] = button;
  }
  const selectedText = element("strong", "", selectedInfo);
  const selectedAudio = element("audio", undefined, selectedBar);
  selectedAudio.controls = true;
  selectedAudio.preload = "metadata";
  const defaultMaterials = element("details", undefined, content, "h3lv-default-materials");
  let defaultEditor = null;
  const segmentsBody = element("section", undefined, content, "h3lv-segments");
  const projectSettings = element('details', undefined, content, 'h3lv-project-settings');
  element('summary', '项目设置与生成参数', projectSettings);
  const settingsText = element('p', '', projectSettings, 'h3lv-notice');
  projectSettings.ontoggle = async () => {
    if (!projectSettings.open || !plan) return;
    const id=plan.id;
    settingsText.textContent='正在读取已保存的生成参数…';
    try {
      const value=await request(endpoint('/settings'));
      if (plan.id!==id) return;
      settingsText.textContent=`项目ID：${value.project_id}\n${value.fps} fps · 单段最长 ${plan.max_seconds} 秒`+
        (value.recorded ? `\n生成后端：${value.backend}${value.workflow_id ? ` · RH 工作流ID：${value.workflow_id}` : ''}\n以下为最近一次生成保存的参数；新任务使用提交时的工作流配置。\n`+
          value.nodes.map(node=>`${node.type} #${node.id}：`+Object.entries(node.values).map(([key,val])=>`${key}=${val}`).join(' · ')).join('\n') : '\n尚无生成参数记录；首次生成时读取工作流配置。');
    } catch(error) {if(plan.id===id)settingsText.textContent=error.message;}
  };
  const recovery = element('details', undefined, content, 'h3lv-project-settings');
  element('summary', 'RH 异常任务恢复', recovery);
  element('p','仅创建结果未知时，核实RH任务列表后绑定已有任务ID；确认云端没有该任务时可清除占位。下载失败或已有任务ID时，直接点击顶部“开始 / 继续生成”。',recovery,'h3lv-help');
  const recoveryNotice=element('p','',recovery,'h3lv-notice');
  const recoveryActions=element('div',undefined,recovery,'h3lv-actions');
  const recoveryIndex=element('select',undefined,recoveryActions);
  recoveryIndex.setAttribute('aria-label','恢复段号');
  const recoveryId=element('input',undefined,recoveryActions);
  recoveryId.placeholder='RH任务ID';recoveryId.setAttribute('aria-label','RH任务ID');
  const recoverButton=actionButton(recoveryActions,'绑定任务ID',async()=>{
    if(dirty || busy(plan))throw new Error('请先保存修改，并等待当前任务停止。');
    const index=Number(recoveryIndex.value);
    if(!recoveryRows(plan).some(row=>row.index===index))throw new Error('没有创建结果未知的RH任务可绑定。');
    await request(endpoint('/rh-recover'),{index,task_id:recoveryId.value});
    recoveryId.value='';await load();
  });
  const clearUnknown = actionButton(recoveryActions, '已核实 RH 无此任务', async () => {
    if (dirty || busy(plan)) throw new Error('请先保存修改，并等待当前任务停止。');
    const row = recoveryRows(plan).find(item => item.index === Number(recoveryIndex.value));
    if (!row) throw new Error('请选择创建结果未知的分段。');
    const target = endpoint('/rh-recover');
    if (!await confirmDialog({title:'确认 RH 没有这次任务？', message:'请先到 RunningHub 任务列表核对。清除后可重新生成本段，重新提交会产生新的计费任务。', confirmText:'已核实，清除占位'})) return;
    if (target !== endpoint('/rh-recover')) throw new Error('当前项目已切换，请重新核实。');
    await request(target, {index:row.index, confirmed_no_task:true, expected_created:row.job.created ?? null});
    await load();
  });
  let plan = null;
  let analysis = null;
  let rows = [];
  let details = [];
  let selected = 0;
  const endpoint = (suffix = "") => `/h3lv/project/${encodeURIComponent(select.value)}${suffix}`;
  const state = () => ({plan, analysis, rows, selected});

  function markDirty() {
    dirty = true;
    const completed = plan.segments.filter(row => row.job?.status === "completed" && !needsReplacement(row)).length;
    status.textContent = `状态：draft · 修改未保存，尚不可生成 · ${completed}/${plan.segments.length} 段完成`;
    status.classList.add("is-dirty");
  }
  function previewUrl(index, vocals = false) {
    const start = index === 0 ? 0 : Number(rows[index-1].end.value);
    const end = Number(rows[index].end.value);
    return api.apiURL(endpoint(`/audio?index=${index}&start=${start.toFixed(6)}&end=${end.toFixed(6)}`+
      `${vocals ? "&vocals=1" : ""}&revision=${plan.revision}`));
  }
  function selectedPreviewUrl(index) {
    return previewUrl(index, selectedTrack === "vocals");
  }
  function syncTrackSwitch() {
    for (const [value, button] of Object.entries(trackButtons)) {
      button.classList.toggle("is-active", value === selectedTrack);
      button.setAttribute("aria-pressed", String(value === selectedTrack));
    }
  }
  function selectTrack(value) {
    if (selectedTrack === value) return;
    selectedTrack = value;
    syncTrackSwitch();
    if (rows.length) selectedAudio.src = selectedPreviewUrl(selected);
    updateSelected(selected, false);
  }
  syncTrackSwitch();
  function refreshPreviewAudio(index) {
    if (!rows[index]) return;
    if (selected === index || selected === index+1) selectedAudio.src = selectedPreviewUrl(selected);
    if (rows[index].audio) rows[index].audio.src = previewUrl(index);
  }
  function updateSelected(index, refreshAudio = true) {
    if (!plan?.segments.length) return;
    selected = Math.max(0, Math.min(plan.segments.length-1, index));
    const start = selected === 0 ? 0 : Number(rows[selected-1].end.value);
    const end = Number(rows[selected].end.value);
    selectedText.textContent = `当前试听（${selectedTrack === "vocals" ? "人声" : "原曲"}）：`+
      `第 ${selected+1} 段 · ${start.toFixed(3)}—${end.toFixed(3)}s`;
    if (refreshAudio) selectedAudio.src = selectedPreviewUrl(selected);
    canvas.drawTimeline?.();
  }
  function refreshDraftDisplays() {
    rows.forEach((item, index) => {
      const start = index === 0 ? 0 : Number(rows[index-1].end.value);
      const end = Number(item.end.value);
      const duration = end-start;
      const editFrames = Math.round(end*24)-Math.round(start*24);
      const generationFrames = 5+17*Math.ceil((Math.max(124, Math.ceil(duration*24), editFrames)-5)/17);
      item.time.textContent = `${start.toFixed(3)}—${end.toFixed(3)}s`;
      item.duration.textContent = `${duration.toFixed(3)}s`;
      item.editFrames.textContent = `${editFrames} 剪辑帧`;
      item.generationFrames.textContent = `${generationFrames} 生成帧`;
      if (index < rows.length-1) {
        const range = cutRange(start, Number(rows[index+1].end.value), plan.max_seconds);
        item.end.min = range.min; item.end.max = range.max;
      }
    });
  }
  function moveBoundary(index, proposed) {
    if (typeof busy === "function" && busy(plan)) return;
    const start = index === 0 ? 0 : Number(rows[index-1].end.value);
    const nextEnd = Number(rows[index+1].end.value);
    const {min: lower, max: upper} = cutRange(start, nextEnd, plan.max_seconds);
    if (lower > upper) return;
    rows[index].end.value = Math.max(lower, Math.min(upper, proposed)).toFixed(3);
    refreshDraftDisplays();
    markDirty();
    updateSelected(index, false);
  }
  createTimeline(canvas, state, index => updateSelected(index), moveBoundary,
    index => { refreshPreviewAudio(index); updateSelected(selected); },
    async (start, end, signal) => {
      const path = endpoint(`/audio?index=0&start=${start.toFixed(6)}&end=${end.toFixed(6)}`);
      const waves = await Promise.all([false, true].map(async vocals => {
        const response = await api.fetchApi(path+(vocals ? "&vocals=1" : ""), {signal});
        if (!response.ok) throw new Error("局部波形读取失败");
        return pcmWavePeaks(await response.arrayBuffer());
      }));
      return {original: waves[0], vocals: waves[1]};
    }, async time => {
      await saveDraft(time);
      await load();
      const summary = projects.find(item => item.id === plan.id);
      if (summary) summary.count = plan.segments.length;
      populateProjects(plan.id);
    }, async index => {
      await saveDraft(undefined, index);
      selected = index;
      await load();
      const summary = projects.find(item => item.id === plan.id);
      if (summary) summary.count = plan.segments.length;
      populateProjects(plan.id);
    });

  function renderCards() {
    segmentsBody.replaceChildren(); rows = []; details = [];
    plan.segments.forEach(row => {
      const card = element("details", undefined, segmentsBody, "h3lv-card");
      const summary = element("summary", undefined, card);
      const main = element("span", undefined, summary, "h3lv-summary-main");
      element("strong", `第 ${row.index+1} 段`, main);
      const time = element("span", `${row.start.toFixed(3)}—${row.end.toFixed(3)}s`, main, "h3lv-time");
      const duration = element("span", `${row.duration.toFixed(3)}s`, main, "h3lv-duration");
      element("span", row.reason || "未标注切点原因", summary, "h3lv-reason");
      element("span", segmentStatus(row), summary, needsReplacement(row) ? "h3lv-chip risk" : "h3lv-chip neutral");
      card.ontoggle = () => {
        if (!card.open) return;
        if (segmentAudio.preload !== "metadata") segmentAudio.preload = "metadata";
        details.forEach(other => { if (other !== card) other.open = false; });
        updateSelected(row.index);
      };
      const body = element("div", undefined, card, "h3lv-card-body");
      const inner = element("div", undefined, body, "h3lv-segment-editor");
      let resultPanel;
      if (row.video_preview?.filename) {
        body.classList.add("has-preview");
        resultPanel = element("div", undefined, body, "h3lv-segment-result");
        const preview = element("figure", undefined, resultPanel, "h3lv-segment-preview");
        element("figcaption", row.replacement_previous_job || needsReplacement(row) ? "上一版结果 · 新版成功后替换" : "当前分段结果", preview);
        const video = element("video", undefined, preview);
        video.controls = true;
        video.preload = "metadata";
        video.playsInline = true;
        video.src = outputPreviewUrl(row.video_preview);
      }
      element("p", row.text || "未识别出文字，人声状态仍需试听确认。", inner, "h3lv-lyrics");
      if (row.asr_suspicious_text) {
        element("p", `疑似 ASR 识别幻觉，已忽略：${row.asr_suspicious_text}`,
          inner, "h3lv-lyrics h3lv-asr-suspicious");
      }
      if (row.warnings?.length) {
        const warningList = element("ul", undefined, inner, "h3lv-warnings");
        row.warnings.forEach(warning => element("li", warning, warningList));
      }
      const metrics = element("div", undefined, inner, "h3lv-metrics");
      const generationFrames = element("span", `${row.generation_frames} 生成帧`, metrics);
      const editFrames = element("span", `${row.edit_frames} 剪辑帧`, metrics);
      const end = document.createElement("input");
      end.type = "number"; end.step = ".01"; end.value = row.end;
      end.disabled = row.index === plan.segments.length-1 || busy(plan);
      const range = cutRange(row.start, plan.segments[row.index+1]?.end ?? row.end, plan.max_seconds);
      end.min = range.min; end.max = range.max;
      end.oninput = () => {
        if (!Number.isFinite(Number(end.value))) return;
        refreshDraftDisplays(); markDirty(); updateSelected(selected, false); canvas.drawTimeline?.();
      };
      end.onchange = () => { refreshPreviewAudio(row.index); updateSelected(selected); };
      element("p", "本段原曲试听（包含伴奏、前奏和间奏，可拖动进度条）", inner, "h3lv-audio-label");
      const segmentAudio = element("audio", undefined, inner, "h3lv-segment-audio");
      segmentAudio.controls = true;
      segmentAudio.preload = "none";
      segmentAudio.src = api.apiURL(endpoint(`/audio?index=${row.index}&revision=${plan.revision}`));
      let note, rowRefs, renderReferences, materialControls, visualTypeSelect, shotIntent;
      if (plan.materials_version) {
        materialControls = materialEditor(inner, {projectId:plan.id, index:row.index,
          refs:row.refs || [], note:row.material_note || "",
          source:row.reference_source || (row.refs?.length ? "custom" : "default"),
          defaults:() => ({refs:defaultEditor.refs, note:defaultEditor.getNote()}), changed:markDirty,
          unified:true, shotRequest:row.shot_request, legacyIntent:row.shot_intent || ''});
        note = materialControls.note; rowRefs = materialControls.refs; renderReferences = materialControls.renderRefs;
      } else {
      note = element("textarea", undefined, inner, "h3lv-material-note");
      note.value = row.material_note || "";
      note.placeholder = "本段素材说明，例如：图1是人物，图2是场景。编号要和下面的参考图顺序一致。";
      note.oninput = markDirty;
      const referenceBlock = element("div", undefined, inner, "h3lv-references");
      const referenceHeader = element("div", undefined, referenceBlock, "h3lv-reference-header");
      element("span", "本段参考图", referenceHeader, "h3lv-audio-label");
      const referenceLimit = referenceSlotLimit();
      const referenceList = element("div", undefined, referenceBlock, "h3lv-reference-list");
      rowRefs = Array.isArray(row.refs) ? [...row.refs] : [];
      if (!referenceLimit) {
        element("p", "当前工作流还没有接出 ref_image 槽位：请先在画布上用“加载图像”节点依次接到 "
          + "MiniMax H3 视频参考节点的 ref_image_0、ref_image_1……每接一个槽位，可用的参考图就多一张。",
          referenceBlock, "h3lv-reference-empty");
      }
      renderReferences = () => {
        referenceList.replaceChildren();
        if (!rowRefs.length) {
          element("p", `本段未配置参考图，将使用默认参考图（${defaultReferenceText()}）。`,
            referenceList, "h3lv-reference-empty");
          return;
        }
        rowRefs.forEach((name, position) => {
          const item = element("figure", undefined, referenceList, "h3lv-reference-item");
          const image = document.createElement("img");
          image.src = referencePreviewUrl(plan.id, name);
          image.alt = `第 ${position + 1} 张参考图`;
          image.loading = "lazy";
          item.append(image);
          element("figcaption", `图${position + 1}`, item);
          const tools = element("div", undefined, item, "h3lv-reference-tools");
          const move = step => {
            if (position + step < 0 || position + step >= rowRefs.length) return;
            [rowRefs[position], rowRefs[position + step]] = [rowRefs[position + step], rowRefs[position]];
            markDirty();
            renderReferences();
          };
          const earlier = element("button", "←", tools, "h3lv-reference-tool");
          earlier.type = "button";
          earlier.title = "前移";
          earlier.disabled = position === 0;
          earlier.onclick = () => move(-1);
          const later = element("button", "→", tools, "h3lv-reference-tool");
          later.type = "button";
          later.title = "后移";
          later.disabled = position === rowRefs.length - 1;
          later.onclick = () => move(1);
          const drop = element("button", "移除", tools, "h3lv-reference-tool");
          drop.type = "button";
          drop.onclick = async () => {
            rowRefs.splice(position, 1);
            markDirty();
            renderReferences();
            await removeReferenceImage(plan.id, name);
          };
        });
      };
      const fileInput = document.createElement("input");
      fileInput.type = "file";
      fileInput.accept = "image/*";
      fileInput.hidden = true;
      fileInput.onchange = async () => {
        const file = fileInput.files?.[0];
        fileInput.value = "";
        if (!file) return;
        addButton.disabled = true;
        try {
          rowRefs.push(await uploadReferenceImage(plan.id, row.index, file));
          markDirty();
          renderReferences();
        } catch (error) {
          await messageDialog({title: "参考图上传失败", message: error.message || String(error), tone: "error"});
        } finally {
          addButton.disabled = false;
        }
      };
      referenceHeader.append(fileInput);
      const addButton = actionButton(referenceHeader,
        referenceLimit ? `＋ 上传参考图（上限 ${referenceLimit} 张）` : "＋ 上传参考图", async () => {
          if (rowRefs.length >= referenceLimit) throw new Error(`本段最多 ${referenceLimit} 张参考图。`);
          fileInput.click();
        }, "reference-add");
      addButton.disabled = !referenceLimit;
      addButton.title = referenceLimit ? "" : "当前画布没有接出 ref_image 槽位";
      actionButton(referenceHeader, "套用到所有分段", async () => {
        if (!await confirmDialog({
          title: "把本段的参考图套用到所有分段？",
          message: "所有分段的参考图列表与素材说明都会被本段的内容覆盖，其他分段已有的参考图会被替换。",
          confirmText: "套用到所有分段",
        })) return;
        rows.forEach(item => {
          item.refs.splice(0, item.refs.length, ...rowRefs);
          item.note.value = note.value;
          item.renderRefs();
        });
        markDirty();
      }, "reference-copy");
      renderReferences();
      }
      if (plan.materials_version) {
        const shotControl = element("div", undefined, inner, "h3lv-shot-control");
        const shotLabel = element("label", "本段画面", shotControl);
        visualTypeSelect = element("select", undefined, shotLabel);
        const performanceLabel = plan.mode === "speaking" ? "人物口播" : "人物演唱";
        for (const [value, label] of [["performance", performanceLabel],
          ["atmosphere", "人物剧情（不演唱）"], ["environment", "空镜环境"]]) {
          const option = element("option", label, visualTypeSelect);
          option.value = value;
        }
        visualTypeSelect.value = row.visual_type || "performance";
        const sectionName = {intro:"前奏", interlude:"间奏", outro:"尾奏"}[row.audio_section];
        const audioHint = row.audio_role === "vocal" ? "检测到识别人声" :
          (row.audio_role === "instrumental" ? `疑似${sectionName || "无人声段"}` : "人声状态需试听确认");
        element("span", `${audioHint}；人物剧情和空镜不使用人声参考。`,
          shotControl, "h3lv-shot-control-help");
      }
      const advanced = element('details', undefined, inner, 'h3lv-shot-advanced');
      const advancedSummary = element('summary', '高级设置', advanced);
      element('p','“本段怎么拍”填写后按你的要求扩写，留空才使用自动简报。以下手写提示词仅用于直连接法。',advanced,'h3lv-help');
      shotIntent=document.createElement('textarea');
      if (!materialControls) {element('p','动作与运镜（旧项目）',advanced,'h3lv-help'); advanced.append(shotIntent);}
      shotIntent.value=row.shot_intent || '';
      shotIntent.placeholder='例如：女人走出房间，镜头缓慢跟随。留空则按图片和自动简报生成。';
      shotIntent.oninput=markDirty;
      const prompt = document.createElement("textarea");
      prompt.value = row.prompt || "";
      let briefSource=row.brief_source || 'legacy';
      if (visualTypeSelect) {
        let currentVisualType = visualTypeSelect.value;
        visualTypeSelect.onchange = async () => {
          const nextVisualType = visualTypeSelect.value;
          if (nextVisualType === currentVisualType) return;
          visualTypeSelect.disabled = true;
          try {
            const result = await request(endpoint("/brief-preview"), {
              revision:plan.revision, index:row.index, visual_type:nextVisualType});
            prompt.value = result.prompt;
            briefSource='automatic';
            updateAdvancedLabel();
            currentVisualType = nextVisualType;
            markDirty();
          } catch (error) {
            visualTypeSelect.value = currentVisualType;
            await messageDialog({title: "导演简报更新失败", message:error.message || String(error), tone:"error"});
          } finally {
            visualTypeSelect.disabled = false;
          }
        };
      }
      const directPrompt = element("details", undefined, advanced, "h3lv-direct-prompt");
      element("summary", "手写提示词（segment_prompt 直连，可选）", directPrompt);
      element("p", "此处文字由 MV Generator 节点的 segment_prompt 原样输出。默认多图扩写接法不读取这里；只有手动把 segment_prompt 接到 H3 的 prompt 时才使用。",
        directPrompt, "h3lv-help");
      const finalPrompt = element("textarea", undefined, directPrompt, "h3lv-direct-prompt-editor");
      finalPrompt.value = row.final_prompt || "";
      finalPrompt.placeholder = "粘贴或输入本段要直接发送给 H3 的提示词。插件不扩写、不校验、不回退。";
      finalPrompt.spellcheck = false;
      function updateAdvancedLabel() {
        advancedSummary.textContent = '高级设置' + (finalPrompt.value ? ' · 已有手写提示词' : '');
      }
      finalPrompt.oninput = () => {updateAdvancedLabel(); markDirty();};
      updateAdvancedLabel();
      rows.push({end, prompt, finalPrompt, shotIntent, getBriefSource:()=>briefSource, note, materialControls, visualType:visualTypeSelect,
        refs: rowRefs, renderRefs: renderReferences, duration, time,
        generationFrames, editFrames, audio:segmentAudio});
      details.push(card);
      const resultControls = element("div", undefined, resultPanel || inner, "h3lv-result-controls");
      const live=element('p','',resultControls,'h3lv-live-progress');
      live.dataset.index=String(row.index);
      if (busy(plan) && plan.progress?.index===row.index) live.textContent=progressText(plan);
      if (row.job?.backend === "runninghub") {
        element("p", `RunningHub · ${row.job.task_id || "创建结果未知"}${row.job.provider_status ? ` · ${row.job.provider_status}` : ""}`, resultControls, "h3lv-job");
        if (row.job.status === "creating_unknown") element('p','请在面板底部“RH 异常任务恢复”中绑定已有任务ID。',resultControls,'h3lv-help');
      }
      if (row.job || needsReplacement(row)) {
        element('p',seedText(row),resultControls,'h3lv-help');
        element("p", `生成状态：${segmentStatus(row)}${needsReplacement(row) ? ` · ${row.regeneration_reason || "需要重新生成"}` : ""}`+
          `${row.job?.error ? ` · ${row.job.error}` : ""}`, resultControls, "h3lv-job");
        actionButton(resultControls, "将本段加入重做", async () => {
          if (dirty) throw new Error("请先保存并确认当前修改。");
          if (!plan.approved) throw new Error("请先保存并确认分段方案。");
          const audioMode = owner.widgets?.find(widget => widget.name === "audio_processing")?.value;
          await request(endpoint("/retry"), {index:row.index, reroll:true, ...(audioMode ? {audio_processing:audioMode} : {})});
          toast('已加入重做','点击顶部“开始 / 继续生成”执行。当前结果保留。');
          await load();
        }, "segment-run");
        element('p','加入后，点击顶部“开始 / 继续生成”执行。插件自动为本段换新种子，无需手动改画布采样器种子。失败重试沿用本次种子，当前结果保留。',resultControls,'h3lv-help');
      }
      if (row.takes?.length) {
        actionButton(resultControls, `恢复上一版（${row.takes.length}）`, async () => {
          if (!await confirmDialog({
            title: `恢复第 ${row.index+1} 段上一版？`,
            message: "恢复后不会重跑其他片段，但需要重新合成最终视频。",
            confirmText: "恢复上一版",
          })) return;
          await request(endpoint("/restore"), {index: row.index}); await load();
        });
      }
      if (row.failed_attempts?.length) {
        element("p", `保留了 ${row.failed_attempts.length} 次失败的新版本记录；当前仍采用上一个成功版本。`, resultControls, "h3lv-job");
      }
    });
  }

  async function load() {
    if (!select.value) {
      status.textContent = "还没有分析项目，请先运行 H3 音频分析节点。";
      notice.textContent = "没有可审核的项目。";
      return;
    }
    plan = await request(endpoint());
    settingsText.textContent=`项目ID：${plan.id}`;
    if(projectSettings.open)void projectSettings.ontoggle();
    recovery.hidden=plan.generation_backend!=='runninghub' && !plan.segments.some(row=>row.job?.backend==='runninghub');
    const unknown=recoveryRows(plan);
    recoveryIndex.replaceChildren();
    for(const row of unknown){const option=element('option',`第 ${row.index+1} 段`,recoveryIndex);option.value=String(row.index);}
    recoveryNotice.textContent=unknown.length ? '绑定后，点击顶部“开始 / 继续生成”查询并获取原任务结果。' : '当前没有创建结果未知的RH任务，无需手动绑定。';
    recoverButton.disabled=busy(plan) || dirty || !unknown.length;
    recoverButton.dataset.busy=String(recoverButton.disabled);
    clearUnknown.disabled=recoverButton.disabled;clearUnknown.dataset.busy=recoverButton.dataset.busy;
    recoveryIndex.disabled=recoverButton.disabled;recoveryId.disabled=recoverButton.disabled;
    if (!plan.materials_version && !plan.segments.some(row => row.job)) {
      plan = await request(endpoint("/edit"), {revision:plan.revision, materials:{refs:[], note:""},
        segments:plan.segments.map(row => ({...row, reference_source:row.refs?.length ? "custom" : "default"}))});
    }
    syncDefaultReferenceControl();
    const defaultOpen = defaultMaterials.open;
    defaultMaterials.replaceChildren();
    const defaultHeader = element("summary", undefined, defaultMaterials, "h3lv-default-materials-header");
    const defaultHeaderText = element("div", undefined, defaultHeader, "h3lv-default-materials-title");
    element("h3", "项目默认参考图", defaultHeaderText);
    const defaultToggle = element("span", defaultOpen ? "收起" : "展开", defaultHeader,
      "h3lv-default-materials-toggle");
    defaultMaterials.open = defaultOpen;
    defaultMaterials.ontoggle = () => {
      defaultToggle.textContent = defaultMaterials.open ? "收起" : "展开";
    };
    if (plan.materials_version) {
      element("p", "上传一次，所有使用默认的分段自动继承；本段自定义的图片保持独立。",
        defaultHeaderText, "h3lv-help");
      defaultEditor = materialEditor(defaultMaterials, {projectId:plan.id, refs:plan.default_refs || [],
        note:plan.default_material_note || "",
        extraReferences:() => rows.map(row => row.materialControls?.inheritedText()).filter(Boolean).join("\n"),
        reorder:(before, after) => rows.forEach(row => row.materialControls?.remapInherited(before, after)),
        changed:() => {markDirty(); rows.forEach(row => row.renderRefs());}});
    } else {
      element("p", "当前沿用画布参考图。启用内置素材后，请上传默认图并核对每段用途。",
        defaultHeaderText, "h3lv-help");
      actionButton(defaultMaterials, "启用内置素材管理", async () => {
        if (dirty) throw new Error("请先保存当前修改。");
        await request(endpoint("/edit"), {revision:plan.revision, materials:{refs:[], note:""},
          segments:plan.segments.map(row => ({...row, reference_source:row.refs?.length ? "custom" : "default"}))});
        await load();
      });
    }
    analysis = await request(endpoint("/analysis"));
    if (widget) widget.value = plan.id;
    owner.properties = {...owner.properties, h3lv_project: plan.id};
    showProjectVideoPreview(plan);
    dirty = false; selected = Math.min(selected, plan.segments.length-1);
    status.textContent = statusText(plan);
    canvasProgress(owner,canvasProgressText(plan));
    renderFailure(errorCard, plan.error ? (plan.error_info || {
      summary:"旧任务失败记录", reason:plan.error,
      action:"旧记录可能没有保存节点详情，请下载错误日志核对；不能仅凭总错误判断为提示词问题。"
    }) : null, {locate: (id, type) => {
      if (dirty) {
        toast("请先保存修改", "保存分段修改后再定位节点，避免丢失未保存内容。", "warn"); return;
      }
      const node = app.graph?.getNodeById(id);
      if (!node || (type && node.comfyClass !== type)) {
        toast("当前画布没有对应节点", "请打开生成时使用的本地工作流核对。", "warn"); return;
      }
      app.canvas.selectNode(node);
      app.canvas.centerOnNode(node);
      shade.style.display = "none";
      toast("已定位节点", "修复后重新打开分段面板继续。");
      canvas.disposeTimeline?.(); shade.remove();
    }});
    status.textContent += ` · ${plan.generation_backend === "runninghub" ? "RunningHub" : "本地"}`;
    status.classList.remove("is-dirty");
    const failedIndex = plan.segments.findIndex(row => row.job?.status === "failed");
    runButton.textContent = failedIndex >= 0 ? `▶ 重试第 ${failedIndex+1} 段并继续` :
      "开始 / 继续生成";
    runButton.disabled=busy(plan);
    runButton.dataset.busy=String(busy(plan));
    notice.textContent = analysis.available === false ? analysis.reason :
      `诊断：${analysis.phrases?.length || 0} 个识别句段 · ${analysis.sections?.length || 0} 个疑似无人声区 · `+
      `${analysis.rhythm?.tempo_bpm ? `约 ${analysis.rhythm.tempo_bpm} BPM（仅次级参考）` : "未取得稳定节拍参考"}`+
      ` · 运镜：${plan.mode === "speaking" ? "口播固定机位规则" : "唱歌动态规则"}`+
      `${analysis.legacy_notice ? ` · ${analysis.legacy_notice}` : ""}`;
    renderCards();
    segmentsBody.querySelectorAll('.segment-run').forEach(button=>{button.disabled=busy(plan);button.dataset.busy=String(busy(plan));});
    updateSelected(selected);
    if (details[selected]) details[selected].open = true;
    if (plan.final_video && plan.final_preview?.filename) {
      const result = element("section", undefined, segmentsBody, "h3lv-result");
      const resultHeader = element("div", undefined, result, "h3lv-result-header");
      element("h3", plan.final_stale ? "当前旧版成片（有片段待更新）" : "合并结果", resultHeader);
      const revealButton = actionButton(resultHeader, "打开文件位置", async () => {
        await request(endpoint("/reveal-final"), {});
        revealButton.textContent = "已打开并选中文件";
        await new Promise(resolve => setTimeout(resolve, 1200));
        revealButton.textContent = "打开文件位置";
      }, "reveal-final");
      const video = element("video", undefined, result);
      video.controls = true;
      video.preload = "metadata";
      video.playsInline = true;
      video.src = outputPreviewUrl(plan.final_preview);
    }
  }

  async function saveDraft(splitTime, removeCut) {
    let revision = plan.revision;
    if (dirty || splitTime !== undefined || removeCut !== undefined) {
      const saved = await request(endpoint("/edit"), {revision,
        ...(splitTime !== undefined ? {split_time:splitTime} : {}),
        ...(removeCut !== undefined ? {remove_cut:removeCut} : {}),
        reference_default_count: defaultSelect.value === "all" ? null : Number(defaultSelect.value),
        ...(plan.materials_version ? {materials:{refs:defaultEditor.refs, note:defaultEditor.getNote()}} : {}),
        segments: rows.map(row => ({end: Number(row.end.value), prompt: row.prompt.value,
          shot_intent:row.shotIntent.value, brief_source:row.getBriefSource(),
          ...(row.materialControls?.getRequest() !== undefined ? {shot_request:row.materialControls.getRequest()} : {}),
          final_prompt: row.finalPrompt.value,
          material_note: row.materialControls ? row.materialControls.getNote() : row.note.value, refs: row.refs,
          ...(row.materialControls ? {reference_source:row.materialControls.source.value,
            visual_type:row.visualType.value, brief_matches_visual_type:true} : {})}))});
      if (splitTime !== undefined && saved.segments.length !== rows.length+1) {
        throw new Error('后台尚未加载增加切点功能，请重启ComfyUI并刷新页面后重试。');
      }
      if (removeCut !== undefined && saved.segments.length !== rows.length-1) {
        throw new Error('后台尚未加载删除切点功能，请重启ComfyUI并刷新页面后重试。');
      }
      plan = saved; revision = saved.revision; dirty = false;
    }
    return revision;
  }
  async function saveAndApprove() {
    const revision = await saveDraft();
    const approved = await request(endpoint("/approve"), {revision});
    plan = approved;
    dirty = false;
    return approved;
  }
  actionButton(controls, "保存并确认", async () => {
    if (!await confirmDialog({
      title: "保存并确认分段？",
      message: "请确认已经试听并检查所有切点。保存后，这个项目将允许开始顺序生成。",
      confirmText: "保存并确认",
    })) return;
    try {await saveAndApprove();}
    finally {await load();}
  }, "primary");
  actionButton(controls, "重新分析分段", async () => {
    await reanalyzeProject(owner);
  });
  const runButton = actionButton(controls, "开始 / 继续生成", async () => {
    if (dirty) throw new Error("请先保存修改并重新确认。");
    if (!plan?.approved) throw new Error("请先确认分段。");
    const restoreStatus = () => {
      if (!plan) return;
      status.textContent = `${statusText(plan)} · ${plan.generation_backend === "runninghub" ? "RunningHub" : "本地"}`;
      canvasProgress(owner, canvasProgressText(plan));
    };
    status.textContent='正在准备提交请求，尚未确认生成任务接收';
    canvasProgress(owner,status.textContent);
    try {
      const payload = await buildGenerationPayload();
      const failedIndex = plan.segments.findIndex(row => row.job?.status === "failed");
      if (failedIndex >= 0) {
        const failedRow = plan.segments[failedIndex];
        const failureReason = String(failedRow.job?.error || "上一次任务被停止，或节点没有生成可用视频。");
        const decision = await confirmDialog({
          title: `第 ${failedIndex + 1} 段上次没有生成完成`,
          message: `原因：${failureReason}\n\n将重新生成第 ${failedIndex + 1} 段；成功后自动继续后续分段。`,
          confirmText: `重跑第 ${failedIndex + 1} 段并继续`,
          secondaryText: "重新分析分段",
        });
        if (decision === "secondary") {
          restoreStatus();
          await reanalyzeProject(owner, {ask: false});
          return;
        }
        if (!decision) { restoreStatus(); return; }
        const audioMode = payload.prompt[payload.loader_id].inputs.audio_processing;
        await request(endpoint("/retry"), {index:failedIndex, ...(audioMode ? {audio_processing:audioMode} : {})});
        payload.replace_snapshot = true;
      }
      await request(endpoint("/run"), payload);
      toast('生成请求已接收','执行进度可在分段审核面板查看。');
      clearVideoNodePreview(payload.video_id);
      await load();
    } catch (error) {
      restoreStatus();
      throw error;
    }
  }, "run");
  actionButton(controls, "当前段完成后暂停", async () => {
    await request(endpoint("/pause"), {}); await load();
  }, "pause");
  actionButton(controls, "停止后续生成", async () => {
    if (!await confirmDialog({
      title: "停止提交后续片段？",
      message: "当前正在生成的片段会正常完成，完成后不再提交新的片段。",
      confirmText: "停止后续生成",
      confirmClass: "stop",
      tone: "warning",
    })) return;
    await request(endpoint("/stop"), {}); await load();
  }, "stop");
  actionButton(controls, "仅重新合并", async () => {
    status.textContent='已发出合并请求，正在等待处理结果；原成片保留。';
    canvasProgress(owner,status.textContent);
    try {
      await request(endpoint("/assemble"), {});
      await load();
    } catch (error) {
      if (plan) {
        status.textContent = `${statusText(plan)} · ${plan.generation_backend === "runninghub" ? "RunningHub" : "本地"}`;
        canvasProgress(owner, canvasProgressText(plan));
      }
      throw error;
    }
  });
  actionButton(controls, "刷新状态", load);
  select.onchange = async () => {
    if (dirty && plan) {
      const ok = await confirmDialog({
        title: "切换项目并放弃未保存修改？",
        message: "当前项目有尚未保存的切点或素材修改。继续切换将放弃这些未保存修改。",
        confirmText: "放弃修改并切换",
        confirmClass: "stop",
        tone: "warning",
      });
      if (!ok) { select.value = plan.id; return; }
      dirty = false;
    }
    selected = 0;
    load().catch(error => messageDialog({title: "项目加载失败", message: error.message, tone: "error"}));
  };
  try { await load(); }
  catch (error) { if (shade.isConnected) await initialError(error); return; }
  if (!shade.isConnected) { canvas.disposeTimeline?.(); return; }
  let polling = false;
  const timer = setInterval(async () => {
    if (!shade.isConnected) { clearInterval(timer); canvas.disposeTimeline?.(); return; }
    if (polling || dirty || !plan || !["running", "pausing", "stopping", "merging"].includes(plan.run_status)) return;
    const targetId = plan.id;
    polling = true;
    try {
      const latest = await request(endpoint());
      if (!shade.isConnected || dirty || !plan || plan.id !== targetId || select.value !== targetId) return;
      status.textContent = `${statusText(latest)} · ${latest.generation_backend === "runninghub" ? "RunningHub" : "本地"}`;
      canvasProgress(owner,canvasProgressText(latest));
      segmentsBody.querySelectorAll('.h3lv-live-progress').forEach(item=>{
        item.textContent=busy(latest) && Number(item.dataset.index)===latest.progress?.index ? progressText(latest) : '';
      });
      const oldDone = plan.segments.filter(row => row.job?.status === "completed" && !needsReplacement(row)).length;
      const newDone = latest.segments.filter(row => row.job?.status === "completed" && !needsReplacement(row)).length;
      if (latest.run_status !== plan.run_status || oldDone !== newDone) await load();
    } catch (error) {
      if (shade.isConnected && plan?.id === targetId) status.textContent = error.message;
    } finally {
      polling = false;
    }
  }, 2000);
}

app.registerExtension({
  name: "PixelFantasy.H3LongVideo",
  afterConfigureGraph() {
    setTimeout(() => restoreFinalVideoPreview(), 0);
    setTimeout(async () => {
      for (const node of app.graph?._nodes || []) {
        if (node.comfyClass !== 'H3LVUnified') continue;
        const pid=node.properties?.h3lv_project || node.widgets?.find(w=>w.name==='project_id')?.value;
        if (!/^[0-9a-f]{32}$/.test(pid || '')) continue;
        try {canvasProgress(node,canvasProgressText(await request(`/h3lv/project/${pid}`)));}
        catch {canvasProgress(node,'状态读取失败，请打开分段面板查看。');}
      }
    }, 0);
  },
  async setup() {
    if (!app.__h3lvFinalListenerInstalled) {
      app.__h3lvFinalListenerInstalled = true;
      api.addEventListener('execution_error', event => {
        const data = event.detail || {};
        if (String(data.exception_type || '').split('.').pop() !== 'ASRError') return;
        const owner = (app.graph?._nodes || []).find(node =>
          ['H3LVUnified', 'H3LVAnalyze'].includes(node.comfyClass) &&
          node.comfyClass === data.node_type && String(node.id) === String(data.node_id));
        if (!owner) return;
        canvasProgress(owner, '语音识别失败，请查看错误面板或下载错误日志。');
        showAsrFailure(String(data.exception_message || 'ASR 子进程执行失败。'));
      });
      api.addEventListener('h3lv-progress', async event=>{
        const data=event.detail || {};
        const nodes=(app.graph?._nodes || []).filter(node=>node.comfyClass==='H3LVUnified' &&
          (node.properties?.h3lv_project || node.widgets?.find(w=>w.name==='project_id')?.value)===data.project_id);
        if (!nodes.length) return;
        const text=progressText({...data,run_status:['completed','failed','paused'].includes(data.progress?.stage) ? data.progress.stage : 'running'});
        for (const node of nodes) canvasProgress(node,text);
        // The stage event has no completed jobs or task ID; read the saved state only.
        try {
          const latest=await request(`/h3lv/project/${data.project_id}`);
          showProjectVideoPreview(latest);
          for (const node of nodes) {
            const current=node.properties?.h3lv_project || node.widgets?.find(w=>w.name==='project_id')?.value;
            if (current===data.project_id) canvasProgress(node,canvasProgressText(latest));
          }
        } catch {} // Keep the received stage if the read-only refresh is unavailable.
      });
      api.addEventListener("h3lv-final", event => {
        const data = event.detail || {};
        showFinalOnVideoNode(data.preview, data.project_id, data.video_id);
      });
      api.addEventListener("h3lv-segment", event => {
        const data = event.detail || {};
        showFinalOnVideoNode(data.preview, data.project_id, data.video_id);
      });
      api.addEventListener("h3lv-model-download", event => {
        const data = event.detail || {};
        const totalMiB = Math.round((Number(data.total) || 0) / 1024 / 1024);
        if (data.state === "started") {
          toast("正在下载人声分离模型", `首次使用约需下载 ${totalMiB} MiB，完成后会自动继续分析。`);
        } else if (data.state === "resuming") {
          const doneMiB = Math.round((Number(data.downloaded) || 0) / 1024 / 1024);
          toast("正在续传人声分离模型", `已下载 ${doneMiB}/${totalMiB} MiB，完成后会自动继续分析。`);
        } else if (data.state === "completed") {
          toast("人声分离模型已就绪", "正在继续音频分析。", "success");
        }
      });
    }
    if (app.__h3lvQueueGuardInstalled) return;
    app.__h3lvQueueGuardInstalled = true;
    const originalQueuePrompt = app.queuePrompt.bind(app);
    app.queuePrompt = async function (number, batchCount = 1, options = {}) {
      const nodes = app.graph?._nodes || [];
      const unified = nodes.filter(node => node.comfyClass === "H3LVUnified" && (node.mode ?? 0) === 0);
      if (unified.length === 1) {
        const node = unified[0];
        const runAction = action => withUiLogging(action, {source: "h3lv", action: "运行工作流",
          node_id: node.id, project_id: node.properties?.h3lv_project || ""})();
        const requestedTargets = Array.isArray(options) ? options :
          (options?.queueNodeIds ?? options?.partialExecutionTargets);
        const partialTargets = Array.isArray(requestedTargets)
          ? requestedTargets.map(item => String(item?.nodeId ?? item)) : [];
        if (partialTargets.length) {
          const selectedItems = app.canvas?.selectedItems;
          const nodeSelected = Boolean(selectedItems?.has?.(node) ||
            app.canvas?.selected_nodes?.[node.id] === node || node.selected);
          if (partialTargets.includes(String(node.id)) || nodeSelected) {
            await runAction(() => analyzeOnly(node));
            return;
          }
          return originalQueuePrompt.apply(this, arguments);
        }
        const projectWidget = node.widgets?.find(item => item.name === "project_id");
        const previousProject = String(node.properties?.h3lv_project || projectWidget?.value || "").trim();
        if (previousProject) {
          try {
            const plan = await request(`/h3lv/project/${encodeURIComponent(previousProject)}`);
            if (plan.approved) {
              await runAction(() => startApprovedSequence(node, plan));
            } else {
              await runAction(() => openReview(node));
            }
            return;
          } catch (error) {
            const message = String(error?.message || error);
            if (!message.includes("项目文件不完整") && !message.includes("项目编号无效")) throw error;
            node.properties = {...node.properties, h3lv_project: ""};
            if (projectWidget) projectWidget.value = "";
          }
        }
        await runAction(() => analyzeOnly(node));
        return;
      }
      return originalQueuePrompt.apply(this, arguments);
    };
  },
  async beforeRegisterNodeDef(nodeType, nodeData) {
    if (nodeData.name !== "H3LVUnified") return;
    const oldConfigured = nodeType.prototype.onConfigure;
    nodeType.prototype.onConfigure = function (info) {
      const values = info?.widgets_values;
      const oldActivities = new Set(["auto", "moderate", "dynamic"]);
      const oldFramings = new Set(["medium close-up", "medium shot", "full shot", "close-up"]);
      if (Array.isArray(values) && oldActivities.has(values[6]) && oldFramings.has(values[7])) {
        values.splice(6, 2);
        const names = ["mode", "max_seconds", "target_seconds", "asr_python", "asr_model",
          "asr_device", "director_mode", "project_id", "segment_index"];
        names.forEach((name, index) => {
          const widget = this.widgets?.find(item => item.name === name);
          if (widget) widget.value = values[index];
        });
      }
      const result = oldConfigured?.call(this, info);
      const audioMode=this.widgets?.find(widget=>widget.name==='audio_processing');
      if(audioMode && !['直接使用','提取人声'].includes(audioMode.value))audioMode.value='提取人声';
      const vocalsIndex = this.inputs?.findIndex(input => input.name === "vocals");
      if (vocalsIndex >= 0) this.removeInput(vocalsIndex);
      syncHiddenWidgetConnections(this);
      alignProjectNode(this);
      return result;
    };
    const oldCreated = nodeType.prototype.onNodeCreated;
    nodeType.prototype.onNodeCreated = function () {
      const result = oldCreated?.apply(this, arguments);
      const vocalsIndex = this.inputs?.findIndex(input => input.name === "vocals");
      if (vocalsIndex >= 0) this.removeInput(vocalsIndex);
      const directorLabels = {
        asr_python: "语音识别 Python 覆盖（可选）",
        asr_model: "语音识别模型覆盖（可选）",
        asr_device: "语音识别设备",
      };
      for (const item of this.widgets || []) {
        if (directorLabels[item.name]) item.label = directorLabels[item.name];
      }
      for (const name of ["mode", "director_mode", "project_id", "segment_index"]) {
        const internal = this.widgets?.find(item => item.name === name);
        setWidgetHidden(internal, true);
      }
      const backendLabels = {backend:"生成后端",audio_processing:"音频处理", rh_workflow_id:"RH 工作流 ID",
        rh_region:"RH 区域", rh_instance_type:"RH 实例"};
      for (const item of this.widgets || []) {
        if (backendLabels[item.name]) item.label = backendLabels[item.name];
      }
      for(const output of this.outputs || []) {
        if(output.name==='original_audio_padded')output.label='分段原声';
        if(output.name==='vocals_padded')output.label='参考人声';
      }
      const rulesWidget = this.addWidget("button", "运镜规则：查看与修改", null,
        () => openDirectorRules(this).catch(error => messageDialog({
          title: "无法打开运镜规则", message: error.message, tone: "error"})));
      rulesWidget.serialize = false;

      this.addWidget("button", "检查 RH 配置（不生成）", null,
        () => checkRunningHub().catch(error => messageDialog({
          title: "RH配置检查未通过", message: error.message, tone: "error"}))).serialize = false;

      const technicalWidgets = ["asr_python", "asr_model", "asr_device"]
        .map(name => this.widgets?.find(item => item.name === name)).filter(Boolean);
      for (const item of technicalWidgets) setWidgetHidden(item, true);
      syncHiddenWidgetConnections(this);
      const reanalyzeWidget = this.addWidget("button", "重新分析并分段", null,
        () => reanalyzeProject(this).catch(error => messageDialog({
          title: "无法重新分析分段", message: error.message, tone: "error"})));
      reanalyzeWidget.serialize = false;
      const widget = this.addWidget("button", "打开分段与生成控制", null,
        () => openReview(this).catch(error => messageDialog({
          title: "无法打开分段审核", message: error.message, tone: "error"})));
      widget.serialize = false;
      this.addWidget("button", "下载错误日志", null,
        () => downloadErrorLog().catch(error => messageDialog({
          title: "无法下载错误日志", message: error.message, tone: "error"}))).serialize = false;
      canvasProgress(this,'尚未准备项目 · 请先重新分析并分段');
      setTimeout(() => {alignProjectNode(this);resizeNodeToVisibleWidgets(this);}, 0);
      return result;
    };
    const oldExecuted = nodeType.prototype.onExecuted;
    nodeType.prototype.onExecuted = function (message) {
      oldExecuted?.apply(this, arguments);
      if (message?.h3lv_project?.[0]) {
        const projectId = message.h3lv_project[0];
        this.properties = {...this.properties, h3lv_project: projectId};
        const ownProject = this.widgets?.find(item => item.name === "project_id");
        if (ownProject) ownProject.value = projectId;
        setTimeout(() => openReview(this).catch(error => messageDialog({
          title: "无法打开分段审核", message: error.message, tone: "error"})), 0);
      }
    };
  }
});
