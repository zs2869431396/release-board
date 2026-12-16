"use strict";
const $ = id => document.getElementById(id);
const glyph = {
  plus:"M5 12h14M12 5v14",
  calendar:"M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2M7 3v4M17 3v4M3 10h18m-13 5h3",
  clock:"M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M12 7v5l3 2",
  grid:"M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  tasks:"m3 6 2 2 3-4m3 2h10M3 13l2 2 3-4m3 2h10M4 20h2m5 0h10",
  trash:"M4 6h16M9 6V3h6v3m-9 0 1 15h10l1-15M10 10v7m4-7v7",
  inbox:"M3 13 6 4h12l3 9v6H3zM3 13h5l2 3h4l2-3h5",
  send:"M3 10 21 3l-7 18-3-8-8-3Zm8 3L21 3",
  screen:"M3 4h18v13H3zM12 17v4m-4 0h8",
  right:"m9 6 6 6-6 6", next:"M4 12h16m-6-6 6 6-6 6",
  close:"m6 6 12 12M18 6 6 18",
  active:"M21 12a9 9 0 1 1-9-9m4 1 2 1m2 3 1 1M12 7v10a5 5 0 0 0 0-10",
  hold:"M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M10 9v6m4-6v6",
  check:"M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M8 12l3 3 5-6",
  alert:"M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M12 8v5m0 3v.01",
  copy: 'M8 8h12v13H8z M15 5V3H3v13h2',
  refresh: 'M20 10a8.5 8.5 0 0 0-14-4L3 9m0-6v6h6m-5 5a8.5 8.5 0 0 0 14 4l3-3m0 6v-6h-6',
  sun: 'M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5',
  moon: 'M21 13A9 9 0 1 1 11 3a7 7 0 0 0 10 10Z',
  branch: 'M6 4v12m0-2c0-5 11 0 11-7M9 19a3 3 0 1 1-6 0 3 3 0 0 1 6 0M20 4a3 3 0 1 1-6 0 3 3 0 0 1 6 0',
  users: 'M3 21v-2c0-5 13-5 13 0v2M13 7a3.5 3.5 0 1 1-7 0 3.5 3.5 0 0 1 7 0M17 4a3.5 3.5 0 0 1 0 7m1 4q4 1 4 6',
  search: 'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0M15 15l6 6',
  merge: 'M6 4v13m0-10c0 6 12 0 12 10M9 4a3 3 0 1 1-6 0 3 3 0 0 1 6 0M9 20a3 3 0 1 1-6 0 3 3 0 0 1 6 0M21 20a3 3 0 1 1-6 0 3 3 0 0 1 6 0',
};
const icon = name => `<svg aria-hidden="true" viewBox="0 0 24 24"><path d="${glyph[name]}"/></svg>`;
const escapeHTML = value => String(value ?? "").replace(/[&<>"']/g, c =>
  ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"})[c]);
const e = escapeHTML;
const short = s => e(s?.slice(0, 9) || "未获取");
const pages={overview:"一屏总览",requirements:"需求清单",mine:"待进测试",prod:"待发正式",preview:"预览测试机",team:"同事开发中"};
const statuses={active:"重点推进",hold:"暂缓待定",archived:"已放弃"};
const stages={todo:"未开工",doing:"开发中",testing:"已给测试",done:"已上线",paused:"暂缓"};
const filters={open:"进行中",...stages,done:"已上线历史"};
const priorities={high:"紧急",normal:"普通",low:"低"};
const unfinished=r=>["todo","doing","testing"].includes(r.status);
const requirements=()=>model.requirements||[];
const reqCount=stage=>requirements().filter(r=>stage==="open"?unfinished(r):r.status===stage).length;
let reqFilter="open", reqWrites=Promise.resolve();
const nav=[...document.querySelectorAll("nav button")];
const drafts=new Map();
let catalog, model, page="overview", selected=null, saving=0, polling=false, switching=false;
const refreshing=new Set();
const activeProject=()=>catalog?.projects.find(p=>p.id===model?.projectId);
const hasAzure=()=>model.azureEnabled??Boolean(model.azure);
let timer,autoTimer,redraw=false;
const editing=()=>document.activeElement?.matches("#detail textarea,#detail input[data-field],#detail select");
const draftKey=(kind,key,field,project=model.projectId)=>JSON.stringify([project,kind,key,field]);
const day=date=>e(date?.slice(5,10)||"");
const dot=type=>`<i class="dot ${type}"></i>`;
const empty=text=>`<div class="empty">${e(text)}</div>`;
const allBranches=()=>[...model.myUnmergedBranches,...model.teamUnmergedBranches];
const branchFor=key=>allBranches().find(b=>b.key===key);
const vms=()=>model.azure?.previews||[];
const previewFor=slot=>vms().find(v=>v.slot===slot)||{slot};
const power=vm=>vm.powerState==="VM running"?"运行中":
  ["VM stopped","VM deallocated"].includes(vm.powerState)?"已关机":"未获取";
const gap=lag=>lag==null?"暂时无法核对版本":lag?`差 ${lag} 次更新`:"已是最新";
function toast(message, error=false) {
  clearTimeout(timer);
  $("toast").textContent = message;
  $("toast").hidden = false;
  timer = setTimeout(() => $("toast").hidden=true, error ? 6500 : 2600);
}

async function api(path, payload) {
  const response = await fetch("/api/"+path, payload ? {
    method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload)
  } : {cache:"no-store"});
  const value = response.headers.get("Content-Type")?.includes("application/json")
    ? await response.json() : await response.text();
  if (!response.ok) throw new Error(value.error || `请求失败 (${response.status})`);
  return value;
}

function report(error) {
  toast(error instanceof TypeError ? "本地服务连接失败，请重新打开看板。" : error.message, true);
}

// Project management and health use the global API. Board reads and writes always name their project.
function projectApi(path,payload,project=model?.projectId) {
  if (!project) throw new Error("请先选择项目。");
  return payload ? api(path,{...payload,project}) : api(path+"?project="+encodeURIComponent(project));
}

function renderProjects() {
  const picker=$("projectSelect");
  picker.replaceChildren(...catalog.projects.map(p=>new Option(p.name,p.id)));
  const firstRun=catalog.projects.length===0;
  document.body.classList.toggle("onboarding",firstRun);
  $("onboarding").hidden=!firstRun;
  if (firstRun) {
    document.title="Release Board · 发布看板";
    $("content").replaceChildren();
    selected=null;
    renderDrawer(true);
    return;
  }
  picker.value=model.projectId;
  picker.title=activeProject().name;
  document.title=picker.title+" · 发布看板";
  picker.disabled=$("addProject").disabled=false;
}

async function switchProject(id,projects=catalog) {
  const target=projects.projects.some(p=>p.id===id)?id:projects.defaultProjectId;
  if (target===model?.projectId) {
    catalog=projects;
    renderProjects();
    return;
  }
  switching=true;
  const panels=document.querySelectorAll(".sidebar,main,#drawer");
  panels.forEach(el=>el.inert=true);
  try {
    const next=target ? await projectApi("state",null,target) : await api("state");
    if (next.projectId!==target) throw new Error("项目数据不匹配，请重新选择。");
    catalog=projects;
    model=next;
    if (target) localStorage.selectedProjectId=target;
    else localStorage.removeItem("selectedProjectId");
    renderProjects();
    $("warnings").open=false;
    $("toast").hidden=true;
    if (!target) return;
    navigate(page);
    if (!model.syncedAt) refresh(hasAzure());
  } finally {
    if (model) $("projectSelect").value=model.projectId;
    panels.forEach(el=>el.inert=false);
    switching=false;
  }
}

function theme(light) {
  document.documentElement.dataset.theme = light ? "light" : "dark";
  localStorage.theme = document.documentElement.dataset.theme;
  $("theme").innerHTML = icon(light ? "moon" : "sun") + (light ? "切换深色模式" : "切换浅色模式");
  $("theme").title = light ? "切换至深色" : "切换至浅色";
}

const titleFor=b=>b.summary || b.latestSubject || b.key;
const releaseWarning=p=>/^\s*(?:⚠|注意|上线前)/u.test(p.note);

function renderSidebar() {
  const env=(name,text,signal,reason)=>`<div class="env" title="${e(reason||"")}">${dot(signal)}${name}<strong class="${signal}">${e(text)}</strong></div>`;
  const count=model.prodItems.length;
  if (hasAzure()) {
    const vm=model.azure?.qa||{}, prod=model.azure?.prod||{};
    const current=vm.sourceSha && vm.sourceSha===model.qa?.sha;
    $("environments").innerHTML=
      env("测试环境",!vm.sourceSha?"未获取":vm.cached?"上次记录":current?"已是最新":"与远端有差异",
        !vm.sourceSha||vm.cached?"":current?"ok":"warn",vm.cached?"显示上次记录，当前状态待确认":"")+
      env("正式环境",model.prodRawCount==null?"未获取":count?`差 ${count} 项未上线`:"已同步",
        model.prodRawCount==null?"":count?"warn":"ok",prod.cached?"显示上次记录":"");
  } else {
    const pending=model.myUnmergedBranches.filter(b=>b.status!=="archived").length;
    const comparable=model.main?.sha && model.prodRawCount!=null;
    $("environments").innerHTML=
      env("测试分支",!model.qa?.sha?"待同步":pending?`${pending} 项待测试`:"已同步",model.qa?.sha?"ok":"")+
      env("主分支",!comparable?"待核对":count?`${count} 项待发布`:"已同步",!comparable?"":count?"warn":"ok");
  }
  const counts={requirements:reqCount("open"),mine:model.myUnmergedBranches.filter(b=>b.status!=="archived").length,
    prod:count, preview:vms().length,team:model.teamUnmergedBranches.length};
  nav.forEach(btn=>{
    const name=btn.dataset.view;
    btn.hidden=name==="preview"&&!hasAzure();
    btn.setAttribute("aria-current",name===page?"page":"false");
    if (name!=="overview") btn.querySelector("span").textContent=counts[name];
  });
  const warnings=model.warnings||[];
  $("warnings").hidden=!warnings.length;
  $("warningCount").textContent=warnings.length+" 条提醒";
  $("issues").textContent=warnings.map(w=>w.replace(/\brg-[\w-]+/gi,"部分环境")).join("\n");
  delete $("stamp").dataset.offline;
  $("stamp").title="";
  $("stamp").textContent=model.syncedAt?model.syncedAt.slice(5,10)+" "+model.syncedAt.slice(11,16)+" 已同步":"尚未同步";
  renderRefresh();
  $("heading").textContent=pages[page];
  $("filter").hidden=page!=="mine";
  $("searchBox").hidden=!["mine","team","requirements"].includes(page);
  const isReq=page==="requirements";
  $("search").placeholder=isReq?"搜索需求或会话":"搜索功能或备注";
  $("search").setAttribute("aria-label",$("search").placeholder);
  $("weekly").hidden=$("addReq").hidden=!isReq && page!=="overview";
  $("copy").querySelector("span").textContent=isReq?"导出清单":"复制摘要";
  $("copy").title=isReq?"复制全部需求进度到剪贴板":"复制发布摘要";
  $("content").dataset.page=page;
}

function section(title,symbol,items,html,link="",type="") {
  return `<section class="${type}"><div class="sectionHead"><h2>${icon(symbol)}${e(title)}<small>${items.length}</small></h2>
    ${link?`<button data-go="${link}">查看全部${icon("next")}</button>`:""}</div>${html||empty("暂无待处理内容")}</section>`;
}

function row(kind,key,title,sub,tag,date,check="") {
  const chosen=selected?.kind===kind && selected.key===key;
  return `<div class="line ${chosen?"selected":""}" data-kind="${kind}" data-key="${e(key)}">${check}
    <button class="textRow" aria-expanded="${chosen}"><span class="text"><span class="title">${e(title)}</span>
    ${sub?`<span class="sub">${e(sub)}</span>`:""}</span>${tag}${date?`<time>${day(date)}</time>`:""}</button></div>`;
}

function branchRow(b) {
  const team=page==="team";
  const slot=hasAzure() && b.matchedPreviews[0]?.slot;
  const tag=team?b.author:slot?`预览机 ${slot}`:!b.isRemote?"仅在本机":"已共享";
  const note=b.note|| (team?"同事正在开发":b.status==="archived"?"已停止推进":b.status==="hold"?"等待确认下一步":"待安排测试");
  return row("branch",b.key,titleFor(b),note,`<span class="tag">${e(tag)}</span>`,b.date);
}

function prodRow(p,compact=false) {
  const warning=releaseWarning(p)?'<span class="warn" title="上线提醒">'+icon("alert")+'</span>':"";
  const checkbox=`<input class="check" type="checkbox" aria-label="核对${e(p.title)}" ${p.checked?"checked":""}>`;
  return row("prod",p.key,p.title,compact?"":p.note||(p.checked?"已核对":"点击补充上线备注"),
    `<span class="owner">${p.owner==="me"?"我负责":"同事负责"}</span>`,compact?"":p.date,checkbox+warning);
}

function machineName(vm) {
  const b=branchFor(vm.branch);
  if (b) return titleFor(b);
  if (vm.integrated) return "已进入测试的旧版功能";
  return vm.name?"暂未关联功能":"未获取";
}

function machineRow(slot) {
  const vm=previewFor(slot);
  const cached=vm.cached||vm.powerCached;
  const state=power(vm);
  const signal=state==="运行中"&&!cached?"ok":"";
  const message=!vm.name?"本次未读取到机器信息":vm.integrated?"已进入测试环境":gap(vm.lag);
  return row("machine",slot,`预览机 ${slot} · ${machineName(vm)}`,message+(cached?" · 上次记录":""),
    `<span class="tag ${signal}">${dot(signal)}${state}</span>`);
}

function reqOverview() {
  return `<div class="reqOverview"><h2>${icon("tasks")}需求闭环</h2>${["todo","doing","testing","done"].map(key=>
    `<button data-stage="${key}">${dot(key)}${stages[key]}<strong>${reqCount(key)}</strong></button>`).join("")}</div>`;
}

function reminders() {
  const {runningPreviews=[],staleRequirements=[]}=model.reminders||{};
  const notices=[];
  if (hasAzure() && runningPreviews.length) {
    notices.push(`<button data-go="preview">${icon("screen")}预览机 ${e(runningPreviews.join("、"))} 正在运行，用完记得关机省费${icon("right")}</button>`);
  }
  if (staleRequirements.length) {
    const days=model.staleDays??catalog.staleDays;
    notices.push(`<button data-go="requirements">${icon("clock")}${staleRequirements.length} 项需求超过 ${days} 天未更新${icon("right")}</button>`);
  }
  return notices.length?`<div class="reminders">${notices.join("")}</div>`:"";
}

function reqRow(r) {
  const chosen=selected?.kind==="req" && selected.key===r.id;
  const status=r.branchStatus;
  const linked=status?.previewSlots?.length?(hasAzure()?"预览机 "+status.previewSlots.join("、"):"分支开发中"):status?.label;
  const agent=[r.agent,r.sessionTitle].filter(Boolean).join(" · ");
  const info=[r.requester?e(r.requester)+"提":"",agent?`<span class="agentBadge">${e(agent)}</span>`:"",
    e(linked),e(r.note.trim().replace(/\s+/g," ").slice(0,64))].filter(Boolean).join(" · ");
  const suggestion=status?.suggestedStatus;
  const action=suggestion?`<button class="suggestChip" data-suggest="${suggestion}">${
    suggestion==="testing"?"代码已进测试 · 点此送测":"代码已上正式 · 标为已上线"}</button>`:"";
  const date=reqFilter==="done"?r.doneAt:r.updatedAt||r.createdAt;
  return `<div class="line reqLine ${chosen?"selected":""}" data-kind="req" data-key="${e(r.id)}">
    <button class="textRow" aria-expanded="${chosen}" title="${e(r.id)} · ${stages[r.status]}">
      ${dot(r.status)}<span class="text"><span class="reqTitle"><span class="title">${e(r.title)}</span>
      ${r.priority==="high"?'<span class="urgent">紧急</span>':""}</span>
      <span class="sub">${info||e(r.description)||stages[r.status]}</span></span>
    </button>${action}<time>${day(date)}</time></div>`;
}

function reqList(query) {
  const tabs=Object.entries(filters).map(([key,label])=>`<button data-stage="${key}" aria-pressed="${reqFilter===key}">
    ${label}<span>${reqCount(key)}</span></button>`).join("");
  const rows=requirements().filter(r=>(reqFilter==="open"?unfinished(r):r.status===reqFilter) &&
    [r.id,r.title,r.requester,r.description,r.note,r.agent,r.sessionTitle,r.sessionId,r.branch,
      ...(r.sessions||[]).flatMap(s=>[s.agent,s.sessionTitle,s.sessionId]),
      stages[r.status],priorities[r.priority],r.branchStatus?.label].join(" ").toLowerCase().includes(query));
  const groups=reqFilter==="open"?["doing","todo","testing"]:[reqFilter];
  let list="";
  for (const stage of groups) {
    const date=r=>stage==="done"?r.doneAt:r.updatedAt;
    const items=rows.filter(r=>r.status===stage).sort((a,b)=>
      (stage==="done"?0:Object.keys(priorities).indexOf(a.priority)-Object.keys(priorities).indexOf(b.priority))
      || (date(b)||"").localeCompare(date(a)||""));
    if (!items.length) continue;
    const heading=reqFilter==="open"?`<h2>${stages[stage]}</h2>`:"";
    list+=`<section class="reqGroup">${heading}${items.map(reqRow).join("")}</section>`;
  }
  return `<div class="reqFilters" aria-label="按进度筛选">${tabs}</div>`+
    (list||empty(query?"没有找到匹配的需求":"这里暂时没有需求"));
}

function renderList() {
  const mine=model.myUnmergedBranches, prod=model.prodItems;
  const query=$("search").value.trim().toLowerCase();
  const matches=b=>[b.latestSubject,b.summary,b.note,b.key,b.author,b.sha,...b.refs]
    .join(" ").toLowerCase().includes(query);
  let html=page==="overview"?reqOverview()+reminders():"";
  if (page==="overview" || page==="mine") {
    for (const [status,label] of Object.entries(statuses)) {
      if (status==="archived" && (page==="overview"||$("hide").checked)) continue;
      const items=mine.filter(b=>b.status===status && matches(b));
      if (!items.length && (page==="mine" || status==="hold")) continue;
      const overview=page==="overview" && status==="active";
      html+=section(overview?"重点推进（待进测试）":label,status==="archived"?"inbox":status,items,
        items.map(branchRow).join(""),overview?"mine":"",status);
    }
    if (page==="overview") {
      const reminder=prod.filter(p=>!p.checked && releaseWarning(p)).map(p=>
        `<button class="risk" data-risk="${e(p.key)}">${icon("alert")}上线提醒 · ${e(p.note)}${icon("right")}</button>`).join("");
      html+=section("测试已好 · 待发正式","check",prod,
        prod.slice(0,5).map(p=>prodRow(p,true)).join("")+reminder,"prod","release compact");
    }
  } else if (page==="requirements") {
    html=reqList(query);
  } else if (page==="prod") {
    for (const owner of ["me","team"]) {
      const rows=prod.filter(p=>p.owner===owner);
      if (rows.length) html+=section(owner==="me"?"我负责的功能":"同事负责的功能","check",rows,
        rows.map(p=>prodRow(p)).join(""),"","release");
    }
  } else if (page==="preview") {
    const slots=vms().map(vm=>vm.slot);
    html=section("预览机状态","screen",slots,slots.map(machineRow).join("")||empty("暂无预览机记录"),"","machine");
  } else {
    const rows=model.teamUnmergedBranches.filter(matches);
    if (rows.length) html=section("同事正在开发的功能","users",rows,rows.map(branchRow).join(""));
  }
  $("content").innerHTML=html||empty(query?"没有找到符合条件的功能":"暂无待处理内容");
}

function getItem() {
  if (!selected) return null;
  if (selected.kind==="req") return requirements().find(r=>r.id===selected.key);
  if (selected.kind==="prod") return model.prodItems.find(p=>p.key===selected.key);
  if (selected.kind==="machine") return previewFor(selected.key);
  return branchFor(selected.key);
}

function textField(field,label,value,rows) {
  const key=draftKey(selected.kind,selected.key,field);
  const text=drafts.get(key)??value;
  return `<label><span class="label">${label}</span><textarea rows="${rows}" data-field="${field}"
    placeholder="${field==="note"?"添加备注…":"填写功能名称"}" maxlength="2000">${e(text)}</textarea>
    ${field==="note"?"<small>手动修改会锁定，AI 不会覆盖</small>":""}</label>`;
}

function technical(label,pairs,commits=[]) {
  const records=commits.map(c=>`<p class="record"><code>${short(c.sha)}</code>${e(c.subject)}
    <small>${e(c.author)} · ${e(c.date)}</small></p>`).join("");
  return `<details><summary>查看技术详情：${label}</summary><dl>
    ${pairs.map(([name,value])=>`<dt>${name}</dt><dd>${e(value||"未获取")}</dd>`).join("")}
    </dl>${records}</details>`;
}

function branchDetail(b) {
  const progress=hasAzure()?b.matchedPreviews.map(p=>`在预览机 ${e(p.slot)} · ${gap(p.lag)}${p.cached?"（上次记录）":""}`).join("<br>")||
    (b.isRemote?"已共享，暂未关联预览机":"仅在本机"):(b.isRemote?"已共享，待进测试分支":"仅在本机");
  const location=b.isLocal?(b.isRemote?"本机和远端":"仅在本机"):"仅在远端";
  const buttons=Object.entries(statuses).map(([key,name])=>`<button data-status="${key}" aria-pressed="${b.status===key}">${name}</button>`).join("");
  const editable=model.myUnmergedBranches.some(row=>row.key===b.key);
  const edit=editable?`${textField("summary","功能名称",b.summary,2)}
    <div><div class="label">当前状态</div><div class="seg">${buttons}</div></div>
    ${textField("note","我的备注",b.note,4)}`:`<h3>${e(titleFor(b))}</h3><p>负责人 · ${e(b.author)}</p>`;
  const pairs=[["分支名",b.key],["版本号",b.sha.slice(0,9)],["位置",location],
    ["更新日期",b.date],["更新次数",`${b.aheadCount} 次`]];
  const links=(b.linkedRequirements||[]).map(r=>`<button class="linkedReq" data-req="${e(r.id)}">
    ${dot(r.status)}<span>${e(r.id)} · ${e(r.title)}</span>${icon("right")}</button>`).join("");
  return edit+(links?`<div><div class="label">关联需求</div>${links}</div>`:"")+
    `<div><div class="label">当前进度</div>${progress}</div>`+
    technical("分支名 / 版本号 / 更新记录",pairs,b.commits)+
    `<div class="copyBtns"><button class="outlined" data-copy="branch">${icon("copy")}复制分支名</button>
    <button class="solid" data-copy="merge">${icon("merge")}复制合并指令</button></div>`;
}

function prodDetail(p) {
  return `<h3>${e(p.title)}</h3><label class="checkLabel"><input type="checkbox" id="confirmed" ${p.checked?"checked":""}>已核对上线内容</label>
    ${textField("note","上线备注",p.note,5)}
    <div><div class="label">当前进度</div>已进入测试环境，等待正式上线。<small>勾选只记录核对进度，正式上线后将自动移出清单。</small></div>`+
    technical("版本号 / 更新记录",[["功能说明",p.title],["版本号",p.sha.slice(0,9)],["提交人",p.author],
      ["更新日期",p.date],["更新次数",`${p.count} 次`],...(p.prs.length?[["合并请求",p.prs.map(n=>"#"+n).join("、")]]:[])],p.commits);
}

function machineDetail(vm) {
  const b=branchFor(vm.branch);
  const cached=vm.cached||vm.powerCached;
  return `<h3>预览机 ${e(vm.slot)} · ${e(machineName(vm))}</h3>
    <p><span class="label">当前进度</span>${!vm.name?"没有读取到这台机器的信息。":vm.integrated?"这项功能已进入测试环境。":gap(vm.lag)}
    ${cached?"<small>上次记录，本次未取得实时状态。</small>":""}</p>
    <p><span class="label">使用人</span>${e(vm.leaseOwner||"未获取")}</p>`+
    technical("分支名 / 版本号 / 更新记录",[["分支名",vm.branch],["运行版本",vm.sourceSha?.slice(0,9)],
      ["最新版本",b?.sha.slice(0,9)],["机器名称",vm.name],["电源状态",vm.powerState],
      ["核对时间",(vm.powerObservedAt||vm.observedAt)?.slice(0,19).replace("T"," ")]],b?.commits||[]);
}

const sessionKey=s=>JSON.stringify(s.sessionId?[s.sessionId]:[s.agent,s.sessionTitle]);

function recentPicker() {
  if (!model.recentSessions?.length) return "";
  const options=model.recentSessions.map(s=>`<option value="${e(sessionKey(s))}">[${e(s.agent||"其他")}] ${e(s.sessionTitle||"未命名会话")} (${day(s.updatedAt)})</option>`);
  return `<select id="recentSession" aria-label="从近期会话选择">
    <option value="">从近期会话选择…</option>${options.join("")}</select>`;
}

function sessionHistory(r) {
  const history=r.sessions||[];
  if (!history.length || (history.length===1 && sessionKey(history[0])===sessionKey(r))) return "";
  const rows=history.slice().reverse().map(s=>{
    const label=e(s.sessionTitle||"未命名会话");
    const copyId=s.sessionId?`<button data-history="${e(s.sessionId)}" title="复制会话 ID 或链接" aria-label="复制「${label}」的会话 ID">${icon("copy")}</button>`:"";
    return `<li><span class="agentBadge">${e(s.agent||"其他")}</span><span title="${label}">${label}</span>
      <time title="${e(s.linkedAt?.slice(0,10))}">${day(s.linkedAt)}</time>${copyId}</li>`;
  });
  return `<div class="sessionHistory"><h3>历史参与会话 (${history.length})</h3><ul>${rows.join("")}</ul></div>`;
}

function reqDetail(r) {
  const value=key=>e(drafts.get(draftKey("req",r.id,key))??r[key]);
  const input=(key,max,hint)=>`<input data-field="${key}" maxlength="${max}" value="${value(key)}"
    placeholder="${hint}" autocomplete="off">`;
  const area=(key,label,hint)=>`<label><span class="label">${label}</span>
    <textarea data-field="${key}" rows="2" maxlength="4000" placeholder="${hint}">${value(key)}</textarea></label>`;
  const options=(values,current)=>Object.entries(values).map(([key,name])=>
    `<option value="${e(key)}" ${current===key?"selected":""}>${e(name)}</option>`).join("");
  const branches=new Map(allBranches().map(b=>[b.key,b.key]));
  if (r.branch) branches.set(r.branch,r.branch);
  const steps=Object.entries(stages).map(([key,label])=>
    `<button data-step="${key}" aria-pressed="${r.status===key}">${label}</button>`).join("");
  const agents=new Set(["Antigravity","Codex","Claude","其他"]);
  if (r.agent) agents.add(r.agent);
  const pills=[...agents].map(a=>`<button data-agent="${e(a)}" aria-pressed="${a===r.agent}">${e(a)}</button>`).join("");
  const suggestion=r.branchStatus?.suggestedStatus;
  const dates={createdAt:"建单",startedAt:"开工",testingAt:"送测",doneAt:"上线"};
  const timeline=Object.entries(dates).map(([key,name])=>
    `<span title="${e(r[key]?.slice(0,16).replace("T"," ")||"")}">${name} ${day(r[key])||"—"}</span>`).join(" · ");
  const banner=suggestion?`<div class="reqBanner">${suggestion==="testing"?"关联分支已合入测试环境":"关联分支已上正式环境"}
    <button data-suggest="${suggestion}">标为「${stages[suggestion]}」</button></div>`:"";
  return `${banner}
    <label class="titleEdit"><span class="label">需求标题</span>
      <textarea data-field="title" rows="1" required maxlength="200">${value("title")}</textarea></label>
    <div class="pair">
      <label><span class="label">提出人</span>${input("requester",100,"选填")}</label>
      <label><span class="label">优先级</span><select data-field="priority">${options(priorities,r.priority)}</select></label>
    </div>
    <div><div class="label">当前状态</div><div class="seg reqSteps">${steps}</div></div>
    <div class="execution"><div class="executionHead"><h2>执行智能体与会话</h2>${recentPicker()}</div>
      <div class="pills">${pills}</div>
      <label class="inlineField"><span>会话名称</span>${input("sessionTitle",200,"如 搜索功能验收")}</label>
      <div class="sessionLink"><label class="inlineField"><span>会话 ID / 链接</span>
        ${input("sessionId",1024,"填入编号或链接")}</label>
        <button data-copy="session" class="outlined" title="复制会话 ID 或链接" aria-label="复制会话 ID 或链接">${icon("copy")}</button>
      </div>
      <label class="inlineField"><span>关联分支</span><select data-field="branch">
        <option value="">暂不关联</option>${options(Object.fromEntries(branches),r.branch)}</select></label>
      ${sessionHistory(r)}
    </div>
    ${area("description","需求说明与验收点","补充需求和验收方式…")}
    ${area("note","进度备注","记录下一步或测试反馈…")}
    <div class="reqFoot"><div class="reqActions">
      <button class="solid" data-copy="start">${icon("copy")}复制开工指令</button>
      <button data-delete="req">${icon("trash")}删除</button>
    </div><div class="timeline">${timeline}</div></div>`;
}

function renderDrawer(reset=false) {
  if (editing() && !reset) {redraw=true;return}
  redraw=false;
  const item=getItem();
  $("drawer").hidden=$("shade").hidden=!item;
  if (!item) {selected=null;$("detail").replaceChildren();return}
  const scroll=reset?0:$("detail").scrollTop;
  const techOpen=!reset && $("detail").querySelector("details")?.open;
  const kind=selected.kind;
  $("drawer").classList.toggle("requirement",kind==="req");
  $("context").textContent=kind==="req"?item.id:kind==="machine"?power(item):kind==="prod"?(item.checked?"已核对":"待发正式"):
    model.myUnmergedBranches.includes(item)?statuses[item.status]:"同事开发中";
  $("detail").innerHTML=kind==="req"?reqDetail(item):kind==="machine"?machineDetail(item):kind==="prod"?prodDetail(item):branchDetail(item);
  if (techOpen) $("detail").querySelector("details").open=true;
  $("detail").scrollTop=scroll;
}

function render() {
  if (!model?.projectId) return;
  if (page==="preview" && !hasAzure()) {page="overview";selected=null}
  renderSidebar();
  renderList();
  renderDrawer();
}
function select(kind,key) {
  selected=kind?{kind,key}:null;
  renderDrawer(true);
  renderList();
  if (selected) $("close").focus({preventScroll:true});
}
function navigate(name,stage="open") {
  page=name;selected=null;
  reqFilter=stage;
  $("search").value="";
  $("content").scrollTop=0;
  render();
}
function accept(next) {
  if (next.projectId!==model.projectId || BigInt(next.versionToken)<BigInt(model.versionToken)) return false;
  model=next;
  render();
  return true;
}

function updateReq(id,fields,sessionBranch) {
  // Serialize quick edits so a slower earlier save cannot undo a later change.
  const project=model.projectId;
  saving++;
  reqWrites=reqWrites.then(async()=>{
    try {
      // Resolve the branch after earlier edits, even if the drawer has since changed projects.
      if (sessionBranch) {
        const current=project===model.projectId ? model : await projectApi("state",null,project);
        if (!current.requirements.find(r=>r.id===id)?.branch) fields.branch=sessionBranch;
      }
      const next=await projectApi("requirements/update",{id,...fields},project);
      for (const [field,value] of Object.entries(fields)) {
        const key=draftKey("req",id,field,project);
        if (drafts.get(key)===value) drafts.delete(key);
      }
      if (accept(next)) toast("已保存");
    } catch (error) {if (project===model.projectId) {render();report(error)}}
    finally {saving--}
  });
}

async function deleteReq(r) {
  if (!window.confirm(`删除「${r.title}」？删除后无法恢复。`)) return;
  const project=model.projectId;
  saving++;
  try {
    await reqWrites;
    const next=await projectApi("requirements/delete",{id:r.id},project);
    for (const field of Object.keys(r)) drafts.delete(draftKey("req",r.id,field,project));
    if (accept(next)) toast("需求已删除");
  } catch (error) {if (project===model.projectId) report(error)}
  finally {saving--}
}

function kickoff(r) {
  const project=activeProject();
  const fields={project:project.id,id:r.id,status:"doing",agent:"<当前智能体>",sessionTitle:"<当前会话名称>",
    sessionId:"<当前会话 ID 或链接>",branch:"<实际工作分支>"};
  const command=`python board_cli.py --project ${project.id} req-update ${r.id} --status doing --agent '${fields.agent}' --session-title '${fields.sessionTitle}' --session-id '${fields.sessionId}' --branch '${fields.branch}'`;
  return `请接手「${project.name}」的 ${r.id}「${r.title}」
仓库路径　${project.repoPath}
提出人　${r.requester||"未填写"}
需求说明与验收点
${r.description||"未填写"}

开工前请调用 MCP 工具 board_req_upsert 更新这条需求。把尖括号中的内容换成本次实际的智能体、会话和分支，未知的字段请省略。
${JSON.stringify(fields,null,2)}

仅在 MCP 不可用时，在 Release Board 安装目录下用 PowerShell 执行以下命令，同样替换占位符。
${command}
遇到用户锁定的字段，请保留原值，省略这些字段后重试。交付测试时更新为 testing，确认正式上线后更新为 done，并用 note 记录验证结果。`;
}

async function save(kind,key,field,value) {
  saving++;
  const project=model.projectId;
  const id=draftKey(kind,key,field);
  try {
    const next=await projectApi((kind==="branch"?"branches":"prod")+"/annotate",{key,[field]:value});
    if (drafts.get(id)===value) drafts.delete(id);
    if (accept(next)) toast("已保存");
  } catch (error) {if (project===model.projectId) {render();report(error)}}
  finally {saving--}
}
function renderRefresh() {
  const busy=refreshing.has(model.projectId);
  $("refresh").disabled=busy;
  $("refresh").innerHTML=icon("refresh")+(busy?"刷新中…":"刷新状态");
}
async function refresh(remote=true) {
  const project=model?.projectId;
  if (!project || refreshing.has(project)) return;
  refreshing.add(project);
  renderRefresh();
  try {
    const next=await projectApi("refresh",{fetch:remote,azure:remote&&hasAzure()});
    if (accept(next)) toast(next.warnings.length?"已刷新，部分状态需核对":"已刷新最新状态");
  } catch (error) {if (project===model.projectId) report(error)}
  finally {
    refreshing.delete(project);
    renderRefresh();
  }
}

async function poll() {
  const id=model?.projectId;
  const busy=()=>switching || saving || refreshing.has(id) || editing() || id!==model?.projectId ||
    $("newReq").open || $("projectDialog").open;
  if (polling || busy()) return;
  polling=true;
  try {
    if (!model) {
      await switchProject(localStorage.selectedProjectId,await api("projects"));
      return;
    }
    const health=await api("health");
    if (busy()) return;
    const tokens=health.projectTokens;
    if (health.defaultProjectId!==catalog.defaultProjectId || Object.keys(tokens).length!==catalog.projects.length ||
        catalog.projects.some(p=>!Object.hasOwn(tokens,p.id))) {
      const projects=await api("projects");
      if (busy()) return;
      await switchProject(id,projects);
      if (busy()) return;
    }
    if (!id) return;
    if (tokens[id]!==model.versionToken) {
      const next=await projectApi("state");
      if (!busy() && accept(next)) toast("检测到外部更新，已自动刷新");
    } else if ($("stamp").dataset.offline) {
      renderSidebar();
    }
  } catch (error) {
    if (busy()) return;
    if (!model) report(error);
    $("stamp").dataset.offline="1";
    $("stamp").textContent="连接中断 · 正在重试";
    $("stamp").title=error.message;
  } finally {polling=false}
}

function setAuto() {
  clearInterval(autoTimer);
  localStorage.autoRefresh=String($("auto").checked);
  if ($("auto").checked) autoTimer=setInterval(refresh,600000);
}

async function copy(text,label) {
  try {
    await navigator.clipboard.writeText(text);
    toast(`已复制${label}`);
  } catch (error) {
    window.prompt("剪贴板不可用，请手动复制",text);
  }
}

$("content").addEventListener("click",event=>{
  const button=event.target.closest("button");
  if (!button) return;
  if (button.dataset.go) return navigate(button.dataset.go);
  if (button.dataset.stage) {
    if (page==="overview") return navigate("requirements",button.dataset.stage);
    reqFilter=button.dataset.stage;
    $("content").scrollTop=0;
    return select(null);
  }
  if (button.dataset.risk) return select("prod",button.dataset.risk);
  const line=button.closest(".line");
  if (button.dataset.suggest) return updateReq(line.dataset.key,{status:button.dataset.suggest});
  if (line) select(line.dataset.kind,line.dataset.key);
});
$("content").addEventListener("change",event=>{
  const box=event.target;
  if (box.matches(".check")) save("prod",box.closest(".line").dataset.key,"checked",box.checked);
});
$("detail").addEventListener("change",event=>{
  if (event.target.id==="recentSession" && selected?.kind==="req") {
    const session=model.recentSessions.find(s=>sessionKey(s)===event.target.value);
    event.target.blur();
    if (!session) return;
    const {agent,sessionTitle,sessionId,branch}=session;
    updateReq(selected.key,{agent,sessionTitle,sessionId},branch);
    return;
  }
  if (event.target.id==="confirmed") save("prod",selected.key,"checked",event.target.checked);
  if (event.target.matches("select[data-field]")&&selected?.kind==="req") {
    updateReq(selected.key,{[event.target.dataset.field]:event.target.value});
    event.target.blur();
  }
});
$("detail").addEventListener("input",event=>{
  const area=event.target;
  if (area.matches("textarea,input[data-field]")) drafts.set(draftKey(selected.kind,selected.key,area.dataset.field),area.value);
});
$("detail").addEventListener("focusout",event=>{
  const area=event.target;
  if (!area.matches("[data-field]")||!selected) return;
  const {kind,key}=selected;
  const field=area.dataset.field;
  if (kind==="req") {
    const id=draftKey(kind,key,field);
    if (drafts.has(id) && area.value!==area.defaultValue) {
      if (field==="title" && (!area.value.trim() || area.value.includes("\n"))) {
        drafts.delete(id);
        area.value=getItem().title;
        toast("标题需要一行文字，已保留原标题。",true);
      } else {
        updateReq(key,{[field]:area.value});
        return;
      }
    } else if (area.value===getItem()?.[field]) drafts.delete(id);
    if (redraw) setTimeout(()=>renderDrawer(),0);
    return;
  }
  if (area.value!==area.defaultValue) save(kind,key,field,area.value);
  else {
    drafts.delete(draftKey(kind,key,field));
    if (redraw) setTimeout(()=>renderDrawer(),0);
  }
});
$("detail").addEventListener("keydown",event=>{
  const area=event.target;
  if (!area.matches("textarea,input[data-field]")||event.isComposing) return;
  if (event.key==="Escape") {
    event.stopPropagation();area.value=area.defaultValue;area.blur();
  } else if (event.key==="Enter"&&(!event.shiftKey||area.dataset.field==="title")) {
    event.preventDefault();area.blur();
  }
});
// Keep the button under the pointer while the previous field loses focus.
$("detail").addEventListener("mousedown",event=>{
  if (selected?.kind==="req" && editing() && event.target.closest("button")) event.preventDefault();
});
$("detail").addEventListener("click",async event=>{
  const button=event.target.closest("button");
  if (!button||!selected) return;
  const b=getItem();
  if (button.dataset.req) {
    const r=requirements().find(r=>r.id===button.dataset.req);
    if (!r) return;
    navigate("requirements",unfinished(r)?"open":r.status);
    select("req",r.id);
    $("content").querySelector(".selected")?.scrollIntoView({block:"nearest"});
    return;
  }
  if (selected.kind==="req") {
    if (editing()) document.activeElement.blur();
    const {step,suggest,agent}=button.dataset;
    if (step || suggest) {
      if ((step||suggest)!==b.status) updateReq(b.id,{status:step||suggest});
      return;
    }
    if (agent) return updateReq(b.id,{agent:agent===b.agent?"":agent});
    if (button.dataset.delete) return deleteReq(b);
    if (button.dataset.history) return copy(button.dataset.history,"会话 ID");
    const project=model.projectId;
    await reqWrites;
    if (model.projectId!==project) return;
    const req=requirements().find(r=>r.id===b.id);
    if (!req) return;
    if (button.dataset.copy==="session") return req.sessionId?copy(req.sessionId,"会话信息"):toast("请先填写会话 ID 或链接");
    if (button.dataset.copy==="start") return copy(kickoff(req),"开工指令");
    return;
  }
  if (button.dataset.status) save("branch",b.key,"status",button.dataset.status);
  if (button.dataset.copy==="branch") copy(b.key,"分支名");
  if (button.dataset.copy==="merge") copy(`请核对分支 ${b.key}（当前 ${b.sha}）与最新 ${activeProject().qaBranch} 的差异，检查是否已移植、有无冲突并运行相关测试。通过后将该分支合入测试分支，报告合入和验证结果。不要部署正式环境。`,"合并指令");
});
$("close").onclick=$("shade").onclick=()=>select(null);
document.addEventListener("keydown",event=>{
  if (event.key==="Escape"&&selected&&!document.querySelector("dialog[open]")) select(null);
});

const projectDialog=$("projectDialog"), projectForm=$("projectForm");
$("projectSelect").onchange=event=>switchProject(event.target.value).catch(report);
$("firstProject").onclick=$("addProject").onclick=()=>{
  projectForm.reset();
  $("projectAlias").hidden=true;
  $("projectError").hidden=true;
  const current=activeProject();
  $("deleteProject").hidden=!current || current.id===catalog.defaultProjectId;
  $("deleteProject").title=current?"移除「"+current.name+"」":"";
  projectDialog.showModal();
};
$("cancelProject").onclick=$("closeProject").onclick=()=>projectDialog.close();
projectDialog.oncancel=event=>{if ($("saveProject").disabled) event.preventDefault()};

async function manageProject(action) {
  if ($("saveProject").disabled) return;
  const fields=projectForm.elements;
  const values=Object.fromEntries(new FormData(projectForm));
  const repoPath=values.repoPath.trim().replace(/^"(.+)"$/,"$1");
  if (action==="delete" && !window.confirm(`从看板移除「${activeProject().name}」？本机文件和历史记录都会保留。`)) return;
  if (action==="detect" && !$("repoPath").reportValidity()) return;
  $("projectError").hidden=true;
  for (const control of fields) control.disabled=true;
  if (action==="detect") $("detectProject").textContent="探测中…";
  try {
    if (action==="detect") {
      const result=await api("projects/detect",{repoPath});
      for (const key of ["repoPath","name","qaBranch","mainBranch"]) fields[key].value=result[key];
      fields.ownerAuthors.value=result.ownerAuthors.join(", ");
      $("projectAlias").hidden=true;
      fields.id.value="";
      return;
    }
    let id;
    if (action==="add") {
      const added=await api("projects/add",{
        ...(values.id?{id:values.id}:{}),
        repoPath,name:values.name.trim(),qaBranch:values.qaBranch.trim(),mainBranch:values.mainBranch.trim(),
        ownerAuthors:values.ownerAuthors.split(/[,，]/).map(name=>name.trim()).filter(Boolean)
      });
      id=added.id;
    } else {
      await projectApi("projects/delete",{});
    }
    await switchProject(id,await api("projects"));
    projectDialog.close();
    toast(id?"已添加项目":"已移除项目，历史记录已保留");
  } catch (error) {
    $("projectError").hidden=false;
    if (action==="add" && error.message.includes("ID")) {
      $("projectAlias").hidden=false;
      $("projectError").textContent="原代号不可用，请换一个代号创建空白看板。已有记录会保留。";
    } else $("projectError").textContent=error.message;
  } finally {
    for (const control of fields) control.disabled=false;
    $("detectProject").textContent="自动探测";
  }
}
$("detectProject").onclick=()=>manageProject("detect");
$("deleteProject").onclick=()=>manageProject("delete");
projectForm.onsubmit=event=>{event.preventDefault();manageProject("add")};

const form=$("reqForm");
function showRequester() {
  for (const pill of $("requesterPills").children) {
    pill.setAttribute("aria-pressed",String(form.elements.requester.value===pill.textContent));
  }
}
$("addReq").onclick=()=>{
  form.reset();
  showRequester();
  $("reqError").hidden=true;
  $("newReq").showModal();
};
$("cancelReq").onclick=$("dismissReq").onclick=()=>$("newReq").close();
$("requesterPills").onclick=event=>{
  if (!event.target.matches("button")) return;
  const name=event.target.textContent;
  form.elements.requester.value=form.elements.requester.value===name?"":name;
  showRequester();
};
form.elements.requester.oninput=showRequester;
form.onkeydown=event=>{
  if (event.ctrlKey && event.key==="Enter" && !event.isComposing) {
    event.preventDefault();
    form.requestSubmit();
  }
};
form.onsubmit=async event=>{
  event.preventDefault();
  if ($("saveReq").disabled) return;
  const data=Object.fromEntries(new FormData(form));
  // Default values are supplied by the store. Only explicit edits acquire user locks.
  if (!data.requester.trim()) delete data.requester;
  if (!data.description.trim()) delete data.description;
  if (data.status==="todo") delete data.status;
  if (data.priority==="normal") delete data.priority;
  $("saveReq").disabled=true;
  saving++;
  try {
    const next=await projectApi("requirements/create",data);
    if (next.projectId!==model.projectId) return;
    $("newReq").close();
    accept(next);
    if (page==="requirements") navigate("requirements");
    toast(`已记下 ${next.requirements.at(-1).id}`);
  } catch (error) {
    $("reqError").hidden=false;
    $("reqError").textContent=error.message;
  } finally {saving--;$("saveReq").disabled=false}
};
document.querySelectorAll("[data-icon]").forEach(el=>el.insertAdjacentHTML("afterbegin",icon(el.dataset.icon)));
nav.forEach(btn=>btn.onclick=()=>navigate(btn.dataset.view));
$("theme").onclick=()=>theme(localStorage.theme!=="light");
async function copyExport(path,label) {
  const project=model?.projectId;
  try {
    await reqWrites;
    const text=await projectApi(path,null,project);
    if (project===model?.projectId) await copy(text,label);
  } catch (error) {report(error)}
}
$("copy").onclick=()=>page==="requirements"?copyExport("export-requirements","需求清单"):copyExport("export-summary","发布摘要");
$("weekly").onclick=()=>copyExport("export-weekly","本周进度");
$("refresh").onclick=()=>refresh();
$("auto").onchange=setAuto;
$("hide").onchange=$("search").oninput=()=>{selected=null;render()};
theme(localStorage.theme==="light");
$("auto").checked=localStorage.autoRefresh==="true";
setAuto();
poll();
setInterval(poll,5000);
