import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";
import { reportUiError, withUiLogging } from "./diagnostics.js";

import {projectLabel} from "./node_ui.js";

async function request(path, body) {
  const response = await api.fetchApi(path, body === undefined ? {} : {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
  let result;
  try { result = await response.json(); }
  catch { throw new Error(`请求失败（HTTP ${response.status}）：服务返回了非 JSON 响应。`); }
  if (!response.ok) throw new Error(result.error || "请求失败");
  return result;
}
function element(tag, parent, text) {
  const item = document.createElement(tag); if (text !== undefined) item.textContent = text;
  parent.append(item); return item;
}
function dialog(title, id = "h3lv-expansion-dialog") {
  document.getElementById?.(id)?.remove();
  const shade = element("div", document.body); shade.className = "h3lv-shade"; shade.id = id;
  const panel = element("div", shade); panel.className = "h3lv-panel h3lv-expansion-panel";
  const header = element("header", panel); header.className = "h3lv-header";
  element("h2", header, title);
  const close = element("button", header, "关闭"); close.onclick = () => shade.remove();
  const main = element("main", panel); main.className = "h3lv-content";
  const status = element("p", main); status.setAttribute("role", "status");
  return {main, status, close, shade};
}
function button(parent, text, status, action) {
  const b = element("button", parent, text); b.className = "h3lv-button";
  b.onclick = async () => {b.disabled = true; status.textContent = "处理中…";
    try {await action();} catch(error) {
      void reportUiError(error, {source:"expansion", action:text});
      status.textContent = error.message;}
    finally {b.disabled = false;}};
  return b;
}
const widget = (node, name) => node.widgets?.find(item => item.name === name);
const options = node => ({mode:widget(node,"mode").value, model:widget(node,"model").value,
  rule:widget(node,"rule").value, expansion_revision:Number(widget(node,"revision").value)});

async function settingsDialog(node) {
  const {main, status, close, shade} = dialog("MiniMax H3 · MV Prompt Expander — API 设置", "h3lv-expansion-settings");
  let profile;
  try { profile = await request("/h3lv/expansion/settings"); }
  catch (error) { shade.remove(); throw error; }
  element("p", main, "配置仅保存在本机，不随工作流导出。更换服务后请填写对应密钥。读取模型列表或使用所选模型时，会先保存当前配置。");
  if (profile.warning) status.textContent = profile.warning;
  const addressLabel = element("label", main, "API 基础地址");
  const address = element("input", addressLabel); address.value = profile.base_url; address.type = "url";
  const keyLabel = element("label", main, "API Key");
  const key = element("input", keyLabel); key.type = "password"; key.autocomplete = "off";
  key.placeholder = profile.configured ? "已配置，留空保留当前密钥" : "粘贴密钥";
  const timeoutLabel = element("label", main, "连接／读取等待超时（秒）");
  const timeout = element("input", timeoutLabel); timeout.type = "number"; timeout.min = "10"; timeout.max = "3600";
  timeout.value = profile.timeout_seconds ?? 300;
  const responseLabel = element("label", main, "响应方式");
  const responseMode = element("select", responseLabel);
  element("option", responseMode, "普通 JSON（兼容优先）").value = "json";
  element("option", responseMode, "流式 SSE（服务需支持 stream）").value = "stream";
  responseMode.value = profile.response_mode || "json";
  const thinkingLabel = element("label", main, "思考参数");
  const thinking = element("select", thinkingLabel);
  element("option", thinking, "自动适配已知接口／型号，未知服务不注入").value = "auto";
  element("option", thinking, "遵循服务默认（不自动注入思考参数）").value = "provider_default";
  thinking.value = profile.thinking_mode || "auto";
  const advanced = element("details", main);
  element("summary", advanced, "额外请求参数（高级，JSON 对象）");
  element("p", advanced, "按服务文档填写，例如 {\"enable_thinking\":false}。覆盖自动参数；null 可移除字段。不能改写模型、素材、stream 或密钥。仅保存在本机。");
  const extra = element("textarea", advanced); extra.rows = 5; extra.value = JSON.stringify(profile.extra_body || {}, null, 2);
  extra.setAttribute("aria-label", "额外请求参数");
  element("p", main, "不自动重试：超时请求可能已产生费用。支持标准 /chat/completions 的服务；多图扩写还需模型支持图片输入。");
  const fields = [address, key, timeout, responseMode, thinking, extra];
  const formValue = () => JSON.stringify(fields.map(field => String(field.value)));
  let savedValue = profile.warning ? null : formValue(), saving = null;
  const dirty = () => formValue() !== savedValue;
  for (const field of fields) field.oninput = field.onchange = () => {
    status.textContent = dirty() ? "配置已修改，尚未保存。点击保存、读取模型列表或使用所选模型后生效。" : "";
  };
  close.onclick = () => {
    if (!saving && dirty() && !window.confirm("API 配置尚未保存。确定放弃修改并关闭？取消可返回保存。")) return;
    shade.remove();
  };
  async function saveCurrent() {
    if (saving) return saving;
    if (!dirty()) return;
    let extraBody;
    try {extraBody = JSON.parse(extra.value);} catch {throw new Error("额外请求参数不是有效 JSON，请修正或填写 {}。");}
    const payload = {base_url:address.value, api_key:key.value,
      timeout_seconds:Number(timeout.value), response_mode:responseMode.value,
      thinking_mode:thinking.value, extra_body:extraBody};
    for (const field of fields) field.disabled = true;
    saving = request("/h3lv/expansion/settings", payload).then(result => {
      address.value = result.base_url;
      key.value = "";
      key.placeholder = result.configured ? "已配置，留空保留当前密钥" : "粘贴密钥";
      savedValue = formValue();
    }).finally(() => {
      for (const field of fields) field.disabled = false;
      saving = null;
    });
    return saving;
  }
  button(main, "保存本机配置", status, async () => {
    await saveCurrent(); status.textContent = "配置已保存。";
  });
  const search = element("input", main); search.placeholder = "筛选模型名称，例如 qwen";
  const models = element("select", main); models.size = 9;
  let names = [];
  const render = () => {models.replaceChildren(); names.filter(name => name.toLowerCase().includes(search.value.toLowerCase())).forEach(name => element("option", models, name).value = name);};
  search.oninput = render;
  button(main, "读取模型列表", status, async () => {await saveCurrent(); names = (await request("/h3lv/expansion/models")).models; render(); status.textContent = `读取到 ${names.length} 个模型；多图扩写需选择支持视觉的模型。`;});
  button(main, "使用所选模型", status, async () => {if (!models.value) throw new Error("请先选择模型。"); await saveCurrent(); widget(node,"model").value = models.value; node.setDirtyCanvas(true); status.textContent = `配置已保存，已选择 ${models.value}`;});
}
async function previewDialog(node) {
  const {main, status, shade} = dialog("MiniMax H3 · MV Prompt Expander — 分段预览与编辑", "h3lv-expansion-preview");
  element("p", main, "先在 MV Generator 节点保存素材与镜头简报。当前模型、扩写规则和分段内容完全一致时自动读取缓存，否则调用 API 重新生成。修改后保存会要求重新确认该项目。");
  const projects = element("select", main);
  let list;
  try { list = await request("/h3lv/projects"); }
  catch (error) { shade.remove(); throw error; }
  for (const p of list) element("option", projects, projectLabel(p, `${p.mode} · ${p.count}段 · ${p.id.slice(0,8)}`)).value = p.id;
  const linkId = node.inputs?.find(input => input.name === "material")?.link;
  const link = app.graph?.getLink?.(linkId) ?? (app.graph?.links instanceof Map ? app.graph.links.get(linkId) : app.graph?.links?.[linkId]);
  const source = link && app.graph.getNodeById(link.origin_id);
  const current = source && (source.properties?.h3lv_project || widget(source,"project_id")?.value);
  if (list.some(p => p.id === current)) projects.value = current;
  const segments = element("select", main);
  const description = element("p", main);
  const text = element("textarea", main); text.rows = 18;
  let plan, previewKey, previewOptions;
  async function load() {
    if (!projects.value) {status.textContent = "还没有分析项目。"; return;}
    plan = await request(`/h3lv/project/${encodeURIComponent(projects.value)}`); segments.replaceChildren();
    plan.segments.forEach(row => element("option", segments, `第 ${row.index+1} 段 · ${row.start.toFixed(2)}–${row.end.toFixed(2)}s`).value = row.index);
    update();
  }
  function update() {
    const row = plan.segments[Number(segments.value)];
    const inherited = (row.reference_source || (row.refs?.length ? "custom" : "default")) === "default";
    const typeLabel = row.visual_type === "environment" ? "空镜环境" : (row.visual_type === "atmosphere" ? "人物剧情（不演唱）" : "人物演唱");
    description.textContent = `${typeLabel} · ${(inherited ? plan.default_refs : row.refs)?.length || 0} 张图 · ${inherited ? plan.default_material_note || "" : row.material_note || ""}`;
    text.value = row.expanded_prompt || ""; previewKey = null; status.textContent = "";
  }
  projects.onchange = () => load().catch(error => status.textContent = error.message);
  segments.onchange = update;
  button(main, "生成提示词（自动复用缓存）", status, async () => {
    if (!plan?.materials_version) throw new Error("请先在 MV Generator 面板启用内置素材管理。");
    const targetIndex = Number(segments.value);
    previewOptions = options(node);
    const result = await request(`/h3lv/project/${encodeURIComponent(plan.id)}/expand`, {revision:plan.revision, index:targetIndex, ...previewOptions});
    if (Number(segments.value) !== targetIndex) return;
    text.value = result.text; previewKey = result.key;
    status.textContent = result.source === "cache" ? "已读取匹配缓存，可以编辑后保存。" :
      (result.source === "saved" ? "已读取本段保存过的提示词。" :
      (result.source === "manual" ? "已读取本段导演简报。" : "已通过 API 生成并写入缓存，可以编辑后保存。"));
  });
  button(main, "保存本段提示词", status, async () => {
    if (!previewKey) throw new Error("请先扩写或读取当前设置的缓存。");
    if (JSON.stringify(options(node)) !== JSON.stringify(previewOptions)) throw new Error("节点设置已变化，请重新扩写。");
    const targetIndex = Number(segments.value);
    const result = await request(`/h3lv/project/${encodeURIComponent(plan.id)}/expand`, {revision:plan.revision, index:targetIndex, ...previewOptions, key:previewKey, text:text.value});
    plan.revision = result.revision;
    if (plan.segments[targetIndex]) plan.segments[targetIndex].expanded_prompt = text.value;
    status.textContent = "已保存。请在 MV Generator 面板刷新并确认后生成。";
  });
  await load();
}
app.registerExtension({name:"H3LV.PromptExpansion", async beforeRegisterNodeDef(nodeType, nodeData) {
  if (nodeData.name !== "H3LVPromptExpand") return;
  const original = nodeType.prototype.onNodeCreated;
  nodeType.prototype.onNodeCreated = function() {
    const result = original?.apply(this, arguments);
    const ruleWidget = widget(this, "rule");
    if (ruleWidget) {
      ruleWidget.label = "扩写规则（指导模型如何反推 H3 提示词）";
      ruleWidget.options = {...ruleWidget.options,
        tooltip:"这不是本段最终提示词；它会与内置 H3 规则、导演简报、画面类型、声音关系和参考图一起发给模型，指导模型如何组织结果。"};
    }
    this.addWidget("button", "API 设置与模型选择", null, () => withUiLogging(() => settingsDialog(this),
      {source:"expansion", action:"API 设置", node_id:this.id})().catch(error => window.alert(error.message))).serialize = false;
    this.addWidget("button", "分段扩写预览 / 编辑", null, () => withUiLogging(() => previewDialog(this),
      {source:"expansion", action:"扩写预览", node_id:this.id})().catch(error => window.alert(error.message))).serialize = false;
    this.size[0] = Math.max(this.size[0], 380);
    return result;
  };
}});
