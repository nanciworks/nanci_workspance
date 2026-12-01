#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""沃尔玛店铺图片下载池 —— 管理网页 + Excel 下载服务。

对外（frp: files.hitb.pro:20008 -> 本机 8021）：
    /walmart-store-image-pool/share   页面：搜索 / 批量导入 / 打包下载 / 删除 / 重新获取
    /api/rows?q=&page=&size=          行数据（JSON）
    /api/import                       上传 xlsx 批量导入店铺ID
    /api/delete  {id}                 删除任务行 + 明细 + 文件
    /api/refetch {id}                 重新获取（回到待处理，桥接重采）
    /zip?ids=1,2                      批量打包 Excel
    /d/<seller_id>                    单店 Excel（沃尔玛<seller_id>.xlsx）

用法：
    python scripts/serve_exports.py
"""
from __future__ import annotations

import io
import json
import os
import re
import socketserver
import time
import zipfile
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, quote, unquote, urlparse

import pymysql

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXPORT_DIR = os.path.join(ROOT, "data", "exports")
DB_CONFIG = os.path.join(ROOT, "config", "yingdao_db.json")
PORT = int(os.environ.get("XTABLE_FILES_PORT", 8021))
MAX_ZIP_FILES = 300
TABLE = "all_walmart_shop_image_task"
LINK_TABLE = "all_walmart_store_image_link"
SHARE_PATH = "/walmart-store-image-pool/share"

LOG_PATH = os.path.join(ROOT, "logs", "serve_exports.log")
# 单实例互斥体 + 桥接唤醒事件（同一台机器跨进程）
MUTEX_NAME = "Local\\WalmartPoolExports8021"
WAKE_EVENT = "Local\\WalmartPoolXtableWake"


def log_line(msg: str) -> None:
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        if os.path.isfile(LOG_PATH) and os.path.getsize(LOG_PATH) > 5 * 1024 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def acquire_single_instance():
    """Windows 命名互斥体：已有实例立刻退出，避免 SO_REUSEADDR 叠出多个监听。"""
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        handle = k32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return True  # 拿不到互斥体时不阻断启动，交给端口独占兜底
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            return None
        return handle
    except Exception:
        return True


def signal_bridge() -> None:
    """前端提交/重新获取后 set 一次命名事件，桥接立即轮询，不必等满 poll 间隔。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateEventW.restype = wintypes.HANDLE
        k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL,
                                     wintypes.LPCWSTR]
        h = k32.CreateEventW(None, True, False, WAKE_EVENT)  # manual-reset
        if not h:
            return
        k32.SetEvent(wintypes.HANDLE(h))
        k32.CloseHandle(wintypes.HANDLE(h))
    except Exception:
        pass

PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>沃尔玛店铺图片下载池</title>
<style>

:root{
  --paper:#fdfdfc; --ink:#202220; --pale:#f7f7f4;
  --line:rgba(32,34,32,.09); --line-soft:rgba(32,34,32,.05);
  --muted:rgba(32,34,32,.50); --muted-2:rgba(32,34,32,.34);
  --ok:#568f66; --run:#54809f; --bad:#b56a55; --skip:#bd8a3c; --wait:#94948a;
  --serif:Georgia,"Songti SC","STSong",serif;
  --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  --sans:system-ui,-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;height:100%}
body{background:var(--paper);color:var(--ink);font-family:var(--sans);
     font-size:15.5px;line-height:1.55;-webkit-font-smoothing:antialiased;overflow:hidden}
.shell{max-width:1600px;height:100vh;margin:0 auto;padding:30px 42px 20px;
       display:flex;flex-direction:column}
.head{display:flex;align-items:flex-end;justify-content:space-between;gap:20px;
      padding-bottom:17px;border-bottom:1px solid var(--line);flex:none}
.title{font-family:var(--serif);font-weight:400;font-size:32px;line-height:1.08;
       letter-spacing:-.02em;margin:0}
.tools{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.search{position:relative}
.search input{width:238px;height:39px;padding:0 12px 0 34px;border:1px solid var(--line);
              border-radius:7px;background:#fff;color:var(--ink);font-family:var(--mono);
              font-size:14px;letter-spacing:.02em;outline:none;transition:border-color .15s,box-shadow .15s}
.search input::placeholder{color:var(--muted-2)}
.search input:focus{border-color:rgba(32,34,32,.32);box-shadow:0 0 0 3px rgba(32,34,32,.05)}
.search svg{position:absolute;left:11px;top:12px;width:16px;height:16px;stroke:var(--muted);fill:none}
.btn{height:39px;padding:0 19px;border:1px solid var(--line);border-radius:7px;background:#fff;
     color:var(--ink);font-family:var(--sans);font-size:14px;cursor:pointer;
     transition:background .15s,border-color .15s,color .15s;white-space:nowrap}
.btn:hover{border-color:rgba(32,34,32,.28);background:rgba(32,34,32,.025)}
.btn:active{background:rgba(32,34,32,.05)}
.btn:disabled{opacity:.45;cursor:not-allowed}
.btn.primary{border-color:rgba(32,34,32,.36);background:rgba(32,34,32,.04)}
.btn.primary:hover{background:rgba(32,34,32,.08)}
.panel{margin-top:19px;background:var(--pale);border:1px solid var(--line-soft);
       border-radius:11px;overflow:hidden;flex:none;
       display:flex;flex-direction:column;max-height:calc(100vh - 172px)}
.table-wrap{overflow:auto;max-height:calc(100vh - 268px)}
.table-wrap::-webkit-scrollbar{width:10px;height:10px}
.table-wrap::-webkit-scrollbar-thumb{background:rgba(32,34,32,.16);border-radius:6px;
                                     border:3px solid var(--pale)}
.table-wrap::-webkit-scrollbar-thumb:hover{background:rgba(32,34,32,.26)}
.table-wrap::-webkit-scrollbar-track{background:transparent}
table{width:100%;border-collapse:separate;border-spacing:0;min-width:1320px;table-layout:fixed}
th{font-family:var(--mono);font-size:12.5px;font-weight:400;letter-spacing:.06em;
   text-transform:uppercase;color:var(--muted);text-align:left;
   padding:13px 15px;border-bottom:1px solid var(--line);white-space:nowrap;
   background:#f4f4f0;position:sticky;top:0;z-index:2}
th.cb{width:51px}
th.c-id{width:78px}
th.c-seller{width:162px}
th.c-status{width:112px}
th.c-pc{width:102px}
th.c-ic{width:102px}
th.c-dl{width:129px}
th.c-time{width:194px}
th.c-note{width:221px}
th.c-ops{width:167px}
td{padding:12px 15px;border-bottom:1px solid var(--line-soft);font-size:14.5px;
   vertical-align:middle;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
tbody tr:last-child td{border-bottom:0}
tbody tr:hover td{background:rgba(32,34,32,.018)}
.cb{text-align:center;padding-left:0;padding-right:0}
.num{font-family:var(--mono);font-size:14px;color:var(--muted)}
.mono{font-family:var(--mono);font-size:14px}
.chip{display:inline-flex;align-items:center;gap:6px;height:27px;padding:0 11px;
      border-radius:999px;font-size:13.5px;line-height:1;border:1px solid transparent}
.chip i{width:5px;height:5px;border-radius:50%;background:currentColor;display:inline-block}
.chip.wait{color:var(--wait);background:rgba(148,148,138,.10);border-color:rgba(148,148,138,.24)}
.chip.run{color:var(--run);background:rgba(84,128,159,.10);border-color:rgba(84,128,159,.26)}
.chip.ok{color:var(--ok);background:rgba(86,143,102,.10);border-color:rgba(86,143,102,.26)}
.chip.bad{color:var(--bad);background:rgba(181,106,85,.10);border-color:rgba(181,106,85,.26)}
.chip.skip{color:var(--skip);background:rgba(189,138,60,.10);border-color:rgba(189,138,60,.26)}
a.dl{font-family:var(--mono);font-size:14px;color:var(--run);text-decoration:none;
     border-bottom:1px dashed rgba(84,128,159,.35)}
a.dl:hover{color:#3d6684;border-bottom-color:rgba(84,128,159,.7)}
.note{color:var(--muted);font-size:14px;overflow:hidden;
      text-overflow:ellipsis;display:block}
.ops{display:flex;gap:15px}
.op{background:none;border:0;padding:0;font-family:var(--sans);font-size:14px;color:var(--muted);
    cursor:pointer;border-bottom:1px dashed transparent}
.op:hover{color:var(--ink);border-bottom-color:rgba(32,34,32,.35)}
.op.danger:hover{color:var(--bad);border-bottom-color:rgba(181,106,85,.5)}
.foot{display:flex;align-items:center;justify-content:space-between;gap:17px;flex:none;
      padding:13px 15px;border-top:1px solid var(--line);background:rgba(253,253,252,.7)}
.total{font-family:var(--mono);font-size:12.5px;letter-spacing:.04em;color:var(--muted)}
.pager{display:flex;align-items:center;gap:7px}
.pager button{min-width:32px;height:32px;padding:0 9px;border:1px solid var(--line);
              border-radius:7px;background:#fff;color:var(--ink);font-family:var(--mono);
              font-size:14px;cursor:pointer}
.pager button:hover:not(:disabled){border-color:rgba(32,34,32,.28)}
.pager button:disabled{opacity:.35;cursor:not-allowed}
.pager button.on{background:rgba(32,34,32,.07);border-color:rgba(32,34,32,.26)}
.pager span{color:var(--muted-2);font-family:var(--mono);font-size:12px;padding:0 2px}
.dd{position:relative}
.dd-btn{height:32px;padding:0 11px;border:1px solid var(--line);border-radius:7px;background:#fff;
        color:var(--ink);font-family:var(--mono);font-size:13px;cursor:pointer;
        display:inline-flex;align-items:center;gap:8px;transition:border-color .15s,background .15s}
.dd-btn:hover{border-color:rgba(32,34,32,.28);background:rgba(32,34,32,.02)}
.dd-btn .arrow{width:8px;height:8px;border-right:1.5px solid var(--muted);border-bottom:1.5px solid var(--muted);
               transform:translateY(-2px) rotate(45deg);transition:transform .15s}
.dd.open .dd-btn .arrow{transform:translateY(2px) rotate(-135deg)}
.dd-menu{position:absolute;right:0;bottom:calc(100% + 7px);min-width:126px;background:#fff;
         border:1px solid var(--line);border-radius:9px;padding:5px;
         box-shadow:0 12px 32px rgba(32,34,32,.11);display:none;z-index:30}
.dd.open .dd-menu{display:block}
.dd-item{padding:7px 10px;border-radius:5px;font-family:var(--mono);font-size:13px;
         color:var(--ink);cursor:pointer;white-space:nowrap}
.dd-item:hover{background:rgba(32,34,32,.045)}
.dd-item.on{background:rgba(32,34,32,.08);font-weight:500}
input[type=checkbox]{appearance:none;-webkit-appearance:none;width:15px;height:15px;
  border:1px solid rgba(32,34,32,.26);border-radius:4px;background:#fff;cursor:pointer;
  position:relative;vertical-align:middle;transition:border-color .12s,background .12s}
input[type=checkbox]:hover{border-color:rgba(32,34,32,.45)}
input[type=checkbox]:checked{background:#fff;border-color:rgba(32,34,32,.55)}
input[type=checkbox]:checked::after{content:"";position:absolute;left:4px;top:0.5px;
  width:4.5px;height:8.5px;border-right:1.8px solid var(--ink);border-bottom:1.8px solid var(--ink);
  transform:rotate(42deg)}
.empty{padding:54px 20px;text-align:center;color:var(--muted)}
.empty b{display:block;font-family:var(--serif);font-weight:400;font-size:22px;color:var(--ink);margin-bottom:6px}
#toasts{position:fixed;left:50%;bottom:26px;transform:translateX(-50%);display:flex;
        flex-direction:column;gap:8px;z-index:60}
.toast{background:#fff;border:1px solid var(--line);border-left:3px solid var(--ok);
       border-radius:8px;box-shadow:0 10px 28px rgba(32,34,32,.09);
       padding:10px 16px;font-size:13.5px;min-width:210px;animation:in .18s ease}
.toast.bad{border-left-color:var(--bad)}
@keyframes in{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.overlay{position:fixed;inset:0;background:rgba(32,34,32,.22);display:none;
         align-items:center;justify-content:center;z-index:50;padding:20px}
.overlay.on{display:flex}
.modal{background:var(--paper);border-radius:12px;border:1px solid var(--line);
       box-shadow:0 24px 64px rgba(32,34,32,.16);width:440px;max-width:100%;overflow:hidden}
.modal h3{font-family:var(--serif);font-weight:400;font-size:22px;margin:0;
          padding:21px 23px 10px;letter-spacing:-.01em}
.modal .body{padding:0 23px 8px;color:var(--muted);font-size:14.5px}
.textinput{width:100%;height:41px;border:1px solid var(--line);border-radius:7px;background:#fff;
           font-family:var(--mono);font-size:14.5px;padding:0 12px;outline:none;color:var(--ink)}
.modal textarea.textinput{height:153px;padding:10px 12px;line-height:1.7;resize:vertical;display:block}
.textinput:focus{border-color:rgba(32,34,32,.32);box-shadow:0 0 0 3px rgba(32,34,32,.05)}
.modal .filebox{margin:9px 23px 0;border:1px dashed rgba(32,34,32,.20);border-radius:9px;
                padding:19px;text-align:center;color:var(--muted);font-size:13.5px;cursor:pointer}
.modal .filebox:hover{border-color:rgba(32,34,32,.36);background:rgba(32,34,32,.015)}
.modal .filebox b{color:var(--ink);font-weight:500}
.modal .actions{display:flex;justify-content:flex-end;gap:10px;padding:19px 23px 21px}
.link-tip{font-family:var(--mono);font-size:12px;color:var(--muted-2);margin:0 23px;
          padding:10px 0 0;border-top:1px solid var(--line-soft)}
.link-tip a{color:var(--run);text-decoration:none;border-bottom:1px dashed rgba(84,128,159,.35)}
.link-tip a:hover{color:#3d6684}
@media (max-width:1600px){
  .shell{padding:26px 30px 18px;max-width:100%}
  .title{font-size:29px}
  body{font-size:14.5px}
  td{font-size:13.8px} th{font-size:11.5px}
  .panel{max-height:calc(100vh - 160px)}
  .table-wrap{max-height:calc(100vh - 252px)}
  .search input{width:210px}
}
@media (max-width:1350px){
  .shell{padding:20px 18px 16px}
  .title{font-size:26px}
  body{font-size:13.8px}
  td{font-size:13.2px} th{font-size:11px}
  table{min-width:1180px}
  .btn{height:36px;font-size:13.5px;padding:0 14px}
  .search input{height:36px;font-size:13px;width:190px}
  .panel{max-height:calc(100vh - 146px)}
  .table-wrap{max-height:calc(100vh - 234px)}
}
@media (max-width:1100px){
  .shell{padding:17px 12px 14px}
  .title{font-size:23px}
  body{font-size:13.2px}
  td{font-size:12.8px}
  table{min-width:1060px}
  .search input{width:160px}
}
@media (max-width:760px){
  body{overflow:auto}
  .shell{height:auto;min-height:100vh}
  .panel{max-height:none}
  .head{flex-direction:column;align-items:flex-start;gap:12px}
  .title{font-size:21px}
  .search input{width:100%}
  .tools{width:100%}
  .foot{flex-direction:column;align-items:flex-start}
}

</style></head><body>
<div class="shell">
  <div class="head">
    <div>
      <h1 class="title">沃尔玛店铺图片下载池</h1>
    </div>
    <div class="tools">
      <div class="search">
        <svg viewBox="0 0 24 24" stroke-width="1.6"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.6-3.6"/></svg>
        <input id="q" placeholder="搜索店铺ID" autocomplete="off">
      </div>
      <button class="btn" onclick="openAdd()">新增</button>
      <button class="btn" onclick="openImport()">批量导入</button>
      <button class="btn primary" id="zipBtn" onclick="downloadZip()" disabled>打包下载所选</button>
    </div>
  </div>

  <div class="panel">
    <div class="table-wrap">
      <table>
        <thead><tr>
          <th class="cb"><input type="checkbox" id="all" onchange="toggleAll(this.checked)"></th>
          <th class="c-id">编号</th><th class="c-seller">店铺ID</th><th class="c-status">状态</th>
          <th class="c-pc">商品数</th><th class="c-ic">图片数</th><th class="c-dl">下载</th>
          <th class="c-time">提交时间</th><th class="c-note">备注</th><th class="c-ops">操作</th>
        </tr></thead>
        <tbody id="rows"></tbody>
      </table>
    </div>
    <div class="foot">
      <div class="total" id="total"></div>
      <div class="pager" id="pager"></div>
    </div>
  </div>
</div>

<div id="toasts"></div>

<div class="overlay" id="importOverlay">
  <div class="modal">
    <h3>批量导入店铺</h3>
    <div class="filebox" id="filebox" onclick="document.getElementById('file').click()">
      <b id="fileName">点击选择 Excel 文件</b>
    </div>
    <input type="file" id="file" accept=".xlsx" style="display:none" onchange="onFile()">
    <div class="link-tip"><a href="/api/template">下载导入模板</a></div>
    <div class="actions">
      <button class="btn" onclick="closeImport()">取消</button>
      <button class="btn primary" id="importBtn" onclick="doImport()" disabled>开始导入</button>
    </div>
  </div>
</div>

<div class="overlay" id="addOverlay">
  <div class="modal">
    <h3>新增店铺</h3>
    <div style="padding:14px 24px 0">
      <textarea id="addSellers" class="textinput" rows="6" spellcheck="false"
                placeholder="每行一个店铺ID"
                onkeydown="if(event.key==='Enter'&&(event.ctrlKey||event.metaKey))doAdd()"></textarea>
    </div>
    <div class="actions">
      <button class="btn" onclick="closeAdd()">取消</button>
      <button class="btn primary" id="addBtn" onclick="doAdd()">添加</button>
    </div>
  </div>
</div>

<div class="overlay" id="confirmOverlay">
  <div class="modal">
    <h3 id="confirmTitle">确认</h3>
    <div class="body" id="confirmText"></div>
    <div class="actions">
      <button class="btn" onclick="closeConfirm()">取消</button>
      <button class="btn primary" id="confirmOk">确定</button>
    </div>
  </div>
</div>

<script>
const state={page:1,size:20,q:'',total:0,rows:[],selected:new Map()};
const $=s=>document.querySelector(s);

function toast(msg,bad){
  const el=document.createElement('div');
  el.className='toast'+(bad?' bad':''); el.textContent=msg;
  $('#toasts').appendChild(el);
  setTimeout(()=>el.remove(),2600);
}
function fmtTime(s){return s?String(s).replace('T',' ').slice(0,19):'-';}
function chip(status){
  const map={'待处理':'wait','采集中':'run','成功':'ok','失败':'bad','跳过':'skip'};
  return `<span class="chip ${map[status]||'wait'}"><i></i>${status||'-'}</span>`;
}
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}

async function load(silent){
  const p=new URLSearchParams({q:state.q,page:state.page,size:state.size});
  try{
    const r=await fetch('/api/rows?'+p,{cache:'no-store'});
    const j=await r.json();
    state.rows=j.rows||[]; state.total=j.total||0; state.page=j.page||1;
    render();
  }catch(e){ /* 静默失败，等下次刷新 */ }
}
function rowHtml(r){
  const dl=r.download_url
    ? `<a class="dl" href="http://files.hitb.pro:20008/d/${esc(r.seller_id)}" target="_blank" rel="noopener">${esc(r.seller_id)}</a>`
    : '<span class="num">—</span>';
  const note=r.error_message?`<span class="note" title="${esc(r.error_message)}">${esc(r.error_message)}</span>`:'<span class="num">—</span>';
  return `<tr data-id="${r.id}" data-seller="${esc(r.seller_id)}" data-sig="${rowSig(r)}">
    <td class="cb"><input type="checkbox" class="rowcb" value="${r.id}" onchange="onRow(this)"></td>
    <td class="num">${r.id}</td>
    <td class="mono">${esc(r.seller_id)}</td>
    <td>${chip(r.status)}</td>
    <td class="num">${r.product_count||0}</td>
    <td class="num">${r.image_count||0}</td>
    <td>${dl}</td>
    <td class="num">${fmtTime(r.create_time)}</td>
    <td>${note}</td>
    <td><div class="ops">
      <button class="op" onclick="refetch(${r.id})">重新获取</button>
      <button class="op danger" onclick="removeRow(${r.id},'${esc(r.seller_id)}')">删除</button>
    </div></td>
  </tr>`;
}
function rowSig(r){
  return [r.status,r.product_count,r.image_count,r.download_url||'',r.error_message||'',r.seller_id].join('|');
}
function render(){
  const rows=state.rows, tb=$('#rows');
  if(!rows.length){
    if(!tb.querySelector('.empty')){
      tb.innerHTML='<tr><td colspan="10"><div class="empty"><b>暂无任务</b>用「批量导入」添加店铺ID，或换个关键词搜索</div></td></tr>';
    }
  }else{
    tb.querySelectorAll('.empty').forEach(el=>el.closest('tr').remove());
    const existing=new Map([...tb.querySelectorAll('tr[data-id]')].map(tr=>[String(tr.dataset.id),tr]));
    const seen=new Set();
    rows.forEach((r,i)=>{
      const id=String(r.id), sig=rowSig(r);
      seen.add(id);
      let tr=existing.get(id);
      if(!tr || tr.dataset.sig!==sig){
        const tmp=document.createElement('tbody');
        tmp.innerHTML=rowHtml(r);
        const nt=tmp.firstElementChild;
        if(tr) tr.replaceWith(nt); else tr=nt;
        tr=nt;
      }
      const cur=tb.children[i];
      if(cur!==tr) tb.insertBefore(tr, cur||null);
    });
    existing.forEach((tr,id)=>{ if(!seen.has(id)) tr.remove(); });
  }
  rows.forEach(r=>{ if(state.selected.has(r.id)){ const cb=tb.querySelector(`.rowcb[value="${r.id}"]`); if(cb) cb.checked=true; }});
  updateSelection();
  renderPager();
  $('#total').textContent=`共 ${state.total} 条记录`;
}
function pageCount(){return Math.max(1,Math.ceil(state.total/state.size));}
let pagerSig='';
function renderPager(){
  const sig=[state.page,state.total,state.size].join('|');
  if(sig===pagerSig) return;
  if(document.querySelector('#dd.open')) return;
  pagerSig=sig;
  const pc=pageCount(),p=state.page,parts=[];
  const btn=(n,label)=>{
    if(label===undefined) label=n;
    return `<button class="${n===p?'on':''}" ${n===p?'':`onclick="go(${n})"`}>${label}</button>`;
  };
  parts.push(`<button onclick="go(${p-1})" ${p<=1?'disabled':''}>‹</button>`);
  const set=new Set([1,pc,p-2,p-1,p,p+1,p+2].filter(n=>n>=1&&n<=pc));
  const arr=[...set].sort((a,b)=>a-b);
  arr.forEach((n,i)=>{ if(i&&n-arr[i-1]>1) parts.push('<span>…</span>'); parts.push(btn(n)); });
  parts.push(`<button onclick="go(${p+1})" ${p>=pc?'disabled':''}>›</button>`);
  parts.push(`<div class="dd" id="dd">
    <button class="dd-btn" onclick="toggleDD(event)"><span>${state.size} 条/页</span><i class="arrow"></i></button>
    <div class="dd-menu">
      ${[20,50,100].map(s=>`<div class="dd-item ${s===state.size?'on':''}" onclick="setSize(${s})">${s} 条/页</div>`).join('')}
    </div>
  </div>`);
  $('#pager').innerHTML=parts.join('');
}
function go(n){ state.page=Math.min(Math.max(1,n),pageCount()); load(); }
function setSize(s){ state.size=parseInt(s,10); state.page=1; load(); }
function toggleDD(e){ e.stopPropagation(); const dd=$('#dd'); if(dd) dd.classList.toggle('open'); }
document.addEventListener('click',()=>{ const dd=$('#dd'); if(dd) dd.classList.remove('open'); });
function toggleAll(v){
  state.rows.forEach(r=>{ if(v) state.selected.set(r.id,r.seller_id); else state.selected.delete(r.id); });
  document.querySelectorAll('.rowcb').forEach(c=>c.checked=v);
  updateSelection();
}
function onRow(cb){
  const tr=cb.closest('tr'), id=parseInt(cb.value,10), seller=tr.dataset.seller;
  if(cb.checked) state.selected.set(id,seller); else state.selected.delete(id);
  updateSelection();
}
function updateSelection(){
  $('#zipBtn').disabled=state.selected.size===0;
  $('#zipBtn').textContent=state.selected.size?`打包下载所选 (${state.selected.size})`:'打包下载所选';
  const all=state.rows.length>0&&state.rows.every(r=>state.selected.has(r.id));
  $('#all').checked=all;
}
function downloadZip(){
  if(!state.selected.size) return;
  const sellers=[...new Set([...state.selected.values()])].join(',');
  location.href='/zip?ids='+sellers;
}
function refetch(id){
  fetch('/api/refetch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})})
    .then(r=>r.json()).then(j=>{ toast(j.ok?'已重新排队，等待采集':'操作失败',!j.ok); load(); });
}
function removeRow(id,seller){
  showConfirm('删除任务',`确定删除店铺 ${seller} 的任务行和导出文件？`,()=>{
    fetch('/api/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id})})
      .then(r=>r.json()).then(j=>{ toast(j.ok?'已删除':'删除失败',!j.ok);
        state.selected.delete(id); load(); });
  });
}
function showConfirm(title,text,onOk){
  $('#confirmTitle').textContent=title; $('#confirmText').textContent=text;
  $('#confirmOk').onclick=()=>{ closeConfirm(); onOk(); };
  $('#confirmOverlay').classList.add('on');
}
function closeConfirm(){ $('#confirmOverlay').classList.remove('on'); }
function openAdd(){ $('#addOverlay').classList.add('on'); setTimeout(()=>$('#addSellers').focus(),50); }
function closeAdd(){ $('#addOverlay').classList.remove('on'); $('#addSellers').value=''; }
function parseIds(text){
  const m=(text||'').match(/\d{4,}/g)||[];
  return [...new Set(m)];
}
function doAdd(){
  const ids=parseIds($('#addSellers').value);
  if(!ids.length){ toast('请输入至少一个店铺ID',true); return; }
  $('#addBtn').disabled=true;
  fetch('/api/add',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({seller_ids:ids})})
    .then(r=>r.json()).then(j=>{
      $('#addBtn').disabled=false;
      if(j.ok){ toast('已新增 '+j.inserted+' 个店铺'); closeAdd(); state.page=1; load(); }
      else toast(j.message||'新增失败',true);
    }).catch(()=>{ $('#addBtn').disabled=false; toast('新增失败',true); });
}
function openImport(){ $('#importOverlay').classList.add('on'); }
function closeImport(){ $('#importOverlay').classList.remove('on'); $('#file').value=''; $('#fileName').textContent='点击选择 Excel 文件'; $('#importBtn').disabled=true; }
function onFile(){
  const f=$('#file').files[0];
  $('#fileName').textContent=f?f.name:'点击选择 Excel 文件';
  $('#importBtn').disabled=!f;
}
function doImport(){
  const f=$('#file').files[0]; if(!f) return;
  const fd=new FormData(); fd.append('file',f);
  $('#importBtn').disabled=true; $('#importBtn').textContent='导入中…';
  fetch('/api/import',{method:'POST',body:fd}).then(r=>r.json()).then(j=>{
    $('#importBtn').textContent='开始导入';
    if(j.ok){ toast(`导入成功：${j.inserted} 条${j.skipped?`，跳过 ${j.skipped} 条`:''}`); closeImport(); state.page=1; load(); }
    else toast('导入失败：'+(j.message||'未知错误'),true);
  }).catch(()=>{ $('#importBtn').textContent='开始导入'; toast('导入失败',true); });
}

let timer=null;
$('#q').addEventListener('input',e=>{
  clearTimeout(timer);
  timer=setTimeout(()=>{ state.q=e.target.value.trim(); state.page=1; load(); },250);
});
load();
setInterval(()=>{ if(!document.hidden && !state.selected.size) load(true); },5000);
</script>
</body></html>
"""


def load_db_config():
    with open(DB_CONFIG, encoding="utf-8") as f:
        return json.load(f)


def db():
    cfg = load_db_config()
    return pymysql.connect(
        host=cfg["host"], user=cfg["user"], password=cfg["password"],
        database=cfg["database"], charset=cfg.get("charset", "utf8mb4"),
        connect_timeout=8, autocommit=True,
    )


def norm_seller(raw):
    s = (raw or "").strip()
    m = re.search(r"(\d{4,})", s)
    return m.group(1) if m else ""


class Handler(BaseHTTPRequestHandler):
    server_version = "WalmartPool/1.0"

    # ---------- helpers ----------
    def _json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _read_multipart(self):
        ctype = self.headers.get("Content-Type", "")
        m = re.search(r"boundary=([^;]+)", ctype)
        if not m:
            return None
        boundary = m.group(1).strip('"').encode()
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        for part in body.split(b"--" + boundary):
            if b"\r\n\r\n" not in part:
                continue
            head, data = part.split(b"\r\n\r\n", 1)
            if b'name="file"' in head and b"filename=" in head:
                return data[:-2] if data.endswith(b"\r\n") else data
        return None

    def _send_bytes(self, data, ctype, filename=None, ascii_name="download.bin"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if filename:
            self.send_header(
                "Content-Disposition",
                "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (ascii_name, quote(filename)),
            )
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _page(self):
        self._send_bytes(PAGE.encode("utf-8"), "text/html; charset=utf-8")

    # ---------- routes ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path).rstrip("/") or "/"

        if path in ("/", "/index.html"):
            self.send_response(302)
            self.send_header("Location", SHARE_PATH)
            self.end_headers()
            return
        if path == SHARE_PATH:
            self._page()
            return
        if path == "/api/rows":
            qs = parse_qs(parsed.query)
            q = (qs.get("q", [""])[0] or "").strip()
            try:
                page = max(1, int(qs.get("page", ["1"])[0]))
                size = min(100, max(5, int(qs.get("size", ["20"])[0])))
            except ValueError:
                page, size = 1, 20
            self.api_rows(q, page, size)
            return
        if path == "/api/template":
            self.api_template()
            return
        if path == "/zip":
            ids = [x for x in parse_qs(parsed.query).get("ids", [""])[0].split(",") if x]
            ids = [x for x in ids if re.fullmatch(r"\d{4,}", x)][:MAX_ZIP_FILES]
            buf = io.BytesIO()
            n = 0
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for sid in ids:
                    full = os.path.join(EXPORT_DIR, "%s.xlsx" % sid)
                    if os.path.isfile(full):
                        zf.write(full, arcname="沃尔玛%s.xlsx" % sid)
                        n += 1
            if n == 0:
                self.send_error(404)
                return
            name = "沃尔玛店铺图片链接_%s.zip" % time.strftime("%Y%m%d_%H%M")
            self._send_bytes(buf.getvalue(), "application/zip", name, "walmart_images.zip")
            return

        m = re.fullmatch(r"/d/(\d{4,})", path)
        if m:
            sid = m.group(1)
            full = os.path.join(EXPORT_DIR, "%s.xlsx" % sid)
            if not os.path.isfile(full):
                self.send_error(404)
                return
            with open(full, "rb") as f:
                data = f.read()
            self._send_bytes(
                data,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "沃尔玛%s.xlsx" % sid,
                "walmart_%s.xlsx" % sid,
            )
            return

        self.send_error(404)

    def do_POST(self):
        path = unquote(urlparse(self.path).path).rstrip("/")
        if path == "/api/import":
            self.api_import()
            return
        if path == "/api/add":
            self.api_add()
            return
        if path == "/api/delete":
            self.api_delete()
            return
        if path == "/api/refetch":
            self.api_refetch()
            return
        self.send_error(404)

    # ---------- api ----------
    def api_rows(self, q, page, size):
        where, args = ("WHERE seller_id LIKE %s", ["%%%s%%" % q]) if q else ("", [])
        with db() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM %s %s" % (TABLE, where), args)
            total = cur.fetchone()[0]
            cur.execute(
                "SELECT id, seller_id, status, product_count, image_count, download_url, "
                "create_time, error_message FROM %s %s ORDER BY id DESC LIMIT %%s OFFSET %%s"
                % (TABLE, where),
                args + [size, (page - 1) * size],
            )
            rows = [
                {
                    "id": r[0], "seller_id": r[1], "status": r[2],
                    "product_count": r[3], "image_count": r[4],
                    "download_url": r[5], "create_time": r[6].isoformat(sep=" ") if r[6] else "",
                    "error_message": r[7] or "",
                }
                for r in cur.fetchall()
            ]
        self._json({"ok": True, "rows": rows, "total": total, "page": page, "size": size})

    def api_add(self):
        data = self._read_json()
        raw = data.get("seller_ids")
        if not isinstance(raw, list):
            raw = [data.get("seller_id")] if data.get("seller_id") else []
        sids = []
        for x in raw:
            sid = norm_seller(str(x))
            if re.fullmatch(r"\d{4,}", sid) and sid not in sids:
                sids.append(sid)
        if not sids:
            self._json({"ok": False, "message": "店铺ID 无效"}, 400)
            return
        with db() as conn, conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO %s (seller_id, status) VALUES (%%s, '待处理')" % TABLE,
                [(s,) for s in sids],
            )
        signal_bridge()
        self._json({"ok": True, "inserted": len(sids), "seller_ids": sids})

    def api_template(self):
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "店铺ID"
        ws.append(["店铺ID (seller_id)"])
        ws.column_dimensions["A"].width = 24
        buf = io.BytesIO()
        wb.save(buf)
        self._send_bytes(
            buf.getvalue(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "沃尔玛店铺导入模板.xlsx",
            "walmart_store_template.xlsx",
        )

    def api_import(self):
        blob = self._read_multipart()
        if not blob:
            self._json({"ok": False, "message": "未收到文件"}, 400)
            return
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
            ws = wb.active
            col = None
            sellers = []
            for ri, row in enumerate(ws.iter_rows(values_only=True), start=1):
                if ri == 1:
                    for ci, v in enumerate(row):
                        if v and ("seller_id" in str(v).lower() or "店铺" in str(v)):
                            col = ci
                            break
                    if col is None:
                        self._json({"ok": False, "message": "表头缺少 seller_id 列"}, 400)
                        return
                    continue
                if col < len(row):
                    sid = norm_seller(row[col])
                    if sid:
                        sellers.append(sid)
        except Exception as e:
            self._json({"ok": False, "message": "Excel 解析失败: %s" % e}, 400)
            return
        if not sellers:
            self._json({"ok": False, "message": "没有可导入的店铺ID"}, 400)
            return
        uniq = list(dict.fromkeys(sellers))
        with db() as conn, conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO %s (seller_id, status) VALUES (%%s, '待处理')" % TABLE,
                [(s,) for s in uniq],
            )
        signal_bridge()
        self._json({"ok": True, "inserted": len(uniq), "skipped": len(sellers) - len(uniq)})

    def api_delete(self):
        data = self._read_json()
        try:
            rid = int(data.get("id"))
        except (TypeError, ValueError):
            self._json({"ok": False, "message": "id 无效"}, 400)
            return
        with db() as conn, conn.cursor() as cur:
            cur.execute("SELECT seller_id FROM %s WHERE id=%%s" % TABLE, (rid,))
            row = cur.fetchone()
            if not row:
                self._json({"ok": False, "message": "记录不存在"}, 404)
                return
            seller = row[0]
            cur.execute("DELETE FROM %s WHERE id=%%s" % TABLE, (rid,))
            cur.execute("DELETE FROM %s WHERE task_id=%%s" % LINK_TABLE, (rid,))
            cur.execute(
                "SELECT COUNT(*) FROM %s WHERE seller_id=%%s AND status='成功'" % TABLE,
                (seller,),
            )
            keep_file = cur.fetchone()[0] > 0
        if not keep_file:
            path = os.path.join(EXPORT_DIR, "%s.xlsx" % seller)
            if os.path.isfile(path):
                os.remove(path)
        self._json({"ok": True})

    def api_refetch(self):
        data = self._read_json()
        try:
            rid = int(data.get("id"))
        except (TypeError, ValueError):
            self._json({"ok": False, "message": "id 无效"}, 400)
            return
        with db() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE %s SET status='待处理', force_rerun=1, retry_count=0, "
                "error_message=NULL WHERE id=%%s" % TABLE,
                (rid,),
            )
            if cur.rowcount == 0:
                self._json({"ok": False, "message": "记录不存在"}, 404)
                return
        signal_bridge()
        self._json({"ok": True})

    def log_message(self, fmt, *args):
        pass


class _Server(socketserver.ThreadingTCPServer):
    """端口独占：旧实例没退干净时新实例直接失败，而不是叠出第二个监听。"""

    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        if os.name == "nt":
            import socket
            # SO_EXCLUSIVEADDRUSE(-5)：Windows 上禁止其他进程复用同一端口
            self.socket.setsockopt(socket.SOL_SOCKET,
                                   getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)
        super().server_bind()


def main() -> None:
    os.makedirs(EXPORT_DIR, exist_ok=True)
    guard = acquire_single_instance()
    if guard is None:
        log_line("another exports server is running, exit")
        return
    try:
        with _Server(("0.0.0.0", PORT), Handler) as httpd:
            log_line("listening on 0.0.0.0:%d" % PORT)
            httpd.serve_forever()
    except OSError as e:
        log_line("bind %d failed: %s" % (PORT, e))
        return


if __name__ == "__main__":
    main()
