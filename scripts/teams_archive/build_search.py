"""Build a standalone offline Teams text search page from a read-only index."""

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from urllib.parse import urlsplit


def local_time(timestamp):
    # Accept the different fractional second precisions used by Graph and SQLite.
    stamp = re.sub(
        r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), timestamp, count=1
    )
    instant = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if not instant.tzinfo:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def teams_url(url):
    if not url or re.search(r"[\\\s\x00-\x1f\x7f]", url):
        return ""
    try:
        u = urlsplit(url)
    except ValueError:
        return ""
    return (
        url
        if u.scheme == "https"
        and u.netloc.lower() in {"teams.microsoft.com", "teams.cloud.microsoft"}
        else ""
    )


def encode(data):
    # Never let a message close the application/json element, including in HTML
    # comment mode. Keep message content out of HTML and executable source.
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace(
        "<", "\\u003c"
    )


def write_snapshot(db, out):
    metadata = dict(
        db.execute("SELECT key,value FROM metadata WHERE key IN ('start','end')")
    )
    channels = list(
        db.execute(
            "SELECT id,team,name FROM channels ORDER BY team,name COLLATE NOCASE"
        )
    )
    order = {c[0]: i for i, c in enumerate(channels)}
    header = [
        local_time(metadata["start"]),
        local_time(metadata["end"]),
        [c[1:] for c in channels],
    ]
    out.write("[" + encode(header) + ",[")
    groups = {}
    count = 0
    for (
        channel,
        msg,
        root,
        created,
        author,
        subject,
        body,
        url,
        context,
    ) in db.execute("""
            SELECT channel_id,id,root_id,created,author,subject,body,url,context_only
            FROM messages ORDER BY julianday(created),id
    """):
        thread = groups.setdefault((channel, root or msg), len(groups))
        row = [
            order[channel],
            thread,
            int(not root or msg == root),
            local_time(created),
            author or "",
            subject or "",
            body or "",
            teams_url(url),
            int(context or 0),
        ]
        if count:
            out.write(",\n")
        out.write(encode(row))
        count += 1
    out.write("]]")
    return count


def build(directory):
    database, dest = directory / "index.sqlite", directory / "search.html"
    if (
        dest.suffix.lower() != ".html"
        or dest.is_symlink()
        or (dest.exists() and dest.samefile(database))
    ):
        raise ValueError(
            "Expected a separate .html destination, not the source or a symlink"
        )
    with closing(
        sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=dest.parent, delete=False
        ) as out:
            try:
                out.write(PAGE_START)
                count = write_snapshot(db, out)
                out.write(PAGE_END)
                out.close()
                os.replace(out.name, dest)
            finally:
                Path(out.name).unlink(missing_ok=True)
    return count


PAGE_START = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';script-src 'unsafe-inline';style-src 'unsafe-inline';base-uri 'none';form-action 'none';connect-src 'none'">
<meta name="referrer" content="no-referrer">
<title>Teams 频道检索 · Marlow</title>
<style>
:root{--ink:#192533;--muted:#56687a;--line:#dbe2e8;--accent:#2558c4;--soft:#e9f0ff;--bg:#f5f7fa;--paper:#fff;--selected:#eef4ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;color:var(--ink)}
button,input,select,a{font:inherit;color:inherit}
button,input,select{border:1px solid var(--line);border-radius:8px;background:var(--paper);padding:8px 11px;min-width:0}
button,select{cursor:pointer}
button:hover:not(:disabled),a:hover{color:var(--accent);background:var(--soft)}
button:disabled{opacity:.42;cursor:default}
:focus-visible{outline:3px solid #699ff5;outline-offset:2px}
button{font-weight:500}
button.plain{border:0;background:transparent;color:var(--accent)}
a{color:var(--accent);text-decoration:none;border-radius:5px}
h1,h2,h3,p{margin:0}
h1{font-size:24px;letter-spacing:-.5px}h2{font-size:17px}h3{font-size:14px;font-weight:600}
time,.number,.count{font-variant-numeric:tabular-nums}
small,.dim,time{font-size:13px;color:var(--muted)}
header{background:#13283f;color:#fff}
.bar,.layout{max-width:1410px;margin:auto;padding:0 32px}
.bar,.line,.marks,.meta,.pager,.threadbar,.label{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.bar{min-height:62px;justify-content:space-between}
.brand{font-size:19px;font-weight:650;letter-spacing:-.4px;display:flex;align-items:center;gap:12px}
.brand span{font-size:14px;font-weight:400;border-left:1px solid #587088;padding-left:12px;color:#daebff}
.status{font-size:13px;color:#dae8f7;display:flex;align-items:center;gap:8px}
.status:before{content:"";width:7px;height:7px;background:#7ee2c9;border-radius:100%}
.layout{display:grid;grid-template-columns:255px minmax(0,1fr);gap:32px;margin-top:27px}
aside{position:sticky;top:12px;max-height:calc(100vh - 30px);align-self:start;overflow:auto;padding:4px 6px 18px 3px}
.navigation button{display:flex;align-items:center;gap:9px;text-align:left;width:100%;font-weight:400;border:0;background:transparent;padding:8px 10px;overflow-wrap:anywhere}
.navigation button[aria-current=true]{font-weight:600;color:var(--accent);background:var(--soft)}
.navigation button b{color:var(--muted);margin-left:auto;font-size:12px;font-weight:500}
.navigation h3{display:flex;align-items:center;gap:8px;padding:18px 10px 6px}
.badge{width:7px;height:7px;border-radius:2px;flex-shrink:0;background:#486cc2}
.c1{background:#1a8677}.c2{background:#a86b1c}.c3{background:#9061ba}
.hash{color:#7891ad;font-size:16px}
main{padding-bottom:45px;min-width:0}
.heading,.resultbar,.threadbar{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.heading{margin-bottom:16px}
.box,dialog{background:var(--paper);border:1px solid var(--line);border-radius:13px;box-shadow:0 2px 3px rgba(12,39,73,.025)}
.controls{padding:16px}
.query{position:relative;display:flex;align-items:center}
.query svg{position:absolute;left:15px;color:var(--muted);pointer-events:none}
#q{width:100%;padding:12px 16px 12px 44px;font-size:16px;border-color:#adbfd0}
#q:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px #a2c4ff55}
.filters{display:grid;grid-template-columns:1.2fr 1fr 1fr .85fr auto;gap:10px;align-items:end;margin-top:12px}
.filters label{color:var(--muted);font-size:12px;min-width:0}
.filters input,.filters select{display:block;width:100%;padding:7px;font-size:14px;color:var(--ink);margin-top:3px;height:38px}
#clear{height:38px;padding:7px}
.resultbar{margin:16px 0 12px}
#sort{background:transparent;font-size:13px;padding:6px 7px;border:0;color:var(--muted)}
#total{font-size:15px;font-weight:600}
.entry{padding:18px 20px;overflow-wrap:anywhere}
.entry+.entry{border-top:1px solid var(--line)}
.meta{gap:7px 11px;font-size:13px}
.meta b{font-size:14px}
.meta time{margin-left:auto}
.channel{color:var(--muted);font-size:13px;display:inline-flex;align-items:center;gap:6px}
.pill{border-radius:5px;background:var(--bg);font-size:12px;color:var(--muted);padding:2px 6px}
.body{margin-top:8px;line-height:1.75;white-space:pre-wrap;font-size:15px}
.subject{margin-top:10px;font-size:16px;font-weight:650}
.actions{display:flex;align-items:center;gap:18px;flex-wrap:wrap;margin-top:10px;font-size:13px}
.actions button.plain{padding:4px 6px;margin-left:-6px}
.actions a{color:var(--muted)}
mark{background:#ffdf83;color:#332507;border-radius:3px}
.pager{justify-content:center;gap:12px;margin:18px 0;color:var(--muted);font-size:13px}
.empty{padding:55px 20px;text-align:center;color:var(--muted)}
.empty b{display:block;font-size:17px;color:var(--ink);margin-bottom:8px}
.footer{margin-top:20px;color:var(--muted);font-size:12px}
dialog{width:min(860px,95vw);height:min(92vh,1080px);max-height:95dvh;padding:0;color:inherit;overflow:hidden}
dialog[open]{display:flex;flex-direction:column}
dialog::backdrop{background:rgba(12,27,53,.4)}
html:has(dialog[open]){overflow:hidden}
.threadbar{padding:16px 20px;border-bottom:1px solid var(--line);flex-wrap:nowrap}
.threadbar button{flex-shrink:0}
#threadList{overflow-y:auto;overscroll-behavior:contain}
#threadList .entry{border-left:3px solid transparent}
#threadList .current{border-left-color:var(--accent);background:var(--selected)}
#threadList .reply{padding-left:36px}
#threadPages{margin:0;border-top:1px solid var(--line);padding:12px 8px;margin-top:auto}
.info{background:var(--bg);color:var(--muted);padding:10px 18px;font-size:13px}
#mobile{display:none}
@media(max-width:1050px){.bar,.layout{padding:0 20px}.layout{grid-template-columns:210px minmax(0,1fr);gap:18px}.filters{grid-template-columns:1fr 1fr 1fr}.filters label:first-child{grid-column:span 2;grid-row:2}.filters #clear{grid-column:3;grid-row:2}}
@media(max-width:820px){aside{display:none}#mobile{display:block;width:100%;margin-bottom:12px}.layout{display:block;margin-top:18px}.heading h1{display:none}.heading{margin-bottom:9px}.heading .dim{font-size:12px}.bar{min-height:54px}.filters{grid-template-columns:1fr 1fr 1fr}}
@media(max-width:540px){.layout,.bar{padding:0 12px}.status{font-size:11px}.brand{font-size:17px;gap:8px}.brand span{font-size:13px;padding-left:8px}.entry,.controls,.threadbar{padding:13px}.meta{gap:4px 9px}.meta time{margin-left:0;font-size:12px}.meta .channel{order:-1;flex-basis:100%}.filters{grid-template-columns:1fr 1fr;gap:7px}.filters label:first-child,.filters #clear{grid-area:auto}.filters #clear{grid-column:span 2;height:31px;padding:2px}.pager{gap:7px}.pager button{padding:7px 9px}.actions{gap:12px}#threadList .reply{padding-left:22px}#q{font-size:14px}.filters input,.filters select{font-size:13px}dialog{width:97vw;height:94dvh;max-width:97vw}}
@media(prefers-color-scheme:dark){:root{--ink:#edf2fb;--muted:#adbed2;--line:#37445a;--accent:#95bdff;--soft:#263e61;--bg:#111a27;--paper:#192535;--selected:#203557;color-scheme:dark}}
</style>
</head>
<body>
<header><div class="bar"><div class="brand"><svg viewBox="0 0 30 30" width="27" height="27" aria-hidden="true"><rect width="30" height="30" rx="8" fill="#4377ed"/><path d="M7 21V9l8 9 8-9v12" fill="none" stroke="#fff" stroke-width="3" stroke-linejoin="round" stroke-linecap="round"/></svg>Marlow<span>Teams 频道检索</span></div><div class="status">本地快照</div></div></header>
<div class="layout">
<aside><nav id="navigation" class="navigation" aria-label="按频道筛选"></nav></aside>
<main>
<div class="heading"><h1 id="title">全部频道</h1><div id="range" class="dim"></div></div>
<select aria-label="按频道筛选" id="mobile"></select>
<section class="box controls" aria-label="检索条件">
<div class="query">
<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="10" cy="10" r="7"/><path d="M15 15l7 7"/></svg>
<input type="search" id="q" placeholder="搜索中英文，多个关键词用空格分隔" aria-label="搜索消息" autocomplete="off">
</div>
<div class="filters">
<label>发言人<input type="search" id="author" list="names" placeholder="全部发言人" autocomplete="off"></label>
<datalist id="names"></datalist>
<label>开始日期<input id="from" type="date"></label>
<label>结束日期<input id="to" type="date"></label>
<label>消息类型<select id="kind"><option value="all">全部消息</option><option value="post">仅主帖</option><option value="reply">仅回复</option></select></label>
<button id="clear" type="button" class="plain">重置筛选</button>
</div>
</section>
<div class="resultbar"><span id="total" role="status"></span><select id="sort" aria-label="时间排序"><option value="desc">最新在前</option><option value="asc">最早在前</option></select></div>
<section class="box" id="results" aria-label="检索结果"></section>
<nav class="pager" id="pages" aria-label="结果分页"></nav>
<div class="footer">按 UTC 显示。打开讨论可查看本次索引内的主帖与回复。仅包含文字，图片和文件未下载。打开原文需要 Teams 权限。</div>
</main></div>
<dialog id="thread" aria-labelledby="threadTitle">
<div class="threadbar"><div><h2 id="threadTitle">讨论</h2><p id="threadMeta" class="dim"></p></div><button id="closeThread" aria-label="关闭讨论">关闭 ×</button></div>
<div id="threadList"></div>
<nav class="pager" id="threadPages" aria-label="讨论分页"></nav>
</dialog>
<script type="application/json" id="data">"""


PAGE_END = r"""</script>
<script>
"use strict";
const $=id=>document.getElementById(id);
const [[start,end,channels],rows]=JSON.parse($("data").textContent);
$("data").remove();
const [CH,THREAD,POST,TIME,AUTHOR,SUBJECT,BODY,URL_,OLD]=[0,1,2,3,4,5,6,7,8];
const groups=new Map(), names=new Set(), channelsByTeam=new Map(), counts=channels.map(()=>0);
const fmt=n=>n.toLocaleString('zh-CN'), fold=s=>s.normalize("NFKC").toLowerCase();
const authorIndex=new Map(), searchIndex=new Array(rows.length);
function el(tag,cls="",text=""){
  const node=document.createElement(tag); node.className=cls; node.textContent=text; return node;
}
function btn(label,action,cls=""){
  const b=el('button',cls,label); b.type='button'; b.addEventListener('click',action);return b;
}
function goTeams(url){
  try {
    const u=new URL(url);
    if(u.protocol!=="https:" || !["teams.microsoft.com","teams.cloud.microsoft"].includes(u.host) || u.username || u.password) return null;
    const a=el('a',"","Teams 原文 ↗"); a.href=u.href; a.target="_blank"; a.rel="noopener noreferrer"; return a;
  }catch{return null}
}
const channelColor=[];
channels.forEach(([team,name],i)=>{
  if(!channelsByTeam.has(team)) channelsByTeam.set(team,[]);
  channelsByTeam.get(team).push(i);
});
let total=0;
rows.forEach((r,i)=>{
  if(!groups.has(r[THREAD])) groups.set(r[THREAD],[]);
  groups.get(r[THREAD]).push(i);
  if(!r[OLD]){
    counts[r[CH]]++;total++;
    if(r[AUTHOR]) {names.add(r[AUTHOR]);authorIndex.set(fold(r[AUTHOR]),true)}
  }
});
for(const group of groups.values()){
  const root=group.findIndex(i=>rows[i][POST]);
  if(root>0) group.unshift(group.splice(root,1)[0]);
}
for(const name of [...names].sort((a,b)=>a.localeCompare(b,'zh-CN'))) $("names").append(new Option(name,name));
$("range").textContent=start.slice(0,16)+" — "+end.slice(0,16)+" · UTC";
for(const id of ["from","to"]){$(id).min=start.slice(0,10); $(id).max=end.slice(0,10)}
let selected=-1, hits=[], page=0, terms=[], delayed;
const navBtns=new Map();
function switchChannel(i){
  selected=i;
  $("mobile").value=String(i);
  for(const [label,b] of navBtns) b.setAttribute("aria-current",String(label===i));
  $("title").textContent=i===-1?"全部频道":channels[i].join(" / ");
  filter();window.scrollTo(0,0);
}
function navItem(i,count){
  const label=i===-1?"全部频道":channels[i][1];
  const b=btn("",()=>switchChannel(i));
  if(i!==-1)b.append(el("span","hash","#"));
  b.append(el("span","",label),el("b","number",fmt(count)));
  navBtns.set(i,b);$("navigation").append(b);
  $("mobile").append(new Option((i===-1?label:channels[i].join(' / '))+'  ('+fmt(count)+')',String(i)));
}
navItem(-1,total);
let color=0;
for(const [team,ids] of channelsByTeam){
  const h=el("h3");
  h.append(el('span','badge c'+color),document.createTextNode(team));$("navigation").append(h);
  for(const i of ids){channelColor[i]=color;navItem(i,counts[i])}
  color=(color+1)%4;
}
function filter(){
  clearTimeout(delayed);page=0;hits=[];
  terms=[...new Set(fold($("q").value.trim()).split(/\s+/u).filter(Boolean))];
  const author=fold($("author").value.trim()),exact=authorIndex.has(author);
  const from=$("from").value, to=$("to").value, kind=$("kind").value;
  const threads=new Set();
  for(let i=0;i<rows.length;i++){
    const r=rows[i];
    if(r[OLD] || (selected!==-1 && r[CH]!==selected))continue;
    if((kind==="post" && !r[POST]) || (kind==="reply" && r[POST]))continue;
    if((from && r[TIME].slice(0,10)<from) || (to && r[TIME].slice(0,10)>to))continue;
    if(author && (exact?fold(r[AUTHOR])!==author:!fold(r[AUTHOR]).includes(author)))continue;
    if(terms.length){
      if(!searchIndex[i])searchIndex[i]=fold([r[SUBJECT],r[BODY],r[AUTHOR]].join(" "));
      if(!terms.every(term=>searchIndex[i].includes(term))) continue;
    }
    hits.push(i);threads.add(r[THREAD]);
  }
  if($("sort").value==="desc")hits.reverse();
  $("total").textContent=fmt(hits.length)+" 条消息 · "+fmt(threads.size)+" 个讨论";
  render();
}
function mark(node,original,preview=false){
  let text=original;
  if(preview && original.length>330){
    const lower=terms.length?fold(original):"";
    const match=terms.map(t=>lower.indexOf(t)).filter(at=>at>=0);
    const at=match.length?Math.max(0,Math.min(...match)-75):0;
    text=(at?"…":"")+original.slice(at,at+330)+(at+330<original.length?"…":"");
  }
  if(!terms.length){node.textContent=text;return}
  const lower=fold(text);
  if(lower.length!==text.length){node.textContent=text;return}
  let pos=0;
  for(let pass=0;pass<100;pass++){
    let next=-1,size=0;
    for(const term of terms.slice(0,16)){
      const p=lower.indexOf(term,pos);
      if(p!==-1 && (next===-1 || p<next)){next=p;size=term.length}
    }
    if(next===-1)break;
    node.append(document.createTextNode(text.slice(pos,next)),el('mark','',text.slice(next,next+size)));
    pos=next+size;
  }
  node.append(document.createTextNode(text.slice(pos)));
}
function entry(i,inDialog=false,active=false){
  const r=rows[i], ch=r[CH], group=groups.get(r[THREAD]);
  const item=el("article","entry"+(r[POST]?"":" reply")+(active?" current":""));
  const meta=el("div","meta");
  if(!inDialog){
    const tag=el('span','channel');
    tag.append(el('span','badge c'+channelColor[ch]),document.createTextNode(channels[ch].join(" / ")));
    meta.append(tag);
  }
  meta.append(el("b","",r[AUTHOR]||"未知发言人"),el("span","pill",r[OLD]?"时间范围外的主帖":r[POST]?"主帖":"回复"));
  if(active) meta.append(el("span","pill","所选消息"));
  meta.append(el('time','',r[TIME].slice(0,16)));
  item.append(meta);
  if(r[SUBJECT]){
    const heading=el("h3","subject"); mark(heading,r[SUBJECT],!inDialog);item.append(heading);
  }
  if(r[BODY]){
    const body=el("p","body");mark(body,r[BODY],!inDialog);item.append(body);
  }
  const actions=el("div","actions");
  if(!inDialog){
    const replies=group.length-rows[group[0]][POST];
    actions.append(btn(replies?"查看讨论 · "+fmt(replies)+" 条回复":"查看全文",()=>openThread(i),"plain"));
  }
  const link=goTeams(r[URL_]);if(link)actions.append(link);
  if(actions.childNodes.length)item.append(actions);
  return item;
}
const PAGE=25,THREAD_PAGE=40;
function pages(nav,current,limit,move){
  nav.replaceChildren();
  if(limit<=1)return;
  function change(label,n){
    const b=btn(label,()=>move(n));b.disabled=n<0||n>=limit||n===current;return b;
  }
  nav.append(change("首页",0),change("上一页",current-1),el("span","count",fmt(current+1)+" / "+fmt(limit)),
             change("下一页",current+1),change("末页",limit-1));
}
function render(){
  const results=$("results");results.replaceChildren();
  if(!hits.length){
    const bad=$("from").value && $("to").value && $("from").value>$("to").value;
    const empty=el("div","empty");
    empty.append(el("b","",bad?"开始日期晚于结束日期":"没有匹配的消息"),btn("重置筛选",reset,"plain"));
    results.append(empty);
  }
  for(const i of hits.slice(page*PAGE,(page+1)*PAGE))results.append(entry(i));
  pages($("pages"),page,Math.ceil(hits.length/PAGE),n=>{
    page=n;render();$("total").scrollIntoView({block:"start"});
  });
}
function openThread(id){
  const row=rows[id],group=groups.get(row[THREAD]),first=rows[group[0]],index=group.indexOf(id);
  const selectedPage=Math.floor(index/THREAD_PAGE);
  const dlg=$("thread"), list=$("threadList");
  $("threadTitle").textContent=channels[row[CH]].join(" / ");
  $("threadMeta").textContent=fmt(group.length-first[POST])+" 条回复 · 按时间先后显示";
  function show(p){
    list.replaceChildren();
    if(!first[POST])list.append(el("p","info","主帖无可用文字，以下为已收录的回复。"));
    for(const i of group.slice(p*THREAD_PAGE,(p+1)*THREAD_PAGE))list.append(entry(i,true,i===id));
    pages($("threadPages"),p,Math.ceil(group.length/THREAD_PAGE),show);
    if(!dlg.open)dlg.showModal();
    if(p===selectedPage){
      const active=list.querySelector(".current");
      list.scrollTop=active.offsetTop-list.offsetTop-Math.max(0,(list.clientHeight-active.offsetHeight)/2);
    }else list.scrollTop=0;
  }
  show(selectedPage);
}
function reset(){
  for(const id of ["q","author","from","to"])$(id).value="";
  $("kind").value="all";$("sort").value="desc";switchChannel(-1);
}
$("mobile").onchange=e=>switchChannel(Number(e.target.value));
$("closeThread").onclick=()=>$("thread").close();
$("thread").onclose=()=>{$("threadList").replaceChildren();$("threadPages").replaceChildren()};
$("clear").onclick=reset;
for(const id of ["from","to","kind","sort"])$(id).onchange=filter;
for(const id of ["q","author"]){
  $(id).oninput=()=>{clearTimeout(delayed);delayed=setTimeout(filter,140)};
  $(id).onkeydown=e=>{if(e.key==="Enter"&&!e.isComposing)filter()};
}
document.addEventListener("keydown",e=>{
  if(!$("thread").open && !e.ctrlKey && !e.metaKey && !e.altKey && e.key==="/" && !["INPUT","SELECT"].includes(e.target.tagName)){
    e.preventDefault();$("q").focus();
  }
});
reset();
</script>
</body></html>
"""
