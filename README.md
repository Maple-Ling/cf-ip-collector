# cf-ip-collector

在 NAS 上定时 **从 Cloudflare 官方网段采样 + 拉取优选源**，测速排序后推送回 CF Worker，供订阅脚本读取。

## 项目地址与同步信息

| 项目 | 地址 |
|---|---|
| GitHub 仓库 | https://github.com/Maple-Ling/cf-ip-collector （Public，分支 `main`） |
| NAS 源目录 | `/vol1/1000/docker/cf-ip-collector`（飞牛 NAS `192.168.1.200`） |
| 本地项目目录 | `D:/02_Projects/code/cf优选` |

后续同步流程：

```bash
# 1. 从 NAS 拉取到本项目目录（在 D:/02_Projects/code/cf优选 下执行）
scp -r maple@192.168.1.200:/vol1/1000/docker/cf-ip-collector/. .

# 2. 提交并推送到 GitHub
git add -A
git commit -m 'Sync from NAS'
git push origin main
```

> `.gitignore` 已排除 `config.json`、`logs/`、`__pycache__/`、`ip/`、`best_ips.txt`，同步时不会把真实密钥和运行产物推到 GitHub。

## 为什么需要「官方网段随机采样」

实测数据（642 个候选，同一时刻）：

| 来源 | 候选数 | 10MB/s+ 命中 |
|---|---|---|
| 各优选源（bestcf / three_net / wetest / 164746） | 42 | 1 |
| **官方网段随机采样** | 600 | **6** |

低延迟 IP 只占 CF 网段的 3~5%，光靠上游优选列表最多拿到几十个候选，
**必须自己采样才能凑齐 5 个以上高速节点**。

## 目录结构

```
/vol1/1000/docker/cf-ip-collector/
├── fetch_ips.py        # 阶段1：拉取源 + 官方网段采样 -> ip/*.txt
├── collector.py        # 阶段2：读 ip/ -> TCPing -> 测速 -> 推送
├── config.json         # 配置
├── ip/                 # IP 候选池（每个源一个文件）
│   ├── cf_random.txt   #   官方网段随机采样（600 个，每天全新）
│   ├── bestcf.txt      #   ipdb 优选
│   ├── three_net.txt   #   三网分流优选
│   ├── wetest.txt      #   wetest 优选
│   └── top10.txt       #   164746 优选
├── cf-worker-data.js   # 【CF】数据 Worker：/test 测速端点 + /api/update + /api/best
├── vless-sub-worker.js # 【CF】订阅 Worker：读取 /api/best 生成 vless:// 订阅
├── best_ips.txt        # 最终结果（自动生成）
├── logs/               # fetch.log / run.log / cron.log
└── README.md
```

## 两个 Worker 的分工

本系统有 **两个** 部署在 Cloudflare 的 Worker，别搞混：

| 文件 | 部署到 | 作用 | 路由 |
|---|---|---|---|
| `cf-worker-data.js` | 数据域名（如 `speedtest.maple521.cc.cd`） | 存 IP + 提供测速端点 | `/test`、`/api/update`、`/api/best`、`/api/status` |
| `vless-sub-worker.js` | 订阅域名（如 `cfyx.maple521.ggff.net`） | 生成客户端订阅 | `/`、`/{UUID}/sub` |

数据流：

```
NAS(collector.py) --POST /api/update--> 数据Worker  -->  KV['best']
                                                            |
客户端订阅 --GET /{UUID}/sub?domain=xxx--> 订阅Worker --GET /api/best--+
```

订阅 Worker 的默认值已调好（IP 源固定为数据 Worker），
订阅地址只需带机器域名即可：

```
https://<订阅worker>/<UUID>/sub?domain=<你的VPS域名>
```

可选参数：`path=/你的WS路径`、`prefix=节点名前缀`、`dkby=yes`（只要443）。

## 工作流程

```
阶段1  fetch_ips.py
   ├─ cf_random: 从 15 个官方 IPv4 网段加权随机采样 N 个
   └─ 各优选源: HTTP 拉取并解析
        ↓ 写入 ip/<name>.txt
阶段2  collector.py
   读取 ip/*.txt -> 去重
        -> 对 443 与 80 分别 TCPing（双端口独立）
        -> 每端口独立按延迟筛选 -> 低延迟窗口 -> 窗口内按速度排序
        -> 每端口各取 top_n -> 合并输出（节点数翻倍）
        -> 写 best_ips.txt + POST 到 Worker/KV
```

### 双端口（80 + 443）设计

因为优选节点会同时用到 80（非 TLS）和 443（TLS）两种端口，
而有时某一端口的连接性会出问题，所以本项目对两个端口**独立测速、独立筛选、独立输出**：

| 环节 | 行为 |
|---|---|
| TCPing | 443 与 80 各测一轮，并统计「双端口均存活」数量 |
| 延迟筛选 | 每个端口各自用 `max_latency_ms` 过滤，互不影响 |
| 下载测速 | 443 用 `https://`，80 自动改用 `http://`（CF 80 端口直返 200，不跳转） |
| 排序（入选） | 每端口独立：延迟升序取 `latency_window` 个 -> 窗口内按速度取 `top_n` |
| 排序（输出） | 所有入选节点按**综合评分**全局排序：`score = 0.6×速度归一化 + 0.4×延迟归一化`，快且低延迟的在前。权重可在 `config.json` 用 `sort_weight_speed` / `sort_weight_latency` 调整 |
| 输出 | `IP:443#速度` 与 `IP:80#速度` 各自成行，某端口全挂不影响另一端口 |

这样即使 443 当天全部受限，80 端口仍能输出可用节点，反之亦然。

### 日志结构

| 文件 | 性质 | 说明 |
|---|---|---|
| `logs/run.log` | 总日志（追加） | 所有历史运行记录，超 5MB 轮转为 `.1` |
| `logs/fetch.log` | 拉取日志（追加） | 只记录 fetch 阶段 |
| `logs/cron.log` | 调度日志（追加） | run_daily.sh 的整轮输出含 DNS 同步 |
| `logs/daily/YYYY-MM-DD.log` | **每日日志（覆盖）** | 当天完整流程日志，重跑则重新记录 |
| `logs/report/YYYY-MM-DD.txt` | **测速报告（覆盖）** | 每端口全部被测 IP 的延迟/速度明细 + 入选标记 |

`logs/daily/` 与 `logs/report/` 自动清理 30 天前的文件。

**磁盘**：测速数据全部丢弃到 `/dev/null`，每天仅写入约 200 字节结果 + 日志。

## 部署步骤

### 第一步：改 config.json

仓库中提供 `config.example.json` 模板，复制为 `config.json` 后填写自己的配置；`config.json` 已在 `.gitignore` 中排除，不会提交到仓库。

至少填两项：
- `worker_url`：数据 Worker 地址，如 `https://cf-ip-data.xxx.workers.dev`
- `update_key`：自定义推送密钥（长随机串）

留空 `worker_url` 时只本地输出、不推送。

### 第二步：部署数据 Worker

1. Cloudflare 控制台 -> Workers & Pages -> 创建 Worker
2. 粘贴 `cf-worker-data.js` 内容并部署
3. Worker -> 设置 -> 变量：
   - **KV 命名空间绑定**：变量名 `IP_KV`
   - **环境变量**：`UPDATE_KEY`（与 config.json 一致，建议加密）
4. 访问 `https://<worker>/api/status` 应返回 JSON

### 第三步：配置定时任务

飞牛控制面板 -> 任务计划（或 `crontab -e`）：

```cron
HOME=/vol1/1000
30 4 * * * /usr/bin/python3 /vol1/1000/docker/cf-ip-collector/fetch_ips.py >> /vol1/1000/docker/cf-ip-collector/logs/cron.log 2>&1
40 4 * * * /usr/bin/python3 /vol1/1000/docker/cf-ip-collector/collector.py >> /vol1/1000/docker/cf-ip-collector/logs/cron.log 2>&1
```

> ⚠️ **必须显式设置 `HOME=/vol1/1000`**：本机 `/home/maple` 不存在。
> 先拉取（04:30）再测速（04:40），间隔 10 分钟足够 fetch 完成。

### 第四步：接入订阅

订阅脚本已支持自定义优选 API，直接追加参数：

```
&piu=https://<你的worker>/api/best
```

完整示例：

```
https://<订阅worker>/<你的UUID>/sub?domain=<你的域名>&epd=no&epi=no&egi=yes&piu=https://<数据worker>/api/best&path=/
```

## 手动运行

```bash
# 阶段1：拉取 + 采样
python3 fetch_ips.py

# 阶段2：测速（不推送）
python3 collector.py --dry-run

# 完整（会推送）
python3 collector.py

# 临时取前 10 个
python3 collector.py --dry-run --top 10
```

## 源类型说明（fetch_ips.py）

| type | 说明 |
|---|---|
| `cf_random` | **从官方网段随机采样**，需配 `count`（默认 500） |
| `plain_ip` | 每行一个 IP（可带 `:port` / `#备注`） |
| `remark_ip` | 同 plain_ip（`IP#备注`） |
| `csv_ip` | 逗号/空白分隔的纯 IP |
| `wetest_html` | 解析 wetest.vip 表格页面 |

## 主要配置项

| 字段 | 默认 | 说明 |
|---|---|---|
| `ports` | `[443, 80]` | 要测速与输出的端口列表（各自独立筛选） |
| `latency_window` | 20 | 低延迟窗口大小：延迟最低的 N 个里挑最快的 |
| `sort_weight_speed` | 0.6 | 输出排序的速度权重（与延迟权重之和建议为 1） |
| `sort_weight_latency` | 0.4 | 输出排序的延迟权重（越低分越高） |
| `sources[].count` | 500 | `cf_random` 采样数量（越大命中越多，耗时线性增加） |
| `port` | 443 | 旧字段，保留兼容（`ports` 缺失时用它） |
| `max_latency_ms` | 300 | TCPing 延迟上限 |
| `min_speed_mbps` | 10.0 | 下载测速门槛 |
| `top_n` | 5 | **每个端口**保留数量（`ports` 两个端口则总共最多 2×top_n 个） |
| `max_speed_tests` | 40 | 最多测速多少个（按延迟优先，控制流量） |
| `speed_test_bytes` | 10000000 | 单次下载字节数（10MB） |
| `speed_test_timeout` | 8 | 单次下载最长秒数 |
| `latency_rounds` | 3 | 每个 IP 握手测试次数（取最快） |
| `latency_timeout` | 1.5 | 单次握手超时（秒） |
| `latency_concurrency` | 64 | 延迟测试并发 |
| `speed_concurrency` | 8 | 测速并发 |
| `worker_url` / `update_key` | 空 | 推送目标与密钥 |

## 行为约定

- **没有任何 IP 通过筛选时不推送**，Worker 上的旧数据保持不变（不会把好数据清空）。
- 单个源抓取失败只记警告，继续用其它源。
- `cf_random` 每次覆盖写入（每天全新样本）；其余源支持 `--keep` 合并去重。

## 实测性能（i3-4170 / 8G）

| 阶段 | 耗时 |
|---|---|
| 拉取 642 个候选 | 6 s |
| TCPing 642 个（单端口） | 27 s |
| 测速 40 个（10MB/次） | 5 s |
| **合计（单端口）** | **约 32 s** |

> 启用双端口 `[443, 80]` 后，TCPing 与测速各跑两遍，总耗时约翻倍。
> 测速流量也随之翻倍（每端口 60 × 20MB ≈ 1.2GB）。

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 2 | 无可用 IP |
| 3 | 无 IP 通过延迟筛选 |
| 4 | 无 IP 达到速度门槛（未推送） |
| 5 | 缺少 curl |
