import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {alignProjectNode, projectLabel, renameProject} from '../web/node_ui.js';
import {captureReference} from '../web/reference_sync.js';
import {insertImageMention, mentionedImageNumbers, remapImageMentions} from '../web/material_mentions.js';
import {shotRequestText} from '../web/shot_request.js';

const source = name => fs.readFileSync(new URL('../web/' + name, import.meta.url), 'utf8');
const main = source('h3lv.js');

function dom() {
  const document = {getElementById:()=>null};
  function matches(node,selector) {
    return selector.split(',').some(part=>{
      const key=part.trim();
      return key[0]==='.' ? node.className.split(' ').includes(key.slice(1)) : key[0]==='#' ? node.id===key.slice(1) : node.tag===key;
    });
  }
  function element(tag,text,parent,className='') {
    const node = {tag,textContent:text,children:[],value:'',dataset:{},style:{},className,classList:{toggle(){},add(){}},isConnected:true,
      append(...children){
        for(const child of children){
          child.remove();child.isConnected=true;child.parentElement=this;this.children.push(child);
        }
      },
      replaceChildren(...children){for(const child of [...this.children])child.remove();this.append(...children);},
      setAttribute(){},removeAttribute(){},focus(){document.activeElement=this;},
      remove(){
        if(this.parentElement){const siblings=this.parentElement.children;siblings.splice(siblings.indexOf(this),1);this.parentElement=null;}
        this.isConnected=false;
      },
      closest(selector){return matches(this,selector)?this:this.parentElement?.closest(selector);},
      querySelector(selector){return this.querySelectorAll(selector)[0];},
      querySelectorAll(selector){
        return this.children.flatMap(child=>[...(matches(child,selector)?[child]:[]),...child.querySelectorAll(selector)]);
      },
      contains(item){return item===this || this.children.some(child=>child.contains(item));}};
    parent?.append(node);
    return node;
  }
  document.body=element('body');document.createElement=tag=>element(tag);
  function actionButton(parent,label,callback) {
    const button=element('button',label,parent);button.onclick=callback;return button;
  }
  function find(node,condition) {
    if(condition(node))return node;
    for(const child of node.children){const value=find(child,condition);if(value)return value;}
  }
  return {document,element,actionButton,find};
}

test('MV review closes while projects load and removes its shade on initial request error',async()=>{
  const code=main.slice(main.indexOf('async function openReview('),main.indexOf('app.registerExtension('));
  for(const closeEarly of [true,false]){
    const {document,element,actionButton,find}=dom(),errors=[];
    let reject;
    const request=()=>new Promise((_,failed)=>{reject=failed;});
    const open=Function('document','element','actionButton','request','messageDialog',code+';return openReview;')(
      document,element,actionButton,request,async error=>errors.push(error));
    const waiting=open({});const shade=document.body.children[0];
    if(closeEarly)await find(shade,n=>n.textContent==='关闭').onclick();
    reject(new Error('cannot read projects'));
    await waiting;
    assert.equal(shade.isConnected,false);
    assert.deepEqual(errors.map(e=>e.message),closeEarly?[]:['cannot read projects']);
  }
});

test('Enter activates the focused confirmation, cancellation or secondary choice',async()=>{
  const code=main.slice(main.indexOf('function confirmDialog('),main.indexOf('function messageDialog('));
  for(const [label,expected] of [['取消',false],['保存',true],['放弃','secondary']]){
    const {document,element,actionButton,find}=dom();
    let keydown;
    const win={addEventListener:(_,fn)=>keydown=fn,removeEventListener(){}};
    const dialog=Function('element','actionButton','window','document',code+';return confirmDialog;')(element,actionButton,win,document);
    const result=dialog({title:'选择',message:'保存修改？',confirmText:'保存',secondaryText:'放弃'});
    await Promise.resolve();
    const button=find(document.body,n=>n.textContent===label);
    button.focus();
    let handled=false;
    keydown({key:'Enter',target:button,preventDefault(){handled=true;}});
    if(!handled)button.onclick();
    assert.equal(await result,expected);
  }
});

test('naming and clearing a project updates its top selector without changing its ID',async()=>{
  const item={id:'saved',created:100,duration:12.34,count:2},fallback='old label';
  assert.equal(projectLabel(item,fallback),fallback);
  const calls=[],original=globalThis.window;
  try {
    globalThis.window={prompt:()=> '   访谈   '};
    const request=async (url,body)=>{calls.push([url,body]);return body;};
    assert.equal(await renameProject(item,'/h3talk',request),true);
    assert.equal(projectLabel(item,fallback),['访谈',new Date(100000).toLocaleString(),'12.34秒','2段'].join(' · '));
    assert.deepEqual(calls[0],['/h3talk/project/saved/rename',{name:'访谈'}]);
    globalThis.window.prompt=()=>null;
    assert.equal(await renameProject(item,'/h3lv',request),false);
    globalThis.window.prompt=()=>' ';
    await renameProject(item,'/h3lv',request);
    assert.equal(projectLabel(item,fallback),fallback);
    assert.equal(calls.length,2);
  } finally {if(original===undefined)delete globalThis.window;else globalThis.window=original;}
});

test('default image reorder updates inherited shot requests and deletion checks their mentions',()=>{
  const {document,find}=dom(),alerts=[];
  const code=source('materials.js').replace(/^import[^\n]*\n/gm,'').replace('export function','function');
  const editor=Function('document','window','api','insertImageMention','mentionedImageNumbers','remapImageMentions','shotRequestText',
    code+';return materialEditor;')(document,{alert:msg=>alerts.push(msg)},{apiURL:v=>v},insertImageMention,mentionedImageNumbers,remapImageMentions,shotRequestText);
  const start=main.indexOf('      defaultEditor = materialEditor(defaultMaterials');
  const setup=main.slice(start,main.indexOf('    } else {',start));
  const root=document.createElement('section'),rows=[];
  const defaults=Function('materialEditor','defaultMaterials','plan','rows','markDirty','let defaultEditor;'+setup+';return defaultEditor;')(
    editor,root,{id:'p',default_refs:['A.png','B.png']},rows,()=>{});
  for(const type of ['default','custom']){
    const controls=editor(document.createElement('section'),{projectId:'p',refs:['C.png'],source:type,
      defaults:()=>({refs:defaults.refs,note:defaults.getNote()}),unified:true,shotRequest:'@图1 人物',changed(){}});
    rows.push({materialControls:controls,renderRefs:controls.renderRefs});
  }
  find(root,n=>n.textContent==='移除').onclick();
  assert.equal(alerts.length,1);assert.deepEqual(defaults.refs,['A.png','B.png']);
  find(root,n=>n.textContent==='→').onclick();
  assert.deepEqual(defaults.refs,['B.png','A.png']);
  assert.equal(rows[0].materialControls.getRequest(),'@图2 人物');
  assert.equal(rows[1].materialControls.getRequest(),'@图1 人物');
});

test('RH settings action adds no serialized placeholder',()=>{
  const code=source('rh_settings.js').replace(/^import[^\n]*\n/gm,'');
  let extension;
  Function('app','alignProjectNode',code)({registerExtension:value=>extension=value},()=>{});
  function Node(){}
  extension.beforeRegisterNodeDef(Node,{name:'H3LVUnified'});
  const node=new Node(),widgets=[{name:'backend',value:'本地'}];
  node.addWidget=(type,name,value)=>{const widget={type,name,value};widgets.push(widget);return widget;};
  node.onNodeCreated();
  assert.equal(widgets[1].serialize,false);
  assert.deepEqual(widgets.filter(w=>w.serialize!==false).map(w=>w.value),['本地']);
});

test('talking iframe syncHost preserves the working top rename button before project management',async()=>{
  const {document,find}=dom(),inner=dom(),calls=[];
  const host=source('talking_rh.js'),panel=source('talking_panel.js');
  const showCode=host.slice(host.indexOf('async function showPanel('),host.indexOf('app.registerExtension('));
  const item={id:'saved',created:100,duration:3,count:1};
  const renameProject=async(project,base)=>{calls.push([project.id,base]);project.name='访谈';return true;};
  const show=Function('document','api','currentProject','request','projectId','projectLabel','renameProject',showCode+';return showPanel;')(
    document,{clientId:'test'},async()=>item,async()=>[item],()=>item.id,projectLabel,renameProject);
  await show({});
  const frame=find(document.body,n=>n.tag==='iframe'),toolbar=frame.parentElement.children[0];
  frame.previousElementSibling=toolbar;
  const rename=find(toolbar,n=>n.textContent==='重命名'),manage=find(toolbar,n=>n.textContent==='管理项目');
  const select=toolbar.querySelector('select'),handler=rename.onclick;
  document.head=document.createElement('head');
  document.querySelector=()=>document.head.querySelector('style');
  const iframe={parent:{document},frameElement:frame};
  const syncCode=panel.slice(panel.indexOf('  function syncHost()'),panel.indexOf('  async function request('));
  const sync=Function('window','document',syncCode+';return syncHost;')(iframe,inner.document);
  sync();sync();
  assert.deepEqual(toolbar.querySelector('.h3lv-project-row').children,[toolbar.querySelector('span'),select,rename,manage]);
  assert.equal(rename.onclick,handler);
  await rename.onclick();
  assert.deepEqual(calls,[[item.id,'/h3talk']]);
  assert.match(select.children[0].textContent,/^访谈 · /);
});

test('a rejected rename is visible above the open project manager',async()=>{
  const {document,element,find}=dom(),hiddenCard=element('div',undefined,document.body),reports=[];
  document.querySelector=()=>hiddenCard;
  const window={addEventListener(){},removeEventListener(){}};
  const code=main.slice(main.indexOf('function actionButton('),main.indexOf('// Both node panels'));
  const project={id:'saved',duration:5,count:1,created:100,status:'draft'};
  const error=Object.assign(new Error('名称保存失败'),{diagnostic:{action:'请重试'}});
  const show=Function('document','window','element','request','projectLabel','renameProject','reportUiError','renderFailure',
    code+';return projectManagerDialog;')(document,window,element,async()=>[project],projectLabel,async()=>{throw error;},
    e=>reports.push(e),()=>assert.fail('rename failure reached the underlying error card'));
  const manager=show(project.id);
  await Promise.resolve();
  const shade=document.body.querySelector('.h3lv-project-manager-shade');
  const filter=shade.querySelector('select');filter.value='all';filter.onchange();
  const rename=find(shade,n=>n.textContent==='重命名');
  const action=rename.onclick();
  await new Promise(resolve=>setImmediate(resolve));
  const dialog=document.body.children.at(-1);
  assert.ok(dialog.className.includes('h3lv-confirm-shade'));
  assert.match(dialog.querySelector('p').textContent,/名称保存失败.*请重试/s);
  await find(dialog,n=>n.textContent==='知道了').onclick();
  await action;
  assert.deepEqual(reports,[error]);assert.equal(shade.isConnected,true);assert.equal(rename.disabled,false);
  await find(shade,n=>n.textContent==='关闭').onclick();
  assert.equal(await manager,null);
});

test('renameProject works via DOM modal when window.prompt is unavailable (ComfyUI Desktop)',async()=>{
  const {document,find}=dom();
  const originalDoc=globalThis.document,originalWin=globalThis.window;
  const item={id:'desktop1',created:100,duration:10,count:2},calls=[];
  try {
    globalThis.document=document;
    globalThis.window={addEventListener(){},removeEventListener(){}};
    const request=async (url,body)=>{calls.push([url,body]);return body;};
    const pending=renameProject(item,'/h3lv',request);
    const shade=document.body.children[0];
    const input=find(shade,n=>n.tag==='input');
    input.value='  桌面版作品  ';
    find(shade,n=>n.textContent==='保存名称').onclick();
    assert.equal(await pending,true);
    assert.equal(item.name,'桌面版作品');
    assert.deepEqual(calls,[['/h3lv/project/desktop1/rename',{name:'桌面版作品'}]]);
    assert.equal(shade.isConnected,false);
  } finally {
    if(originalDoc===undefined)delete globalThis.document;else globalThis.document=originalDoc;
    if(originalWin===undefined)delete globalThis.window;else globalThis.window=originalWin;
  }
});

test('alignProjectNode mutates node.widgets in place for Vue frontend compatibility',()=>{
  const widgets=[{name:'backend',value:'本地'},{name:'打开分段与生成控制',type:'button'},{name:'other',type:'combo'}];
  const node={comfyClass:'H3LVUnified',widgets,inputs:[],size:[420,200]};
  alignProjectNode(node);
  assert.equal(node.widgets,widgets);
  assert.deepEqual(node.widgets.map(w=>w.name),['backend','other','打开分段与生成控制']);
});

test('captureReference fails fast on execution_success without executed output and cancels queued job',async()=>{
  const listeners=new Map(),deleted=[];
  const api={
    addEventListener(name,fn){(listeners.get(name) || listeners.set(name,new Set()).get(name)).add(fn);},
    removeEventListener(name,fn){listeners.get(name)?.delete(fn);},
    async queuePrompt(){return {prompt_id:'p-empty'};},
    async fetchApi(path,init){deleted.push([path,JSON.parse(init.body)]);return {ok:true};},
  };
  const promise=captureReference(api,{id:'cap-1',snapshot:{}},{timeoutMs:5000});
  await new Promise(resolve=>setImmediate(resolve));
  for(const fn of [...(listeners.get('execution_success') || [])])fn({detail:{prompt_id:'p-empty'}});
  await assert.rejects(promise,/读取参考图未产出图片/);

  const controller=new AbortController();
  const promise2=captureReference(api,{id:'cap-2',snapshot:{}},{timeoutMs:5000,signal:controller.signal});
  await new Promise(resolve=>setImmediate(resolve));
  controller.abort();
  await assert.rejects(promise2,/已取消读取参考图/);
  assert.deepEqual(deleted,[['/queue',{delete:['p-empty']}]]);
});

test('talking panel html exposes clear-unknown control and accurate initial reference toggle',()=>{
  const html=source('talking_panel.html');
  assert.ok(html.includes('id="clear-unknown"'));
  assert.ok(html.includes('<span class="h3lv-default-materials-toggle">收起</span>'));
});
