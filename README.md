# 三端一致性验收器（three-end conformance）

小程序 / iOS / 鸿蒙 指向同一套后端，但三端分属三个仓、配置形态各异，过去只能靠"人去点一遍"。结果是：
**每次核验都是一次性动作，没人能证明下次还成立，也无法区分"真的通了"和"看起来通了"。**

本目录把这件事收敛成一个命令：`python3 run.py`。

> 真 looma 上线后的修订方案见 **`PLAN.md`**（身份面分裂 P0 + 8 条真 404 + 执行顺序）。

---

## 一、"一致"到底指什么（四条不变量）

| # | 不变量 | 机器判据 |
|---|---|---|
| I1 | **入口一致**：三端解析出的 origin 两两相等，且只能是「LAN 联调」或「生产」两者之一 | 从 4 个落点提取后做集合比较 |
| I2 | **无假成功**：任一端源码里声明的 `/v1/*`，不能在网关落到 `legacy-stub` 或 404 | 逐路径探测 + 响应体分类 |
| I3 | **共用路径真存在**：被 ≥2 端引用的路径必须是网关显式注册路由 | 交集 + 分类断言 |
| I4 | **鉴权契约一致**：无 token / 坏 token → 401 且带 `{error, message}`；有效 token → 200 且带 `email` | 三态矩阵 |

> 注意：**"三端路径集相同"不是目标**。鸿蒙对齐了整个后端面（122 条），小程序只用 10 条，
> 这是产品形态差异，不是不一致。真正要防的是"某端调用了一个后端其实没有的路径，
> 而桩又回了 200"——这正是 I2/I3 要杀的。

## 二、为什么单点核验一定会被骗（桩时代的教训，保留以防回归）

2026-11-14 12:45 之前，`:5200` 跑的是 `legacy-stub`（Python，非真 looma）。它对**任何**路径都返回：

```json
{"via": "legacy-stub", "method": "GET", "path": "/v1/任意乱写", "auth": ""}
```

所以 `curl` 看到 200 不代表路径存在。判据必须是**响应体里的 `via` 标记**，而不是状态码。
这也是 `classify()` 的核心：`STUB` 与 `OK` 必须分开。

真 looma 上线后乱写路径返回真 `404 {"error":"not_found"}`，`STUB` 分类自然归零——
但桩退场也把 8 条真 404 暴露了出来（见 `PLAN.md` 第 2 节），这正是保留该分类的价值。

## 三、七个层

| 层 | 检查 | 失败意味着 |
|---|---|---|
| **L0** 环境 | 网关 `/health`、en0 与入口主机一致、`:5200` 身份是否为 `looma-backend`、`:5433` 仅作参考 | 环境没准备好，后面都不可信 |
| **L1** 入口 | 4 个配置落点（小程序 switch、iOS xcconfig、鸿蒙 config.ts、两个适配器默认值）+ 本地配置未被 `git add` | 有端指错地址，或差点把本地地址提交 |
| **L2** 调用面 | 每端声明的路径逐条探测、分类；参数化前缀补探 `前缀/probe-id` | 端调用面存在真缺口；或本地不可验证 |
| **L3** 共用路径 | ≥2 端共用的路径分类 | 三端一起假成功 |
| **L4** 鉴权 | 夹具账号三态矩阵 | 鉴权面行为漂移 |
| **L5** 端内守卫 | 小程序 `config.test.ts` 模式自适应（联调态应红、收工态应绿） | 开关与守卫断言脱节 |
| **L6** 身份面 | token 归属（iss/sub）、token→`/v1/quota`、token→游戏画像 `id` 非空、PG 与 SQLite 用户集合对比 | 登录成功但下游不认这个用户（身份面分裂） |

## 四、判定口径（关键设计）

| 结论 | 含义 | 影响退出码 |
|---|---|---|
| `PASS` | 断言成立 | 否 |
| `WARN` | 下游服务未启动（如 enterprise :3010） | 否 |
| `UNVERIFIED` | 路径被桩吞掉，本地无法判定真实行为 | 否（`--strict` 时为是） |
| `FAIL` | 真缺口：404 / 连不通 / 入口不一致 / 身份面分裂 | **是** |

刻意把"桩"与"缺口"分开，是为了让脚本在**有限的本地环境里仍然长期可用**：常红等于没人看。
桩已于 2026-11-14 12:45 退场，`UNVERIFIED` 当前为 0；`--strict` 现在是默认期望的用法。

## 五、用法

```bash
cd ~/Desktop/declare/conformance
python3 run.py                 # 全量，输出 report.md / report.json，退出码 0/1
python3 run.py --only L1,L4    # 只跑某几层（改完配置先跑 L1，几十毫秒）
python3 run.py --strict        # 真 looma 就绪后：落桩也算失败
python3 run.py --record        # 重新记录 baseline（接口行为基线）
```

产物：

- `report.md` — 人看的表格，带每条的期望/实际/备注
- `report.json` — CI 消费
- `baseline.json` — 上次每条路径的分类，用于漂移检测（第二次运行应 0 漂移）

### 5.1 发布后置只读门禁（L0 / L7）

只跑只读的两层，供 CI 在发布后自动执行；不需要本机那四棵树，也不需要本机栈：

```bash
python3 run.py --print-config --tracks cn          # 先看解析后的地址/期望（不发请求）
python3 run.py --only L0,L7 --prod --tracks cn     # 106 单轨
python3 run.py --only L0,L7 --prod --tracks cn,overseas   # 双轨（两轨 pin 已对齐时）
```

- 地址由 `CONFORMANCE_CN_BASE` / `CONFORMANCE_OVERSEAS_BASE` 注入，manifest 内写成 `${VAR:-默认值}`；
- 单轨跳过 `same_keys` / 信封相等断言，避免"另一轨旧 pin"造成假红；
- `--prod` 强制只读：不读本机树、不跑 L4/L6 写库。

> **海外轨域名迁移（2026-12）**：`api.genz.ltd` 已废弃，默认改为 `https://api.szbolent.com`；
> 旧域名现已无 A 记录。迁移期间 `api.szbolent.com` 仍解析到 106.52.73.17 且无 443，
> 所以 `--tracks cn,overseas` 用默认值会红（真实缺口，见 `docs/POST_RELEASE_GATE.md` §二的告警块），
> CI 默认单轨 `cn` 不受影响。

完整说明、CI 挂载方式与失败处置见 [`docs/POST_RELEASE_GATE.md`](docs/POST_RELEASE_GATE.md)。

## 六、必须人工的部分（脚本不假装能覆盖）

1. **iOS / 鸿蒙真机与模拟器的 UI 行为**：登录、点按、页面跳转。工程无 UI 测试 target，模拟器钥匙串为加密 blob 无法注入假 token。
2. **iOS 冷启动恢复链**（旧 token → 401 → 清钥匙串 → 重登录 → 恢复）：服务端契约由 L4 覆盖，客户端分支只能手工点一遍，或日后补 XCUITest。
3. **鸿蒙编译与签名**：需 DevEco，命令行无法替代。
4. **真机网络**：小程序真机能否连通 LAN，取决于手机与 Mac 同网段、防火墙放行；脚本只能验证 Mac 侧。
5. **主体与提审资质**：仓库文件无法证明微信侧登记主体。
6. **起 looma（`:5200`）必须用人工终端**：自动化工具的后台进程会带 `CODEBUDDY_SAFE_DELETE_SANDBOX=1`，
   Chroma 打不开 → `/v1/ask` 的 `sources=[]`，RAG 静默降级成模板/泛答。判定方法：
   `/bin/ps -o pid=,tty=,command= -p <pid>`（应是 `ttysXXX`）＋ `/bin/ps eww -p <pid> | grep -c '^CODEBUDDY'` 应为 **0**。

## 七、怎么"确保验证成功"（机制而非承诺）

1. **单一提取点**：每端只有一个 origin 落点、一组 glob，配置一漂就红，不靠人记得住；
2. **分类而非观感**：用 `via` 标记把"假 200"识别出来，杜绝"curl 通了就算过"；
3. **可重复**：无随机、无 LLM、无 UI；同一环境连跑两次结果必须一致（已实测 0 漂移）；
4. **退出码即结论**：`run.py` 返回非 0 就是没过，可直接挂 CI / pre-push；
5. **分层可定位**：红了直接看层号——L1 是地址，L2/L3 是接口面，L4 是鉴权，L5 是端内守卫。

## 八、当前状态（2026-11-15 00:4x 实测，三端问答栏全通 + 身份面已收口 + 内容层降级清零）

- **身份面已统一（写侧 + 读侧 + id 口径）**：19 个仅 PG 存在的账号按原 id/hash 迁入 SQLite（缺失 0，**按 `lower(email)` 对拍**；按 id 曾有 4 条种子行错位，**v2.9 已对齐、现已逐行相等**，见 `PLAN.md` 第 1 节末与 §6），网关以 `env -u ZERVI_DEV_AUTH` 重启，`/v1/auth/*` 全部落到 looma。读侧 v2.2 补了 **JIT 投影建档**：looma 新注册账号首次访问业务服务时按 `sub` 在 PG 建投影行（`email_hash=sha256(trim+lower)`、`supabase_uid=NULL`），此前这类账号在 `Required` 端点一律 401。详见 `PLAN.md` 第 1、3、6 节。
- **8 条 404 全部收敛**：6 条是「声明大于实现」的契约噪声（死常量/文档注释，已清），1 条是真实调用方式错误（`logout` 改清本地凭证），1 条是业务 404 误判（新增 `DOMAIN_404` 分类）。
- **假成功口子已堵**：`gate_write()` 让 resume 四条写路径在「带 token 却解析不出用户」时返 401，不再静默降级 `guest-*` 写库。
- **产品功能待办**（非联调阻断）：`users/update`、`users/avatar`、`ask/history`、`ask/stream` 后端未实现。
- `enterprise`（:3010）未启动，7 条 502，属环境问题。
- `:5433` 无进程，但 pgvector 无消费方，不构成阻塞。

- **种子账号 500 已修（v2.9）**：4 个名册账号的 `sub` 原先是 SQLite 的 uuid4，与 `TEST-IDENTITY.md` 的
  `…0001~0004` 冲突，JIT 撞 `users_email_key` 全线 500。已用 `align_roster_ids.py` 把 SQLite 4 行连同
  **145 个单元格 / 24 个「表.列」**一起对齐到名册 id（先备份、单事务、对拍 0 丢失），
  并把「同邮箱异 id」从 500 改成 **409 `identity_conflict`**。结果：4/4 账号 `sub` = 名册 id、
  `/v1/resume/list` 4/4 200、PG 上原先不可见的 **9 条旧 documents 重新可见**。详见 `PLAN.md` §6。

**账本当前读数（21:24 实测）**：SQLite 73 用户（58 有邮箱）、PG（`genzltd` 库）32 用户（31 有邮箱）、
`PG ⊆ SQLite` 缺失 **0**；名册 4 行两侧同 id；`documents` 44 条，其中 6 条是历史冒烟留下的 `guest-*` 孤儿（未清）。
> PG 要连 `genzltd`（`zervi-rust/.env` 的 `DATABASE_URL`）；连 `looma` 库会得到 43/28 这种完全不同的读数。

**三端问答已改判（v3.1）**：`/v1/ask` 的四棵树契约是 **3:1**（小程序 / iOS / 鸿蒙 `-deveco` 发
`{query, session_history}` 读 `answer`；只有鸿蒙主克隆发 `{message}`），Tatha `:8010` 只认 `message`
且三个 LLM key 全空 —— 网关原先的特判是「为一棵树配的」。已取消特判，`/v1/ask` 落 fallback 到 looma `:5200`，
实测 **200 / 6.21s**。⚠️ v3.1 时内容层仍降级：Chroma 打不开（`sources=0`，无检索）；`/v1/mbti` 仍 502。
**v3.4 已把这条归因收窄**：真因是启动进程带了 `CODEBUDDY_SAFE_DELETE_SANDBOX=1`（沙箱 shell 有、Terminal 起的
服务进程 `CODEBUDDY_*` 为 0），不是「沙箱一律不行」；换普通终端后检索已通，见下段。详见 `PLAN.md` §8.6 / §8.11。

**RAG 检索已真通（v3.4，普通终端实例）**：Jason 在 Terminal.app 起 `:5200`（`b06e03f`，`ttys004`）后，
`POST /v1/ask` **直连 `:5200` 与经 `:3333` 网关都是 200 / `sources_n=3`**，同一请求在 `llm_usage` 落
`deepseek/deepseek-chat/ok`。库本身一直健康（`looma_knowledge=12`、`poetry_full=78,656`，只读+immutable 直查）。
⚠️ 两个坑：① **别从自动化工具侧起 looma**（会带沙箱标记 → `2570 disk I/O error` → `sources=0`）；
② 数 Chroma 条数不能用 `PersistentClient`（库被运行中的 looma 持有时，第二个进程同样报 `2570`）。
⇒ 内容层降级最后一块 `/v1/mbti` 也已收口，见下段。

**`/v1/mbti` 已收口（v3.6，内容层降级清零）**：tatha 在 `planetx-tatha-main` 用
`PYTHONPATH=src .venv/bin/python -m uvicorn tatha.api.app:app --host 127.0.0.1 --port 8010` 起服
（**别用 `uv run`**，`.venv/bin/uvicorn` 解释器路径是坏的）。`POST /v1/mbti` 契约是
`{"text": <自述>}`（≥20 字含性格关键词才出类型），**直连与经网关均 200**（`ISTJ / conf=100`）；
经网关 `/v1/ask` 复测仍 200 / `sources_n=3`，路由改判未被回退。tatha 无 chroma/sqlite 依赖
（纯内存配额），没有 looma 那个沙箱坑，但**自动化侧后台起的实例会随会话回收**——长期在位请人工终端起。
tatha 的三个 LLM key 为空**不影响** `/v1/mbti`（规则计算），而 `ask` 已不路由到 tatha，无需配 key。
⇒ **内容层降级清单清零**：链上不再有「HTTP 通但内容降级」的端点。`PLAN.md` §8.12。

⚠️ **配额日界是 UTC，北京时间 08:00 重置（v3.7）**：`looma` 的 `quota.py:93-94` 用
`datetime.now(timezone.utc).date()` 做配额日期键 ⇒ 日重置在**北京时间 08:00**，不是本地零点。
0–8 点做跨日验收时拿到的 429 是**预期**，别当「没重置」的 bug；`beta_free` 的可用窗口是
每天 08:00 后的前 30 条未缓存提问；探针消耗会记到 UTC 前一天的行上，对账按 UTC 日期取行。
这条只约束 looma（tatha 配额是进程内存字典，重启即清零）。详见 `PLAN.md` §7.8。

**小程序端问答栏也已转绿（v3.5 核验）**：同一栏在 v3.0 栈上是 **502（Connection refused :8010）**；
v3.4 栈上按小程序契约 `{query, session_history}` 经 `:3333/v1/ask` 拿到 **200 / 1.57 s**，
`intent=rag`、`mode=chat`、`answer_len=152`、**`sources_n=3`**，内容与 iOS / 鸿蒙同源。
⇒ 三端问答栏 **HTTP、内容、检索三项全通**；「网关特判只为 1 棵树配的」这处判断在第四棵树上也得到实证。

⚠️ **名册账号的问答配额会咬人（v3.5 新记）**：`beta_free`（`…0001`）2026-11-14 的 `ask` 已 **30/30 顶格**，
未缓存提问实测返 **429 `quota_exceeded`**（`daily_limit=30`、`reason=free_quota_exhausted`）。
闸门位于**缓存之后**——命中缓存既不烧配额、也不受满额影响，所以「偶尔还能 200」不代表配额没满。
复跑问答验收请换名册 **`…0003`/`…0004`**（`pro` 档 `ask` 99999 **且**已有 `ask_rag` 授权，实测 200 / 1.14 s）；
`…0002` 虽然额度也是 99999，但**没有 `ask_rag` 授权**，换过去会从 429 变 403 `consent_required`。
别把 429/403 读成链路回归。详见 `PLAN.md` §7.7。

**问答链路现已由 DeepSeek 直接伺服（v3.3）**：此前日志里的 `402 Payment Required` **不是账户欠费**——
本机有两把 key，根 `.env` 那把余额 **-0.02 CNY**，`backend/.env` 那把 **168.88 CNY**，
而 `dev.sh` 后 source 根 `.env` 把好 key 覆盖了（`backend/.env` 才是部署脚本认的真源）。
停用根 `.env` 的旧 key 后，重启实测 `deepseek failed` **0 次**，三条 ask 分别 **1.62 s / 2.54 s / 2.70 s**。

**审计缺口已补 + provider 组合按区域固化（v3.4，`looma-zervi-dev` `b06e03f`）**：
- DeepSeek **成功**原先不写 `llm_usage`（`central_brain.py:173` 提前 `return`），看板长期少算主 provider；
  现已改为落到底部统一记录，实测 `deepseek · deepseek-chat · ok · 105→52 tok · ¥0.000209 · 1103 ms`。
- 三种 provider 按**合规底线**分区：境内 `deepseek,ollama`、海外 `openai,ollama`（两区都保留本地 ollama 兜底）。
  单一真源在 `backend/src/config.py`：`LLM_PROVIDER_POLICY` + `resolve_llm_provider_order()`；
  `LLM_PROVIDER_ORDER` 显式优先，未设置则按 `DEPLOY_REGION` 推导（未设按境内）。`central_brain` / `app.py` 三处 /
  `admin_routes` 全部共用它，越区 provider 只在日志告警（不硬拦截，避免把兜底一起打挂）。
  海外部署脚本那句 sed 也由 `deepseek,ollama` 改正为 `openai,ollama`。详见 `PLAN.md` §8.11。

**兜底模型也已改指 7B（v3.2）**：真正被代码读的键是 `OLLAMA_MODEL`（`central_brain.py:197`），
根 `.env` 里的 `LLM_MODEL` 是**死键**——所以兜底一直用着最弱的 `qwen2.5-coder:1.5b`。
已改为本机已有的 `qwen2.5:7b`，并把 `API_REQUEST_TIMEOUT` 抬到 180 s（7B 实测 5.5–6.0 tok/s，800 token 上限约需 133 s）（`PLAN.md` §8.9）。

**小程序端联调已实测通过（v3.0）**：微信开发者工具 → `planetx-miniprogram-thomas`（开关 `true`、LAN `:3333`）
→ api-gateway → looma，`401 → POST /v1/auth/wechat 200 → GET /v1/auth/profile 200` 序列复现一致，
账号数 72→72（**登录不建号**：dev 态固定映射到 `planetx.seed@genz.ltd`）。
⚠️ 主克隆已收工、开关 `false` → 打生产，**两棵树不能混开**，切过去不会有任何 diff 提示；详见 `PLAN.md` §7。

当前：`run.py` **29 通过 / 3 警告 / 1 失败**（唯一失败是 L1「三端入口两两相等」——
小程序已回生产源、iOS 与鸿蒙仍指 LAN），退出码 1；
`scripts/local-dev-up/smoke_check.sh`（在 zervi-rust 仓）**PASS=11 FAIL=0，退出码 0**。
⚠️ 这两个脚本打的是 LAN IP / 真入口，**在沙箱里跑会得到假 FAIL**（`Sandbox Intercept Info` 拦截
`192.168.3.96:3333` → L0/L4 全 403）；必须非沙箱执行。
工具：`migrate_identity.py`（身份合并，dry-run 默认）、`align_roster_ids.py`（名册 id 对齐，dry-run 默认）。

## 九、扩展

加一个端：在 `manifest.json` 的 `ends` 加一项（root / origin 规则 / path_globs）。
加一条契约断言：改 `layer4()` 或新增 layer 函数，并在 `main()` 里挂上。
换机器/换网段：只改 `manifest.json` 的 `gateway` 与 `allowed_origins`。

**鸿蒙端核验收口 + 缓存 TTL 口径（v3.8）**：鸿蒙主克隆 `AiChatPage` 已编译装机（HAP 23:03:06）并在真实 App
上三轮运行时验证——此前 §9.2 的「未编译」已过时并订正。P1 隐私门冷启动读回失败已修
（`PrivacyStore.ets`，preferences 直读直写替代 persistProp，冷启动 ×2 不再弹门）。
⚠️ 新口径：**答案缓存 TTL 只有 120 秒**（`ask_routes.py:33`）——「缓存命中不烧配额」只在 120 s 内成立，
跨小时验收不能指望缓存兜住。`b2167a2`（build-profile 模板化）已推鸿蒙主克隆 origin；
⚠️ ~~含签名口令的旧 build-profile 仍在远端 git 历史里~~ **已消解（v3.9）**：4 个口令值 + 6 个证书路径
pickaxe 全历史零命中，口令从未入库，无需改写历史。详见 `PLAN.md` §7.9 / §9.12 / §10.4。

**收工完成 + 生产复验（v3.9，2026-11-15 晨）**：三端 + deveco 四棵树全部回生产入口（联调改动 stash 可恢复），
验收器已改造为模式自适应（收工态下 L4/L6 夹具会写现网数据故 SKIP），收工态复跑
**PASS — 13/0/0/4/0，L1「三端入口两两相等」首次转绿**。生产只读复验：契约层成立（403 consent_required /
401 unauthorized 与本地逐字一致），但发现两个生产缺口——① `/v1/mbti` 两轨生产都 404（tatha 端点未上生产）；
② api.szbolent.com 后端 `eb7b258` 在两个远端仓的任何 ref 中都不存在（Vultr 部署溯源待确认）。
另：**「签名口令历史改写」拍板项经 pickaxe 实测消解**——4 个口令值 + 6 个证书路径从未进入任何提交，
历史本来就是干净的，无需强推。详见 `PLAN.md` §10。

**临时切 106 的独立 e2e 轮（v3.10，2026-11-15 晨）**：四棵树入口临时指 `http://106.52.73.17` 跑完已全部恢复
`https://api.szbolent.com`（收工态 L0/L1/L5 复绿）。conformance 联调态打 106：**20/2/5**（5 FAIL 中 1 个是
误探本机 :5200，真缺口 = `/v1/mbti` ×2 与 `users/profile update` ×2）；单独 e2e 矩阵 **25 ok / 1 fail**，
唯一失败 `POST /v1/ask` → 500「问答服务暂时不可用」。根因候选按可能性：① DeepSeek key 无效/欠费——
「标称 configured」的 `_probe_base` **只验网络可达不验 key**（app.py:123）；② RAG 向量链路（EMBED 默认
openai 优先、106 未配）；③ BrainNotConfigured（低）。定位判据见 `PLAN.md` §11.3。另：微信假 code 已从
`appid missing` 进阶为 `invalid code`（106 已配 AppID）；夹具账号 `conformance106@zervi.test` 残留在 106；
`CANARY_PASSWORD` 待提供后补跑只读 cloudtest 段。详见 `PLAN.md` §11。

**v3.11（2026-11-15 08:27）**：Jason 复核订正三处——① §9.12 与前部「口令历史待强推」过时表述清除（以 §10.4 为准）；
② §11.1 `users/profile update` 由「106 轨差」订正为**两轨共缺的产品待办**（SG 同样 404，同批还有
users/avatar、feedback/*）；③ §11.3 ask 500 根因降为**候选未实锤**（需 llm-ops 值或后端堆栈打实）。
新增 **§12 双轨化路线图**：P0 修 ask + ops 合 main + release tag 双轨重部 + /health 溯源；
P1 run.py 双轨化 + L7 两轨契约 diff + e2e 区域参数化；P2 tatha 上双轨 + e2e 账号规范化。
DoD：两轨 /health 同 commit、双轨读数全绿、L7 零差异、ask/mbti 两轨 200、区域差异只剩 env 声明项。

**v3.12（2026-11-15 08:37）**：Jason SSH 实测两台可达（SG root@139.180.184.25 / Docker bind-mount，
106 ubuntu@106.52.73.17 / systemd+release kit），§12 路线定稿（§12.5）：① fetch 订正——origin/main 实为
42827a2（**PR #53 已合 feat**），真实分叉 main 5 / feat 8，ops 6 笔两边未合（gitignore 同族冲突预警）；
② ask 500 由日志实锤收窄——`All LLM providers unavailable` = deepseek 挂 + 106 无 ollama 兜底；
③ eb7b258 为孤儿 SHA（SG 对象库损坏 + GitHub 无对象），统一版本不可锚定它，须先合流（feat+ops→main）
→ 打 tag → 106 用 release kit、SG 用 compose（先 re-clone/rsync 修 .git）各部一次；
④ 统一的是 git SHA + `/health.git_commit`，运行时形态（Docker vs systemd）与 env（两轨各自维护，
WeChat AppID 相同别误并）不求统一。详见 `PLAN.md` §12.5 / §11.3(v3.12)。

**v3.13（2026-11-15 08:52）**：**双轨统一落地 ✅**——tag `stack-v0.1.18`（commit 381042d，annotated，
ls-remote 实测在 GitHub），两轨 `/health.git_commit` 相同；验收只余区域差（deploy_track / llm 优先序 /
QCC）。**ask 500 真根因实锤并反转 §11.3 排序**：BrainNotConfigured（106 thomas-core 停 35f0465 缺
src.agents），非 LLM 层——日志 `All LLM providers unavailable` 是依赖探测输出，与故障不同因；
core 对齐同 SHA + 重启后 `/v1/ask` 200。合流完整性 cherry 实测：feat 8 笔全进、llm 2 笔重做 SHA 进入，
ops 余 4 笔未合（8fecabe auth 种子需评估）。遗留：PR #54 待合、run.py 双轨化（P1-1/P1-2）、tatha（P2-1）、
SG ask 授权链路补打点。详见 `PLAN.md` §12.6。

**v3.14（2026-11-15 09:11）**：**双轨验证首轮 PASS 33/0/0/1/0**（`run.py --only L0,L1,L5,L7`）。
P1-1/P1-2 关闭：`manifest.tracks`（cn/overseas + expect/region_keys/contract_probes）+ L0 双轨 health
同源检查 + L7 两轨契约信封 diff。DoD-1/2/5 ✅；DoD-3 两轨 HTTP 200（106 内容通，SG 卡 OpenAI 429
——上游配额非代码）；DoD-4 仍缺 tatha。SG 排障链钉死：OPENAI_BASE_URL 空 → OPENAI_MODEL 空（同族
空串陷阱，central_brain 两处 `or` 兜底 = `d24712a` 已推 unify/dual-track-stack）→ 429 上游。
~~⚠️ 现网漂移：SG = 381042d+补丁 ≠ tag，下笔 tag（v0.1.19）重部归位~~——**已关闭**：
SG 现网 `a536904f2` / `stack-v0.1.19`；旧「重部后 L0 同 `git_commit`」期望按 §12.8 作废。
详见 `PLAN.md` §12.7。

**v3.15（2026-11-15）**：**同源键改钉 `looma_sha`**。Dell 复跑 L7 PASS；
L0 仅 `same_keys.git_commit` 红属定义 bug（`del_kv GIT_COMMIT` 后两轨 tip 本应分叉：
cn=`d35ccbb…` / overseas=`a536904…`）。`manifest.tracks.same_keys` 用 `looma_sha`；
`git_commit` 迁入 `region_keys`；可选 `expect.looma_sha_kind`。DoD-1 / Runner gates
（非 GitHub Actions CI；本仓尚无 `.github/workflows`，Actions CI DoD 仍开放）/
SG deploy 前置 / rollback 口径见 `PLAN.md` §12.8。
