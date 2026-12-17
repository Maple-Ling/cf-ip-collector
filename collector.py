#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cf-ip-collector — 对 ip/ 目录下的 IP 做 TCPing + 下载测速，取最优推送到 CF Worker

数据来源: <本目录>/ip/*.txt（由 fetch_ips.py 拉取，每行 IP 或 IP#备注）

流程: 读 ip/ 目录 -> 去重 -> TCPing 延迟筛选 -> 下载测速 -> 排序取前 N -> 推送

依赖: Python 3.8+ 标准库 + 系统 curl
约束: 测速数据全部写入 /dev/null，不占用磁盘；不依赖 HOME 目录。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
IPV4_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")

DEFAULTS = {
    "ip_dir": "ip",
    "port": 443,
    "ports": [443, 80],
    "max_latency_ms": 300,
    "min_speed_mbps": 10.0,
    "top_n": 5,
    "max_speed_tests": 30,
    "speed_batch_size": 30,
    "speed_max_rounds": 5,
    "retest_rounds": 2,
    "speed_test_url": "https://speed.cloudflare.com/__down?bytes=20000000",
    "speed_test_host": "",
    "speed_test_bytes": 20000000,
    "speed_test_timeout": 8,
    "latency_rounds": 3,
    "latency_timeout": 2.0,
    "latency_concurrency": 64,
    "speed_concurrency": 8,
    "worker_url": "",
    "update_key": "",
    "output_file": "best_ips.txt",
    "log_file": "logs/run.log",
    "result_file": "logs/latest.txt",
    "latency_window": 20,
    "priority_sources": [],
    "history_pool_file": "logs/history_pool.txt",
    "history_pool_max": 120,
    "history_min_mbps": 12.0,
}


def log(msg, level="INFO", log_file=None, daily_file=None):
    """写日志：同时输出到 stdout、总日志(log_file)、每日日志(daily_file)。"""
    line = "[{}] [{}] {}".format(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), level, msg)
    print(line, flush=True)
    for path in (log_file, daily_file):
        if not path:
            continue
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


def valid_ipv4(value):
    if not IPV4_RE.match(value):
        return False
    return all(0 <= int(x) <= 255 for x in value.split("."))


def parse_line(line):
    """解析一行 -> (ip, remark)。兼容 IP / IP:port / IP#备注 / IP:port#备注"""
    line = line.strip()
    if not line or line.startswith("#"):
        return None, None
    remark = None
    if "#" in line:
        line, remark = line.split("#", 1)
        remark = remark.strip()
    line = line.strip()
    host = line
    if host.startswith("["):
        host = host[1:].split("]")[0]
    elif ":" in host:
        host = host.rsplit(":", 1)[0]
    host = host.strip()
    if valid_ipv4(host):
        return host, remark
    return None, None


def load_ip_files(ip_dir, log_file=None, daily_file=None, priority_names=None):
    """读取 ip_dir 下所有 .txt，返回 ({ip: remark}, set(priority_ip))。

    priority_names: 文件名（不含 .txt）列表，其中的 IP 视为“优先源”（如 top10），
    会强制进入测速阶段，不被延迟排序挤掉（方案 A）。
    """
    result = {}
    priority_ips = set()
    prio = set(n.lower() for n in (priority_names or []))
    if not os.path.isdir(ip_dir):
        log("IP 目录不存在: {}（请先运行 fetch_ips.py）".format(ip_dir), "ERROR", log_file, daily_file)
        return result, priority_ips
    files = sorted(f for f in os.listdir(ip_dir) if f.lower().endswith(".txt"))
    if not files:
        log("IP 目录中没有 .txt 文件（请先运行 fetch_ips.py）", "ERROR", log_file, daily_file)
        return result, priority_ips
    for fname in files:
        path = os.path.join(ip_dir, fname)
        stem = os.path.splitext(fname)[0].lower()
        is_prio = stem in prio
        seen = 0
        try:
            with open(path, encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    ip, remark = parse_line(line)
                    if ip:
                        seen += 1
                        if ip not in result:
                            result[ip] = remark
                        if is_prio:
                            priority_ips.add(ip)
        except OSError as exc:
            log("读取 {} 失败: {}".format(path, exc), "WARN", log_file, daily_file)
            continue
        log("文件 {:<18} -> {:>3} 个IP{}".format(
            fname, seen, "（优先源）" if is_prio else ""), "INFO", log_file, daily_file)
    return result, priority_ips


def tcp_latency(ip, port, rounds, timeout):
    best = None
    for _ in range(rounds):
        start = time.perf_counter()
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                ms = (time.perf_counter() - start) * 1000.0
        except OSError:
            continue
        if best is None or ms < best:
            best = ms
    return best


def speed_test(ip, cfg, port=None):
    """通过 --resolve 把测速域名的解析指向 ip，下载指定大小数据测速。
    返回 (速度MB/s, HTTP状态码)；非 200 一律记为 0（CF 的 1034 受限IP 会被排除）。
    测速数据全部写入 /dev/null，不落盘。

    port 不为 443 时自动改用 http:// （80 等明文端口不能跑 TLS）。
    """
    port = int(port or cfg["port"])
    base_url = cfg.get("speed_test_url") or "https://speed.cloudflare.com/__down?bytes={}".format(cfg["speed_test_bytes"])
    # 用 speed_test_bytes 统一覆盖 URL 里的 bytes 参数，避免两处配置不同步
    nbytes = int(cfg.get("speed_test_bytes") or 20000000)
    if "bytes=" in base_url:
        base_url = re.sub(r"([?&])bytes=\d+", r"\g<1>bytes={}".format(nbytes), base_url)
    host = cfg.get("speed_test_host") or urlparse(base_url).hostname
    # 非 443 端口用 http://（80/8080 等为明文端口）
    if port == 443:
        url = base_url
    else:
        url = "http://" + base_url.split("://", 1)[-1]
    cmd = [
        "curl", "-s", "-o", os.devnull,
        "--max-time", str(cfg["speed_test_timeout"]),
        "--connect-timeout", "4",
        "--resolve", "{}:{}:{}".format(host, port, ip),
        "-w", "%{http_code} %{speed_download}",
        url,
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=cfg["speed_test_timeout"] + 6, text=True)
        parts = (proc.stdout or "").strip().split()
    except Exception:
        return 0.0, "000"
    if not parts:
        return 0.0, "000"
    code = parts[0]
    try:
        bps = float(parts[1]) if len(parts) > 1 and parts[1] else 0.0
    except ValueError:
        bps = 0.0
    if code != "200":
        return 0.0, code
    return bps / 1048576.0, code


def load_history_pool(cfg, log_file=None, daily_file=None):
    """读取历史高分池（方案 C）。

    文件格式每行: IP:端口#速度   （与 best_ips.txt 一致）
    返回 set(ip)，这些 IP 会强制进入测速（复测），让好 IP 不被“用完即弃”。
    """
    path = os.path.join(HERE, cfg.get("history_pool_file", "logs/history_pool.txt"))
    ips = set()
    if not os.path.isfile(path):
        return ips
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                ip, _ = parse_line(line)
                if ip:
                    ips.add(ip)
    except OSError as exc:
        log("读取历史池失败: {}".format(exc), "WARN", log_file, daily_file)
    return ips


def update_history_pool(cfg, chosen, log_file=None, daily_file=None):
    """把本次达标节点写入历史池，并按速度降序保留前 N 个（方案 C）。"""
    path = os.path.join(HERE, cfg.get("history_pool_file", "logs/history_pool.txt"))
    min_mbps = float(cfg.get("history_min_mbps", 12.0))
    keep_max = int(cfg.get("history_pool_max", 120))

    # 旧池 -> {ip: (port, mbps)}
    pool = {}
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    s = line.strip()
                    if not s or s.startswith("#"):
                        continue
                    ip, _ = parse_line(s)
                    # 从备注中提取速度（兼容 "36.77MB/s" 和 "61ms 36.77MB/s" 两种格式）
                    remark = s.split("#", 1)[1] if "#" in s else ""
                    m = re.search(r"([\d.]+)\s*MB/s", remark)
                    mbps = float(m.group(1)) if m else 0.0
                    pm = re.search(r":(\d+)", s.split("#")[0])
                    port = int(pm.group(1)) if pm else int(cfg["port"])
                    if ip and (ip not in pool or mbps > pool[ip][1]):
                        pool[ip] = (port, mbps)
        except OSError:
            pass

    # 本次达标的并入（同 IP 取更快）
    for ip, p, _ms, mbps in chosen:
        if mbps < min_mbps:
            continue
        if ip not in pool or mbps > pool[ip][1]:
            pool[ip] = (p, mbps)

    ordered = sorted(pool.items(), key=lambda kv: kv[1][1], reverse=True)[:keep_max]
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# 历史高分池（自动维护，每日复测）\n")
            for ip, (p, mbps) in ordered:
                fh.write("{}:{}#{:.2f}MB/s\n".format(ip, p, mbps))
        log("历史高分池已更新: {} 个（门槛 {}MB/s，上限 {}）".format(
            len(ordered), min_mbps, keep_max), "INFO", log_file, daily_file)
    except OSError as exc:
        log("写入历史池失败: {}".format(exc), "WARN", log_file, daily_file)


def push_to_worker(cfg, payload, log_file=None, daily_file=None, retries=3):
    """推送结果到 CF Worker；失败自动重试，确保每日覆盖不丢。"""
    base = (cfg.get("worker_url") or "").strip()
    if not base:
        log("未配置 worker_url，跳过推送（仅本地输出）", "WARN", log_file, daily_file)
        return False
    url = base.rstrip("/") + "/api/update"
    last_err = None
    for attempt in range(1, retries + 2):
        req = urllib.request.Request(
            url,
            data=payload.encode("utf-8"),
            method="POST",
            headers={
                "X-Update-Key": cfg.get("update_key", ""),
                "Content-Type": "text/plain; charset=utf-8",
                "User-Agent": "cf-ip-collector/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = resp.read().decode("utf-8", "ignore").strip()
            log("推送成功（第 {} 次尝试）: HTTP {} {}".format(attempt, resp.status, body), "INFO", log_file, daily_file)
            return resp.status == 200
        except Exception as exc:
            last_err = exc
            log("推送失败（第 {} 次尝试）: {}".format(attempt, exc), "WARN", log_file, daily_file)
            if attempt <= retries:
                time.sleep(2 * attempt)
    log("推送最终失败: {}（KV 保留旧数据）".format(last_err), "ERROR", log_file, daily_file)
    return False


def load_config(path):
    cfg = dict(DEFAULTS)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    if os.environ.get("CFIP_WORKER_URL"):
        cfg["worker_url"] = os.environ["CFIP_WORKER_URL"]
    if os.environ.get("CFIP_UPDATE_KEY"):
        cfg["update_key"] = os.environ["CFIP_UPDATE_KEY"]
    return cfg


def main(argv=None):
    parser = argparse.ArgumentParser(description="对 ip/ 目录下的 IP 测速并推送")
    parser.add_argument("--config", default=os.path.join(HERE, "config.json"))
    parser.add_argument("--dry-run", action="store_true", help="只测速与输出，不推送")
    parser.add_argument("--top", type=int, default=None, help="覆盖 top_n")
    parser.add_argument("--no-filter", action="store_true", help="不做延迟/速度过滤")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if args.top:
        cfg["top_n"] = args.top

    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    log_file = os.path.join(HERE, cfg.get("log_file", "logs/run.log"))
    daily_file = None  # 已取消每日日志，只保留持续日志 + 结果文件

    ip_dir = cfg.get("ip_dir", "ip")
    if not os.path.isabs(ip_dir):
        ip_dir = os.path.join(HERE, ip_dir)

    started = time.time()
    log("=" * 64, "INFO", log_file, daily_file)
    log("开始测速 | 目录 {} | 延迟门槛 {}ms | 速度门槛 {}MB/s | 取前 {} 个".format(
        ip_dir, cfg["max_latency_ms"], cfg["min_speed_mbps"], cfg["top_n"]), "INFO", log_file, daily_file)

    if not shutil.which("curl"):
        log("未找到 curl，无法测速，退出", "ERROR", log_file, daily_file)
        return 5

    # 1) 读取 ip/ 目录
    ip_map, priority_ips = load_ip_files(
        ip_dir, log_file, daily_file, cfg.get("priority_sources") or [])
    if not ip_map:
        log("没有可用的 IP，退出", "ERROR", log_file, daily_file)
        return 2
    candidates = list(ip_map.keys())
    log("待测 IP 去重后 {} 个（其中优先源 {} 个）".format(
        len(candidates), len(priority_ips)), "INFO", log_file, daily_file)

    # 方案 C：读取历史高分池，这些 IP 今天会强制复测
    hist_ips = load_history_pool(cfg, log_file, daily_file)
    hist_ips &= set(candidates)
    log("历史高分池命中 {} 个（会强制复测）".format(len(hist_ips)), "INFO", log_file, daily_file)

    # 2) TCPing：80 和 443 分别测（两个端口独立判断连通性）
    ports = cfg.get("ports") or [cfg["port"]]
    ports = [int(p) for p in ports]
    latency_by_port = {}   # {port: {ip: ms}}
    for p in ports:
        lat = {}
        with ThreadPoolExecutor(max_workers=cfg["latency_concurrency"]) as pool:
            futures = {pool.submit(tcp_latency, ip, p, cfg["latency_rounds"],
                                   cfg["latency_timeout"]): ip for ip in candidates}
            for fut in as_completed(futures):
                ip = futures[fut]
                try:
                    ms = fut.result()
                except Exception:
                    ms = None
                if ms is not None:
                    lat[ip] = ms
        latency_by_port[p] = lat
        log("端口 {} TCPing 存活 {} 个".format(p, len(lat)), "INFO", log_file, daily_file)

    dual_ok = set(candidates)
    for p in ports:
        dual_ok &= set(latency_by_port.get(p, {}).keys())
    log("双端口({})均通畅 {} 个（供参考）".format("/".join(str(p) for p in ports), len(dual_ok)),
        "INFO", log_file, daily_file)

    # 每个端口独立筛选延迟合格的 IP
    alive_by_port = {}
    for p in ports:
        lat = latency_by_port.get(p, {})
        if args.no_filter:
            alive_by_port[p] = sorted(lat.items(), key=lambda x: x[1])
        else:
            alive_by_port[p] = sorted(
                ((ip, ms) for ip, ms in lat.items() if ms <= cfg["max_latency_ms"]),
                key=lambda x: x[1])
        log("端口 {} 延迟 <= {}ms 的 {} 个".format(p, cfg["max_latency_ms"], len(alive_by_port[p])),
            "INFO", log_file, daily_file)

    if not any(alive_by_port[p] for p in ports):
        log("所有端口都没有 IP 通过延迟筛选，退出（不推送，保留旧数据）", "ERROR", log_file, daily_file)
        return 3

    # 3~4) 每个端口独立测速 + 独立排序筛选（端口之间互不影响）
    window = max(1, int(cfg.get("latency_window", 20)))
    chosen_by_port = {}
    results_by_port = {}
    used_window_by_port = {}
    for p in ports:
        alive = alive_by_port[p]
        if not alive:
            chosen_by_port[p] = []
            results_by_port[p] = []
            used_window_by_port[p] = 0
            continue

        # 测速目标选取（方案 A + C）：
        #   ① 优先源 IP（如 top10）只要延迟合格就必定被测，不参与延迟竞争
        #   ② 历史高分池 IP 也必定被测（复测，让好 IP 能持续被用）
        #   ③ 剩下的名额再按延迟升序补齐
        max_tests = int(cfg["max_speed_tests"])
        prio_set = set(priority_ips)
        hist_set = set(hist_ips)
        must_test = []
        for ip, ms in alive:
            if ip in prio_set or ip in hist_set:
                must_test.append((ip, ms))
        rest = [(ip, ms) for ip, ms in alive if ip not in prio_set and ip not in hist_set]
        budget = max(0, max_tests - len(must_test))
        targets = must_test + rest[:budget]
        targets.sort(key=lambda x: x[1])

        log("端口 {} 测速目标：优先源 {} 个 + 历史高分 {} 个 + 延迟补齐 {} 个 = {} 个".format(
            p, len([i for i, _ in must_test if i in prio_set]),
            len([i for i, _ in must_test if i in hist_set and i not in prio_set]),
            len(targets) - len(must_test), len(targets)), "INFO", log_file, daily_file)

        # 分批测速：不足 top_n 时自动追加下一批（避免一次性测完浪费流量）
        need = int(cfg["top_n"])
        batch_size = max(1, int(cfg.get("speed_batch_size", max_tests)))
        max_rounds = max(1, int(cfg.get("speed_max_rounds", 4)))
        tested = set()
        results = []
        codes = {}
        rnd_idx = 0
        chosen = []
        used_window_by_port[p] = 0

        while rnd_idx < max_rounds:
            rnd_idx += 1
            batch = [t for t in targets if t[0] not in tested][:batch_size]
            if not batch:
                break
            for ip, _ms in batch:
                tested.add(ip)
            log("端口 {} 第 {}/{} 批测速：{} 个目标 x {} 字节（已达标 {} / {}）".format(
                p, rnd_idx, max_rounds, len(batch), cfg["speed_test_bytes"],
                len(chosen), need), "INFO", log_file, daily_file)

            with ThreadPoolExecutor(max_workers=cfg["speed_concurrency"]) as pool:
                futures = {pool.submit(speed_test, ip, cfg, p): ip for ip, _ in batch}
                for fut in as_completed(futures):
                    ip = futures[fut]
                    try:
                        mbps, code = fut.result()
                    except Exception:
                        mbps, code = 0.0, "000"
                    codes[code] = codes.get(code, 0) + 1
                    results.append((ip, latency_by_port[p][ip], mbps))

            # 每批后重新筛选，看是否够数
            by_latency = sorted(results, key=lambda x: x[1])
            if not by_latency:
                chosen = []
                used_window_by_port[p] = 0
            elif args.no_filter:
                chosen = sorted(by_latency[: need], key=lambda x: x[1])
                used_window_by_port[p] = min(window, len(by_latency))
            else:
                qualified = [s for s in by_latency if s[2] >= cfg["min_speed_mbps"]]
                w = window
                cand = []
                while True:
                    limit_ms = by_latency[min(w, len(by_latency)) - 1][1]
                    cand = [s for s in qualified if s[1] <= limit_ms]
                    if len(cand) >= need or w >= len(by_latency):
                        break
                    w *= 2
                used_window_by_port[p] = min(w, len(by_latency))
                if cand:
                    fastest = sorted(cand, key=lambda x: x[2], reverse=True)[: need]
                    chosen = sorted(fastest, key=lambda x: x[1])
                else:
                    chosen = []

            log("端口 {} 第 {} 批后：达标 {} 个（目标 {}）".format(
                p, rnd_idx, len(chosen), need), "INFO", log_file, daily_file)
            if len(chosen) >= need:
                log("端口 {} 已凑够 {} 个，停止追加测速".format(p, need),
                    "INFO", log_file, daily_file)
                break

        log("端口 {} 测速状态码统计: {}".format(p, codes), "INFO", log_file, daily_file)
        bad = {k: v for k, v in codes.items() if k != "200"}
        if bad:
            log("端口 {} 非 200 共 {} 个（受限/连不通，已排除）".format(p, sum(bad.values())),
                "WARN", log_file, daily_file)
        if not chosen:
            log("端口 {} 没有 IP 达到 {} MB/s 门槛".format(p, cfg["min_speed_mbps"]),
                "WARN", log_file, daily_file)
        else:
            log("端口 {} 低延迟窗口 {} 个 -> 达标 {} 个 -> 取前 {} -> 输出按延迟升序".format(
                p, used_window_by_port[p], len(chosen), len(chosen)), "INFO", log_file, daily_file)

        chosen_by_port[p] = chosen
        results_by_port[p] = results
        log("端口 {} 最终选出 {} 个".format(p, len(chosen)), "INFO", log_file, daily_file)

    # 5) 输出
    # 5.1) 汇总所有端口的入选节点
    all_chosen = []  # (ip, port, ms, mbps)
    for p in ports:
        for ip, ms, mbps in chosen_by_port.get(p, []):
            all_chosen.append((ip, p, ms, mbps))

    # 5.2) 复测：对入选节点重测多次取中位数，减少网络抖动导致的误判
    #   单次采样可能正好碰上快/慢的瞬间，复测后结果更稳
    retest_rounds = int(cfg.get("retest_rounds", 2))
    if all_chosen and retest_rounds > 0 and not args.no_filter:
        log("开始复测 {} 个入选节点（每个再测 {} 次，取中位数）...".format(
            len(all_chosen), retest_rounds), "INFO", log_file, daily_file)
        retested = []
        for ip, p, ms, first_mbps in all_chosen:
            samples = [first_mbps]
            for _ in range(retest_rounds):
                try:
                    mbps, code = speed_test(ip, cfg, p)
                    if code == "200" and mbps > 0:
                        samples.append(mbps)
                except Exception:
                    pass
            samples.sort()
            median = samples[len(samples) // 2]
            retested.append((ip, p, ms, median))
            log("  复测 {:<16}:{} 采样 {} -> 中位数 {:.2f} MB/s".format(
                ip, p, "/".join("{:.1f}".format(s) for s in samples), median),
                "INFO", log_file, daily_file)
        all_chosen = retested

    # 5.3) 合并输出：汇总所有入选节点，按综合评分全局排序（快且低延迟的在前）
    #   score = w_speed × 速度归一化 + w_latency × 延迟归一化
    #   速度越高分越高；延迟越低分越高。归一化范围取本次入选集合的 min~max。
    w_speed = float(cfg.get("sort_weight_speed", 0.6))
    w_lat = float(cfg.get("sort_weight_latency", 0.4))

    if all_chosen:
        speeds = [c[3] for c in all_chosen]
        lats = [c[2] for c in all_chosen]
        s_min, s_max = min(speeds), max(speeds)
        l_min, l_max = min(lats), max(lats)
        s_span = s_max - s_min
        l_span = l_max - l_min

        def score(c):
            sn = (c[3] - s_min) / s_span if s_span > 0 else 1.0
            ln = (l_max - c[2]) / l_span if l_span > 0 else 1.0
            return w_speed * sn + w_lat * ln

        all_chosen.sort(key=score, reverse=True)

    if not all_chosen:
        log("最终列表为空，未推送（保留 Worker 上的旧数据）", "WARN", log_file, daily_file)
        return 4

    # 输出格式: IP:端口#延迟ms 速度MB/s
    #   DNS 侧正则 (?:#.*)?$ 只取 IP，备注不影响 DNS
    lines = ["{}:{}#{:.0f}ms {:.2f}MB/s".format(ip, p, ms, mbps)
             for ip, p, ms, mbps in all_chosen]
    payload = "\n".join(lines) + "\n"

    # 方案 C：把本次达标节点并入历史高分池（供明天复测）
    #   --dry-run 不写池，避免测试数据污染真实历史
    if not args.dry_run:
        update_history_pool(cfg, all_chosen, log_file, daily_file)
    log("最终选出 {} 个节点（{} 个端口独立筛选，综合评分排序 速度{}/延迟{}）:".format(
        len(lines), len(ports), w_speed, w_lat), "INFO", log_file, daily_file)
    for idx, (ip, p, ms, mbps) in enumerate(all_chosen, 1):
        log("  #{:<2} {:<16}:{:<3} 延迟 {:>7.1f}ms  速度 {:>7.2f} MB/s  score {:.3f}".format(
            idx, ip, p, ms, mbps, score((ip, p, ms, mbps))),
            "INFO", log_file, daily_file)

    out_path = os.path.join(HERE, cfg.get("output_file", "best_ips.txt"))
    try:
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
        log("结果已写入 {}".format(out_path), "INFO", log_file, daily_file)
    except OSError as exc:
        log("写入结果文件失败: {}".format(exc), "WARN", log_file, daily_file)

    # 5.3) 每日结果文件（logs/latest.txt，每次覆盖，一眼看清）
    try:
        result_path = os.path.join(HERE, cfg.get("result_file", "logs/latest.txt"))
        os.makedirs(os.path.dirname(result_path), exist_ok=True)
        with open(result_path, "w", encoding="utf-8") as fh:
            fh.write("运行时间 : {}\n".format(datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            fh.write("耗时     : {:.1f}s\n".format(time.time() - started))
            fh.write("候选     : {} 个（延迟合格 {}）\n".format(
                len(candidates), len(alive_by_port.get(ports[0], [])) if ports else 0))
            fh.write("输出     : {} 个节点（延迟门槛 {}ms / 速度门槛 {}MB/s）\n".format(
                len(all_chosen), cfg["max_latency_ms"], cfg["min_speed_mbps"]))
            fh.write("\n{:<4} {:<17} {:>5} {:>9} {:>11} {:>7}\n".format(
                "排名", "IP", "端口", "延迟(ms)", "速度(MB/s)", "评分"))
            fh.write("-" * 58 + "\n")
            for idx, (ip, p, ms, mbps) in enumerate(all_chosen, 1):
                fh.write("{:<4} {:<17} {:>5} {:>9.1f} {:>11.2f} {:>7.3f}\n".format(
                    idx, ip, p, ms, mbps, score((ip, p, ms, mbps))))
            fh.write("\n可直接复制（IP:端口#速度）:\n")
            fh.write(payload)
        log("结果摘要已写入 {}".format(result_path), "INFO", log_file, daily_file)
    except OSError as exc:
        log("写入结果摘要失败: {}".format(exc), "WARN", log_file, daily_file)

    if args.dry_run:
        log("--dry-run 模式，跳过推送", "INFO", log_file, daily_file)
    else:
        push_to_worker(cfg, payload, log_file, daily_file)

    log("完成，耗时 {:.1f}s".format(time.time() - started), "INFO", log_file, daily_file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
