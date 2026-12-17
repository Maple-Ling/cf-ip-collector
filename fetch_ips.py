#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fetch_ips — 把 config.json 里配置的优选源拉取到本地 ip/ 目录

支持的源类型:
  plain_ip    每行一个 IP（可带 :port / #备注）
  remark_ip   同上（语义别名）
  csv_ip      逗号/空白分隔
  wetest_html 解析 wetest.vip 表格页面
  cf_random   从 Cloudflare 官方网段随机采样 N 个 IP（关键：扩充候选池）

每个源写成一个文件: ip/<name>.txt
用法:
  python3 fetch_ips.py            # 覆盖写入（cf_random 每次全新）
  python3 fetch_ips.py --keep     # 与旧文件合并去重（保留历史 IP）
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import random
import re
import sys
import time
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
IPV4_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")

# Cloudflare 官方 IPv4 网段（https://www.cloudflare.com/ips-v4）
CF_IPV4_SEGMENTS = [
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
]


def log(msg, level="INFO", log_file=None, daily_file=None):
    """写日志：stdout + 总日志(log_file) + 每日日志(daily_file)"""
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


def valid_ipv4(v):
    if not IPV4_RE.match(v):
        return False
    return all(0 <= int(x) <= 255 for x in v.split("."))


def http_get(url, timeout=20, retries=2):
    last = None
    for _ in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (cf-ip-fetch)"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            for enc in ("utf-8", "gb2312", "gbk", "latin-1"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
            return raw.decode("utf-8", errors="ignore")
        except Exception as exc:
            last = exc
            time.sleep(1)
    raise last


def parse_line(line):
    """解析一行 -> (ip, remark)"""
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


def gen_cf_random(count, seed=None):
    """从 Cloudflare 官方网段按段大小加权随机采样 count 个 IP"""
    rnd = random.Random(seed)
    nets = [ipaddress.ip_network(s) for s in CF_IPV4_SEGMENTS]
    weights = [n.num_addresses for n in nets]
    out, seen = [], set()
    guard = count * 20
    while len(out) < count and guard > 0:
        guard -= 1
        net = rnd.choices(nets, weights=weights)[0]
        ip = str(net.network_address + rnd.randrange(1, net.num_addresses - 1))
        if ip not in seen:
            seen.add(ip)
            out.append((ip, "rand"))
    return out


def extract(text, kind):
    out = []
    if kind == "wetest_html":
        for m in re.finditer(r'data-label="优选地址">\s*([^<\s]+)', text):
            ip = m.group(1).strip()
            if valid_ipv4(ip):
                out.append((ip, None))
    elif kind == "csv_ip":
        for token in re.split(r"[,\s;]+", text):
            ip, remark = parse_line(token)
            if ip:
                out.append((ip, remark))
    else:  # plain_ip / remark_ip / auto
        for line in text.splitlines():
            ip, remark = parse_line(line)
            if ip:
                out.append((ip, remark))
    return out


def parse_cidr_list(text):
    """解析 CIDR 列表（每行一个网段），返回 [(network, remark)]

    用于 CM-CIDR / AS13335 这类纯网段列表。
    """
    nets = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            nets.append(ipaddress.ip_network(line, strict=False))
        except ValueError:
            continue
    return nets


def sample_from_cidr_list(nets, count, per_cidr=0):
    """从 CIDR 网段列表随机采样 IP。

    per_cidr > 0 时：每个网段固定抽 per_cidr 个（保证均匀覆盖每个段）
    per_cidr = 0 时：按段大小加权随机抽 count 个
    """
    rnd = random.Random()
    out, seen = [], set()

    if per_cidr > 0:
        # 每段均匀抽样，保证 68 个段都有代表
        for net in nets:
            take = min(per_cidr, net.num_addresses)
            for _ in range(take):
                for _try in range(20):
                    ip = str(net.network_address + rnd.randrange(0, net.num_addresses))
                    if ip not in seen:
                        seen.add(ip)
                        out.append((ip, "cm"))
                        break
        return out

    if not nets:
        return out
    weights = [n.num_addresses for n in nets]
    guard = count * 20
    while len(out) < count and guard > 0:
        guard -= 1
        net = rnd.choices(nets, weights=weights)[0]
        ip = str(net.network_address + rnd.randrange(0, net.num_addresses))
        if ip not in seen:
            seen.add(ip)
            out.append((ip, "cm"))
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description="拉取优选 IP 到 ip/ 目录")
    parser.add_argument("--config", default=os.path.join(HERE, "config.json"))
    parser.add_argument("--keep", action="store_true", help="与已有文件合并去重，保留历史 IP")
    args = parser.parse_args(argv)

    cfg = {"ip_dir": "ip", "sources": []}
    if os.path.exists(args.config):
        with open(args.config, encoding="utf-8") as fh:
            cfg.update(json.load(fh))

    ip_dir = cfg.get("ip_dir", "ip")
    if not os.path.isabs(ip_dir):
        ip_dir = os.path.join(HERE, ip_dir)
    os.makedirs(ip_dir, exist_ok=True)
    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    log_file = os.path.join(HERE, "logs/fetch.log")

    # 每日独立日志（与 collector 同一份，追加）：logs/daily/2026-11-22.log
    daily_dir = os.path.join(HERE, cfg.get("daily_log_dir", "logs/daily"))
    daily_file = None
    try:
        os.makedirs(daily_dir, exist_ok=True)
        daily_file = os.path.join(daily_dir, datetime.now().strftime("%Y-%m-%d") + ".log")
    except OSError:
        pass

    log("=" * 64, "INFO", log_file, daily_file)
    log("开始拉取，源 {} 个 -> {}".format(len(cfg["sources"]), ip_dir), "INFO", log_file, daily_file)

    total = 0
    failed = 0
    for src in cfg["sources"]:
        name = src.get("name") or "source"
        kind = src.get("type", "auto")
        path = os.path.join(ip_dir, name + ".txt")

        try:
            if kind == "cf_random":
                count = int(src.get("count", 500))
                entries = gen_cf_random(count)
                keep = False  # 随机采样每次全新
            elif kind == "cidr_list":
                # CIDR 网段列表（如 CM-CIDR）→ 随机采样
                text = http_get(src["url"])
                nets = parse_cidr_list(text)
                if not nets:
                    raise ValueError("CIDR 列表为空或格式错误")
                per_cidr = int(src.get("per_cidr", 0))
                count = int(src.get("count", 512))
                entries = sample_from_cidr_list(nets, count, per_cidr)
                keep = False
                log("源 {} 解析出 {} 个网段，采样 {} 个 IP".format(
                    name, len(nets), len(entries)), "INFO", log_file, daily_file)
            else:
                text = http_get(src["url"])
                entries = extract(text, kind)
                keep = args.keep
        except Exception as exc:
            log("源 {} 拉取失败: {}（保留原文件）".format(name, exc), "ERROR", log_file, daily_file)
            failed += 1
            continue

        if not entries:
            log("源 {} 解析出 0 个 IP（保留原文件）".format(name), "WARN", log_file, daily_file)
            failed += 1
            continue

        merged = {}
        if keep and os.path.exists(path):
            try:
                with open(path, encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        ip, remark = parse_line(line)
                        if ip:
                            merged[ip] = remark
            except OSError:
                pass
        fresh = {}
        for ip, remark in entries:
            fresh[ip] = remark
        merged.update(fresh)

        with open(path, "w", encoding="utf-8") as fh:
            for ip, remark in merged.items():
                fh.write("{}{}\n".format(ip, "#" + remark if remark else ""))

        total += len(fresh)
        log("源 {:<12} -> 文件 {:<16} 共 {:>4} 个IP（本次新增 {}）".format(
            name, name + ".txt", len(merged), len(fresh)), "INFO", log_file, daily_file)

    log("拉取完成，本次共获取 {} 个 IP，失败源 {} 个".format(total, failed), "INFO", log_file, daily_file)
    return 0 if total > 0 else 2


if __name__ == "__main__":
    sys.exit(main())
