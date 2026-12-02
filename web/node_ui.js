// Shared canvas presentation; parameter values, ports and serialization stay owned by each node.
import {syncHiddenWidgetConnections} from './widget_visibility.js';
const actions=['运镜规则：查看与修改','RH API 设置','检查 RH 配置（不生成）',
  '重新分析并分段','打开分段与生成控制','下载错误日志'];
const sizes=new WeakMap(),callbacks=new WeakSet();

export function alignProjectNode(node) {
  if(!['H3LVUnified','H3LVTalkingAvatar','H3LVTalkingRH'].includes(node.comfyClass))return;
  node.color='#263b4b';node.bgcolor='#1c2b36';node.boxcolor='#74a9cf';
  const backend=node.widgets?.find(w=>w.name==='backend');
  if(backend && !callbacks.has(backend)) {
    callbacks.add(backend);const previous=backend.callback;
    backend.callback=function(...args){const result=previous?.apply(this,args);alignProjectNode(node);return result;};
  }
  if(node.comfyClass==='H3LVUnified')for(const widget of node.widgets || []) {
    if(!['rh_workflow_id','rh_region','rh_instance_type','workflow_id','region','instance_type'].includes(widget.name))continue;
    if(!sizes.has(widget))sizes.set(widget,widget.computeSize);
    widget.hidden=backend?.value!=='RunningHub';
    widget.computeSize=widget.hidden?()=>[0,-4]:sizes.get(widget);
  }
  const buttons=(node.widgets || []).filter(w=>w.type==='button' && actions.includes(w.name));
  buttons.sort((a,b)=>actions.indexOf(a.name)-actions.indexOf(b.name));
  const progress=(node.widgets || []).filter(w=>w.type==='h3talk-progress');
  const tail=new Set([...buttons,...progress]);
  if(node.widgets){
    const ordered=[...node.widgets.filter(w=>!tail.has(w)),...buttons,...progress];
    node.widgets.splice(0,node.widgets.length,...ordered);
  }
  syncHiddenWidgetConnections(node);
  const computed=node.computeSize?.();
  if(computed)node.setSize?.([Math.max(420,node.size?.[0] || 0,computed[0]),computed[1]]);
  node.setDirtyCanvas?.(true,true);
}

export function projectLabel(project, fallback) {
  if (!project.name) return fallback;
  const date = new Date(project.created * 1000).toLocaleString();
  return [project.name, date, project.duration.toFixed(2) + "秒", project.count + "段"].join(" · ");
}

function promptProjectName(current) {
  const doc = typeof document !== "undefined" ? document : null;
  if (!doc?.body?.append || typeof doc.createElement !== "function") {
    return Promise.resolve(typeof window !== "undefined" && typeof window.prompt === "function"
      ? window.prompt("项目名称（最多 80 个字符，留空恢复默认显示）", current)
      : null);
  }
  return new Promise(resolve => {
    const shade = doc.createElement("div");
    shade.className = "h3lv-shade h3lv-settings-shade";
    shade.style.zIndex = "10030";
    const panel = doc.createElement("div");
    panel.className = "h3lv-settings-panel h3lv-confirm-panel";
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    const heading = doc.createElement("h2");
    heading.textContent = "重命名项目";
    const help = doc.createElement("p");
    help.className = "h3lv-help";
    help.textContent = "最多 80 个字符，留空恢复默认日期显示。";
    const input = doc.createElement("input");
    input.type = "text";
    input.maxLength = 80;
    input.value = current || "";
    input.placeholder = "输入项目名称";
    input.setAttribute("aria-label", "项目名称");
    input.style.width = "100%";
    const actions = doc.createElement("div");
    actions.className = "h3lv-actions";
    const cancel = doc.createElement("button");
    cancel.type = "button";
    cancel.className = "h3lv-button";
    cancel.textContent = "取消";
    const confirm = doc.createElement("button");
    confirm.type = "button";
    confirm.className = "h3lv-button primary";
    confirm.textContent = "保存名称";
    actions.append(cancel, confirm);
    panel.append(heading, help, input, actions);
    shade.append(panel);
    doc.body.append(shade);
    let done = false;
    const win = typeof window !== "undefined" ? window : null;
    const finish = value => {
      if (done) return;
      done = true;
      win?.removeEventListener?.("keydown", onKeyDown);
      shade.remove();
      resolve(value);
    };
    const onKeyDown = event => {
      if (event.key === "Escape") { event.preventDefault?.(); finish(null); }
      else if (event.key === "Enter" && event.target === input) { event.preventDefault?.(); finish(input.value); }
    };
    cancel.onclick = () => finish(null);
    confirm.onclick = () => finish(input.value);
    shade.onclick = event => { if (event.target === shade) finish(null); };
    win?.addEventListener?.("keydown", onKeyDown);
    queueMicrotask(() => { input.focus?.(); input.select?.(); });
  });
}

export async function renameProject(project, basePath, request) {
  if (!project) return false;
  const value = await promptProjectName(project.name || "");
  if (value === null || value.trim() === (project.name || "")) return false;
  const result = await request(basePath + "/project/" + encodeURIComponent(project.id) + "/rename", {name:value.trim()});
  project.name = result.name;
  return true;
}
