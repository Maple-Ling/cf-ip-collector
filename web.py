#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""web — cf-ip-collector 状态页面 + 配置管理 + 手动执行（零依赖，仅标准库）

启动:
    python3 web.py                # 默认 0.0.0.0:33336
    python3 web.py --port 8080

功能:
    - 查看当前节点（IP/端口/延迟/速度/评分）
    - 修改阈值（速度门槛、延迟门槛、输出数量、并发等）
    - 修改定时执行时间（写 crontab）
    - 手动触发一次执行
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PORT = 33336
CONFIG_PATH = os.path.join(HERE, "config.json")
PYTHON = "/usr/bin/python3"

# 运行状态（内存）
RUN_STATE = {"running": False, "started": None, "last_rc": None, "log": ""}
RUN_LOCK = threading.Lock()

# 可在线修改的配置项（白名单 + 校验）
EDITABLE = {
    "min_speed_mbps": (float, 0.1, 10000.0),
    "max_latency_ms": (int, 10, 5000),
    "top_n": (int, 1, 50),
    "max_speed_tests": (int, 1, 1000),
    "speed_batch_size": (int, 1, 200),
    "speed_max_rounds": (int, 1, 20),
    "retest_rounds": (int, 0, 10),
    "speed_test_bytes": (int, 1000000, 200000000),
    "speed_test_timeout": (int, 3, 120),
    "latency_concurrency": (int, 1, 256),
    "speed_concurrency": (int, 1, 64),
}


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, CONFIG_PATH)


def read_text(path, limit=None):
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            data = fh.read()
        return data[:limit] if limit else data
    except OSError:
        return ""


def parse_nodes(text):
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^(\d{1,3}(?:\.\d{1,3}){3}):(\d+)(?:#(.*))?$", line)
        if m:
            out.append((m.group(1), m.group(2), (m.group(3) or "").strip()))
    return out


def parse_latest(text):
    rows = []
    for line in text.splitlines():
        m = re.match(r"^(\d+)\s+(\d{1,3}(?:\.\d{1,3}){3})\s+(\d+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*$", line)
        if m:
            rows.append({
                "rank": m.group(1), "ip": m.group(2), "port": m.group(3),
                "latency": float(m.group(4)), "speed": float(m.group(5)),
                "score": float(m.group(6)),
            })
    return rows


def parse_latest_meta(text):
    meta = {}
    for line in text.splitlines():
        if ":" in line and not line.strip().startswith(("-", "#")):
            k, _, v = line.partition(":")
            k = k.strip()
            if k in ("运行时间", "耗时", "候选", "输出"):
                meta[k] = v.strip()
    return meta


# ---------------- 定时任务 ----------------

def get_cron_time():
    """读取 crontab 中 run_daily.sh 的执行时间 -> "HH:MM" """
    try:
        out = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
        for line in out.stdout.splitlines():
            if "run_daily.sh" in line and not line.strip().startswith("#"):
                parts = line.split()
                if len(parts) >= 5 and parts[0].isdigit() and parts[1].isdigit():
                    return "{:02d}:{:02d}".format(int(parts[1]), int(parts[0]))
    except Exception:
        pass
    return ""


def set_cron_time(hhmm):
    """把 crontab 中 run_daily.sh 的时间改为 hhmm（保留其他条目）"""
    m = re.match(r"^(\d{1,2}):(\d{2})$", hhmm.strip())
    if not m:
        raise ValueError("时间格式应为 HH:MM")
    h, mi = int(m.group(1)), int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        raise ValueError("时间超出范围")

    script = os.path.join(HERE, "run_daily.sh")
    newline = "{} {} * * * {}".format(mi, h, script)

    try:
        cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
        lines = cur.stdout.splitlines() if cur.returncode == 0 else []
    except Exception:
        lines = []

    out, replaced = [], False
    for line in lines:
        if "run_daily.sh" in line and not line.strip().startswith("#"):
            if not replaced:
                out.append(newline)
                replaced = True
            continue
        out.append(line)
    if not replaced:
        out.append(newline)

    p = subprocess.run(["crontab", "-"], input="\n".join(out) + "\n",
                       text=True, capture_output=True, timeout=10)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or "写入 crontab 失败")
    return newline


# ---------------- 手动执行 ----------------

def _run_job():
    with RUN_LOCK:
        RUN_STATE["running"] = True
        RUN_STATE["started"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        RUN_STATE["log"] = ""
    try:
        script = os.path.join(HERE, "run_daily.sh")
        p = subprocess.run(["/bin/bash", script], capture_output=True, text=True, timeout=1800)
        with RUN_LOCK:
            RUN_STATE["last_rc"] = p.returncode
            RUN_STATE["log"] = (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        with RUN_LOCK:
            RUN_STATE["last_rc"] = -1
            RUN_STATE["log"] = "执行超时（30 分钟）"
    except Exception as exc:
        with RUN_LOCK:
            RUN_STATE["last_rc"] = -1
            RUN_STATE["log"] = "执行失败: {}".format(exc)
    finally:
        with RUN_LOCK:
            RUN_STATE["running"] = False


def start_job():
    with RUN_LOCK:
        if RUN_STATE["running"]:
            return False
    threading.Thread(target=_run_job, daemon=True).start()
    return True


# ---------------- 页面 ----------------


def build_html(msg=""):
    cfg = load_config()
    best = read_text(os.path.join(HERE, cfg.get("output_file", "best_ips.txt")))
    latest = read_text(os.path.join(HERE, cfg.get("result_file", "logs/latest.txt")))
    pool = read_text(os.path.join(HERE, cfg.get("history_pool_file", "logs/history_pool.txt")))

    rows = parse_latest(latest)
    meta = parse_latest_meta(latest)
    nodes = parse_nodes(best)
    pool_n = len(parse_nodes(pool))

    log_tail = "\n".join(read_text(os.path.join(HERE, cfg.get("log_file", "logs/run.log"))).splitlines()[-30:])
    cron_time = get_cron_time()

    with RUN_LOCK:
        running = RUN_STATE["running"]
        started = RUN_STATE["started"] or "-"
        last_rc = RUN_STATE["last_rc"]

    def esc(s):
        return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    node_rows = ""
    if rows:
        for r in rows:
            node_rows += (
                "<tr><td>{rank}</td><td class='mono'>{ip}</td><td>{port}</td>"
                "<td class='num'>{latency:.1f}</td><td class='num'>{speed:.2f}</td>"
                "<td class='num'>{score:.3f}</td></tr>"
            ).format(**r)
    else:
        node_rows = "<tr><td colspan='6' class='empty'>暂无数据（等待首次运行）</td></tr>"

    copy_text = "\n".join("{}:{}#{}".format(ip, p, sp) for ip, p, sp in nodes) or "暂无节点"

    status_html = ('<span class="badge run">执行中…</span>' if running
                   else '<span class="badge">空闲</span>')
    msg_html = ('<div class="msg">' + esc(msg) + '</div>') if msg else ""
    run_disabled = "disabled" if running else ""
    rc_txt = ("（上次退出码 {}）".format(last_rc) if last_rc is not None else "")

    def cfg_input(key, label, step="1"):
        t, lo, hi = EDITABLE[key]
        val = cfg.get(key, "")
        return ('<label class="field"><span>' + label + '</span>'
                '<input type="number" name="' + key + '" value="' + str(val) +
                '" min="' + str(lo) + '" max="' + str(hi) + '" step="' + step + '">'
                '</label>')

    inputs = "".join([
        cfg_input("min_speed_mbps", "速度门槛 MB/s", "0.1"),
        cfg_input("max_latency_ms", "延迟门槛 ms"),
        cfg_input("top_n", "输出节点数"),
        cfg_input("max_speed_tests", "最多测速数"),
        cfg_input("speed_batch_size", "每批测速数"),
        cfg_input("speed_max_rounds", "最多批次"),
        cfg_input("retest_rounds", "复测次数"),
        cfg_input("speed_test_bytes", "测速文件字节"),
        cfg_input("speed_test_timeout", "测速超时 秒"),
        cfg_input("latency_concurrency", "延迟并发"),
        cfg_input("speed_concurrency", "测速并发"),
    ])

    css = """
*{box-sizing:border-box}
body{margin:0 auto;padding:16px;max-width:980px;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
     background:#0f1115;color:#e6e6e6;line-height:1.5}
h1{font-size:19px;margin:0 0 14px;color:#fff;font-weight:600}
h2{font-size:13px;margin:22px 0 10px;color:#8ab4f8;font-weight:600;
   text-transform:uppercase;letter-spacing:.5px}
.card{background:#181b21;border:1px solid #262b33;border-radius:10px;padding:14px;margin-bottom:14px}
.meta{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px}
.meta div{font-size:13px}
.meta .k{color:#8b93a1;font-size:11px;display:block;margin-bottom:2px}
.meta .v{color:#fff;font-weight:600}
table{width:100%;border-collapse:collapse;font-size:13px}
th{text-align:left;padding:8px 6px;color:#8b93a1;font-size:11px;font-weight:600;
   border-bottom:1px solid #262b33;text-transform:uppercase}
td{padding:8px 6px;border-bottom:1px solid #1f242c}
tr:last-child td{border-bottom:none}
.num{text-align:right;font-variant-numeric:tabular-nums}
.mono{font-family:ui-monospace,Menlo,Consolas,monospace;color:#7ee787}
.empty{text-align:center;color:#6b7280;padding:24px}
pre{background:#0b0d11;border:1px solid #262b33;border-radius:8px;padding:12px;
    overflow-x:auto;font-size:12px;color:#9aa4b2;margin:0;max-height:300px}
button{background:#2563eb;color:#fff;border:none;padding:9px 18px;border-radius:7px;
       font-size:13px;cursor:pointer;font-weight:500}
button:active{background:#1d4ed8}
button:disabled{background:#374151;color:#9ca3af;cursor:not-allowed}
.badge{display:inline-block;padding:2px 9px;border-radius:10px;font-size:11px;
       background:#1e3a2f;color:#4ade80;font-weight:600;margin-left:6px}
.badge.run{background:#3b2f1e;color:#fbbf24}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px}
.field{display:flex;flex-direction:column;gap:4px;font-size:12px;color:#8b93a1}
.field input{background:#0b0d11;border:1px solid #2b313b;border-radius:6px;
             padding:7px 9px;color:#e6e6e6;font-size:13px;width:100%}
.field input:focus{outline:none;border-color:#2563eb}
.msg{padding:10px 14px;border-radius:8px;margin-bottom:14px;font-size:13px;
     background:#1e3a2f;color:#4ade80;border:1px solid #2a5a3f}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.hint{font-size:11px;color:#6b7280;margin-top:6px}
"""

    js = """
function copyNodes(){
  var t=document.getElementById('copybox').innerText;
  navigator.clipboard.writeText(t).then(function(){
    var b=document.querySelector('#copybtn');var o=b.innerText;
    b.innerText='已复制';setTimeout(function(){b.innerText=o;},1200);
  });
}
"""

    html = []
    html.append('<!DOCTYPE html>\n<html lang="zh-CN"><head>')
    html.append('<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">')
    html.append('<title>CF 优选 IP 控制台</title>')
    html.append('<style>' + css + '</style></head><body>')
    html.append('<h1>CF 优选 IP 控制台 ' + status_html + '</h1>')
    html.append(msg_html)
    html.append('<div class="card"><div class="meta">')
    html.append('<div><span class="k">上次运行</span><span class="v">' + esc(meta.get("运行时间", "-")) + '</span></div>')
    html.append('<div><span class="k">耗时</span><span class="v">' + esc(meta.get("耗时", "-")) + '</span></div>')
    html.append('<div><span class="k">候选 IP</span><span class="v">' + esc(meta.get("候选", "-")) + '</span></div>')
    html.append('<div><span class="k">输出节点</span><span class="v">' + esc(meta.get("输出", "-")) + '</span></div>')
    html.append('<div><span class="k">历史高分池</span><span class="v">' + str(pool_n) + ' 个</span></div>')
    html.append('<div><span class="k">定时执行</span><span class="v">' + esc(cron_time or "未设置") + '</span></div>')
    html.append('</div></div>')

    html.append('<h2>手动执行</h2><div class="card"><div class="row">')
    html.append('<form method="post" action="/run" style="margin:0">')
    html.append('<button type="submit" ' + run_disabled + '>立即执行一次</button></form>')
    html.append('<span class="hint">开始时间：' + esc(started) + ' ' + esc(rc_txt) + '</span>')
    html.append('</div></div>')

    html.append('<h2>阈值设置</h2><div class="card">')
    html.append('<form method="post" action="/save"><div class="grid">' + inputs + '</div>')
    html.append('<div class="row" style="margin-top:14px"><button type="submit">保存阈值</button>')
    html.append('<span class="hint">修改后下次执行生效，无需重启</span></div></form></div>')

    html.append('<h2>定时执行时间</h2><div class="card">')
    html.append('<form method="post" action="/cron"><div class="row">')
    html.append('<label class="field" style="max-width:170px"><span>每天执行时间</span>')
    html.append('<input type="time" name="time" value="' + esc(cron_time) + '"></label>')
    html.append('<button type="submit" style="align-self:flex-end">保存时间</button></div>')
    html.append('<div class="hint">写入系统 crontab，仅修改本项目条目，不影响其他任务</div></form></div>')

    html.append('<h2>当前生效节点</h2><div class="card"><table>')
    html.append('<thead><tr><th>#</th><th>IP</th><th>端口</th><th class="num">延迟 ms</th>')
    html.append('<th class="num">速度 MB/s</th><th class="num">评分</th></tr></thead>')
    html.append('<tbody>' + node_rows + '</tbody></table></div>')

    html.append('<h2>一键复制</h2><div class="card">')
    html.append('<button id="copybtn" onclick="copyNodes()">复制节点列表</button>')
    html.append('<pre id="copybox">' + esc(copy_text) + '</pre></div>')

    html.append('<h2>最近日志</h2><div class="card"><pre>')
    html.append(esc(log_tail) if log_tail else "暂无日志")
    html.append('</pre></div>')
    html.append('<script>' + js + '</script>')
    html.append('</body></html>')
    return "\n".join(html)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path not in ("/", "/index.html"):
            self._send(404, "not found", "text/plain; charset=utf-8")
            return
        qs = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
        msg = qs.get("msg", [""])[0]
        try:
            self._send(200, build_html(msg))
        except Exception as exc:  # noqa: BLE001
            self._send(500, "<h1>渲染失败</h1><pre>{}</pre>".format(exc))

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8") if length else ""
            form = parse_qs(raw)

            if path == "/run":
                ok = start_job()
                msg = "已开始执行，请稍后刷新查看结果" if ok else "已有任务在运行中"
                return self._redirect(msg)

            if path == "/save":
                cfg = load_config()
                changed, errs = [], []
                for key, (typ, lo, hi) in EDITABLE.items():
                    if key not in form:
                        continue
                    v = form[key][0].strip()
                    if v == "":
                        continue
                    try:
                        num = typ(float(v)) if typ is int else float(v)
                        if not (lo <= num <= hi):
                            errs.append("{} 超出范围 {}-{}".format(key, lo, hi))
                            continue
                        cfg[key] = num
                        changed.append(key)
                    except ValueError:
                        errs.append("{} 不是有效数字".format(key))
                if changed:
                    save_config(cfg)
                if errs:
                    return self._redirect("部分保存失败: " + "; ".join(errs))
                return self._redirect("已保存 {} 项配置".format(len(changed)))

            if path == "/cron":
                t = form.get("time", [""])[0]
                try:
                    set_cron_time(t)
                    return self._redirect("定时执行时间已改为 {}".format(t))
                except Exception as exc:  # noqa: BLE001
                    return self._redirect("保存失败: {}".format(exc), err=True)

            self._send(404, "not found", "text/plain; charset=utf-8")
        except Exception as exc:  # noqa: BLE001
            self._redirect("操作失败: {}".format(exc), err=True)

    def _redirect(self, msg, err=False):
        from urllib.parse import quote
        loc = "/?msg=" + quote(msg) + ("&err=1" if err else "")
        self.send_response(303)
        self.send_header("Location", loc)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):
        pass


def main():
    ap = argparse.ArgumentParser(description="cf-ip-collector 控制台")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = ap.parse_args()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print("控制台已启动: http://{}:{}/".format(args.host, args.port), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止", flush=True)
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
