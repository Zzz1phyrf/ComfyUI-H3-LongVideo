import {app} from "../../scripts/app.js";
import {api} from "../../scripts/api.js";
import {syncHiddenWidgetConnections} from "./widget_visibility.js";
import {talkingStatus} from './talking_status.js';
import {setTalkingStatus} from './talking_progress.js';
import {alignProjectNode, projectLabel, renameProject} from './node_ui.js';
import {downloadErrorLog,reportUiError} from './diagnostics.js';
import {referenceCaptureId,referenceBranch,captureReference} from './reference_sync.js';

const projectId=node=>node.widgets?.find(w=>w.name==='project_id')?.value;
const validId=id=>/^[0-9a-f]{32}$/.test(id || '');
async function request(path,body) {
  const response=await api.fetchApi(path,body===undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  let result;
  try { result=await response.json(); }
  catch { const error=new Error(`请求失败（HTTP ${response.status}）：服务返回了非 JSON 响应。`); error.status=response.status; throw error; }
  if(!response.ok) {
    const error=new Error(result.error || '请求失败，请检查后台日志。');
    error.status=response.status;error.code=result.code;
    throw error;
  }
  return result;
}
async function currentProject(node) {
  const id=projectId(node);
  if(!validId(id))return null;
  try {
    const plan=await request(`/h3talk/project/${id}`);
    if(projectId(node)!==id)throw new Error('当前项目已切换，请重新操作。');
    return plan;
  } catch(error) {
    if(error.status!==404 || error.code!=='PROJECT_NOT_FOUND')throw error;
    if(projectId(node)!==id)throw new Error('当前项目已切换，请重新操作。');
    node.widgets.find(w=>w.name==='project_id').value='';
    delete node.__talkingCanvasVideoId;
    status(node,'本机没有此工作流绑定的项目 · 已解除绑定，请重新分析并分段');
    node.setDirtyCanvas?.(true,true);
    return null;
  }
}
function status(node,text) {
  setTalkingStatus(node,text);
}
function syncTalkingVideo(owner,plan) {
  const preview=plan.canvas_preview;
  // A poll started on a previous tab may return after a different graph is active.
  if(!(app.graph?._nodes || []).includes(owner) ||
    !['H3LVTalkingAvatar','H3LVTalkingRH'].includes(owner.comfyClass) || projectId(owner)!==plan.id)return;
  owner.__talkingCanvasVideoId=plan.canvas_video_id;
  const videos=(app.graph?._nodes || []).filter(node=>node.comfyClass==='SaveVideo' &&
    (!plan.canvas_video_id || String(node.id)===String(plan.canvas_video_id)));
  if(videos.length!==1)return;
  const video=videos[0];
  if(!preview?.filename) {
    const key=`${plan.id}/empty`;
    if(video.__talkingPreview!==key) {
      api.dispatchCustomEvent('executed',{node:String(video.id),display_node:String(video.id),output:{images:[],animated:[true]}});
      video.__talkingPreview=key;video.title='视频输出 · 等待当前项目生成';
    }
    return;
  }
  const key=`${plan.id}/${preview.subfolder || ''}/${preview.filename}/${plan.canvas_preview_kind}`;
  if(video.__talkingPreview===key)return;
  video.title=plan.canvas_preview_kind==='final' ? '视频输出 · 完整成片' :
    `视频输出 · 第 ${Number(plan.canvas_preview_index)+1} 段原片`;
  api.dispatchCustomEvent('executed',{node:String(video.id),display_node:String(video.id),
    output:{images:[{filename:preview.filename,subfolder:preview.subfolder || '',type:preview.type || 'output'}],animated:[true]}});
  video.__talkingPreview=key;
}
async function refreshStatus(node) {
  const id=projectId(node);
  if(!validId(id) || node.__talkingPolling || node.__talkingPreparing) return;
  node.__talkingPolling=true;
  try {const plan=await currentProject(node);if(plan && projectId(node)===id){status(node,talkingStatus(plan));syncTalkingVideo(node,plan);}}
  catch(error){if(projectId(node)===id)status(node,'状态读取失败，请打开分段面板查看。');}
  finally{node.__talkingPolling=false;}
}
function button(node,label,action) {
  const widget=node.addWidget('button',label,null,async()=>{
    if(widget.disabled)return;
    widget.disabled=true;node.setDirtyCanvas?.(true,true);
    try{await action();}catch(error){status(node,error.message);void reportUiError(error,{workflow:'口播',source:'talking_node',action:label,node_id:String(node.id),project_id:projectId(node)});await showMessage({title:label+'失败',message:error.message,tone:'error'});}
    finally{widget.disabled=false;node.setDirtyCanvas?.(true,true);}
  });
  widget.serialize=false;return widget;
}
function showMessage(options) {
  if(app.h3lvMessageDialog)return app.h3lvMessageDialog(options);
  alert(options.message);
}
async function checkRH(node) {
  const value=name=>node.widgets.find(w=>w.name===name)?.value;
  status(node,'正在检查 RH 配置（不生成）…');
  const result=await request('/h3talk/rh-check',{workflow_id:value('workflow_id'),region:value('region'),instance_type:value('instance_type'),
    generation_strategy:value('generation_strategy') || '原有续接',
    independent:node.comfyClass==='H3LVTalkingAvatar' || value('continuation_mode')==='独立窗口（自然动作）'});
  status(node,`RH配置检查通过 · ${result.workflow_id}`);
  const contract=['原图首尾锚定','原图首尾锚定（RH测试）'].includes(result.generation_strategy) ? '原图首尾锚定、音频参考、音频零遮罩及采样链路' : 'Ref2VA、人声参考、音频零遮罩及采样链路';
  await showMessage({title:'RH配置检查通过',message:`工作流 ${result.workflow_id} 可读取，${contract}检查通过。\n没有上传素材或提交生成。实际模型加载、额度及生成效果仍需运行验证。`});
}
async function analyze(node,{ask=true}={}) {
  if(node.__talkingPreparing)throw new Error('正在准备分段，请等待节点执行完成。');
  const plan=await currentProject(node);
  if(plan?.controller_active)throw new Error('当前项目仍在生成，请等待完成或暂停后再重新分析。');
  if(ask && app.h3lvConfirmDialog && !await app.h3lvConfirmDialog({title:'重新分析并分段？',
    message:'将按节点当前设置创建一个新的分段项目；现有项目和已生成文件不会删除。',confirmText:'重新分析并分段'}))return false;
  const snapshot=await app.graphToPrompt();
  const target=snapshot.output?.[String(node.id)];
  if(!target)throw new Error('执行图中没有找到口播节点，请检查输入连线。');
  target.inputs.project_id='';
  node.__talkingPreparing=true;status(node,'正在准备音频与分段 · 旧项目和成片保留');
  try{await api.queuePrompt(0,snapshot,{partialExecutionTargets:[String(node.id)]});}
  catch(error){node.__talkingPreparing=false;throw error;}
}

async function syncReference(node,expectedId=projectId(node)) {
  if(node.__talkingReferenceSync)throw new Error('正在读取当前参考图，请等待完成。');
  function checkOwner() {
    if(!(app.graph?._nodes || []).includes(node) || projectId(node)!==expectedId)
      throw new Error('工作流或项目已切换，已停止同步参考图。');
  }
  checkOwner();node.__talkingReferenceSync=true;
  try {
    const plan=await currentProject(node);
    if(!plan)throw new Error('请先分析音频分段。');
    if(plan.config?.talking_profile!=='fl2va-flat-rh-v1')return {status:'unchanged',plan};
    if(plan.controller_active)throw new Error('正在生成的项目继续使用原图，请等任务结束或暂停后再换图。');
    const branch=referenceBranch(await app.graphToPrompt(),node.id,referenceCaptureId());
    checkOwner();status(node,'正在读取画布参考图 · 保留音频与切点');
    node.__talkingReferenceAbort=new AbortController();
    let image;
    try{image=await captureReference(api,branch,{signal:node.__talkingReferenceAbort.signal});}
    finally{delete node.__talkingReferenceAbort;}
    async function checkCurrent() {
      checkOwner();
      if(referenceBranch(await app.graphToPrompt(),node.id).signature!==branch.signature)
        throw new Error('读取期间画布参考图发生变化，请重新同步。');
      checkOwner();
    }
    await checkCurrent();
    const body={image,expected_fingerprint:plan.editing_fingerprint};
    let result=await request(`/h3talk/project/${expectedId}/reference`,body);
    if(result.status==='confirmation_required') {
      const options={title:'换图并创建重做版本？',
        message:'当前项目已有生成记录。使用新图需要重新生成全部分段；音频、已保存切点和提示词保留，旧项目与视频完整保留。',confirmText:'使用新图创建重做版本'};
      if(!(app.h3lvConfirmDialog?await app.h3lvConfirmDialog(options):window.confirm(options.message)))
        return {status:'cancelled',plan};
      await checkCurrent();
      result=await request(`/h3talk/project/${expectedId}/reference`,{...body,confirmed_sha256:result.candidate_sha256});
    }
    try{await checkCurrent();}
    catch(error) {
      await showMessage({title:'未启动生成',message:`参考图核对已完成，但当前工作流或图片发生了变化。请回到原工作流，从项目列表选择 ${result.plan.id.slice(0,8)} 后核对再生成。旧项目和视频保留。`});
      return {...result,status:'detached'};
    }
    node.__talkingReferenceSignature=branch.signature;
    if(result.status==='forked') {
      node.widgets.find(w=>w.name==='project_id').value=result.plan.id;
      node.setDirtyCanvas?.(true,true);
    }
    status(node,result.status==='forked'?'已使用新图创建重做版本 · 点击“开始 / 继续生成”生成新版，旧项目保留':
      result.status==='updated'?'参考图已更新 · 音频和切点保持不变':talkingStatus(result.plan));
    syncTalkingVideo(node,result.plan);
    return result;
  } finally {node.__talkingReferenceSync=false;}
}

function hideUnusedLegacyMask(node) {
  const index=node.inputs?.findIndex(input=>input.name==="person_mask");
  if (index>=0 && node.inputs[index].link==null) node.removeInput(index);
}

function resetPictureLabels(node) {
  if (node.comfyClass!=="H3LVTalkingAvatar") return;
  const backgroundInput=node.inputs?.findIndex(input=>input.name==="background_image");
  if (backgroundInput>=0) node.removeInput(backgroundInput);
  const backgroundOutput=node.outputs?.findIndex(output=>output.name==="background_image");
  if (backgroundOutput>=0) node.removeOutput(backgroundOutput);
  for (const input of node.inputs || []) {
    if (input.name==="reference_image") delete input.label;
  }
  if(node.outputs && !node.outputs.some(output=>output.name==='reference_audio'))node.addOutput?.('reference_audio','AUDIO');
  for(const output of node.outputs || []) {
    if(output.name==='audio')output.label='分段原声';
    if(output.name==='reference_audio')output.label='参考人声';
  }
}

const publicWidgets=['backend','workflow_id','region','instance_type','project_id','fixed_prompt','audio_processing','generation_strategy'];
const loadingWidgets=new Map();
function preparePublicCanvas(data) {
  loadingWidgets.clear();
  for(const owner of data.nodes || []) {
    if(owner.type!=='H3LVTalkingAvatar')continue;
    const saved=owner.widgets_values || [];
    const names=typeof saved[4]==='number' ? ['backend','workflow_id','region','instance_type',
      ...(typeof saved[5]==='number' ? ['megapixels'] : []),'seed','project_id','fixed_prompt'] : publicWidgets;
    const values=Object.fromEntries(names.map((name,index)=>[name,saved[index]]));
    values.audio_processing ??= '直接使用';
    values.generation_strategy ??= '原有续接';
    loadingWidgets.set(String(owner.id),values);
    owner.widgets_values=publicWidgets.map(name=>values[name]);
    const output=owner.outputs?.findIndex(item=>item.name==='seed');
    const input=owner.inputs?.findIndex(item=>item.name==='seed');
    const removed=new Set();
    for(const link of data.links || []) {
      if(link[1]===owner.id && link[2]===output && output>=0) {
        removed.add(link[0]);
        const target=data.nodes.find(node=>node.id===link[3]);
        if(target?.type==='SamplerCustom' && Number.isSafeInteger(values.seed))target.widgets_values[1]=values.seed;
      }
      if(link[3]===owner.id && link[4]===input && input>=0)removed.add(link[0]);
    }
    if(output>=0)owner.outputs.splice(output,1);
    if(input>=0)owner.inputs.splice(input,1);
    data.links=(data.links || []).filter(link=>!removed.has(link[0]));
    for(const link of data.links) {
      if(output>=0 && link[1]===owner.id && link[2]>output)link[2]--;
      if(input>=0 && link[3]===owner.id && link[4]>input)link[4]--;
    }
    for(const node of data.nodes) {
      for(const item of node.inputs || [])if(removed.has(item.link))item.link=null;
      for(const item of node.outputs || [])if(item.links)item.links=item.links.filter(id=>!removed.has(id));
    }
    for(const key of ['widget_ue_connectable','input_ue_unconnectable'])
      if(owner.properties?.ue_properties?.[key])delete owner.properties.ue_properties[key].seed;
    if(Array.isArray(owner.outputs) && !owner.outputs.some(item=>item.name==='reference_audio'))
      owner.outputs.push({name:'reference_audio',type:'AUDIO',links:[]});
    // A bound old project retains its frozen graph. New canvases use prepared audio.
    if(!validId(values.project_id) && owner.outputs) {
      const slot=owner.outputs.findIndex(item=>item.name==='reference_audio');
      for(const separation of [...data.nodes]) {
        if(separation.type!=='AudioSeparation')continue;
        const input=(data.links || []).filter(link=>link[3]===separation.id);
        const uses=(data.links || []).filter(link=>link[1]===separation.id);
        if(input.length!==1 || input[0][1]!==owner.id || input[0][2]!==1 || !uses.length)continue;
        if(!uses.every(link=>link[2]===3 && data.nodes.some(n=>n.id===link[3] && n.type==='MiniMaxH3ReferenceToVideo' && n.inputs?.[link[4]]?.name==='ref_audios.ref_audio_0')))continue;
        const oldInput=input[0][0];
        for(const link of uses){link[1]=owner.id;link[2]=slot;}
        owner.outputs[slot].links.push(...uses.map(link=>link[0]));
        owner.outputs[1].links=owner.outputs[1].links?.filter(id=>id!==oldInput);
        data.links=data.links.filter(link=>link[0]!==oldInput);
        data.nodes=data.nodes.filter(node=>node.id!==separation.id);
      }
    }
  }
}

const originalSizes=new WeakMap();
function updateMode(node) {
  const canvas=node.widgets?.find(w=>w.name==="execution_mode")?.value==="画布";
  const remote=node.widgets?.find(w=>w.name==="backend")?.value==="RunningHub";
  for (const widget of node.widgets || []) {
    // Keep serialized legacy strategy values for old graphs, never expose a
    // switch that would require replacing the downstream conditioning graph.
    if (widget.name === 'audio_processing' && node.comfyClass === 'H3LVTalkingAvatar') {
      const strategy = node.widgets.find(item => item.name === 'generation_strategy')?.value;
      const anchored = ['原图首尾锚定', '原图首尾锚定（RH测试）'].includes(strategy);
      widget.options = {...widget.options, values:anchored ? ['直接使用'] : ['直接使用', '提取人声']};
      widget.label = anchored ? (widget.value === '提取人声' ? '首尾锚定请改为直接使用' : '音频处理（首尾锚定使用原声）') : '音频处理';
    }
    if(widget.name==='project_id' || widget.name==='generation_strategy') {
      widget.hidden=true;widget.computeSize=()=>[0,-4];continue;
    }
    if (["first_seconds","segment_seconds","fixed_prompt"].includes(widget.name)) {
      if (!originalSizes.has(widget)) originalSizes.set(widget,widget.computeSize);
      const independent=node.comfyClass==="H3LVTalkingAvatar" || node.widgets.find(w=>w.name==="continuation_mode")?.value==="独立窗口（自然动作）";
      const connected=node.inputs?.some(input=>input.name===widget.name && input.link!=null);
      widget.hidden=widget.name==="fixed_prompt" ? (!independent || connected) : independent;
      widget.computeSize=widget.hidden ? (()=>[0,-4]) : originalSizes.get(widget);
      continue;
    }
    if (!["workflow_id","region","instance_type","generation_strategy","backend","local_model","local_clip","local_video_vae","local_audio_vae","local_upscaler","local_lora","local_clip_read"].includes(widget.name)) continue;
    if (!originalSizes.has(widget)) originalSizes.set(widget,widget.computeSize);
    const localSetting=widget.name.startsWith("local_");
    const cloudSetting=["workflow_id","region","instance_type"].includes(widget.name);
    widget.hidden=canvas || (localSetting && remote) || (cloudSetting && !remote);
    widget.computeSize=widget.hidden ? (()=>[0,-4]) : originalSizes.get(widget);
  }
  syncHiddenWidgetConnections(node);
  alignProjectNode(node);
}

async function showPanel(node) {
  const plan=await currentProject(node);
  if(!plan){await analyze(node,{ask:false});return;}
  const pid=plan.id;
  let projects=await request('/h3talk/projects');
  document.getElementById("h3talk-modal")?.remove();
  const overlay = document.createElement("div"); overlay.id = "h3talk-modal";
  overlay.className='h3lv-shade';
  const content = document.createElement("div");
  content.className='h3lv-panel h3talk-host-panel';
  Object.assign(content.style,{display:'flex',flexDirection:'column',overflow:'hidden'});
  const toolbar=document.createElement('div');Object.assign(toolbar.style,{display:'flex',gap:'12px',padding:'8px 16px',height:'48px',alignItems:'center'});
  const label=document.createElement('span');label.textContent='分析项目';
  const select=document.createElement('select');select.setAttribute('aria-label','分析项目');select.style.flex='1';
  function populateProjects() {
  select.replaceChildren();
  for(const item of projects) {
    const option=document.createElement('option');option.value=item.id;
    option.textContent=projectLabel(item, `${new Date(item.created*1000).toLocaleString()} · ${item.duration.toFixed(2)}秒 · ${item.count}段 · ${item.id.slice(0,8)}`);
    select.append(option);
  }
  select.value=projectId(node);
  }
  populateProjects();
  const rename=document.createElement('button');rename.textContent='重命名';rename.className='h3lv-button project-rename';
  rename.onclick=async()=>{
    rename.disabled=true;
    try {
      if (await renameProject(projects.find(item=>item.id===select.value), '/h3talk', request)) populateProjects();
    } catch(error){await showMessage({title:'重命名失败',message:error.message,tone:'error'});}
    finally{rename.disabled=false;}
  };
  const manage=document.createElement('button');manage.textContent='管理项目';manage.className='h3lv-button project-manager';
  const close = document.createElement("button"); close.textContent = "关闭";close.className='h3lv-button h3talk-close';
  close.onclick = () => overlay.remove();
  const frame = document.createElement("iframe"); frame.src = `/h3talk/project/${pid}/panel?client_id=${encodeURIComponent(api.clientId || "")}`;
  frame.__h3talkAnalyze=()=>analyze(node);
  frame.__h3talkCancelReference=()=>{
    if(!node.__talkingReferenceAbort)return false;
    node.__talkingReferenceAbort.abort();return true;
  };
  frame.__h3talkSyncReference=async expectedId=>{
    const result=await syncReference(node,expectedId);
    if(result.status==='forked')await showPanel(node);
    return result;
  };
  frame.__h3talkReferenceState=async expectedId=>{
    if(!(app.graph?._nodes || []).includes(node) || projectId(node)!==expectedId)return 'different-workflow';
    const branch=referenceBranch(await app.graphToPrompt(),node.id);
    return node.__talkingReferenceSignature===branch.signature?'checked':
      node.__talkingReferenceSignature?'changed':'unchecked';
  };
  Object.assign(frame.style,{width:"100%",height:"calc(100% - 48px)",border:0,borderRadius:"12px"});
  select.onchange=()=>{
  if(frame.contentWindow?.h3talkHasUnsavedChanges?.()) {select.value=projectId(node);void showMessage({title:'尚有未保存的修改',message:'请先保存切点或提示词修改，再切换项目。'});return;}
    node.widgets.find(w=>w.name==='project_id').value=select.value;
    frame.src=`/h3talk/project/${select.value}/panel?client_id=${encodeURIComponent(api.clientId || '')}`;
    void refreshStatus(node);
  };
  manage.onclick=async()=>{
    if(frame.contentWindow?.h3talkHasUnsavedChanges?.()){await showMessage({title:'尚有未保存的修改',message:'请先保存当前切点或提示词修改，再管理项目。'});return;}
    manage.disabled=true;
    try {
      if(typeof app.h3lvProjectManager!=='function')throw new Error('项目管理尚未加载，请刷新页面。');
      const result=await app.h3lvProjectManager(projectId(node),'/h3talk');
      if(!result?.deleted?.length && !result?.renamed)return;
      if(result.deleted.includes(projectId(node))) {
        node.widgets.find(widget=>widget.name==='project_id').value='';
        status(node,'当前项目已删除 · 请重新分析并分段');
        for(const video of app.graph?._nodes || [])if(video.comfyClass==='SaveVideo' && String(video.id)===String(node.__talkingCanvasVideoId)) {
          delete video.__talkingPreview;
          api.dispatchCustomEvent('executed',{node:String(video.id),display_node:String(video.id),output:{images:[],animated:[]}});
        }
        overlay.remove();app.graph.setDirtyCanvas(true,true);return;
      }
      projects=await request('/h3talk/projects');populateProjects();
    } catch(error){await showMessage({title:'项目管理失败',message:error.message,tone:'error'});}finally{manage.disabled=false;}
  };
  toolbar.append(label,select,rename,manage,close);content.append(toolbar,frame); overlay.append(content); document.body.append(overlay);
}

app.registerExtension({
  name:"H3LongVideo.TalkingRH",
  beforeConfigureGraph(data) {preparePublicCanvas(data);},
  loadedGraphNode(node) {
    if(node.comfyClass!=='H3LVTalkingAvatar')return;
    const values=loadingWidgets.get(String(node.id));
    if(values)for(const widget of node.widgets || [])if(publicWidgets.includes(widget.name) && values[widget.name]!==undefined)widget.value=values[widget.name];
    updateMode(node);
  },
  afterConfigureGraph() {
    for(const node of app.graph?._nodes || [])if(node.comfyClass==='H3LVTalkingAvatar')void refreshStatus(node);
  },
  setup() {
    if (app.__h3talkQueueGuardInstalled) return;
    app.__h3talkQueueGuardInstalled=true;
    const timer=setInterval(()=>{
      if (typeof document !== 'undefined' && document.hidden) return;
      for(const node of app.graph?._nodes || []) if(['H3LVTalkingAvatar','H3LVTalkingRH'].includes(node.comfyClass))void refreshStatus(node);
    },2500);
    window.addEventListener('pagehide',()=>clearInterval(timer));
    for(const event of ['execution_error','execution_interrupted']) api.addEventListener(event,()=>{
      for(const node of app.graph?._nodes || []) if(node.__talkingPreparing){node.__talkingPreparing=false;status(node,'分段准备未完成，请查看ComfyUI错误信息。');}
    });
    const original=app.queuePrompt.bind(app);
    app.queuePrompt=async function(number,batchCount=1,options={}) {
      const nodes=(app.graph?._nodes || []).filter(node=>(node.mode ?? 0)===0);
      const owners=nodes.filter(node=>["H3LVTalkingRH","H3LVTalkingAvatar"].includes(node.comfyClass));
      if (owners.length!==1 || nodes.some(node=>node.comfyClass==="H3LVUnified")) return original.apply(this,arguments);
      const owner=String(owners[0].id);
      const snapshot=await app.graphToPrompt();
      const prompt=snapshot.output || {};
      if (!prompt[owner]) throw new Error("没有在执行图中找到Talking Avatar，请检查节点与连线。");
      const requested=Array.isArray(options) ? options : (options?.queueNodeIds ?? options?.partialExecutionTargets);
      const targets=Array.isArray(requested) ? requested.map(item=>String(item?.nodeId ?? item)) : [];
      function ancestors(id,seen=new Set()) {
        id=String(id);
        if (seen.has(id) || !prompt[id]) return seen;
        seen.add(id);
        for (const value of Object.values(prompt[id].inputs || {})) {
          if (Array.isArray(value) && value.length===2 && Number.isInteger(value[1])) ancestors(value[0],seen);
        }
        return seen;
      }
      const sampling=new Set(['SamplerCustom','SelfLiftAvatarH3Sampler','KSampler','KSamplerAdvanced','SamplerCustomAdvanced']);
      if (targets.length && targets.every(id=>{
        const chain=ancestors(id);
        if (!chain.has(owner)) return true; // An unrelated explicitly selected branch.
        return [...chain].some(key=>prompt[key].class_type==='H3LVTalkingMerge') &&
          ![...chain].some(key=>sampling.has(prompt[key].class_type));
      })) return original.apply(this,arguments);
      // Keep the full graph available to PROMPT/canvas.capture, but execute only
      // project preparation. Actual generation is submitted by the controller.
      const plan=await currentProject(owners[0]);
      prompt[owner].inputs.project_id=plan ? plan.id : '';
      return api.queuePrompt(number,snapshot,{partialExecutionTargets:[owner]});
    };
  },
  async beforeRegisterNodeDef(nodeType, nodeData) {
    if (!["H3LVTalkingRH","H3LVTalkingAvatar"].includes(nodeData.name)) return;
    const original = nodeType.prototype.onNodeCreated;
    nodeType.prototype.onNodeCreated = function() {
      original?.apply(this,arguments);
      hideUnusedLegacyMask(this);
      resetPictureLabels(this);
      if(nodeData.name==='H3LVTalkingAvatar') {
        const strategy=this.widgets?.find(widget=>widget.name==='generation_strategy');
        if(strategy)strategy.value='原图首尾锚定';
      }
      const labels={backend:'生成后端',workflow_id:'RH 工作流 ID',region:'RH 区域',instance_type:'RH 实例',audio_processing:'音频处理',generation_strategy:'生成策略'};
      for(const widget of this.widgets || [])if(labels[widget.name])widget.label=labels[widget.name];
      updateMode(this);
      for (const mode of this.widgets.filter(w=>["execution_mode","continuation_mode","backend","audio_processing"].includes(w.name))) {
        const callback=mode.callback;
        mode.callback=(...args)=>{callback?.apply(this,args);updateMode(this);app.graph.setDirtyCanvas(true,true);};
      }
      button(this,'检查 RH 配置（不生成）',()=>checkRH(this));
      button(this,'重新分析并分段',()=>analyze(this));
      button(this,'打开分段与生成控制',()=>showPanel(this));
      button(this,'下载错误日志',()=>downloadErrorLog());
      status(this,'尚未准备项目 · 请先重新分析并分段');
      alignProjectNode(this);
    };
    const configured = nodeType.prototype.onConfigure;
    nodeType.prototype.onConfigure = function(info) {
      configured?.apply(this,arguments);
      const audioMode=this.widgets?.find(widget=>widget.name==='audio_processing');
      if(audioMode && !['直接使用','提取人声'].includes(audioMode.value))audioMode.value='直接使用';
      const values=info.widgets_values;
      if (nodeData.name==='H3LVTalkingAvatar' && typeof values?.[4]==='number') {
        const old=['backend','workflow_id','region','instance_type',
          ...(typeof values?.[5]==='number' ? ['megapixels'] : []),'seed','project_id','fixed_prompt'];
        for (const widget of this.widgets || []) {
          const index=old.indexOf(widget.name);
          if (index>=0 && index<values.length) widget.value=values[index];
        }
      }
      hideUnusedLegacyMask(this);
      resetPictureLabels(this);
      const mode=this.widgets.find(w=>w.name==="continuation_mode");
      const modeIndex=this.widgets.findIndex(w=>w.name==="continuation_mode");
      if (mode && !["独立窗口（自然动作）","旧版latent续接"].includes(info.widgets_values?.[modeIndex])) mode.value="旧版latent续接";
      // Missing serialized fields belong to the old managed node, not the new
      // expanded-canvas default. Never migrate an existing project implicitly.
      const execution=this.widgets.find(w=>w.name==="execution_mode");
      const executionIndex=this.widgets.findIndex(w=>w.name==="execution_mode");
      if (execution && !["内置","画布"].includes(info.widgets_values?.[executionIndex])) execution.value="内置";
      // The original candidate had eight widgets and only supported RH.
      // Preserve that backend when loading its canvas, without changing new nodes.
      if (nodeData.name==="H3LVTalkingRH" && info.widgets_values?.length===8) {
        const backend=this.widgets.find(w=>w.name==="backend");
        if (backend) backend.value="RunningHub";
      }
      updateMode(this);
      void refreshStatus(this);
    };
    const serialized=nodeType.prototype.onSerialize;
    nodeType.prototype.onSerialize=function(info) {
      serialized?.apply(this,arguments);
      if(nodeData.name==='H3LVTalkingAvatar')info.widgets_values=publicWidgets.map(name=>this.widgets.find(widget=>widget.name===name)?.value);
    };
    const executed = nodeType.prototype.onExecuted;
    nodeType.prototype.onExecuted = function(message) {
      executed?.apply(this,arguments);
      const pid = message.talking_rh_project?.[0];
      if (!pid) return;
      this.__talkingPreparing=false;
      this.widgets.find(w => w.name === "project_id").value = pid;
      app.graph.setDirtyCanvas(true,true);
      void refreshStatus(this);
      if (message.talking_rh_open_review?.[0]!==false) showPanel(this).catch(error=>showMessage({title:'无法打开分段审核',message:error.message,tone:'error'}));
    };
  },
});
