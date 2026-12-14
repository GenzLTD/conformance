# 发布后置只读门禁（L0 / L7）

本文只讲**发布之后**用 `run.py` 做的两件事：

1. **L0**：两轨 `/health` 存活 + 区域期望字段（`deploy_track` / `llm_provider` / `qcc_configured` / `looma_sha_kind`）；
2. **L7**：无授权请求打两轨，断言 `401/403` 状态码与错误信封逐字一致。

它**不部署、不写库、不读本机那四棵树、不装任何依赖**（Python 3.10+ 标准库即可），
所以可以挂在任何发布流程的尾部，也可以在本机直接跑。L1–L6 仍然只在联调态人工执行。

---

## 一、为什么只挂 L0 / L7

| 层 | 需要什么 | 能否进发布门禁 |
|---|---|---|
| L1 入口一致 | 本机 4 个源码树 | ❌ CI 没有这些树 |
| L2/L3 调用面 | 本机 `:3333` 网关 + baseline | ❌ 发布环境不跑本机栈 |
| L4 鉴权矩阵 | 写夹具账号（register/login） | ❌ 会写现网数据 |
| L5 端内守卫 | `npx jest` + 小程序仓 | ❌ 依赖前端仓与 node |
| L6 身份面 | L4 token + PG/SQLite | ❌ 写库 + 需要数据库 |
| **L0 双轨 health** | 公网 HTTPS/HTTP | ✅ 只读 |
| **L7 契约信封** | 公网 + 两个无授权探针 | ✅ 只读 |

L0/L7 的共同点：**输入只有 URL，输出只有 PASS/FAIL**。这正是"发布后置"需要的形状。

---

## 二、跑之前先确认的三件事

1. **地址从环境变量来**，不要改 `manifest.json`：
   - `CONFORMANCE_CN_BASE`（默认 `http://106.52.73.17`）
   - `CONFORMANCE_OVERSEAS_BASE`（默认 `https://api.szbolent.com`）
   - `CONFORMANCE_MANIFEST` 可指向另一份 manifest（等价 `--manifest`）
   - 海外轨域名已于 2026-12 迁移：**`api.genz.ltd` 废弃 → `api.szbolent.com`**（旧域名已无 A 记录，本仓文档中的历史记录已统一改写为新域名）。
2. **单轨还是双轨**：
   - `--tracks cn`：只验 106。**106 单独发布时用这个**——SG 可能还钉在旧版本，`same_keys` 会红，但那是预期，不是缺陷。
   - `--tracks cn,overseas`：双轨发布 / 两轨 pin 已对齐时用；此时 `looma_sha` 必须相等，L7 信封必须逐字相等。
3. **只用只读模式**：`--prod --only L0,L7`。`--prod` 会跳过读取本机树，也不会跑 L4/L6。

> ⚠️ **海外轨默认地址当前还不能验收（2026-12-14 实测，务必先读）**
> - `api.szbolent.com` 的 A 记录指向 **106.52.73.17**（与 `szbolent.com` 同一台，即境内轨）；
> - 该机 nginx 只声明了 `server_name szbolent.com www.szbolent.com`，带 `Host: api.szbolent.com` 落到默认站点 → `302`；
> - 该机未监听 443，`https://api.szbolent.com` 连接被重置（curl 35）；
> - 旧域名 `api.genz.ltd` 已无 A 记录；SG 节点 `139.180.184.25` 在本机网络不可达（超时）。
>
> 因此 `--tracks cn,overseas` 用默认值**必然红**（这是真实缺口，不是门禁 bug）。要让它可用，需在 SG 节点：
> ①加 `server_name api.szbolent.com` + 证书（或把 A 记录指向 SG），②确认 `/health` 返回 SG 的 `deploy_track=vultr` 口径，
> ③再用 `CONFORMANCE_OVERSEAS_BASE=https://api.szbolent.com --tracks cn,overseas` 复跑。
> 过渡期 CI 用默认单轨 `cn`，完全不受影响。

---

## 三、用法

```bash
# 看解析后的地址与期望（不发请求，CI 里先跑这一步排错）
python3 run.py --print-config --tracks cn

# 发布后置门禁：106 单轨
python3 run.py --only L0,L7 --prod --tracks cn

# 双轨（两轨 pin 已对齐时）
python3 run.py --only L0,L7 --prod --tracks cn,overseas
```

环境覆盖示例（预发 / 换 IP / 本地反代）：

```bash
CONFORMANCE_CN_BASE=http://10.0.0.12 \
CONFORMANCE_OVERSEAS_BASE=https://staging.example.com \
python3 run.py --only L0,L7 --prod --tracks cn
```

缺变量且没有 `:-` 默认值时会**直接退出**（`SystemExit`），不会用占位地址继续跑。

### 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 无 FAIL（PASS / WARN / SKIP 都不影响） |
| `1` | 有 FAIL（连不通、状态码不符、区域期望不符、双轨信封不一致） |
| `2` | 参数错误（如 `--tracks bogus`） |

产物固定写在脚本目录：`report.md`（人看）+ `report.json`（机器消费），两者都已在 `.gitignore`。

---

## 四、挂到 deploy-orchestrator

`deploy-orchestrator` 的 `deploy-all.yml` 末尾有独立的 `conformance` job（`needs: [verify]`，`if: always()`），
只读执行本仓的 L0/L7：

- 输入 `conformance_gate`（默认 `true`）：关掉就完全跳过；
- 输入 `conformance_tracks`（`cn` / `both`，默认 `cn`）：106 发布用 `cn`，双轨发布用 `both`；
- 变量 `CONFORMANCE_OVERSEAS_BASE`（可选）：海外轨地址，默认 `https://api.szbolent.com`；
- 大陆轨地址复用已有的 `DEPLOY106_HOST`。

本地等价命令（在 `deploy-orchestrator` 仓根）：

```bash
CONFORMANCE_DIR=../conformance ./scripts/conformance-gate.sh
```

### 前置条件

| 项 | 说明 |
|---|---|
| `ORCH_TOKEN` | 除了 thomas-core / looma-zervi 的 Actions 权限，还要能**读私仓** `GenzLTD/conformance`（classic PAT 的 `repo` 已覆盖；fine-grained PAT 要加该仓 `Contents: read`） |
| 网络 | GitHub runner 需能访问 `http://106.52.73.17`（实测公网可达）与海外轨域名 |
| Python | workflow 用 `actions/setup-python@v5`（3.12）；本机 3.10+ 即可 |

---

## 五、红了怎么读

| 现象 | 先查什么 |
|---|---|
| `境内轨 /health` = `0` | 106 的 nginx / 安全组 / 服务是否停；runner 出网是否被限 |
| `/health` 200 但 `looma_sha_kind=unknown` | 部署方式变了（不是 `deploy_tip` 软链），先对齐发布口径再改 expect |
| `区域.llm_provider` 不符 | 106 `/home/ubuntu/looma/.env` 的 `LLM_PROVIDER_POLICY` / 根 `.env` 是否盖住 `backend/.env` |
| `区域.qcc_configured=false` | 凭据被清空或 env 模板回滚 |
| L7 `auth_profile_unauth` 401 → 403/200 | 鉴权中间件顺序变了；403/200 都说明"未授权也进了业务" |
| L7 `ask_unauth` 不是 403 `consent_required` | 招聘会 / AI 问答开关（`JOBFAIR_ENABLED`）被改 |
| 双轨 `looma_sha` 不等 | 正常发布漂移：单轨发布会造成；确认是否该发双轨，而不是直接改断言 |
| 信封 `message` 文案变了 | 两轨任一改了文案；这是**契约变更**，要两轨同时发 |

> 不要为了变绿而改 `manifest.tracks.expect`。expect 是产品口径（106=looma/deepseek/qcc），
> 不是"当前线上是什么"。改它等于把门禁改成橡皮图章。

---

## 六、局限（说清楚，不假装）

- **不覆盖业务成功路径**：L0/L7 只证明"服务在、鉴权边界在"，不证明登录/问答/投递真的可用；
- **不覆盖 UI**：iOS / 鸿蒙 / 小程序界面、冷启动恢复、真机网络切换仍需人工（见 README §六）；
- **不覆盖数据面**：身份分裂、配额、roster 对齐仍归 L4/L6（联调态跑）；
- **不是 7×24 监控**：只在发布后跑一次，两次发布之间的漂移看不到；
- **manifest 含夹具凭据**：即使门禁不用 `auth` 段，仓库也必须保持私有。
