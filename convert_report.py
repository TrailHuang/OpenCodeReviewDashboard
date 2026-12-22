#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
convert_report.py
加载代码审查报告 JSON（如 trunk.json），提供内置 Web 服务，按主题分页面浏览。

用法:
    python convert_report.py                       # 默认加载 trunk.json，监听 0.0.0.0:8080
    python convert_report.py other.json            # 指定 JSON
    python convert_report.py -p 9000               # 指定端口
    python convert_report.py --save report.html    # 额外导出单文件 HTML

特性:
  * 自动加载同目录 JSON（默认 trunk.json），启动后通过 http://<ip>:<port> 访问
  * 左侧树形菜单按主题浏览：概览 / Review 结果 / 项目总结 / 扫描告警 / 工具统计 / 调用明细
  * 兼容正常/失败数据：自动合并 all_details / failure_details / success_details
  * 容错解析：源 JSON 被截断时（最后一条记录不完整），仍能解析并抢救数据
  * 支持按状态、工具、错误类型、严重度、类别、路径等过滤，可导出 CSV
"""

import argparse
import html
import json
import re
import socket
import sys
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


# --------------------------------------------------------------------------
# 一、容错解析
# --------------------------------------------------------------------------

def _find_value_start(text: str, key: str, start: int = 0) -> int:
    m = re.search(r'"' + re.escape(key) + r'"\s*:\s*', text[start:])
    return start + m.end() if m else -1


def _decode_at(text: str, pos: int):
    try:
        obj, end = json.JSONDecoder().raw_decode(text, pos)
        return obj, end
    except json.JSONDecodeError:
        return None, pos


def _salvage_tail(seg: str):
    out = {}
    m = re.search(r'"tool_call_number"\s*:\s*(\d+)', seg)
    if m:
        out['tool_call_number'] = int(m.group(1))
    for key in ('tool_name', 'file_path', 'arguments', 'status'):
        m = re.search(r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)"' % key, seg)
        if m:
            try:
                out[key] = json.loads('"%s"' % m.group(1))
            except Exception:
                out[key] = m.group(1)
            continue
        m = re.search(r'"%s"\s*:\s*"(.*)$' % key, seg, re.S)
        if m:
            out[key] = m.group(1)
    m = re.search(r'"error"\s*:\s*"(.*)$', seg, re.S)
    if m:
        raw = re.sub(r'["\]\}\s,]*$', '', m.group(1).rstrip())
        out['error'] = raw + '（注：源文件在此处截断）'
    return out or None


def load_report(text: str):
    warnings = []
    try:
        return json.loads(text), warnings
    except json.JSONDecodeError as exc:
        warnings.append(
            f'源 JSON 不完整（{exc.msg}，第 {exc.lineno} 行第 {exc.colno} 列），'
            '已启用容错解析：仅保留完整记录，截断处尽力还原。'
        )

    report = {}
    m = re.search(r'"status"\s*:\s*"([^"]*)"', text)
    report['status'] = m.group(1) if m else ''

    for key in ('llm', 'summary'):
        pos = _find_value_start(text, key)
        if pos != -1:
            obj, _ = _decode_at(text, pos)
            if isinstance(obj, dict):
                report[key] = obj

    tc = {}
    pos_tc = _find_value_start(text, 'tool_calls')
    if pos_tc != -1:
        for key in ('total', 'by_tool', 'failure', 'failure_by_tool'):
            pos = _find_value_start(text, key, pos_tc)
            if pos != -1:
                obj, _ = _decode_at(text, pos)
                if obj is not None:
                    tc[key] = obj

    # 尝试读取各种明细数组
    for array_key in ('all_details', 'failure_details', 'success_details'):
        pos = _find_value_start(text, array_key, pos_tc)
        if pos != -1:
            items = []
            i = text.find('[', pos)
            if i != -1:
                i += 1
                n = len(text)
                while i < n:
                    while i < n and text[i] in ' \t\r\n,':
                        i += 1
                    if i >= n or text[i] == ']':
                        break
                    obj, end = _decode_at(text, i)
                    if obj is None:
                        salvaged = _salvage_tail(text[i:])
                        if salvaged:
                            items.append(salvaged)
                            warnings.append(
                                f'第 {salvaged.get("tool_call_number", "?")} 条记录在源文件中被截断，'
                                '已尽力还原字段（错误信息可能不完整）。'
                            )
                        break
                    items.append(obj)
                    i = end
            tc[array_key] = items

    report['tool_calls'] = tc
    return report, warnings


# --------------------------------------------------------------------------
# 二、错误分类 & 数据归一化
# --------------------------------------------------------------------------

def classify(err: str):
    e = (err or '').lower()
    if 'use_libpcre' in e or 'perl-compatible' in e:
        return 'pcre', 'PCRE 不可用'
    if 'timed out' in e or 'deadline exceeded' in e:
        return 'timeout', 'git grep 超时'
    if 'could not open directory' in e or 'no such file or directory' in e:
        return 'nodir', '目录不存在'
    if 'does not exist in the working tree' in e:
        return 'nofile', '文件不存在'
    if "comments' array is required" in e:
        return 'param', '参数缺失'
    return 'other', '其他'

def normalize(report: dict):
    report.setdefault('status', '')
    report.setdefault('llm', {})
    report.setdefault('summary', {})
    tc = report.setdefault('tool_calls', {})
    tc.setdefault('by_tool', {})
    tc.setdefault('failure_by_tool', {})

    all_details = tc.get('all_details') or []
    failures = tc.get('failure_details') or []
    successes = tc.get('success_details') or []

    # 合并逻辑：如果只有 all_details 就用它，否则合并 failures 和 successes
    merged = []
    if all_details:
        merged = all_details
    else:
        merged = failures + successes

    cats = {}
    for d in merged:
        # 标记状态
        if 'status' not in d:
            # 如果在 failure_details 里，默认是 failed
            d['status'] = 'failed' if d in failures else 'success'

        d['cat'] = classify(d.get('error', ''))[0]
        d['catLabel'] = classify(d.get('error', ''))[1]
        cats[d['cat']] = d['catLabel']

    tc['details'] = merged
    report['details'] = merged
    report['categories'] = cats
    report['has_success'] = len(successes) > 0 or any(d['status'] == 'success' for d in merged)

    # ---- 正常评审结果归一化 ----
    raw_comments = report.get('comments') or []
    comments = []
    for idx, c in enumerate(raw_comments, 1):
        if not isinstance(c, dict):
            continue
        start = c.get('start_line')
        end = c.get('end_line')
        try:
            start = int(start)
        except (TypeError, ValueError):
            start = None
        try:
            end = int(end)
        except (TypeError, ValueError):
            end = start
        comments.append({
            'id': idx,
            'path': c.get('path') or '',
            'start_line': start,
            'end_line': end,
            'severity': c.get('severity') or '',
            'category': c.get('category') or '',
            'content': c.get('content') or '',
            'existing_code': c.get('existing_code') or '',
            'suggestion_code': c.get('suggestion_code') or '',
        })

    sev_cn = {'critical': '严重', 'high': '高', 'medium': '中', 'low': '低'}
    cat_cn = {
        'bug': '缺陷', 'security': '安全', 'performance': '性能',
        'maintainability': '可维护性', 'style': '风格', 'documentation': '文档',
        'test': '测试', 'other': '其他',
    }
    by_sev = {}
    by_cat = {}
    for c in comments:
        by_sev[c['severity']] = by_sev.get(c['severity'], 0) + 1
        by_cat[c['category']] = by_cat.get(c['category'], 0) + 1

    report['comments'] = comments
    report['comment_stats'] = {
        'total': len(comments),
        'files': len({c['path'] for c in comments}),
        'by_severity': by_sev,
        'by_category': by_cat,
    }
    report['sev_cn'] = sev_cn
    report['cat_cn'] = cat_cn
    report['project_summary'] = report.get('project_summary') or ''
    report['scan_warnings'] = [
        {
            'file': (w or {}).get('file') or '',
            'type': (w or {}).get('type') or '',
            'message': (w or {}).get('message') or '',
        }
        for w in (report.get('warnings') or [])
        if isinstance(w, dict)
    ]

    return report


# --------------------------------------------------------------------------
# 三、HTML 模板
# --------------------------------------------------------------------------

HTML_TEMPLATE = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
  :root{
    --bg:#f5f7fa; --card:#fff; --line:#e3e8ef; --text:#1f2937; --muted:#6b7280;
    --brand:#2563eb; --red:#dc2626; --green:#059669;
  }
  *{box-sizing:border-box}
  body{
    margin:0; background:var(--bg); color:var(--text);
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
    font-size:14px; line-height:1.55;
    display:flex; min-height:100vh;
  }
  /* ---------- 左侧菜单 ---------- */
  .sidebar{
    width:220px; flex:0 0 220px; background:#0f172a; color:#cbd5e1;
    display:flex; flex-direction:column; position:sticky; top:0; height:100vh; overflow:auto;
  }
  .brand{padding:18px 18px 14px;border-bottom:1px solid #1e293b}
  .brand .t{font-size:15px;font-weight:700;color:#f8fafc;letter-spacing:.3px}
  .brand .s{font-size:11.5px;color:#64748b;margin-top:3px}
  #reportSel{width:100%;margin-top:10px;padding:6px 8px;font-size:12.5px;border-radius:7px;
    border:1px solid #334155;background:#1e293b;color:#e2e8f0;cursor:pointer}
  #reportSel:focus{outline:none;border-color:#93c5fd}
  .nav{padding:10px 0;flex:1}
  .nav .group{padding:12px 18px 6px;font-size:10.5px;color:#64748b;text-transform:uppercase;letter-spacing:.8px}
  .nav a{display:flex;align-items:center;gap:10px;padding:9px 18px;color:#cbd5e1;font-size:13px;
    text-decoration:none;border-left:3px solid transparent;transition:.12s}
  .nav a:hover{background:#1e293b;color:#f8fafc}
  .nav a.active{background:#1e293b;border-left-color:var(--brand);color:#fff;font-weight:600}
  .nav a .ico{width:16px;text-align:center;opacity:.8}
  .nav a .cnt{margin-left:auto;font-size:11px;background:#1e293b;border-radius:999px;padding:0 7px;color:#94a3b8}
  .nav a.active .cnt{background:#334155;color:#e2e8f0}
  .side-foot{padding:12px 18px;border-top:1px solid #1e293b;font-size:11.5px;color:#64748b;line-height:1.6}
  .side-foot b{color:#94a3b8;font-weight:600}
  .side-user{padding:10px 18px;border-top:1px solid #1e293b;display:flex;align-items:center;gap:8px;
    font-size:12px;color:#94a3b8}
  .side-user .who{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#e2e8f0}
  .side-user button{border:1px solid #334155;background:#1e293b;color:#cbd5e1;font-size:11.5px;
    padding:3px 9px;border-radius:6px;cursor:pointer}
  .side-user button:hover{background:#334155;color:#fff}
  /* ---------- 右侧主区域 ---------- */
  .main{flex:1;min-width:0;padding:24px 28px}
  .page{display:none}
  .page.active{display:block}
  .menu-btn{display:none}
  @media (max-width:800px){
    body{display:block}
    .sidebar{position:fixed;left:-240px;top:0;z-index:50;transition:.2s;width:240px;flex-basis:240px;height:100vh}
    body.nav-open .sidebar{left:0;box-shadow:0 0 40px rgba(0,0,0,.4)}
    .menu-btn{display:inline-flex;align-items:center;gap:6px;padding:7px 12px;border:1px solid var(--line);
      background:#fff;border-radius:9px;cursor:pointer;font-size:13px;color:var(--text)}
    .main{padding:16px;max-width:none}
  }
  h1{font-size:20px;margin:0 0 4px;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
  h2{font-size:15px;margin:0 0 12px}
  .page-head{display:flex;align-items:center;gap:12px;margin-bottom:16px;flex-wrap:wrap}
  .page-head h1{margin:0;font-size:19px}
  .sub{color:var(--muted);font-size:12.5px;margin-bottom:20px}
  .badge{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:600;
    background:#fef3c7;color:#92400e;border:1px solid #fde68a}
  .badge.model{background:#eff6ff;color:#1e40af;border-color:#bfdbfe}
  .card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;
    margin-bottom:18px;box-shadow:0 1px 2px rgba(16,24,40,.04)}
  .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:12px}
  .stat{background:#fafbfc;border:1px solid var(--line);border-radius:10px;padding:12px 14px}
  .stat .k{font-size:11.5px;color:var(--muted);text-transform:uppercase;letter-spacing:.4px}
  .stat .v{font-size:19px;font-weight:700;margin-top:3px;font-variant-numeric:tabular-nums}
  .stat .v small{font-size:12px;font-weight:500;color:var(--muted)}
  .tool-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:10px}
  .tool-box{border:1px solid var(--line);border-radius:10px;padding:10px 12px;background:#fafbfc}
  .tool-box .name{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12.5px;font-weight:600}
  .tool-box .nums{font-size:12px;color:var(--muted);margin-top:4px}
  .tool-box .nums b{color:var(--text)}
  .bar{height:6px;border-radius:3px;background:#e5e7eb;margin-top:8px;overflow:hidden;display:flex}
  .bar i{display:block;height:100%}
  .warn{background:#fffbeb;border:1px solid #fde68a;color:#92400e;border-radius:10px;
    padding:12px 16px;margin-bottom:18px;font-size:13px}
  .warn ul{margin:6px 0 0;padding-left:20px}
  .filters{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:14px}
  .filters input[type=search]{flex:1 1 200px;min-width:150px;padding:9px 12px;border:1px solid var(--line);
    border-radius:9px;font-size:13.5px;outline:none;background:#fff}
  .filters input[type=search]:focus{border-color:var(--brand);box-shadow:0 0 0 3px rgba(37,99,235,.12)}
  .filters select{padding:9px 10px;border:1px solid var(--line);border-radius:9px;background:#fff;
    font-size:13px;color:var(--text);outline:none;cursor:pointer}
  .filters button{padding:9px 14px;border:1px solid var(--line);background:#fff;border-radius:9px;
    cursor:pointer;font-size:13px;color:var(--text)}
  .filters button:hover{background:#f3f4f6}
  .chips{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px}
  .chip{border:1px solid var(--line);background:#fff;border-radius:999px;padding:5px 12px;font-size:12.5px;
    cursor:pointer;display:inline-flex;align-items:center;gap:7px;user-select:none;transition:.15s}
  .chip:hover{background:#f3f4f6}
  .chip.active{background:#eff6ff;border-color:#bfdbfe;color:#1e40af;font-weight:600}
  .chip .cnt{background:#eef2f7;border-radius:999px;padding:0 7px;font-size:11.5px;color:var(--muted)}
  .chip.active .cnt{background:#dbeafe;color:#1e40af}
  .table-wrap{overflow:auto;border:1px solid var(--line);border-radius:10px;max-height:72vh}
  table{border-collapse:separate;border-spacing:0;width:100%;font-size:12.8px}
  thead th{position:sticky;top:0;background:#f8fafc;z-index:2;text-align:left;padding:10px 12px;
    border-bottom:1px solid var(--line);font-weight:600;color:#374151;white-space:nowrap;cursor:pointer}
  thead th.no-sort{cursor:default}
  thead th .arrow{color:var(--brand);font-size:11px;margin-left:3px}
  tbody td{padding:9px 12px;border-bottom:1px solid #f1f3f6;vertical-align:top}
  tbody tr:hover td{background:#fafbff}
  tbody tr:last-child td{border-bottom:none}
  td.num{font-variant-numeric:tabular-nums;color:var(--muted);width:56px;white-space:nowrap}
  td.path{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;color:#0f172a;
    word-break:break-all;max-width:260px}
  td.args{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:11.5px;color:#334155;
    max-width:340px;word-break:break-all;cursor:pointer}
  td.args .full{display:none}
  td.args.expanded .full{display:inline}
  td.args.expanded .short{display:none}
  td.err{color:#991b1b;font-size:12px;max-width:330px;word-break:break-word}
  .tag{display:inline-block;padding:2px 9px;border-radius:6px;font-size:11.5px;font-weight:600;white-space:nowrap}
  .t-code_search{background:#dbeafe;color:#1e40af}
  .t-code_comment{background:#ede9fe;color:#5b21b6}
  .t-file_read{background:#d1fae5;color:#065f46}
  .t-file_find{background:#ffedd5;color:#9a3412}
  .t-other{background:#e5e7eb;color:#374151}
  .c-pcre{background:#fee2e2;color:#991b1b}
  .c-timeout{background:#ffedd5;color:#9a3412}
  .c-nofile{background:#ede9fe;color:#5b21b6}
  .c-nodir{background:#fef9c3;color:#854d0e}
  .c-param{background:#cffafe;color:#155e75}
  .c-other{background:#e5e7eb;color:#374151}
  .c-success{background:#d1fae5;color:#065f46}
  mark{background:#fde68a;color:inherit;padding:0 1px;border-radius:2px}
  .empty{padding:36px;text-align:center;color:var(--muted)}
  .pager{display:flex;align-items:center;gap:10px;justify-content:flex-end;margin-top:12px;flex-wrap:wrap}
  .pager .info{color:var(--muted);font-size:12.5px;margin-right:auto}
  .pager button{padding:6px 12px;border:1px solid var(--line);background:#fff;border-radius:8px;
    cursor:pointer;font-size:12.5px}
  .pager button:disabled{opacity:.45;cursor:not-allowed}
  .pager button:not(:disabled):hover{background:#f3f4f6}
  .note{font-size:12px;color:var(--muted);margin-top:10px}
  h2 .r{font-size:12px;font-weight:500;color:var(--muted);margin-left:6px}
  .sec{margin-bottom:18px}
  .sec h3{font-size:14px;margin:0 0 10px;display:flex;align-items:center;gap:8px}
  .sev-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin-bottom:10px}
  .sev-box{border:1px solid var(--line);border-radius:10px;padding:10px 12px;background:#fafbfc;cursor:pointer;transition:.15s}
  .sev-box:hover{border-color:#c7d0dc}
  .sev-box.on{background:#eff6ff;border-color:#93c5fd}
  .sev-box .k{font-size:12px;font-weight:600}
  .sev-box .v{font-size:19px;font-weight:700;margin-top:2px;font-variant-numeric:tabular-nums}
  .sev-bar{display:flex;height:8px;border-radius:4px;overflow:hidden;margin-bottom:8px;background:#e5e7eb}
  .sev-bar i{display:block;height:100%}
  .cat-list{display:flex;flex-wrap:wrap;gap:8px}
  .cat-item{font-size:12.5px;color:var(--muted);background:#f8fafc;border:1px solid var(--line);
    border-radius:999px;padding:4px 11px;cursor:pointer;transition:.15s}
  .cat-item b{color:var(--text);margin-left:3px}
  .cat-item:hover{background:#f3f4f6;color:var(--text)}
  .cat-item.on{background:#eff6ff;border-color:#bfdbfe;color:#1e40af;font-weight:600}
  .cat-item.on b{color:#1e40af}
  .tag.s-critical{background:#fee2e2;color:#991b1b}
  .tag.s-high{background:#ffedd5;color:#9a3412}
  .tag.s-medium{background:#fef3c7;color:#92400e}
  .tag.s-low{background:#e0f2fe;color:#075985}
  .tag.k-bug{background:#fee2e2;color:#991b1b}
  .tag.k-security{background:#fecdd3;color:#9f1239}
  .tag.k-performance{background:#ffedd5;color:#9a3412}
  .tag.k-maintainability{background:#ede9fe;color:#5b21b6}
  .tag.k-style{background:#e0f2fe;color:#075985}
  .tag.k-documentation{background:#d1fae5;color:#065f46}
  .tag.k-test{background:#cffafe;color:#155e75}
  .tag.k-other{background:#e5e7eb;color:#374151}
  details.scan{border:1px solid var(--line);border-radius:10px;background:#fafbfc;margin-bottom:18px}
  details.scan>summary{cursor:pointer;padding:12px 16px;font-size:13.5px;font-weight:600;user-select:none;list-style:none}
  details.scan>summary::-webkit-details-marker{display:none}
  details.scan>summary::before{content:'▸';display:inline-block;margin-right:8px;color:var(--muted);transition:.15s}
  details.scan[open]>summary::before{transform:rotate(90deg)}
  details.scan .scan-body{padding:0 16px 14px}
  .swarn{display:grid;grid-template-columns:170px 1fr;gap:10px;padding:10px 0;border-top:1px solid #f1f3f6;font-size:13px}
  .swarn .f{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;color:#0f172a;word-break:break-all}
  .swarn .m{color:var(--text);word-break:break-word}
  .swarn .m .tag{margin-right:7px}
  .md{font-size:14px;line-height:1.75}
  .md h1{font-size:17px;margin:18px 0 8px}
  .md h2{font-size:15px;margin:16px 0 6px}
  .md h3{font-size:14px;margin:14px 0 6px}
  .md h4{font-size:13.5px;margin:12px 0 4px}
  .md p{margin:8px 0}
  .md ul,.md ol{margin:8px 0;padding-left:24px}
  .md li{margin:4px 0}
  .md ul ul,.md ol ul,.md ul ol{margin:2px 0}
  .md code{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12.5px;background:#f1f3f6;
    padding:1px 5px;border-radius:4px;color:#9f1239}
  .md pre{background:#0f172a;color:#e2e8f0;padding:14px 16px;border-radius:10px;overflow:auto;margin:10px 0}
  .md pre code{background:none;padding:0;color:inherit;font-size:12.5px;line-height:1.55}
  .md b{font-weight:600}
  .md hr{border:none;border-top:1px solid var(--line);margin:14px 0}
  .cm-table{table-layout:fixed}
  .cm-table td{text-align:left}
  .cm-table td.loc{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;color:var(--muted);white-space:nowrap}
  .cm-table td.ct{min-width:0}
  .cm-table td.cc{width:auto}
  .cm-table td.cs{padding-top:7px}
  .st-sel{font-size:12px;padding:3px 4px;border:1px solid #d5dbe3;border-radius:6px;background:#fff;
    color:#374151;max-width:100px;cursor:pointer}
  .st-sel:focus{outline:none;border-color:#93c5fd}
  .cm-table td.cr{padding-top:6px}
  .rk-in{width:100%;min-width:120px;min-height:44px;resize:vertical;font-size:12px;line-height:1.45;
    padding:5px 7px;border:1px solid #d5dbe3;border-radius:6px;background:#fff;color:#374151;
    font-family:inherit}
  .rk-in:focus{outline:none;border-color:#93c5fd;box-shadow:0 0 0 2px rgba(147,197,253,.35)}
  .save-tip{position:fixed;right:24px;bottom:24px;background:#0f172a;color:#e2e8f0;font-size:12.5px;
    padding:9px 16px;border-radius:9px;opacity:0;transition:.25s;pointer-events:none;z-index:99}
  .save-tip.err{background:#991b1b}
  .cm-table td.ct .file{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12.5px;color:var(--brand);
    word-break:break-all;cursor:pointer}
  .cm-table td.ct .file:hover{text-decoration:underline}
  .cm-table td.ct .body{margin-top:5px;white-space:pre-wrap;word-break:break-word}
  .cm-table .codes{margin-top:8px;border:1px solid var(--line);border-radius:8px;overflow:hidden}
  .cm-table .codes details{background:#fff}
  .cm-table .codes summary{cursor:pointer;padding:6px 12px;font-size:12px;color:var(--muted);user-select:none}
  .cm-table .codes summary:hover{color:var(--text);background:#f8fafc}
  .cm-table .codes pre{margin:0;padding:10px 12px;font-family:ui-monospace,Menlo,Consolas,monospace;
    font-size:12px;line-height:1.5;overflow:auto;background:#f8fafc;color:#1f2937;white-space:pre}
  .cm-table .codes details+details{border-top:1px solid var(--line)}
  .cnt-note{font-size:12.5px;color:var(--muted);margin:0 0 8px}
  @media (max-width:640px){ body{padding:12px} .stat .v{font-size:16px} .swarn{grid-template-columns:1fr} }
</style>
</head>
<body>

<aside class="sidebar">
  <div class="brand">
    <div class="t">代码审查报告</div>
    <div class="s" id="brandSub"></div>
    <select id="reportSel" title="切换报告"></select>
  </div>
  <nav class="nav">
    <div class="group">评审结果</div>
    <a href="#overview" data-page="overview"><span class="ico">◈</span>概览</a>
    <a href="#review" data-page="review"><span class="ico">✎</span>Review 评论<span class="cnt" id="navComments"></span></a>
    <a href="#summary" data-page="summary"><span class="ico">▤</span>项目总结</a>
    <a href="#warnings" data-page="warnings"><span class="ico">⚠</span>扫描告警<span class="cnt" id="navWarnings"></span></a>
    <div class="group">工具调用</div>
    <a href="#tools" data-page="tools"><span class="ico">▦</span>工具统计</a>
    <a href="#calls" data-page="calls"><span class="ico">☰</span>调用明细<span class="cnt" id="navCalls"></span></a>
  </nav>
  <div class="side-user" id="sideUser"></div>
  <div class="side-foot" id="sideFoot"></div>
</aside>

<main class="main">
  <button class="menu-btn" id="menuBtn">☰ 菜单</button>
__WARN__

  <section class="page" id="page-overview">
    <div class="page-head">
      <h1>代码审查报告
        <span class="badge" id="statusBadge">—</span>
        <span class="badge model" id="modelBadge">—</span>
      </h1>
    </div>
    <div class="sub" id="subline"></div>
    <div class="card">
      <h2>概览</h2>
      <div class="grid" id="summaryGrid"></div>
    </div>
  </section>

  <section class="page" id="page-review">
    <div class="page-head">
      <h1>Review 评论</h1>
      <span class="sub" id="reviewSub" style="margin:0"></span>
    </div>

    <div class="card">
      <div class="sec" id="sevSec">
        <div class="sev-grid" id="sevGrid"></div>
        <div class="sev-bar" id="sevBar"></div>
        <div class="cat-list" id="catList"></div>
      </div>
    </div>

    <div class="card">
      <div class="sec" id="cmSec">
        <h3>评论明细</h3>
    <div class="filters">
      <input type="search" id="cq" placeholder="搜索 文件路径 / 评论内容 / 现有代码 / 建议代码 / 行号 …">
      <select id="cSev"><option value="">全部严重度</option></select>
      <select id="cCat"><option value="">全部类别</option></select>
      <select id="cPath"><option value="">全部路径</option></select>
      <select id="cSt"><option value="">全部状态</option></select>
      <select id="cSize">
        <option value="25">每页 25</option>
        <option value="50" selected>每页 50</option>
        <option value="100">每页 100</option>
        <option value="9999">全部</option>
      </select>
      <button id="cReset">重置</button>
      <button id="cCsv">导出 CSV</button>
    </div>
    <div class="cnt-note" id="cCount"></div>
    <div class="table-wrap" style="max-height:none">
      <table class="cm-table">
        <thead>
          <tr>
            <th data-key="id" style="width:36px">#<span class="arrow"></span></th>
            <th data-key="severity" style="width:48px">严重度<span class="arrow"></span></th>
            <th data-key="category" style="width:76px">类别<span class="arrow"></span></th>
            <th style="width:48px" class="no-sort">代码</th>
            <th data-key="path" style="width:380px">文件 : 行<span class="arrow"></span></th>
            <th data-key="content">评论<span class="arrow"></span></th>
            <th data-key="status" style="width:110px" class="no-sort">状态<span class="arrow"></span></th>
            <th style="width:200px" class="no-sort">备注</th>
          </tr>
        </thead>
        <tbody id="cbody"></tbody>
      </table>
      <div class="empty" id="cempty" style="display:none">没有匹配的评论</div>
    </div>
    <div class="pager">
      <span class="info" id="cInfo"></span>
      <button id="cFirst">« 首页</button>
      <button id="cPrev">‹ 上一页</button>
      <span id="cNow" style="font-size:12.5px;color:var(--muted)"></span>
      <button id="cNext">下一页 ›</button>
      <button id="cLast">末页 »</button>
    </div>
      </div>
    </div>
  </section>

  <section class="page" id="page-summary">
    <div class="page-head"><h1>项目总结</h1></div>
    <div class="card">
      <div class="md" id="sumBody"></div>
    </div>
  </section>

  <section class="page" id="page-warnings">
    <div class="page-head">
      <h1>扫描告警</h1>
      <span class="sub" id="warnSub" style="margin:0"></span>
    </div>
    <div class="card">
      <div id="scanBody"></div>
    </div>
  </section>

  <section class="page" id="page-tools">
    <div class="page-head"><h1>工具调用统计</h1></div>
    <div class="card">
      <div class="tool-grid" id="toolGrid"></div>
      <div class="note" id="toolNote"></div>
    </div>
  </section>

  <section class="page" id="page-calls">
    <div class="page-head"><h1>调用明细</h1></div>
    <div class="card">
      <h2>调用明细 <span class="r">（失败调用排查）</span></h2>

  <div class="filters">
    <input type="search" id="q" placeholder="搜索 序号 / 工具 / 文件路径 / 参数 / 错误信息 …">
    <select id="fStatus">
      <option value="">全部状态</option>
      <option value="success">成功</option>
      <option value="failed">失败</option>
    </select>
    <select id="fTool"><option value="">全部工具</option></select>
    <select id="fCat"><option value="">全部错误类型</option></select>
    <select id="fPath">
      <option value="">全部路径</option>
      <option value="lib_aarch64/">lib_aarch64/</option>
      <option value="src/">src/</option>
      <option value="__other__">其他路径</option>
    </select>
    <select id="fSize">
      <option value="25">每页 25</option>
      <option value="50" selected>每页 50</option>
      <option value="100">每页 100</option>
      <option value="9999">全部</option>
    </select>
    <button id="btnReset">重置</button>
    <button id="btnCsv">导出 CSV</button>
  </div>

  <div class="chips" id="chips"></div>

  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th data-key="tool_call_number" style="width:56px">#<span class="arrow"></span></th>
          <th data-key="status" style="width:70px">状态<span class="arrow"></span></th>
          <th data-key="tool_name" style="width:120px">工具<span class="arrow"></span></th>
          <th data-key="file_path" style="width:260px">文件路径<span class="arrow"></span></th>
          <th class="no-sort" style="width:340px">参数（点击展开/收起）</th>
          <th class="no-sort">错误信息</th>
          <th data-key="catLabel" style="width:130px">错误类型<span class="arrow"></span></th>
        </tr>
      </thead>
      <tbody id="tbody"></tbody>
    </table>
    <div class="empty" id="empty" style="display:none">没有匹配的记录</div>
  </div>

  <div class="pager">
    <span class="info" id="pageInfo"></span>
    <button id="btnFirst">« 首页</button>
    <button id="btnPrev">‹ 上一页</button>
    <span id="pageNow" style="font-size:12.5px;color:var(--muted)"></span>
    <button id="btnNext">下一页 ›</button>
    <button id="btnLast">末页 »</button>
  </div>

  <div class="note" id="noteLine"></div>
    </div>
  </section>
</main>
<div class="save-tip" id="saveTip"></div>

<script id="report-data" type="application/json">__DATA__</script>
<script>
(function () {
  'use strict';

  var D = JSON.parse(document.getElementById('report-data').textContent);
  var REPORT = D.report_name || '';
  var DETAILS = D.details || [];
  var CATS = D.categories || {};
  var S = D.summary || {};
  var TC = D.tool_calls || {};

  function $(id) { return document.getElementById(id); }
  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }

  /* ---------- 哈希路由：左侧菜单切换页面 ---------- */
  var PAGES = ['overview', 'review', 'summary', 'warnings', 'tools', 'calls'];
  function showPage(name) {
    if (PAGES.indexOf(name) === -1) name = 'overview';
    document.querySelectorAll('.page').forEach(function (p) {
      p.classList.toggle('active', p.id === 'page-' + name);
    });
    document.querySelectorAll('.nav a').forEach(function (a) {
      a.classList.toggle('active', a.getAttribute('data-page') === name);
    });
    window.scrollTo(0, 0);
  }
  function route() {
    showPage((location.hash || '#overview').slice(1));
    document.body.classList.remove('nav-open');
  }
  window.addEventListener('hashchange', route);
  $('menuBtn').addEventListener('click', function () { document.body.classList.toggle('nav-open'); });

  /* ---------- 报告切换 ---------- */
  var reportList = D.report_list && D.report_list.length ? D.report_list : [REPORT];
  $('reportSel').innerHTML = reportList.map(function (n) {
    return '<option value="' + esc(n) + '"' + (n === REPORT ? ' selected' : '') + '>' + esc(n) + '</option>';
  }).join('');
  $('reportSel').addEventListener('change', function (e) {
    location.href = '?name=' + encodeURIComponent(e.target.value) + location.hash;
  });

  route();

  var state = {
    q: '', status: '', tool: '', cat: '', path: '',
    pageSize: 50, page: 1,
    sortKey: 'tool_call_number', sortDir: 'asc'
  };

  function fmt(n) {
    return (n == null || n === '') ? '—' : Number(n).toLocaleString('en-US');
  }
  function fmtTok(n) {
    if (n == null) return '—';
    return (n / 1e6).toFixed(2) + ' M';
  }
  function hl(text, q) {
    var s = esc(text);
    if (!q) return s;
    var qq = esc(q).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    try { return s.replace(new RegExp(qq, 'gi'), function (m) { return '<mark>' + m + '</mark>'; }); }
    catch (e) { return s; }
  }

  /* ---------- 头部 / 概览 ---------- */
  $('statusBadge').textContent = D.status || 'unknown';
  var model = (D.llm || {}).model || '';
  $('modelBadge').textContent = model || '模型未知';
  if (!model) $('modelBadge').style.display = 'none';

  $('subline').textContent =
    '审查文件 ' + fmt(S.files_reviewed) + ' 个 · 评论 ' + fmt(S.comments) +
    ' 条 · 耗时 ' + (S.elapsed || '—');

  /* ---------- Review 结果：严重度 / 类别 / 总结 / 评论明细 ---------- */
  var COMMENTS = D.comments || [];
  var CS = D.comment_stats || {};
  var BS = CS.by_severity || {};
  var BC = CS.by_category || {};
  var sevNames = D.sev_cn || {};
  var catNames = D.cat_cn || {};
  var SEV = [
    {key: 'critical', color: '#dc2626'},
    {key: 'high',     color: '#ea580c'},
    {key: 'medium',   color: '#d97706'},
    {key: 'low',      color: '#0284c7'}
  ];
  var SEV_RANK = {critical: 0, high: 1, medium: 2, low: 3};

  var cstate = {q: '', sev: '', cat: '', path: '', st: '', pageSize: 50, page: 1,
    sortKey: 'id', sortDir: 'asc'};

  function topDir(p) {
    var i = (p || '').indexOf('/');
    return i === -1 ? '(根目录)' : p.slice(0, i + 1);
  }
  function codesHtml(r) {
    if (!r.existing_code && !r.suggestion_code) return '';
    var s = '<div class="codes">';
    if (r.existing_code) s += '<details><summary>现有代码</summary><pre>' + esc(r.existing_code) + '</pre></details>';
    if (r.suggestion_code) s += '<details><summary>建议代码</summary><pre>' + esc(r.suggestion_code) + '</pre></details>';
    return s + '</div>';
  }

  function renderSevGrid() {
    var items = SEV.concat([{key: '', color: '#6b7280'}]);
    $('sevGrid').innerHTML = items.map(function (s) {
      var n = s.key ? (BS[s.key] || 0) : COMMENTS.length;
      var on = cstate.sev === s.key;
      return '<div class="sev-box' + (on ? ' on' : '') + '" data-sev="' + s.key + '">' +
        '<div class="k"><i style="display:inline-block;width:8px;height:8px;border-radius:50%;' +
        'background:' + s.color + ';margin-right:6px"></i>' +
        esc(s.key ? (sevNames[s.key] || s.key) : '全部') + '</div>' +
        '<div class="v">' + fmt(n) + '</div></div>';
    }).join('');

    $('sevBar').innerHTML = COMMENTS.length ? SEV.map(function (s) {
      var pct = ((BS[s.key] || 0) / COMMENTS.length * 100).toFixed(2);
      return '<i style="width:' + pct + '%;background:' + s.color + '" title="' +
        esc(sevNames[s.key] || s.key) + ' ' + pct + '%"></i>';
    }).join('') : '';
  }

  function renderCatList() {
    $('catList').innerHTML = '<span class="cat-item' + (cstate.cat === '' ? ' on' : '') + '" data-cat="">' +
      '全部<b>' + COMMENTS.length + '</b></span>' +
      Object.keys(BC).sort(function (a, b) { return BC[b] - BC[a]; }).map(function (k) {
        var on = cstate.cat === k;
        return '<span class="cat-item' + (on ? ' on' : '') + '" data-cat="' + esc(k) + '">' +
          esc(k ? (catNames[k] || k) : '未分类') + '<b>' + BC[k] + '</b></span>';
      }).join('');
  }

  function cFiltered() {
    var q = cstate.q.trim().toLowerCase();
    var rows = COMMENTS;
    if (q) {
      rows = rows.filter(function (r) {
        return [r.path, r.content, r.existing_code, r.suggestion_code, r.severity, r.category,
          STATUSES[r.id] || '', REMARKS[r.id] || '',
          r.start_line, r.end_line, r.start_line + '-' + r.end_line].join('\n').toLowerCase().indexOf(q) !== -1;
      });
    }
    if (cstate.sev) rows = rows.filter(function (r) { return r.severity === cstate.sev; });
    if (cstate.cat) rows = rows.filter(function (r) { return r.category === cstate.cat; });
    if (cstate.path) rows = rows.filter(function (r) { return topDir(r.path) === cstate.path; });
    if (cstate.st) rows = rows.filter(function (r) {
      return (cstate.st === '__none__' ? !STATUSES[r.id] : STATUSES[r.id] === cstate.st);
    });

    var k = cstate.sortKey, dir = cstate.sortDir === 'asc' ? 1 : -1;
    return rows.slice().sort(function (a, b) {
      if (k === 'severity') {
        var ra = SEV_RANK[a.severity] == null ? 9 : SEV_RANK[a.severity];
        var rb = SEV_RANK[b.severity] == null ? 9 : SEV_RANK[b.severity];
        return (ra - rb) * dir;
      }
      if (k === 'status') {
        var sa = STATUSES[a.id] || '', sb = STATUSES[b.id] || '';
        return sa < sb ? -dir : sa > sb ? dir : (a.id - b.id);
      }
      var x = a[k], y = b[k];
      if (k === 'id') return ((x || 0) - (y || 0)) * dir;
      x = String(x == null ? '' : x).toLowerCase();
      y = String(y == null ? '' : y).toLowerCase();
      return x < y ? -dir : x > y ? dir : 0;
    });
  }

  var STATUS_OPTS = ['待修复', '已修复', '非问题', '无影响'];
  // 服务端条目：{id: {status: {value, by}, remark: {value, by}}}
  function pickMap(entries, kind) {
    var out = {};
    Object.keys(entries || {}).forEach(function (k) {
      var item = entries[k];
      var f = item && item[kind];
      var txt = (f && typeof f === 'object') ? (f.value || '') : (f || '');
      if (txt) out[k] = String(txt);
    });
    return out;
  }
  var STATUSES = pickMap(D.entries, 'status');   // {commentId: statusText}
  var REMARKS = pickMap(D.entries, 'remark');    // {commentId: remarkText}

  function statusOptionsHtml(cur) {
    var lis = ['<option value="">—</option>'];
    var all = STATUS_OPTS.concat(Object.keys(STATUSES).reduce(function (acc, k) {
      var v = STATUSES[k];
      if (v && STATUS_OPTS.indexOf(v) === -1 && acc.indexOf(v) === -1) acc.push(v);
      return acc;
    }, []));
    all.forEach(function (s) {
      lis.push('<option value="' + esc(s) + '"' + (s === cur ? ' selected' : '') + '>' + esc(s) + '</option>');
    });
    return lis.join('');
  }

  function renderComments() {
    var rows = cFiltered();
    var total = rows.length, size = cstate.pageSize;
    var pages = Math.max(1, Math.ceil(total / size));
    if (cstate.page > pages) cstate.page = pages;
    if (cstate.page < 1) cstate.page = 1;
    var start = (cstate.page - 1) * size;
    var pageRows = rows.slice(start, start + size);

    $('cbody').innerHTML = pageRows.map(function (r) {
      var loc = r.start_line == null ? '' :
        (r.start_line === r.end_line ? r.start_line : r.start_line + '-' + r.end_line);
      var sevName = sevNames[r.severity] || r.severity || '—';
      var catName = catNames[r.category] || r.category || '';
      var st = STATUSES[r.id] || '';
      return '<tr>' +
        '<td class="num">' + r.id + '</td>' +
        '<td><span class="tag s-' + esc(r.severity || 'low') + '">' + esc(sevName) + '</span></td>' +
        '<td>' + (catName ? '<span class="tag k-' + esc(r.category) + '">' + esc(catName) + '</span>' : '') + '</td>' +
        '<td>' + (r.existing_code || r.suggestion_code ? '✓' : '') + '</td>' +
        '<td class="ct"><div class="file" data-path="' + esc(r.path) + '" title="点击只看该文件的评论">' +
          hl(r.path, cstate.q) + (loc ? ':<b>' + loc + '</b>' : '') + '</div></td>' +
        '<td class="cc"><div class="body">' + hl(r.content, cstate.q) + '</div>' + codesHtml(r) + '</td>' +
        '<td class="cs"><select class="st-sel" data-id="' + r.id + '">' + statusOptionsHtml(st) + '</select></td>' +
        '<td class="cr"><textarea class="rk-in" data-id="' + r.id + '" placeholder="添加备注…" rows="2">' +
          esc(REMARKS[r.id] || '') + '</textarea></td>' +
        '</tr>';
    }).join('');

    $('cempty').style.display = total === 0 ? 'block' : 'none';
    $('cCount').textContent = '共 ' + total + ' 条评论' +
      (total !== COMMENTS.length ? '（已从 ' + COMMENTS.length + ' 条中筛选）' : '') +
      '，其中带建议代码 ' + rows.filter(function (r) { return r.suggestion_code; }).length + ' 条';
    $('cInfo').textContent = total === 0 ? '共 0 条'
      : '共 ' + total + ' 条，第 ' + start + '–' + (start + pageRows.length - 1) + ' 条';
    $('cNow').textContent = cstate.page + ' / ' + pages;

    $('cFirst').disabled = $('cPrev').disabled = cstate.page <= 1;
    $('cNext').disabled = $('cLast').disabled = cstate.page >= pages;

    document.querySelectorAll('.cm-table thead th[data-key]').forEach(function (th) {
      th.querySelector('.arrow').textContent = th.getAttribute('data-key') === cstate.sortKey
        ? (cstate.sortDir === 'asc' ? '▲' : '▼') : '';
    });
  }

  /* 轻量 Markdown 渲染（用于项目级评审总结） */
  function mdInline(s) {
    s = s.replace(/`([^`]+)`/g, '<code>$1</code>');
    s = s.replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>');
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
    return s;
  }
  function mdToHtml(src) {
    var lines = String(src || '').replace(/\r\n?/g, '\n').split('\n');
    var out = [], para = [], listType = '', inCode = false, codeBuf = [];
    function flushPara() { if (para.length) { out.push('<p>' + para.join('<br>') + '</p>'); para = []; } }
    function flushList() { if (listType) { out.push('</' + listType + '>'); listType = ''; } }
    function flushAll() { flushPara(); flushList(); }
    lines.forEach(function (raw) {
      if (/^\s*```/.test(raw)) {
        if (inCode) { out.push('<pre><code>' + esc(codeBuf.join('\n')) + '</code></pre>'); codeBuf = []; inCode = false; }
        else { flushAll(); inCode = true; }
        return;
      }
      if (inCode) { codeBuf.push(raw); return; }
      var h = raw.match(/^(#{1,4})\s+(.*)$/);
      if (h) { flushAll(); out.push('<h' + h[1].length + '>' + mdInline(esc(h[2])) + '</h' + h[1].length + '>'); return; }
      if (/^\s*([-*_])\s*\1\s*\1[\s\1]*$/.test(raw)) { flushAll(); out.push('<hr>'); return; }
      var li = raw.match(/^\s*[-*+]\s+(.*)$/);
      if (li) {
        flushPara();
        if (listType !== 'ul') { flushList(); out.push('<ul>'); listType = 'ul'; }
        out.push('<li>' + mdInline(esc(li[1])) + '</li>');
        return;
      }
      var ol = raw.match(/^\s*\d+[.)]\s+(.*)$/);
      if (ol) {
        flushPara();
        if (listType !== 'ol') { flushList(); out.push('<ol>'); listType = 'ol'; }
        out.push('<li>' + mdInline(esc(ol[1])) + '</li>');
        return;
      }
      if (!raw.trim()) { flushAll(); return; }
      para.push(mdInline(esc(raw)));
    });
    if (inCode && codeBuf.length) out.push('<pre><code>' + esc(codeBuf.join('\n')) + '</code></pre>');
    flushAll();
    return out.join('\n');
  }

  // 模块初始化
  $('reviewSub').textContent = '共 ' + fmt(COMMENTS.length) + ' 条评论 · 覆盖 ' + fmt(CS.files) + ' 个文件';
  if (!COMMENTS.length) {
    $('sevSec').style.display = 'none';
    $('cmSec').style.display = 'none';
    $('reviewSub').textContent = '源文件中未包含评论明细';
  }
  if (D.project_summary) {
    $('sumBody').innerHTML = mdToHtml(D.project_summary);
  } else {
    $('sumBody').innerHTML = '<div class="empty">源文件中未包含项目级评审总结</div>';
  }

  var SW = D.scan_warnings || [];
  $('warnSub').textContent = SW.length ? '共 ' + SW.length + ' 条告警（子任务执行异常，非代码问题）' : '';
  $('scanBody').innerHTML = SW.length ? SW.map(function (w) {
    return '<div class="swarn"><div class="f">' + esc(w.file || '—') + '</div>' +
      '<div class="m"><span class="tag k-other">' + esc(w.type || 'warning') + '</span>' + esc(w.message) + '</div></div>';
  }).join('') : '<div class="empty">无扫描告警</div>';

  // 侧边栏计数与页脚
  $('navComments').textContent = fmt(COMMENTS.length);
  $('navWarnings').textContent = fmt(SW.length);
  $('navCalls').textContent = fmt(DETAILS.length);
  $('brandSub').textContent = D.status || 'unknown';
  $('sideFoot').innerHTML = '模型 <b>' + esc((D.llm || {}).model || '—') + '</b><br>' +
    '耗时 <b>' + esc(S.elapsed || '—') + '</b>';

  renderSevGrid();
  renderCatList();

  $('cSev').innerHTML = '<option value="">全部严重度</option>' + SEV.map(function (s) {
    return '<option value="' + s.key + '">' + esc(sevNames[s.key] || s.key) + '（' + (BS[s.key] || 0) + '）</option>';
  }).join('');
  $('cCat').innerHTML = '<option value="">全部类别</option>' +
    Object.keys(BC).sort().map(function (k) {
      return '<option value="' + esc(k) + '">' + esc(k ? (catNames[k] || k) : '未分类') + '（' + BC[k] + '）</option>';
    }).join('');
  var dirCount = {};
  COMMENTS.forEach(function (c) { var k = topDir(c.path); dirCount[k] = (dirCount[k] || 0) + 1; });
  $('cPath').innerHTML = '<option value="">全部路径</option>' +
    Object.keys(dirCount).sort().map(function (k) {
      return '<option value="' + esc(k) + '">' + esc(k) + '（' + dirCount[k] + '）</option>';
    }).join('');

  function rebuildStFilter() {
    var counts = {};
    COMMENTS.forEach(function (r) {
      var s = STATUSES[r.id] || '__none__';
      counts[s] = (counts[s] || 0) + 1;
    });
    $('cSt').innerHTML = '<option value="">全部状态</option>' +
      '<option value="__none__"' + (cstate.st === '__none__' ? ' selected' : '') + '>未标注（' +
      (counts.__none__ || 0) + '）</option>' +
      STATUS_OPTS.concat(Object.keys(STATUSES).reduce(function (acc, k) {
        var v = STATUSES[k];
        if (v && STATUS_OPTS.indexOf(v) === -1 && acc.indexOf(v) === -1) acc.push(v);
        return acc;
      }, [])).map(function (s) {
        return '<option value="' + esc(s) + '"' + (cstate.st === s ? ' selected' : '') + '>' +
          esc(s) + '（' + (counts[s] || 0) + '）</option>';
      }).join('');
  }

  // 保存状态：本地立即生效 + POST 到服务端持久化
  function saveStatus(id, val) {
    if (val) STATUSES[id] = val; else delete STATUSES[id];
    var sel = document.querySelector('.st-sel[data-id="' + id + '"]');
    if (sel) sel.value = val;
    rebuildStFilter();
    var cCount0 = $('cCount').textContent;
    if (cstate.st) renderComments();   // 状态筛选激活时重渲染，保持列表准确
    else $('cCount').textContent = cCount0;
    var body = {statuses: {}};
    body.statuses[id] = val;
    postStatus(body, '保存状态');
  }

  // 保存备注
  function saveRemark(id, val) {
    val = (val || '').trim();
    if (val) REMARKS[id] = val; else delete REMARKS[id];
    var body = {remarks: {}};
    body.remarks[id] = val;
    postStatus(body, '保存备注');
  }

  function postStatus(body, what) {
    fetch('api/status?name=' + encodeURIComponent(REPORT), {method: 'POST',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (!j.ok) showSaveTip((what || '保存') + '失败：' + (j.error || '未知错误'), true);
      })
      .catch(function () { showSaveTip('保存失败：无法连接服务（--save 导出的静态页无法保存）', true); });
  }

  // 页面加载后实时拉取最新状态与备注（不依赖服务启动时嵌入的快照）
  fetch('api/status?name=' + encodeURIComponent(REPORT))
    .then(function (r) {
      if (r.status === 401) { location.href = '/login'; return null; }
      return r.json();
    })
    .then(function (j) {
      if (!j) return;
      var ns = pickMap(j, 'status'), nr = pickMap(j, 'remark');
      var ch = false;
      Object.keys(ns).forEach(function (k) { if (STATUSES[k] !== ns[k]) ch = true; });
      Object.keys(STATUSES).forEach(function (k) { if (!(k in ns)) ch = true; });
      Object.keys(nr).forEach(function (k) { if (REMARKS[k] !== nr[k]) ch = true; });
      Object.keys(REMARKS).forEach(function (k) { if (!(k in nr)) ch = true; });
      STATUSES = ns; REMARKS = nr;
      if (ch) { rebuildStFilter(); renderComments(); }
    })
    .catch(function () {});

  var tipTimer = null;
  function showSaveTip(text, isErr) {
    var t = $('saveTip');
    t.textContent = text;
    t.className = 'save-tip' + (isErr ? ' err' : '');
    t.style.opacity = 1;
    clearTimeout(tipTimer);
    tipTimer = setTimeout(function () { t.style.opacity = 0; }, 1800);
  }

  $('cbody').addEventListener('change', function (e) {
    var sel = e.target.closest('.st-sel');
    if (sel) {
      var id = sel.getAttribute('data-id');
      saveStatus(id, sel.value);
      showSaveTip(sel.value ? ('#' + id + ' 已标记为「' + sel.value + '」') : ('#' + id + ' 状态已清除'));
      return;
    }
    var ta = e.target.closest('.rk-in');
    if (ta) {
      var rid = ta.getAttribute('data-id');
      var val = ta.value.trim();
      if ((REMARKS[rid] || '') === val) return;
      saveRemark(rid, val);
      showSaveTip(val ? ('#' + rid + ' 备注已保存') : ('#' + rid + ' 备注已清除'));
    }
  });

  $('cbody').addEventListener('keydown', function (e) {
    if (e.target.closest('.rk-in') && e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      e.target.blur();
    }
  });

  // 当前登录账号 / 退出登录
  fetch('api/me').then(function (r) { return r.json(); }).then(function (j) {
    if (!j || !j.user) return;
    $('sideUser').innerHTML = '<span class="who" title="' + esc(j.user) + '">账号：' + esc(j.user) + '</span>' +
      '<button id="logoutBtn" title="退出登录">退出</button>';
    $('logoutBtn').addEventListener('click', function () {
      fetch('api/logout', {method: 'POST'}).then(function () { location.href = '/login'; });
    });
  }).catch(function () {});

  $('cSt').addEventListener('change', function (e) {
    cstate.st = e.target.value; cstate.page = 1; renderComments();
  });

  rebuildStFilter();

  $('sevGrid').addEventListener('click', function (e) {
    var box = e.target.closest('.sev-box');
    if (!box) return;
    var v = box.getAttribute('data-sev') || '';
    cstate.sev = (cstate.sev === v) ? '' : v;
    $('cSev').value = cstate.sev;
    cstate.page = 1;
    renderSevGrid();
    renderComments();
  });

  $('catList').addEventListener('click', function (e) {
    var item = e.target.closest('.cat-item');
    if (!item) return;
    var v = item.getAttribute('data-cat') || '';
    cstate.cat = (cstate.cat === v) ? '' : v;
    $('cCat').value = cstate.cat;
    cstate.page = 1;
    renderCatList();
    renderComments();
  });

  var cqTimer = null;
  $('cq').addEventListener('input', function (e) {
    clearTimeout(cqTimer);
    var v = e.target.value;
    cqTimer = setTimeout(function () { cstate.q = v; cstate.page = 1; renderComments(); }, 160);
  });
  $('cSev').addEventListener('change', function (e) {
    cstate.sev = e.target.value; cstate.page = 1; renderSevGrid(); renderComments();
  });
  $('cCat').addEventListener('change', function (e) {
    cstate.cat = e.target.value; cstate.page = 1; renderCatList(); renderComments();
  });
  $('cPath').addEventListener('change', function (e) {
    cstate.path = e.target.value; cstate.page = 1; renderComments();
  });
  $('cSize').addEventListener('change', function (e) {
    cstate.pageSize = parseInt(e.target.value, 10) || 50;
    cstate.page = 1; renderComments();
  });
  $('cReset').addEventListener('click', function () {
    cstate.q = ''; cstate.sev = ''; cstate.cat = ''; cstate.path = ''; cstate.st = '';
    cstate.page = 1; cstate.sortKey = 'id'; cstate.sortDir = 'asc';
    $('cq').value = ''; $('cSev').value = ''; $('cCat').value = ''; $('cPath').value = '';
    $('cSt').value = '';
    $('cSize').value = String(cstate.pageSize);
    renderSevGrid(); renderCatList(); renderComments();
  });

  document.querySelectorAll('.cm-table thead th[data-key]').forEach(function (th) {
    th.addEventListener('click', function () {
      var key = th.getAttribute('data-key');
      if (cstate.sortKey === key) {
        cstate.sortDir = cstate.sortDir === 'asc' ? 'desc' : 'asc';
      } else {
        cstate.sortKey = key;
        cstate.sortDir = 'asc';
      }
      renderComments();
    });
  });

  // 点击文件名：只看该文件的评论
  $('cbody').addEventListener('click', function (e) {
    var f = e.target.closest('.file');
    if (!f) return;
    cstate.q = f.getAttribute('data-path') || '';
    $('cq').value = cstate.q;
    cstate.page = 1;
    renderComments();
  });

  $('cFirst').addEventListener('click', function () { cstate.page = 1; renderComments(); });
  $('cPrev').addEventListener('click', function () { cstate.page -= 1; renderComments(); });
  $('cNext').addEventListener('click', function () { cstate.page += 1; renderComments(); });
  $('cLast').addEventListener('click', function () {
    cstate.page = Math.max(1, Math.ceil(cFiltered().length / cstate.pageSize)); renderComments();
  });

  $('cCsv').addEventListener('click', function () {
    var rows = cFiltered();
    var head = ['id', 'severity', 'category', 'path', 'start_line', 'end_line',
      'content', 'existing_code', 'suggestion_code', 'status', 'remark'];
    var lines = [head.join(',')];
    rows.forEach(function (r) {
      lines.push(head.map(function (k) {
        var v = k === 'status' ? (STATUSES[r.id] || '')
          : k === 'remark' ? (REMARKS[r.id] || '')
          : (r[k] == null ? '' : String(r[k]));
        v = v.replace(/"/g, '""');
        return /[",\n\r]/.test(v) ? '"' + v + '"' : v;
      }).join(','));
    });
    var blob = new Blob(['\ufeff' + lines.join('\r\n')], { type: 'text/csv;charset=utf-8' });
    var a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'review-comments.csv';
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 0);
  });

  renderComments();

  var summaryItems = [
    ['审查文件数', fmt(S.files_reviewed)],
    ['评论数', fmt(S.comments != null ? S.comments : COMMENTS.length)],
    ['严重 / 高', fmt(BS.critical) + ' / ' + fmt(BS.high)],
    ['评论涉及文件', fmt(CS.files)],
    ['总 tokens', fmtTok(S.total_tokens) + '<small> (' + fmt(S.total_tokens) + ')</small>'],
    ['输入 tokens', fmtTok(S.input_tokens)],
    ['输出 tokens', fmtTok(S.output_tokens)],
    ['缓存读取 tokens', fmtTok(S.cache_read_tokens)],
    ['工具调用总数', fmt(TC.total)],
    ['失败调用数', fmt(TC.failure)],
    ['耗时', S.elapsed || '—']
  ];
  $('summaryGrid').innerHTML = summaryItems.map(function (it) {
    return '<div class="stat"><div class="k">' + esc(it[0]) + '</div><div class="v">' + it[1] + '</div></div>';
  }).join('');

  /* ---------- 工具调用统计 ---------- */
  var byTool = TC.by_tool || {};
  var failByTool = TC.failure_by_tool || {};
  var toolKeys = Object.keys(byTool);
  Object.keys(failByTool).forEach(function (k) {
    if (toolKeys.indexOf(k) === -1) toolKeys.push(k);
  });
  toolKeys.sort(function (a, b) { return (byTool[b] || 0) - (byTool[a] || 0); });

  $('toolGrid').innerHTML = toolKeys.map(function (k) {
    var total = byTool[k] || 0;
    var fail = failByTool[k] || 0;
    var rate = total ? (fail / total * 100) : 0;
    var cls = /^(code_search|code_comment|file_read|file_find)$/.test(k) ? 't-' + k : 't-other';
    return '<div class="tool-box">' +
      '<div class="name"><span class="tag ' + cls + '">' + esc(k) + '</span></div>' +
      '<div class="nums">调用 <b>' + fmt(total) + '</b> · 失败 <b>' + fmt(fail) +
      '</b> · 失败率 <b>' + rate.toFixed(1) + '%</b></div>' +
      '<div class="bar"><i style="width:' + rate.toFixed(2) + '%;background:#dc2626"></i>' +
      '<i style="flex:1;background:#e5e7eb"></i></div>' +
      '</div>';
  }).join('');

  var hasSuccessData = D.has_success;
  var detailsNote = hasSuccessData
    ? '包含 ' + DETAILS.length + ' 条调用记录。'
    : '当前源文件仅提供失败调用记录（' + DETAILS.length + ' 条），未包含成功的调用明细。';
  $('toolNote').innerHTML = detailsNote +
    (TC.failure && DETAILS.length < TC.failure && !hasSuccessData ? ' 少于失败总数 ' + fmt(TC.failure) + ' 条。' : '');

  $('noteLine').textContent =
    '说明：调用明细来源于源文件中的记录。' +
    (!hasSuccessData ? '由于源 JSON 中未包含 success_details/all_details，此处只展示失败调用；' +
      '正常的 review 结果（评论 / 总结）见上方「Review 结果」模块。' : '');

  /* ---------- 下拉选项 ---------- */
  var toolNames = Array.from(new Set(DETAILS.map(function (d) { return d.tool_name; }))).sort();
  $('fTool').innerHTML = '<option value="">全部工具</option>' +
    toolNames.map(function (t) { return '<option value="' + esc(t) + '">' + esc(t) + '</option>'; }).join('');

  $('fCat').innerHTML = '<option value="">全部错误类型</option>' +
    Object.keys(CATS).map(function (c) {
      return '<option value="' + esc(c) + '">' + esc(CATS[c]) + '</option>';
    }).join('');

  /* ---------- 快捷 chips ---------- */
  var catCount = {};
  DETAILS.forEach(function (d) { catCount[d.cat] = (catCount[d.cat] || 0) + 1; });

  function renderChips() {
    var html = '<span class="chip' + (state.cat === '' ? ' active' : '') + '" data-cat="">' +
      '全部 <span class="cnt">' + DETAILS.length + '</span></span>';
    Object.keys(CATS).forEach(function (c) {
      if (!catCount[c]) return;
      html += '<span class="chip' + (state.cat === c ? ' active' : '') + '" data-cat="' + esc(c) + '">' +
        esc(CATS[c]) + ' <span class="cnt">' + catCount[c] + '</span></span>';
    });
    $('chips').innerHTML = html;
  }
  renderChips();

  $('chips').addEventListener('click', function (e) {
    var chip = e.target.closest('.chip');
    if (!chip) return;
    state.cat = chip.getAttribute('data-cat') || '';
    $('fCat').value = state.cat;
    state.page = 1;
    renderChips();
    render();
  });

  /* ---------- 过滤 / 排序 ---------- */
  function getFiltered() {
    var q = state.q.trim().toLowerCase();
    var rows = DETAILS;

    if (q) {
      rows = rows.filter(function (r) {
        return [r.tool_call_number, r.tool_name, r.file_path, r.arguments, r.error, r.catLabel, r.status]
          .join('\n').toLowerCase().indexOf(q) !== -1;
      });
    }
    if (state.status) rows = rows.filter(function (r) { return r.status === state.status; });
    if (state.tool) rows = rows.filter(function (r) { return r.tool_name === state.tool; });
    if (state.cat) rows = rows.filter(function (r) { return r.cat === state.cat; });
    if (state.path) {
      if (state.path === '__other__') {
        rows = rows.filter(function (r) {
          var p = r.file_path || '';
          return !(p.indexOf('lib_aarch64/') === 0 || p.indexOf('src/') === 0);
        });
      } else {
        rows = rows.filter(function (r) { return (r.file_path || '').indexOf(state.path) === 0; });
      }
    }

    var k = state.sortKey, dir = state.sortDir === 'asc' ? 1 : -1;
    return rows.slice().sort(function (a, b) {
      var x = a[k], y = b[k];
      if (k === 'tool_call_number') return ((x || 0) - (y || 0)) * dir;
      x = String(x == null ? '' : x).toLowerCase();
      y = String(y == null ? '' : y).toLowerCase();
      return x < y ? -dir : x > y ? dir : 0;
    });
  }

  /* ---------- 渲染表格 ---------- */
  var tbody = $('tbody');

  function render() {
    var rows = getFiltered();
    var total = rows.length;
    var size = state.pageSize;
    var pages = Math.max(1, Math.ceil(total / size));
    if (state.page > pages) state.page = pages;
    if (state.page < 1) state.page = 1;

    var start = (state.page - 1) * size;
    var pageRows = rows.slice(start, start + size);

    tbody.innerHTML = pageRows.map(function (r) {
      var args = r.arguments == null ? '' : String(r.arguments);
      var isLong = args.length > 70;
      var argsCell = isLong
        ? '<span class="short">' + hl(args.slice(0, 70) + '…', state.q) + '</span>' +
          '<span class="full">' + hl(args, state.q) + '</span>'
        : hl(args, state.q);

      var toolCls = /^(code_search|code_comment|file_read|file_find)$/.test(r.tool_name)
        ? 't-' + r.tool_name : 't-other';

      var statusCls = r.status === 'success' ? 'c-success' : 'c-other';
      var statusLabel = r.status === 'success' ? '成功' : (r.status === 'failed' ? '失败' : r.status);

      var catCls = 'c-' + (r.cat || 'other');
      var catLabel = r.catLabel || '';

      return '<tr>' +
        '<td class="num">' + esc(r.tool_call_number) + '</td>' +
        '<td><span class="tag ' + statusCls + '">' + esc(statusLabel) + '</span></td>' +
        '<td><span class="tag ' + toolCls + '">' + esc(r.tool_name) + '</span></td>' +
        '<td class="path">' + hl(r.file_path || '', state.q) + '</td>' +
        '<td class="args">' + argsCell + '</td>' +
        '<td class="err">' + hl(r.error || '', state.q) + '</td>' +
        '<td><span class="tag ' + catCls + '">' + esc(catLabel) + '</span></td>' +
        '</tr>';
    }).join('');

    $('empty').style.display = total === 0 ? 'block' : 'none';

    $('pageInfo').textContent = total === 0 ? '共 0 条'
      : '共 ' + total + ' 条，第 ' + start + '–' + (start + pageRows.length - 1) + ' 条';
    $('pageNow').textContent = state.page + ' / ' + pages;

    $('btnFirst').disabled = $('btnPrev').disabled = state.page <= 1;
    $('btnNext').disabled = $('btnLast').disabled = state.page >= pages;

    document.querySelectorAll('thead th[data-key]').forEach(function (th) {
      var arrow = th.querySelector('.arrow');
      if (th.getAttribute('data-key') === state.sortKey) {
        arrow.textContent = state.sortDir === 'asc' ? '▲' : '▼';
      } else {
        arrow.textContent = '';
      }
    });
  }

  /* ---------- 事件绑定 ---------- */
  var qTimer = null;
  $('q').addEventListener('input', function (e) {
    clearTimeout(qTimer);
    var v = e.target.value;
    qTimer = setTimeout(function () {
      state.q = v;
      state.page = 1;
      render();
    }, 160);
  });

  $('fStatus').addEventListener('change', function (e) {
    state.status = e.target.value; state.page = 1; render();
  });
  $('fTool').addEventListener('change', function (e) {
    state.tool = e.target.value; state.page = 1; render();
  });
  $('fCat').addEventListener('change', function (e) {
    state.cat = e.target.value; state.page = 1; renderChips(); render();
  });
  $('fPath').addEventListener('change', function (e) {
    state.path = e.target.value; state.page = 1; render();
  });
  $('fSize').addEventListener('change', function (e) {
    state.pageSize = parseInt(e.target.value, 10) || 50;
    state.page = 1; render();
  });

  $('btnReset').addEventListener('click', function () {
    state.q = ''; state.status = ''; state.tool = ''; state.cat = ''; state.path = '';
    state.page = 1; state.sortKey = 'tool_call_number'; state.sortDir = 'asc';
    $('q').value = ''; $('fStatus').value = ''; $('fTool').value = ''; $('fCat').value = '';
    $('fPath').value = ''; $('fSize').value = String(state.pageSize);
    renderChips(); render();
  });

  document.querySelectorAll('thead th[data-key]').forEach(function (th) {
    th.addEventListener('click', function () {
      var key = th.getAttribute('data-key');
      if (state.sortKey === key) {
        state.sortDir = state.sortDir === 'asc' ? 'desc' : 'asc';
      } else {
        state.sortKey = key;
        state.sortDir = 'asc';
      }
      render();
    });
  });

  tbody.addEventListener('click', function (e) {
    var td = e.target.closest('td.args');
    if (!td) return;
    if (td.querySelector('.full')) td.classList.toggle('expanded');
  });

  $('btnFirst').addEventListener('click', function () { state.page = 1; render(); });
  $('btnPrev').addEventListener('click', function () { state.page -= 1; render(); });
  $('btnNext').addEventListener('click', function () { state.page += 1; render(); });
  $('btnLast').addEventListener('click', function () {
    state.page = Math.max(1, Math.ceil(getFiltered().length / state.pageSize)); render();
  });

  /* ---------- 导出 CSV ---------- */
  $('btnCsv').addEventListener('click', function () {
    var rows = getFiltered();
    var head = ['tool_call_number', 'status', 'tool_name', 'file_path', 'arguments', 'error', 'catLabel'];
    var lines = [head.join(',')];
    rows.forEach(function (r) {
      lines.push(head.map(function (k) {
        var v = r[k] == null ? '' : String(r[k]);
        v = v.replace(/"/g, '""');
        return /[",\n\r]/.test(v) ? '"' + v + '"' : v;
      }).join(','));
    });
    var blob = new Blob(['\ufeff' + lines.join('\r\n')], { type: 'text/csv;charset=utf-8' });
    var a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'review-details.csv';
    document.body.appendChild(a);
    a.click();
    setTimeout(function () {
      URL.revokeObjectURL(a.href);
      a.remove();
    }, 0);
  });

  render();
})();
</script>
</body>
</html>
'''


LOGIN_TEMPLATE = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>登录 · 代码审查报告</title>
<style>
  *{box-sizing:border-box}
  body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
    background:linear-gradient(135deg,#0f172a 0%,#1e293b 55%,#1d4ed8 100%);
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
    color:#1f2937;padding:20px}
  .login-card{width:100%;max-width:380px;background:#fff;border-radius:16px;padding:32px 30px 28px;
    box-shadow:0 24px 60px rgba(0,0,0,.35)}
  .logo{width:44px;height:44px;border-radius:12px;background:#2563eb;color:#fff;display:flex;
    align-items:center;justify-content:center;font-size:20px;font-weight:700;margin-bottom:16px}
  h1{margin:0 0 4px;font-size:20px}
  .sub{color:#6b7280;font-size:13px;margin:0 0 22px}
  label{display:block;font-size:12.5px;color:#4b5563;margin:0 0 6px;font-weight:600}
  input{width:100%;padding:10px 12px;font-size:14px;border:1px solid #d1d5db;border-radius:9px;
    outline:none;transition:.15s}
  input:focus{border-color:#2563eb;box-shadow:0 0 0 3px rgba(37,99,235,.15)}
  button{width:100%;margin-top:18px;padding:10px 12px;font-size:14px;font-weight:600;border:none;
    border-radius:9px;background:#2563eb;color:#fff;cursor:pointer;transition:.15s}
  button:hover{background:#1d4ed8}
  button:disabled{opacity:.6;cursor:not-allowed}
  .err{color:#dc2626;font-size:12.5px;margin-top:10px;min-height:18px}
  .tip{margin-top:18px;padding-top:14px;border-top:1px solid #e5e7eb;color:#9ca3af;font-size:12px;line-height:1.6}
</style>
</head>
<body>
<form class="login-card" id="loginForm">
  <div class="logo">审</div>
  <h1>代码审查报告</h1>
  <p class="sub">请登录后查看评审结果与标注状态</p>
  <label for="user">账号名称</label>
  <input id="user" name="user" placeholder="例如：张三 / zhangsan" maxlength="32" autocomplete="username" autofocus required>
  <button type="submit" id="loginBtn">登录</button>
  <div class="err" id="err"></div>
  <div class="tip">登录账号会记录在 xxx_status.json 中，用于区分标注人。</div>
</form>
<script>
(function () {
  var form = document.getElementById('loginForm');
  form.addEventListener('submit', function (e) {
    e.preventDefault();
    var user = document.getElementById('user').value.trim();
    if (!user) return;
    var btn = document.getElementById('loginBtn');
    document.getElementById('err').textContent = '';
    btn.disabled = true;
    fetch('api/login', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({user: user})})
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (j && j.ok) { location.href = '/'; return; }
        throw new Error((j && j.error) || '登录失败');
      })
      .catch(function (err) {
        document.getElementById('err').textContent = err.message || '登录失败';
        btn.disabled = false;
      });
  });
})();
</script>
</body>
</html>
'''


# --------------------------------------------------------------------------
# 四、组装输出 & Web 服务
# --------------------------------------------------------------------------

PAGE_HTML = ''


def build_html(report: dict, warnings, title: str) -> str:
    report['__truncated'] = bool(warnings)
    payload = json.dumps(report, ensure_ascii=False, separators=(',', ':'))
    payload = payload.replace('</', '<\\/')

    warn_html = ''
    if warnings:
        lis = ''.join('<li>%s</li>' % html.escape(w) for w in warnings)
        warn_html = ('<div class="warn"><b>解析提示</b><ul>%s</ul></div>' % lis)

    return (HTML_TEMPLATE
            .replace('__TITLE__', html.escape(title))
            .replace('__WARN__', warn_html)
            .replace('__DATA__', payload))


def _lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return '127.0.0.1'


# ---------- 多报告管理 ----------
# 扫描脚本同目录的 *.json（排除 *_status.json），页面可切换；每个报告的状态存于 <名>_status.json
BASE_DIR = Path(__file__).resolve().parent
REPORTS = {}          # {报告名: {'html': 页面, 'statuses': {id: 状态}}}
DEFAULT_REPORT = None


def status_path(name: str) -> Path:
    return BASE_DIR / (name + '_status.json')


def list_reports() -> list:
    """脚本目录下所有疑似审查报告的 JSON 文件名（不含 _status.json）。"""
    out = []
    for f in sorted(BASE_DIR.glob('*.json')):
        if f.name.endswith('_status.json'):
            continue
        if f.stem in REPORTS or looks_like_report(f):
            out.append(f.stem)
        else:
            print('提示        : 跳过非报告 JSON: %s' % f.name)
    return out


def looks_like_report(f: Path) -> bool:
    """轻量判断是否为审查报告 JSON（含 comments/tool_calls/summary 之一）。"""
    try:
        head = f.read_text(encoding='utf-8', errors='replace')[:4096]
    except OSError:
        return False
    return ('"comments"' in head or '"tool_calls"' in head
            or '"summary"' in head or '"project_summary"' in head)


def get_report_html(name: str) -> str:
    """按需构建（并缓存）指定报告的页面；不存在抛 KeyError。"""
    html_page = REPORTS.get(name, {}).get('html')
    if html_page:
        return html_page
    f = BASE_DIR / (name + '.json')
    if not f.is_file():
        raise KeyError(name)
    text = f.read_text(encoding='utf-8', errors='replace')
    report, warns = load_report(text)
    report = normalize(report)
    status_data = load_status_file(name)
    report['entries'] = status_data
    report['report_name'] = name
    report['report_list'] = list_reports()
    title = '代码审查报告 · %s' % (report.get('status') or name)
    REPORTS[name] = {'html': build_html(report, warns, title),
                     'status_data': status_data, 'warnings': warns}
    return REPORTS[name]['html']


def _norm_entries(data) -> dict:
    """统一为合并结构：{id: {'status': {value, by}, 'remark': {value, by}}}。
    兼容历史格式：{id: 状态}、带 account + statuses/remarks 的格式。"""
    entries = {}

    def put(cid, kind, txt, by):
        txt = str(txt or '').strip()
        if not txt:
            return
        entries.setdefault(str(cid), {})[kind] = {
            'value': txt, 'by': str(by or '').strip()}

    if not isinstance(data, dict):
        return entries

    if 'statuses' in data or 'remarks' in data or 'account' in data:
        acc = str(data.get('account') or '').strip()
        for kind, key in (('status', 'statuses'), ('remark', 'remarks')):
            src = data.get(key)
            if not isinstance(src, dict):
                continue
            for cid, v in src.items():
                if isinstance(v, dict):
                    put(cid, kind, v.get('value'), v.get('by') or acc)
                else:
                    put(cid, kind, v, acc)
        return entries

    for cid, v in data.items():
        if isinstance(v, dict) and ('status' in v or 'remark' in v):
            for kind in ('status', 'remark'):
                item = v.get(kind)
                if isinstance(item, dict):
                    put(cid, kind, item.get('value'), item.get('by'))
                else:
                    put(cid, kind, item, '')
        else:
            put(cid, 'status', v, '')
    return entries


def load_status_file(name: str) -> dict:
    """读取 <name>_status.json，返回合并结构 {id: {'status': {...}, 'remark': {...}}}。"""
    p = status_path(name)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        print('提示        : 状态文件 %s 解析失败，忽略已保存状态' % p.name)
        return {}
    return _norm_entries(data)


def load_statuses(name: str) -> dict:
    rep = REPORTS.get(name)
    if rep and 'status_data' in rep:
        return {k: dict(v) for k, v in rep['status_data'].items()}
    return load_status_file(name)


def save_statuses(name: str, data: dict, account: str = '') -> None:
    """合并保存：每个 id 一条记录，包含 status / remark 及各自修改人 by。"""
    rep = REPORTS.get(name)
    if rep is None:
        rep = REPORTS[name] = {'html': None}
    entries = rep.setdefault('status_data', load_status_file(name))

    def set_field(cid, kind, raw):
        if isinstance(raw, dict):
            txt = str(raw.get('value') or '').strip()
        elif isinstance(raw, str):
            txt = raw.strip()
        else:
            txt = ''
        cid = str(cid)
        item = entries.setdefault(cid, {})
        if txt:
            item[kind] = {'value': txt, 'by': account}
        else:
            item.pop(kind, None)
        if not item:
            entries.pop(cid, None)

    if isinstance(data.get('entries'), dict):
        for cid, fields in data['entries'].items():
            if isinstance(fields, dict):
                if 'status' in fields:
                    set_field(cid, 'status', fields['status'])
                if 'remark' in fields:
                    set_field(cid, 'remark', fields['remark'])
    else:
        if isinstance(data.get('statuses'), dict):
            for cid, v in data['statuses'].items():
                set_field(cid, 'status', v)
        if isinstance(data.get('remarks'), dict):
            for cid, v in data['remarks'].items():
                set_field(cid, 'remark', v)
        if 'statuses' not in data and 'remarks' not in data:
            for cid, v in data.items():
                if isinstance(v, (str, dict)):
                    set_field(cid, 'status', v)

    status_path(name).write_text(json.dumps(entries, ensure_ascii=False, indent=1),
                                  encoding='utf-8')


class _Handler(BaseHTTPRequestHandler):
    """登录后访问报表；GET/POST /api/status 读写评论状态与备注。"""

    def _user(self) -> str:
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get('Cookie') or '')
        except Exception:
            return ''
        if 'review_user' not in cookie:
            return ''
        return urllib.parse.unquote(cookie['review_user'].value or '').strip()

    def _read_json_body(self):
        try:
            length = int(self.headers.get('Content-Length') or 0)
            return json.loads(self.rfile.read(length).decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            return None

    def _send_bytes(self, body: bytes, ctype: str, code: int = 200, headers=None):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj, code=200, headers=None):
        self._send_bytes(json.dumps(obj, ensure_ascii=False).encode('utf-8'),
                         'application/json; charset=utf-8', code, headers)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        name = (query.get('name') or [DEFAULT_REPORT])[0]
        user = self._user()
        if path in ('/login', '/login.html'):
            self._send_bytes(LOGIN_TEMPLATE.encode('utf-8'), 'text/html; charset=utf-8')
            return
        if path in ('/', '/index.html'):
            if not user:
                self._send_bytes(LOGIN_TEMPLATE.encode('utf-8'), 'text/html; charset=utf-8')
                return
            try:
                self._send_bytes(get_report_html(name).encode('utf-8'),
                                 'text/html; charset=utf-8')
            except KeyError:
                self._send_json({'error': '报告不存在: %s' % name}, 404)
            return
        if path.startswith('/api/') and not user:
            self._send_json({'ok': False, 'error': '未登录'}, 401)
            return
        if path == '/api/me':
            self._send_json({'user': user, 'default': DEFAULT_REPORT})
        elif path == '/api/reports':
            self._send_json({'default': DEFAULT_REPORT, 'reports': list_reports()})
        elif path == '/api/report':
            try:
                self._send_bytes(get_report_html(name).encode('utf-8'),
                                 'text/html; charset=utf-8')
            except KeyError:
                self._send_json({'error': '报告不存在: %s' % name}, 404)
        elif path == '/api/status':
            self._send_json(load_statuses(name))
        else:
            self.send_error(404, 'Not Found')

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path == '/api/login':
            data = self._read_json_body()
            user = str(data.get('user') or '').strip() if isinstance(data, dict) else ''
            if not user:
                self._send_json({'ok': False, 'error': '请输入账号名称'}, 400)
                return
            cookie = 'review_user=%s; Path=/; Max-Age=%d; SameSite=Lax' % (
                urllib.parse.quote(user), 7 * 24 * 3600)
            self._send_json({'ok': True, 'user': user}, headers={'Set-Cookie': cookie})
            return
        if path == '/api/logout':
            self._send_json({'ok': True},
                            headers={'Set-Cookie': 'review_user=; Path=/; Max-Age=0; SameSite=Lax'})
            return
        user = self._user()
        if not user:
            self._send_json({'ok': False, 'error': '未登录'}, 401)
            return
        name = (query.get('name') or [DEFAULT_REPORT])[0]
        if path != '/api/status':
            self.send_error(404, 'Not Found')
            return
        status_data = self._read_json_body()
        if status_data is None:
            self._send_json({'ok': False, 'error': '请求体不是合法 JSON'}, 400)
            return
        if not isinstance(status_data, dict):
            self._send_json({'ok': False, 'error': '需要 JSON 对象'}, 400)
            return
        if 'statuses' not in status_data and 'remarks' not in status_data:
            status_data = {'statuses': status_data}   # 兼容旧客户端
        try:
            save_statuses(name, status_data, user)
        except OSError as exc:
            self._send_json({'ok': False, 'error': str(exc)}, 500)
            return
        self._send_json({'ok': True, 'account': user})

    def log_message(self, fmt, *args):
        sys.stderr.write('[http] %s\n' % (fmt % args))


def serve(default_name: str, host: str, port: int) -> None:
    global DEFAULT_REPORT
    DEFAULT_REPORT = default_name
    # 启动时构建默认报告，其余按需懒加载
    get_report_html(default_name)
    try:
        httpd = ThreadingHTTPServer((host, port), _Handler)
    except OSError as exc:
        raise SystemExit(
            '无法监听 %s:%s（%s），端口可能被占用或系统保留，'
            '请换一个端口重试，例如: python convert_report.py -p 9000'
            % (host, port, exc))
    lan_ip = _lan_ip()
    print('Web 服务已启动:')
    print('  本机访问   : http://127.0.0.1:%d' % httpd.server_port)
    if host in ('0.0.0.0', '::'):
        print('  局域网访问 : http://%s:%d' % (lan_ip, httpd.server_port))
    print('  （Ctrl+C 停止）')
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('\n已停止。')
    finally:
        httpd.server_close()


def build_standalone(input_path: Path, out_path: Path, title) -> None:
    """--save 模式：从指定 JSON 导出单文件 HTML。"""
    text = input_path.read_text(encoding='utf-8', errors='replace')
    report, warnings = load_report(text)
    report = normalize(report)
    report['entries'] = load_status_file(input_path.stem)
    status = report.get('status') or 'unknown'
    page_title = title or ('代码审查报告 · %s' % status)
    if warnings:
        print('容错提示    :')
        for w in warnings:
            print('  - %s' % w)
    out_path.write_text(build_html(report, warnings, page_title), encoding='utf-8')
    print('已导出      : %s' % out_path)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description='加载代码审查 JSON 并提供 Web 服务（左侧菜单分主题浏览，页面可切换报告）')
    ap.add_argument('input', nargs='?', default=str(Path(__file__).with_name('trunk.json')),
                    help='默认报告 JSON 路径（默认：脚本同目录的 trunk.json）')
    ap.add_argument('-p', '--port', type=int, default=8080, help='监听端口（默认 8080）')
    ap.add_argument('--host', default='0.0.0.0', help='监听地址（默认 0.0.0.0）')
    ap.add_argument('--save', metavar='FILE', default=None,
                    help='同时导出单文件 HTML 到指定路径后退出（不启动服务）')
    ap.add_argument('--title', default=None, help='页面标题（默认根据 status 生成）')
    args = ap.parse_args(argv)

    p = Path(args.input)
    if not p.is_file():
        ap.error('输入文件不存在: %s' % p)

    if args.save:
        build_standalone(p, Path(args.save), args.title)
        return

    serve(p.stem, args.host, args.port)


if __name__ == '__main__':
    main()


if __name__ == '__main__':
    main()