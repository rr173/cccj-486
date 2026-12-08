# 多社区会堂双语字幕交换平台（Python + SQLite + HTTP）

多个社区会堂（站点）把活动的**双语可访问字幕**离线编辑后，同步到交换平台；
平台导入**有帧率的字幕交换文件**与**带毫秒时刻的 WebVTT**，按译者授权决定
译文可见范围，交付标准 **SRT / WebVTT** 与一份**可重新导入的伴随清单 `manifest.json`**。

- 仅依赖 Python 3.10+ 标准库 + SQLite（无需 pip 安装任何第三方包）。
- 站点端与平台端是**两个相互独立的 HTTP 进程、两个相互独立的 SQLite 文件**，
  可分别启动、杀死、重启，状态全部持久化。
- 端到端可重跑验收：`./run_acceptance.sh`（或 `python3 scripts/acceptance.py`），
  最终结果 **145/145 检查通过**；另有 27 个单元测试与 7 份独立解析器验收报告
  （R1/R2/R3/R4、特殊 VTT/SRT、独立平台帧率直导）全部 ok
  （见 `runtime/acceptance/acceptance-report.json` 与 `runtime/acceptance/reports/`）。

---

## 1. 一键验收（推荐先看这个）

```bash
cd /workspace/subtitle_exchange
./run_acceptance.sh            # 重新生成样例 -> 清空 runtime/acceptance -> 跑全部场景
# 或：
python3 scripts/make_samples.py
python3 scripts/acceptance.py
python3 -m unittest discover -s tests -v     # 27 个单元测试
```

验收脚本自动完成（全部断言并写报告）：

| 场景 | 覆盖位置 |
|---|---|
| 样例生成：帧率交换 JSON（fps=`24000/1001`）、CRLF 双语 WebVTT、特殊换行 SRT/VTT | `scripts/make_samples.py` |
| 平台未启动时两个站端独立启动、离线导入与修改、发件箱排队 | acceptance 阶段 2 |
| 启动平台后两站同步；同一原文跨站冲突，**两套修改都保留** | 阶段 3 + `tests/test_sync_conflict.py` |
| 幂等批次重放、站点令牌/管理员令牌鉴权 | 阶段 3 |
| **独立重启**站端 A、站端 B、平台（含锁定后再次重启平台） | 阶段 4–5 |
| 审核锁定 B 方案；改选被拒；重启后锁定仍在；三种旧回放被抵住（同批次幂等 / 落败修订 `already_recorded` / 新修订旧回放 `409 segment_locked` 并写拒绝记录） | 阶段 5 |
| 授权 G1 `[0,12000ms]` 优先级 10 与后补 G2 `[10000,22022ms]` 优先级 100 部分重叠；重叠片段决定性授权为 G2 | 阶段 6 + `tests/test_visibility.py` |
| 撤 G1（`scope_type=grant`）→ seg-001~003 译文隐藏、seg-004~008 经 G2 仍可见（R2，5 条译文） | 阶段 7 |
| 特殊换行样例由平台**直接导入两种格式**，多行/行首行尾空格逐字保留 | 阶段 8 |
| 按 `work` 作用域全撤 → R3 译文 0 条（SRT 0 字节、VTT 仅头），8 条合法原文照常发布，双语文件退化为纯原文 | 阶段 9 |
| 六个公开文件经 HTTP 真实下发并与磁盘逐字节一致；**独立解析器** `scripts/independent_verify.py`（与生产解析器无共享代码）核对 文件 ↔ `/public/cues` ↔ 检索索引；撤权短语在文件与搜索中均消失 | 阶段 6–9 |
| 同格式 parse→render 两轮逐字节稳定、时间码零漂移；精确有理数换算断言 | 阶段 6 + `tests/test_timecode.py` |
| `manifest.json` 导入**全新临时库**重新发布，六个文件 SHA256 全部一致；HTTP 回导后再发布（R4）与 R3 逐字节相同 | 阶段 10 + `tests/test_publish.py` |
| 另起干净平台实例，经平台自身 `/api/import` 直接导入帧率交换文件（有理换算落库、授权后 8/8/8 交付并独立验收） | 阶段 11 |

运行产物：

```
runtime/acceptance/
  platform.db                 # 平台 SQLite（站点注册/同步/冲突/授权/发布/索引）
  sites/hall-a.db, hall-b.db  # 两个站点各自的 SQLite（含 outbox）
  public/<WORK>/releases/<rid>/*.srt|*.vtt|manifest.json
  reports/verify-*.json       # 独立解析器验收报告
  logs/*.log                  # 三个 HTTP 后端的 stdout/stderr
  acceptance-report.json      # 141 项检查的结构化结果
  run_info.json               # 本次动态端口与令牌
```

脚本每次启动清空 `runtime/acceptance/`，因此可反复重跑；端口动态分配，不依赖固定端口。

---

## 2. 手动启动两个后端

```bash
ROOT=/workspace/subtitle_exchange
cd "$ROOT"

# 1) 平台库 + 站点令牌 + 作品
python3 launch_platform.py init-db --db runtime/demo/platform.db
python3 launch_platform.py register-site --db runtime/demo/platform.db \
    --site-id hall-a --token tok-a --name "东巷会堂"
python3 launch_platform.py register-site --db runtime/demo/platform.db \
    --site-id hall-b --token tok-b --name "西巷会堂"
python3 launch_platform.py create-work --db runtime/demo/platform.db \
    --work-id W-QS-01 --title "春季邻里讲座"

# 2) 启动平台（端口 18080，管理员令牌 admin-demo-token）
python3 launch_platform.py serve-platform \
    --db runtime/demo/platform.db --public-root runtime/demo/public \
    --host 127.0.0.1 --port 18080 --admin-token admin-demo-token

# 3) 另开终端，启动两个相互独立的站点
python3 launch_site.py serve-site --db runtime/demo/hall-a.db \
    --site-id hall-a --site-token tok-a \
    --platform-url http://127.0.0.1:18080 --port 18081
python3 launch_site.py serve-site --db runtime/demo/hall-b.db \
    --site-id hall-b --site-token tok-b \
    --platform-url http://127.0.0.1:18080 --port 18082
```

> 启动器会自行把项目根加入 `sys.path`，所以 `python -I launch_*.py ...`
> 隔离模式也可运行（验收脚本正是以 `-I` 拉起后端）。

手动体验完整数据流可直接参考 `scripts/acceptance.py` 的 HTTP 调用序列；
也可用 CLI 直接导入/发布/授权/撤回/审核：

```bash
python3 -m subtitle_exchange.cli import-file --db runtime/demo/platform.db \
    --format frame_exchange --path samples/hall_a_frame_exchange.json
python3 -m subtitle_exchange.cli grant --db runtime/demo/platform.db \
    --work-id W-QS-01 --translator tr-chen --scope-type time_range \
    --scope-ref '{"start_ms":0,"end_ms":22022}' --priority 100
python3 -m subtitle_exchange.cli publish --db runtime/demo/platform.db \
    --public-root runtime/demo/public --work-id W-QS-01
python3 -m subtitle_exchange.cli manifest-verify \
    --manifest runtime/demo/public/W-QS-01/releases/<rid>/manifest.json \
    --out-root runtime/demo/repro
```

---

## 3. 架构与代码地图

```
subtitle_exchange/
  timecode.py          # Fraction 精确有理数帧↔毫秒、声明舍入(half_up/half_even/floor/ceil/trunc)、SRT/VTT 时间码
  db.py                # SQLite schema（WAL）、Database 连接工厂
  repository.py        # 只读查询 + 自研倒排检索索引（拉丁分词 / 中文单字+二元组）
  parsers/
    srt.py             # 生产 SRT 解析器（解析器 A）
    vtt.py             # 生产 WebVTT 解析器（解析器 B，cue id / <v> 说话人 / NOTE 块）
    exchange.py        # 帧率交换 JSON 与伴随清单的规范化校验（同一 schema subtitle-exchange/1）
  writers.py           # 确定性 SRT/VTT 渲染 + 双语组合（同输入逐字节稳定）
  manifest.py          # manifest.json 文档与“仅清单可无损保留字段”声明
  visibility.py        # 授权覆盖判定、(priority,version,granted_at) 版本优先级、撤回作用域扣除
  ingest.py            # 三种文件 -> 统一 sync ops；帧换算落地；VTT 双语分隔约定
  sync.py              # 批次幂等、修订不可变、跨站冲突、审核锁定守卫、旧回放拒绝、站点本地落库
  admin.py             # 站点注册/作品/授权/撤回/审核锁定服务
  publish.py           # 可见范围视图 -> 6 个真实文件 + manifest + release_cues + 索引（同事务）
  httpclient.py        # 标准库 JSON HTTP 客户端（站点同步用）
  web.py               # BaseHTTPRequestHandler JSON 基础设施、安全文件下发
  site_server.py       # 站点 HTTP 后端：/site/ingest /site/edit /site/sync /site/outbox ...
  platform_server.py   # 平台 HTTP 后端：/api/sync/batch /api/import /api/authorizations ... /public/*
  cli.py               # 全部命令行子命令
scripts/
  make_samples.py      # 单一 cue 表生成全部样例（时间与换算共用 timecode）
  acceptance.py        # 141 项端到端可重跑验收（编排进程/重启/HTTP/独立验收器）
  independent_verify.py# 与生产代码完全独立的第二套 SRT/VTT 解析器 + 文件/API/索引一致性核对
tests/                 # 27 个 unittest（时间、往返、授权、冲突锁定、发布与清单复现）
samples/               # 生成的样例与 special_expected.json 期望值
run_acceptance.sh      # 一键入口
```

数据流：

```
站点 A 离线工具(帧率 JSON) ──┐
                            ├─ 站点 SQLite + outbox ──HTTP 批次──▶ 平台 SyncService
站点 B Web 编辑器(CRLF VTT) ─┘            (离线可排队)                  │
                                                                      ├─ 不可变修订/冲突/审核锁定
                                                                      ├─ 授权/撤回 -> visibility 引擎
                                                                      └─ Publisher
                                                                           ├─ releases/<rid>/*.srt|*.vtt（真实文件）
                                                                           ├─ manifest.json（全量可重导 + 字段声明）
                                                                           └─ release_cues + search_terms（同一事务索引）
                                                                                    │
公开端 /public/files/... 读真实文件；/public/cues 与 /public/search 读同一发布行与索引
```

---

## 4. 关键语义说明

### 4.1 时间：精确有理数 + 声明舍入 + 同格式不漂移

- 帧率一律解析为 `Fraction`（支持 `"24000/1001"`、`"25"`、`"23.976"`），
  `ms = frame * 1000 / fps` 全程无浮点。
- 只有写入毫秒整数时间码时按文档声明的舍入策略取整（默认 `half_up`：
  非负数 `floor(x + 1/2)`）。精确值（如 `25025/2`）与发布整数（`12513`）同时入库、
  同时进入清单。
- SRT/VTT 原生时间就是整数毫秒，解析即 `Fraction(ms)`；写出器确定性渲染，
  因此 **SRT→SRT、VTT→VTT 的重复导入导出时间码与字节都不再漂移**
  （验收对 6 类文件做了两轮 parse→render 逐字节比对）。
- 多格式/多站点合并同一片段时，帧基准的有理精确值不会被后续毫秒整数覆盖
  （见 `sync.upsert_segment_row` 的合并规则）。

### 4.2 授权、版本优先级与撤回作用域

- 每条译文修订带 `translator_id`；只有该译者在该作品上的**生效授权覆盖片段**时，
  译文才进入译文/双语文件与检索索引。
- 作用域：`work`（全作品）、`segments`（片段键列表）、`time_range`（毫秒窗，区间相交即覆盖）。
- 多个授权同时命中（后补授权与旧授权部分重叠）时，按
  `(priority 越大越优先, version, granted_at)` 选出 `decisive_auth` 并写入
  清单 `visibility_decisions` 与发布行，供审计。
- 撤回（`revocations`）严格按声明作用域：
  - `scope_type=grant` + `auth_id`：仅作废指定授权；
  - `scope_type=work`：该译者在该作品的全部授权作废；
  - `scope_type=time_range` / `segments`：把撤回范围从相关授权覆盖中**扣除**（局部撤权）。
- 原文轨不受授权影响：任何撤权后都能单独发布合法原文（`*.src.*` 始终全量），
  双语文件中被隐藏的译文行直接缺失，退化为原文。
- 每次授权/撤回变化后调用 `POST /api/publish` 生成**不可变新 release**；
  公开指针切换到新 release，旧目录保留。

### 4.3 跨站点冲突与审核锁定（重启后抵抗旧回放）

- 片段以全局稳定 `segment_key` 标识“同一原文片段”（样例中两站共用 `seg-007`，
  Hall B 的 VTT cue 标识符即该键）。
- 同步批次按 `batch_id` 幂等；修订 `revision_id` 全局唯一且**只增不改**，
  冲突双方与所有历史版本都保留在 `track_revisions`。
- 仅当**不同站点**对同一当前原文 head 给出不同文本时建立 `CF-<segment_key>` 冲突；
  同站点连续编辑正常前进；与历史任一修订哈希相同的跨站底稿记为 `duplicate`。
- 审核 `resolve` 选定一方后：所选修订 `locked`、另一方 `loser`、
  `segments.locked_source_rev/current_source_rev` 指向锁定方、`lock_epoch+1`、写审计。
- 锁定后同步守卫（`SyncService._apply_track`）：
  - 锁定修订本身 → `locked_echo`；
  - 已记录旧修订重放 → `already_recorded`；
  - 同 `batch_id` 重放 → 返回首次响应（`idempotent_replay=true`）；
  - **携带新 revision_id 的旧回放/篡改 → `409 segment_locked`**，
    批次记为 `rejected`、写 `sync_rejections`，事务回滚。
  - 所有状态在 SQLite，平台进程重启后守卫继续生效（验收在锁定后重启平台再攻击）。

### 4.4 公开端：真实文件与检索索引同一可见范围

- 一次发布用同一份内存视图生成六个文件与 `release_cues` 行；
  倒排索引 `search_terms` 在同一 SQLite 事务内重建，并先清除本作品旧 release 的索引词
  （`release_cues` 历史行保留作审计）。
- 公开文件路由直接 `open()` 磁盘上的当前 release 文件并校验路径不越界；
  `/public/cues` 读当前 release 的 `release_cues`；`/public/search` 只命中当前索引。
- `scripts/independent_verify.py` 用**另一套独立实现**的 SRT/VTT 解析器
  （不 import 生产包）核对：语法/时间码分隔符/序号、文件与 API 的 cue 三元组
  `(start_ms,end_ms,text)` 多重集完全相等、每条 cue 的抽样检索词可命中、
  禁用短语（撤权译文）在文件与搜索中均为零。

### 4.5 伴随清单与“只能由清单无损保留”的字段

`manifest.json` 与六个交付文件同目录，但**不经公开文件路由下发**（它含被隐藏的
全量译文与治理状态，属交换/审计工件，由 `X-Admin-Token` 的
`GET /api/releases/<rid>/manifest` 或文件系统获取）。它是
`subtitle-exchange/1` 文档，可通过 `POST /api/manifest/import`、
`POST /api/import {format:"manifest"}` 或 CLI `manifest-verify` 重新导入；
`manifest-verify` 会把清单导入全新临时库、重新发布并逐字节比对六个文件。

清单顶层 `lossless_only_fields` 显式声明以下字段**无法由 SRT/WebVTT 无损承载**，
只能由清单保留：轨角色（source/translation 独立轨）、结构化说话人 id、
重叠原因、帧率与原始帧号、精确有理毫秒与舍入声明、修订谱系/站点/冲突/锁定、
授权与撤回及版本优先级、可见性决定性授权、cue 内行结构（含空行边界语义）。

---

## 5. HTTP API 摘要

### 公开（无鉴权，绑定 127.0.0.1）

| 方法路径 | 说明 |
|---|---|
| `GET /health` | 后端角色与 SQLite 计数 |
| `GET /public/works` | 作品与当前 release |
| `GET /public/scope?work_id=` | 当前发布计数与逐片段授权判定决策 |
| `GET /public/cues?work_id=&kind=source\|translation\|bilingual` | 当前 release 的 cue（与文件同内容） |
| `GET /public/search?q=&work_id=&kind=` | 倒排索引检索（中文二元组/拉丁词） |
| `GET /public/files/<work_id>/<artifact>` | 真实交付文件；artifact ∈ `source-srt/source-vtt/translation-srt/translation-vtt/bilingual-srt/bilingual-vtt` |

### 站点端（站点进程，本地）

`POST /site/ingest`（`{format,content,work_id?,options?}`）、
`POST /site/edit`（离线改一条轨，可指定 `revision_id/parent_revision_id`）、
`POST /site/sync`（推送 outbox）、
`GET /site/segments[?work_id=]`、`GET /site/segments/<key>`、`GET /site/outbox`、`GET /health`。

### 平台站点同步（`X-Site-Id` + `X-Site-Token`）

`POST /api/sync/batch`，体为 `{batch_id, site_id, operations:[...]}`；
`batch_id` 幂等；锁定片段的非法旧回放返回 409。

### 平台管理（`X-Admin-Token`，默认 `subx-admin-token`，验收用 `admin-demo-token`）

`POST /api/works`、`POST /api/import`（srt/webvtt/frame_exchange/manifest 直接导入）、
`POST /api/manifest/import`、`GET /api/conflicts[?status=]`、
`GET /api/conflicts/<id>`、`POST /api/conflicts/<id>/resolve`、
`GET/POST /api/authorizations`、`GET/POST /api/revocations`、
`GET /api/sync/rejections`、`POST /api/publish`、
`GET /api/releases?work_id=`、`GET /api/releases/<rid>/manifest`。

---

## 6. 输入格式约定

- **帧率字幕交换文件**（`samples/hall_a_frame_exchange.json`）：
  JSON，`kind="frame-exchange"`，顶层 `fps`（有理数串）、`rounding`、
  `cues[]` 含 `segment_key/seq/start_frame/end_frame/overlap_reason/speaker{id,name}`
  与 `tracks[]`（`role=source|translation`、`lang`、`text`+`lines`、
  译文轨带 `translator_id`）。
- **WebVTT 网页字幕**（`samples/hall_b_web.vtt`）：标准 `WEBVTT` 头、毫秒点号时间码、
  cue 标识符即稳定 `segment_key`、`<v 说话人>…</v>`、CRLF 行尾；
  本项目的双语导入约定为 cue 内单独一行 `---` 分隔原文块与译文块（两块内部均可多行），
  由 `options.bilingual=true, track_separator="---", default_translator_id="tr-chen"` 开启。
  不使用分隔约定时，整段负载作为原文轨（特殊换行样例即如此）。
- **SRT**：标准逗号毫秒、序号连续、块间空行；CRLF/多行/标签均可解析。
- 交付的 SRT/VTT 均为 LF、确定性序号与时间码；空译文分别表现为 0 字节 SRT 与仅 `WEBVTT` 头 VTT。

## 7. 测试与重跑

```bash
python3 -m unittest discover -s tests -v     # 27 项
python3 scripts/independent_verify.py --help # 独立验收器可对任意运行中的平台+release 目录使用
./run_acceptance.sh                         # 全量端到端，幂等可重跑
```

环境无 ffmpeg，因此“公开格式可播放”由两套严格语法解析器
（生产解析器 + `independent_verify.py` 独立解析器）按公开规范逐文件校验
（头部、时间码正则与逗号/点号分隔符、序号连续性、时间不倒挂、块结构、多行文法）。
若机器装有 ffmpeg，可用 `ffmpeg -i <file>.srt -f null -` 或
`ffmpeg -i <file>.vtt -f null -` 做额外解复用校验（脚本未强依赖）。

## 8. 设计取舍与边界

- 纯标准库实现，便于在隔离/离线环境运行；HTTP 用 `ThreadingHTTPServer`，
  每请求短 SQLite 连接（WAL + busy_timeout），适合本任务的多站点演示与验收规模。
- 公开端绑定 `127.0.0.1`；生产部署应置于反向代理/鉴权之后，并为管理令牌与站点令牌
  使用密钥管理而非样例值。
- 检索为自研确定性倒排索引（拉丁词 + 中文单字/二元组），不依赖 FTS5 编译选项，
  中文短查询与短语均可控；需要更强排序时可在 `repository.search` 后替换为 FTS5。
