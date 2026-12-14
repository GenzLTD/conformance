#!/usr/bin/env python3
"""三端一致性验收器（three-end conformance runner）。

为什么需要它：客户端与网关之间没有统一动作时，"看起来对"无法复现。
本脚本把一致性拆成可判定的层，全部为集合分类 / 状态码矩阵，不打 LLM、不驱动 UI，
因此结果可重复、可进 CI；任何 FAIL 直接以退出码 1 结束。

层定义
  L0 环境前提：网关存活、en0 与入口地址一致、识别 :5200 是否为桩；
     若 manifest 声明 tracks，另做双轨 /health 同源 + 区域期望（P1-1）
  L1 入口一致：4 个配置落点提取 origin，必须两两相等且落在白名单（LAN / 生产）
  L2 调用面覆盖：每端源码声明的 /v1/* 逐个探测，命中桩或 404 即 FAIL（假成功）
  L3 共用路径：被 ≥2 端引用的路径必须是网关显式注册路由，不能是桩
  L4 鉴权契约：无 token / 有效 token / 坏 token 三态与错误信封形状
  L5 端内守卫：小程序 config.test.ts 在联调态应红、收工态应绿（模式自适应）
  L7 两轨契约信封 diff：同一组无授权请求打两轨，401/403 信封逐字比对（P1-2）

用法
  python3 run.py                 # 全量（含 L7，若 manifest 有 tracks）
  python3 run.py --only L0,L7    # 只跑双轨 health + 契约 diff
  python3 run.py --only L0,L7 --prod --tracks cn
                                 # 发布后置只读门禁：不读本机树、只验 106 一轨
  python3 run.py --print-config  # 打印解析后的轨地址/期望后退出（不发请求）
  python3 run.py --record        # 用本次结果覆盖 baseline.json
  python3 run.py --purge         # 结束后删除夹具账号（默认保留以便复用）

环境变量（manifest 内以 ${VAR:-默认值} 引用）
  CONFORMANCE_MANIFEST        覆盖 manifest 路径（等价 --manifest）
  CONFORMANCE_CN_BASE         大陆轨地址（默认 http://106.52.73.17）
  CONFORMANCE_OVERSEAS_BASE   海外轨地址（默认 https://api.szbolent.com）
  CONFORMANCE_GATEWAY         本机联调网关（默认 http://192.168.3.96:3333）
  CONFORMANCE_LOOMA_HEALTH    looma /health（默认 http://127.0.0.1:5200/health）
"""

from __future__ import annotations

import argparse
import fnmatch
import glob
import json
import os
import base64
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST_PATH = Path(os.environ.get("CONFORMANCE_MANIFEST") or (HERE / "manifest.json")).resolve()
BASELINE = HERE / "baseline.json"

CHECKS: list[dict] = []

# ── manifest 加载：${VAR} / ${VAR:-默认值} 环境插值 ─────────────────────────
# 只读门禁（L0/L7）需要按环境注入两轨地址（CI / 本地 / 换网段），
# 但缺变量时必须**直接退出**，不能悄悄用占位地址给出假绿。
_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _expand_env(value, where: str):
    if isinstance(value, str):
        def sub(m: re.Match) -> str:
            name, default = m.group(1), m.group(2)
            got = os.environ.get(name, "")
            if got:
                return got
            if default is not None:
                return default
            raise SystemExit(f"manifest {where}: 环境变量 {name} 未设置，且没有 :- 默认值")
        return _PLACEHOLDER.sub(sub, value)
    if isinstance(value, list):
        return [_expand_env(v, f"{where}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, dict):
        return {k: _expand_env(v, f"{where}.{k}") for k, v in value.items()}
    return value


def load_manifest(path: Path) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return _expand_env(raw, str(path))


MANIFEST = load_manifest(MANIFEST_PATH)


def add(layer: str, target: str, expect: str, actual: str, verdict: str, note: str = "") -> None:
    CHECKS.append(
        {"layer": layer, "target": target, "expect": expect, "actual": actual, "verdict": verdict, "note": note}
    )


# ── HTTP ────────────────────────────────────────────────────────────────────


def http(path: str, method: str = "GET", token: str | None = None, body: dict | None = None, timeout: int = 5):
    url = path if path.startswith("http") else MANIFEST["gateway"].rstrip("/") + path
    data = None
    headers = {"Accept": "application/json", "User-Agent": "conformance-runner/1.0"}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace"), r.headers.get("content-type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace"), e.headers.get("content-type", "")
    except Exception as e:  # 连接失败等
        return 0, f"__transport_error__: {e}", ""


def classify(status: int, body: str) -> str:
    if status == 0:
        return "UNREACHABLE"
    if status == 404:
        # 两种 404 必须分开：路由不存在 vs 资源/分享码不存在。
        # 前者是真缺口，后者说明路由存在、只是参数无效（如 /v1/referral/profile-view/<code>）。
        if "Endpoint " in body and "not found" in body:
            return "NOT_FOUND"
        return "DOMAIN_404"
    if MANIFEST["stub_marker"] in body:
        return "STUB"
    if status in (401, 403):
        return "AUTH_REQUIRED"
    if status == 405:
        return "METHOD_ONLY"
    if status >= 500:
        return "DOWNSTREAM_DOWN"
    if status < 400:
        return "OK"
    return f"OTHER_{status}"


REGISTERED_CLASSES = {"AUTH_REQUIRED", "METHOD_ONLY", "OK", "DOWNSTREAM_DOWN"}


# ── 源码提取 ─────────────────────────────────────────────────────────────────


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def extract_origin(rule: dict, root: str) -> tuple[str | None, str]:
    """返回 (origin, 证据描述)。"""
    f = Path(root) / rule["file"]
    txt = _read(f)
    if not txt:
        return None, f"{rule['file']}: 读不到"
    kind = rule["kind"]
    if kind == "miniprogram":
        sw = re.search(r"USE_LOCAL_GATEWAY\s*=\s*(true|false)", txt)
        local = re.search(r"LOCAL_GATEWAY_ORIGIN\s*=\s*'([^']+)'", txt)
        prod = re.search(r"PRODUCTION_ORIGIN\s*=\s*'([^']+)'", txt)
        if not (sw and local and prod):
            return None, f"{rule['file']}: 三个常量未齐"
        on = sw.group(1) == "true"
        return (local.group(1) if on else prod.group(1)), f"{rule['file']} (switch={sw.group(1)})"
    if kind == "xcconfig":
        m = re.search(rf"^{re.escape(rule['key'])}\s*=\s*(.+)$", txt, re.M)
        if not m:
            return None, f"{rule['file']}: 无 {rule['key']}"
        return m.group(1).strip().replace("/$()/", "//"), f"{rule['file']} ({rule['key']})"
    if kind == "ts_const":
        m = re.search(rf"const\s+{re.escape(rule['key'])}\s*=\s*['\"]([^'\"]+)['\"]", txt)
        return (m.group(1) if m else None), f"{rule['file']} ({rule['key']})"
    if kind == "ts_ctor_default":
        m = re.search(r"baseUrl:\s*string\s*=\s*['\"]([^'\"]+)['\"]", txt)
        return (m.group(1) if m else None), f"{rule['file']} (适配器默认 baseUrl)"
    return None, f"未知 kind={kind}"


PATH_RE = re.compile(r"""['"](/v1/[A-Za-z0-9/_.\-]+)['"]""")


def extract_paths(end: dict) -> list[str]:
    root = end["root"]
    found: set[str] = set()
    for pattern in end["path_globs"]:
        for fp in glob.glob(os.path.join(root, pattern), recursive=True):
            rel = os.path.relpath(fp, root)
            if any(fnmatch.fnmatch(rel, ex) for ex in end.get("exclude", [])):
                continue
            for m in PATH_RE.finditer(_read(Path(fp))):
                p = m.group(1)
                if p.endswith("/") or "//" in p or p.count("/") < 2:
                    continue
                found.add(p)
    return sorted(found)


# ── 各层 ────────────────────────────────────────────────────────────────────


def _entry_origins() -> list[tuple[str, str | None]]:
    """只读各端配置文件取入口值，不产生检查行（供模式判定提前用）。"""
    out: list[tuple[str, str | None]] = []
    for end in MANIFEST["ends"]:
        val, _ev = extract_origin(end["origin"], end["root"])
        out.append((end["id"], val))
    return out


def _parse_health(body: str) -> dict:
    try:
        j = json.loads(body)
        return j if isinstance(j, dict) else {}
    except Exception:
        return {}


def layer0_tracks(tracks: list[str] | None = None) -> dict[str, dict]:
    """双轨 /health：同 looma_sha + 区域期望字段（P1-1 / DoD-1 / DoD-5；v3.15）。

    tracks 只决定"验收哪几轨"：单轨模式（106 单独发布）跳过同源比对，但仍校验该轨
    /health 与区域期望；双轨模式才断言 same_keys 相等，避免另一轨旧 pin 造成假红。
    """
    tracks_cfg = MANIFEST.get("tracks")
    if not tracks_cfg:
        add("L0", "双轨 /health", "manifest.tracks", "未配置", "SKIP")
        return {}

    keys = list(tracks) if tracks else [k for k in ("cn", "overseas") if k in tracks_cfg]
    healths: dict[str, dict] = {}
    for key in keys:
        t = tracks_cfg.get(key)
        if not t:
            add("L0", f"双轨 {key}", "已声明", "manifest 缺该轨", "FAIL")
            continue
        base = t["base"].rstrip("/")
        st, body, _ = http(base + "/health", timeout=12)
        h = _parse_health(body) if st == 200 else {}
        healths[key] = h
        label = t.get("label", key)
        if st != 200 or not h:
            add("L0", f"{label} /health", "200 + JSON", f"{st}", "FAIL", base)
            continue
        tip = (h.get("looma_sha") or "")[:12]
        add("L0", f"{label} /health", "200",
            f"{st} looma_sha={tip}… kind={h.get('looma_sha_kind')}", "PASS", base)
        for ek, ev in (t.get("expect") or {}).items():
            actual = h.get(ek)
            add("L0", f"{label} 区域.{ek}", str(ev), str(actual),
                "PASS" if actual == ev else "FAIL",
                "" if actual == ev else "与 manifest.tracks.expect 不符")

    cn_h, ov_h = healths.get("cn") or {}, healths.get("overseas") or {}
    if len(keys) >= 2:
        if not (cn_h and ov_h):
            add("L0", "双轨同源", "两轨 /health 均可读", "有轨不可读，无法比对", "FAIL")
        else:
            same_keys = tracks_cfg.get("same_keys") or ["looma_sha"]
            for k in same_keys:
                a, b = cn_h.get(k), ov_h.get(k)
                add("L0", f"双轨同源.{k}", "两轨相等", f"cn={a!r} overseas={b!r}",
                    "PASS" if a == b and a is not None else "FAIL")
            region_keys = tracks_cfg.get("region_keys") or []
            unexpected = []
            for k in sorted(set(cn_h) | set(ov_h)):
                if k in same_keys or k in region_keys:
                    continue
                if cn_h.get(k) != ov_h.get(k):
                    unexpected.append(k)
            add("L0", "双轨差异仅区域键", "非 region_keys 无差分",
                "0 条意外差" if not unexpected else f"{len(unexpected)} 条：{unexpected}",
                "PASS" if not unexpected else "WARN",
                "region_keys=" + ",".join(region_keys[:6]) + ("…" if len(region_keys) > 6 else ""))
    else:
        add("L0", "双轨同源", "两轨比对", "单轨模式，跳过", "SKIP",
            f"只验收 {', '.join(keys)}；双轨发布请用 --tracks cn,overseas")
    return healths


def layer0(prod: bool = False, prod_origin: str | None = None, tracks: list[str] | None = None) -> None:
    if prod:
        # 收工态（三端已回生产入口）：本机栈可不启动，L0 改为只读探测生产入口。
        if prod_origin:
            st, body, _ = http(prod_origin.rstrip("/") + "/health")
            add("L0", "生产入口 /health", "200", f"{st}", "PASS" if st == 200 else "FAIL", prod_origin)
        elif MANIFEST.get("tracks") and tracks:
            add("L0", "生产入口 /health", "按轨探测", "以 --tracks 指定轨为准", "SKIP",
                "只读门禁用轨地址，不依赖本机三端入口")
        else:
            add("L0", "生产入口 /health", "200", "(取不到统一入口)", "SKIP", "各端入口不一致")
        add("L0", "本机 gateway/en0/fallback/looma", "—", "SKIP", "SKIP",
            "生产态下本机栈可不启动；联调态复跑可得全量 L0")
        # 双轨始终只读探测（不写库），收工态也跑
        layer0_tracks(tracks)
        return

    st, body, _ = http("/health")
    add("L0", "gateway /health", "200", f"{st}", "PASS" if st == 200 else "FAIL")

    host = re.sub(r"^https?://", "", MANIFEST["gateway"]).split(":")[0]
    en0 = ""
    try:
        en0 = subprocess.run(["ipconfig", "getifaddr", "en0"], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        pass
    add("L0", "en0 与入口主机一致", host, en0 or "(取不到)", "PASS" if en0 == host else "WARN",
        "换网后需同步改三端地址" if en0 != host else "")

    st2, body2, _ = http(MANIFEST["unregistered_probe"])
    is_stub = MANIFEST["stub_marker"] in body2
    add("L0", "fallback 是否桩", "非桩（真 404 或真服务）", "桩在跑：任何路径都 200" if is_stub else "非桩",
        "WARN" if is_stub else "PASS",
        "桩在跑时，未注册路径会假成功，必须靠 L2 的分类断言识别" if is_stub else "")

    lo = MANIFEST.get("looma")
    if lo:
        st3, body3, _ = http(lo["health"])
        try:
            svc = json.loads(body3).get("service", "")
        except Exception:
            svc = ""
        ok = st3 == 200 and svc == lo["expect_service"]
        add("L0", "looma 后端身份", f"{lo['expect_service']}", f"{st3} service={svc or '?'}",
            "PASS" if ok else "FAIL",
            "" if ok else "5200 上不是真 looma（桩/空壳），L2 的 404 判定不可信")

    # pgvector 只有 config 一处、无消费方；诗词检索走 Chroma→SQLite 回落。
    try:
        out = subprocess.run(["lsof", "-nP", "-iTCP:5433", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=8).stdout
        up = bool(out.strip())
    except Exception:
        up = False
    add("L0", "pgvector :5433", "参考信息（当前无消费方）", "在听" if up else "无进程", "PASS",
        "looma 代码中 pgvector 仅 config 声明，无调用点；诗词检索实测 backend=sqlite")

    # 联调态也可选跑双轨（只读），便于对照生产
    if MANIFEST.get("tracks"):
        layer0_tracks(tracks)


def layer1() -> list[tuple[str, str]]:
    origins: list[tuple[str, str, str]] = []
    for end in MANIFEST["ends"]:
        val, ev = extract_origin(end["origin"], end["root"])
        origins.append((end["id"], val or "(空)", ev))
        add("L1", f"{end['id']} 入口", MANIFEST["gateway"], val or "(空)",
            "PASS" if val else "FAIL", ev)
        for extra in end.get("extra_origins", []):
            val2, ev2 = extract_origin(extra, end["root"])
            ok = val2 == val
            add("L1", f"{end['id']} 附加落点", val or "(空)", val2 or "(空)",
                "PASS" if ok else "FAIL", ev2 + ("（两处必须同改）" if not ok else ""))

    vals = {v for _, v, _ in origins if v != "(空)"}
    if len(vals) == 1:
        v = vals.pop()
        add("L1", "三端入口两两相等", "全等", v, "PASS" if v in MANIFEST["allowed_origins"] else "FAIL",
            "" if v in MANIFEST["allowed_origins"] else f"不在白名单 {MANIFEST['allowed_origins']}")
    else:
        add("L1", "三端入口两两相等", "1 个取值", f"{len(vals)} 个：{sorted(vals)}", "FAIL")

    # 本地配置不得进暂存区（防误提交）
    for end in MANIFEST["ends"]:
        try:
            out = subprocess.run(["git", "-C", end["root"], "diff", "--cached", "--name-only"],
                                 capture_output=True, text=True, timeout=8).stdout.split()
        except Exception:
            out = []
        staged = [f for f in out if "config" in f.lower() or "xcconfig" in f.lower()]
        add("L1", f"{end['id']} 本地配置未暂存", "0 个暂存", f"{len(staged)} 个", "PASS" if not staged else "FAIL",
            ",".join(staged))

    return [(e, v) for e, v, _ in origins]


def layer2(origin: str | None) -> None:
    if origin != MANIFEST["gateway"]:
        add("L2", "调用面覆盖", "仅在联调态执行", f"当前入口 {origin}", "SKIP", "生产态下不探测本机网关")
        return

    baseline = json.loads(BASELINE.read_text(encoding="utf-8")) if BASELINE.exists() else None
    current: dict[str, str] = {}
    all_paths: dict[str, set[str]] = {}

    for end in MANIFEST["ends"]:
        paths = extract_paths(end)
        all_paths[end["id"]] = set(paths)
        bad, unv, warn, param = [], [], [], []
        for p in paths:
            st, body, _ = http(p)
            cls = classify(st, body)
            # 参数化路径：客户端常写成 `${BASE}/v1/resume/${id}`，提取到的只是前缀。
            # 仅当前缀 404 时补探一次「前缀 + 占位 id」，非 404 说明路由存在（id 不合法而已）。
            if cls == "NOT_FOUND":
                st2, body2, _ = http(p.rstrip("/") + "/probe-id")
                cls2 = classify(st2, body2)
                # 路由存在但参数无效（业务 404 / 401 / 502）也算「路由存在」。
                if st2 != 0 and cls2 != "NOT_FOUND":
                    cls = f"PARAM_PATH({st2})"
                    param.append(p)
            current[p] = cls
            if cls in ("NOT_FOUND", "UNREACHABLE"):
                bad.append(f"{p}={cls}")
            elif cls == "STUB":
                unv.append(p)
            elif cls == "DOWNSTREAM_DOWN":
                warn.append(f"{p}={cls}")
        verdict = "FAIL" if bad else ("UNVERIFIED" if unv else ("WARN" if warn else "PASS"))
        add("L2", f"{end['id']} 调用面（{len(paths)} 条）", "0 条真缺口",
            f"{len(bad)} 条缺口 / {len(param)} 条参数化 / {len(unv)} 条本地不可验证",
            verdict,
            ("真缺口：" + "、".join(sorted(bad)) if bad else "") +
            (f"；下游未起 {len(warn)} 条：{warn[:3]}" if warn else ""))

    if baseline is None:
        BASELINE.write_text(json.dumps(current, indent=2, ensure_ascii=False), encoding="utf-8")
        add("L2", "基线", "首次记录", f"写入 baseline.json（{len(current)} 条）", "PASS")
    else:
        drift = [f"{p}: {baseline.get(p)}→{current[p]}" for p in current if baseline.get(p) != current[p]]
        add("L2", "基线漂移", "0 条漂移", f"{len(drift)} 条" + (f" 例：{drift[:3]}" if drift else ""),
            "PASS" if not drift else "WARN", "接口行为与上次记录不同，需人工确认是否预期")

    shared: dict[str, set[str]] = {}
    for eid, ps in all_paths.items():
        for p in ps:
            shared.setdefault(p, set()).add(eid)
    multi = {p: v for p, v in shared.items() if len(v) >= 2}
    missing = [p for p in multi if current.get(p) in ("NOT_FOUND", "UNREACHABLE")]
    stub_shared = [p for p in multi if current.get(p) == "STUB"]
    add("L3", f"共用路径（{len(multi)} 条）", "全部为网关显式路由",
        f"{len(missing)} 条真缺口 / {len(stub_shared)} 条本地不可验证" +
        (f"：{sorted(stub_shared)[:4]}" if stub_shared else ""),
        "FAIL" if missing else ("UNVERIFIED" if stub_shared else "PASS"),
        "共用路径落桩=三端一起假成功，需真 looma 或生产冒烟兜住" if stub_shared else "")

    over = {p: sorted(v) for p, v in multi.items()}
    note = "、".join(f"{p}×{len(v)}" for p, v in sorted(over.items(), key=lambda x: -len(x[1]))[:5])
    add("L3", "共用路径分布", "参考信息", note or "无", "PASS")


def layer4() -> None:
    a = MANIFEST["auth"]
    st, body, _ = http(a["register"], "POST", body={"email": a["email"], "password": a["password"], "name": a["name"]})
    token = None
    try:
        token = json.loads(body).get("token") or json.loads(body).get("access_token")
    except Exception:
        pass
    if not token:
        st2, body2, _ = http(a["login"], "POST", body={"email": a["email"], "password": a["password"]})
        try:
            token = json.loads(body2).get("token") or json.loads(body2).get("access_token")
        except Exception:
            pass
        add("L4", "夹具登录取 token", "拿到 token", f"register={st} login={st2}", "PASS" if token else "FAIL",
            "" if token else body2[:120])
    else:
        add("L4", "夹具登录取 token", "拿到 token", f"register={st}", "PASS")

    st, body, _ = http(a["profile"])
    ok_shape = False
    try:
        j = json.loads(body)
        ok_shape = "error" in j and "message" in j
    except Exception:
        j = {}
    add("L4", "无 token → 401 + 错误信封", "401 且含 error/message", f"{st} {list(j)}",
        "PASS" if st == 401 and ok_shape else "FAIL")

    st, body, _ = http(a["profile"], token="definitely-not-a-valid-token")
    add("L4", "坏 token → 401", "401", f"{st}", "PASS" if st == 401 else "FAIL")

    if token:
        st, body, _ = http(a["profile"], token=token)
        ok = st == 200 and "email" in body
        add("L4", "有效 token → 200 + 用户体", "200 且含 email", f"{st}", "PASS" if ok else "FAIL")

    if MANIFEST.get("purge_hint"):
        pass
    return token


def _claims(token: str) -> dict:
    try:
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p))
    except Exception:
        return {}


def _env_value(env_file: str, key: str) -> str:
    try:
        for line in Path(env_file).read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def _pg_emails(cfg: dict) -> set[str] | None:
    url = _env_value(cfg["pg_env"], "DATABASE_URL")
    if not url:
        return None
    try:
        out = subprocess.run(["psql", url, "-tAc", "select lower(email) from users where email is not null"],
                             capture_output=True, text=True, timeout=20).stdout
        return {x.strip() for x in out.splitlines() if x.strip()}
    except Exception:
        return None


def _sqlite_emails(cfg: dict) -> set[str] | None:
    db = _env_value(cfg["sqlite_env"], "DATABASE_PATH")
    if not db:
        return None
    base = Path(cfg["sqlite_env"]).parent
    path = (base / db).resolve() if not os.path.isabs(db) else Path(db)
    try:
        out = subprocess.run(["sqlite3", str(path), "select lower(email) from users where email is not null"],
                             capture_output=True, text=True, timeout=20).stdout
        return {x.strip() for x in out.splitlines() if x.strip()}
    except Exception:
        return None


def layer6(token: str | None) -> None:
    """身份面：网关签发的 token 必须能被下游（looma）识别为同一用户。

    这一层是 2026-11-14 真 looma 上线后暴露的主问题：网关本地 dev auth 写 PostgreSQL，
    looma 读 SQLite，JWT_SECRET 相同所以签名能过，但 sub 在下游库中不存在 →
    /v1/quota 401 user not found、/v1/game/profile 返回 id="" 的静默降级。
    """
    cfg = MANIFEST.get("identity")
    if not cfg:
        add("L6", "身份面", "已配置", "manifest 缺 identity 段", "SKIP")
        return
    if not token:
        add("L6", "身份面", "需要 L4 的 token", "无 token，跳过", "SKIP")
        return

    claims = _claims(token)
    sub = claims.get("sub") or ""
    add("L6", "token 归属", "iss=looma 且 sub 有值", f"iss={claims.get('iss')} sub={sub[:8]}…",
        "PASS" if claims.get("iss") == "looma" and sub else "FAIL")

    # ① 跨服务可用性：网关签发的 token 打 looma 用户面
    for p in cfg["probe_paths"]:
        st, body, _ = http(p, token=token)
        detail = body.replace("\n", " ")[:90]
        if p.endswith("game/profile"):
            # looma 对「还没建画像」的用户故意返回 id=None，但会带回 user_id=sub。
            # 因此判据是「解析到了同一个 user」，不是 id 非空。
            try:
                j = json.loads(body)
                uid = j.get("user_id") or ""
            except Exception:
                uid = ""
            ok = st == 200 and uid == sub
            add("L6", "token → 游戏画像 user_id", f"200 且 user_id={sub[:8]}…",
                f"{st} user_id={(uid or '(空)')[:8]}…", "PASS" if ok else "FAIL",
                "" if ok else "画像接口没认回同一个用户（id 为空是正常的，user_id 不匹配才是问题）")
        else:
            ok = st == 200
            add("L6", f"token → {p}", "200", f"{st} {detail}", "PASS" if ok else "FAIL",
                "" if ok else "网关签发的 sub 在下游身份库中不存在（身份面分裂）")

    # ② sub 落在哪个库
    pg = _pg_emails(cfg)
    sq = _sqlite_emails(cfg)
    if pg is not None and sq is not None:
        # 下游（SQLite）天然可能比 PG 多（原生注册用户），所以要求的是「PG ⊆ SQLite」。
        missing = pg - sq
        add("L6", "PG 账号是否都在 looma 库", "PG ⊆ SQLite", 
            f"PG={len(pg)} SQLite={len(sq)} 缺失={len(missing)}",
            "PASS" if not missing else "FAIL",
            "缺失：" + "、".join(sorted(missing)[:5]) if missing else "迁移后无缺口")
        add("L6", "仅 PG 侧账号", "参考信息", f"{len(missing)} 个", "PASS",
            "、".join(sorted(missing)[:6]) + ("…" if len(missing) > 6 else "") if missing else "无")
    else:
        add("L6", "两库用户集合", "可读", "PG 或 SQLite 读不到", "SKIP")


def layer5() -> None:
    g = MANIFEST["miniprogram_guard"]
    cfg = _read(Path(g["repo"]) / g["mode_flag"])
    m = re.search(r"USE_LOCAL_GATEWAY\s*=\s*(true|false)", cfg)
    if not m:
        add("L5", "读开关", "true/false", "未命中", "FAIL")
        return
    on = m.group(1) == "true"
    if not (Path(g["repo"]) / "node_modules").exists():
        add("L5", "小程序守卫测试", "需要 node_modules", "缺失，跳过", "SKIP")
        return
    r = subprocess.run(["npx", "jest", g["test"], "--silent"], cwd=g["repo"],
                       capture_output=True, text=True, timeout=180)
    out = r.stdout + r.stderr
    if on:
        fired = r.returncode != 0 and ("192.168" in out or "LOCAL_GATEWAY" in out)
        add("L5", "小程序守卫（联调态应红）", "失败且点名本地地址",
            f"exit={r.returncode} " + ("命中 LAN 断言" if "192.168" in out else "未命中 LAN 断言"),
            "PASS" if fired else "FAIL", "按提审口径写死生产源，红是预期")
    else:
        add("L5", "小程序守卫（收工态应绿）", "exit=0", f"exit={r.returncode}",
            "PASS" if r.returncode == 0 else "FAIL")


def _envelope_slice(body: str, keys: list[str]) -> dict:
    try:
        j = json.loads(body)
    except Exception:
        return {"__raw__": body[:160]}
    if not isinstance(j, dict):
        return {"__raw__": body[:160]}
    return {k: j.get(k) for k in keys}


def layer7(tracks: list[str] | None = None) -> None:
    """两轨契约信封 diff（P1-2 / DoD-2）：无授权请求，401/403 信封逐字比对。

    单轨模式只验证该轨契约，不断言两轨信封相等（另一轨可能仍在旧 pin）。
    """
    tracks_cfg = MANIFEST.get("tracks")
    if not tracks_cfg:
        add("L7", "两轨契约 diff", "manifest.tracks", "未配置", "SKIP")
        return
    keys = list(tracks) if tracks else ["cn", "overseas"]
    for key in keys:
        if not (tracks_cfg.get(key) or {}).get("base"):
            add("L7", "两轨契约 diff", f"{key}.base", "缺轨声明", "FAIL")
            return

    probes = tracks_cfg.get("contract_probes") or []
    if not probes:
        add("L7", "两轨契约 diff", "已声明 probes", "contract_probes 空", "SKIP")
        return

    for probe in probes:
        pid = probe.get("id", probe.get("path", "?"))
        method = probe.get("method", "GET")
        path = probe["path"]
        expect_st = int(probe.get("expect_status", 401))
        env_keys = list(probe.get("envelope_keys") or ["error", "message"])
        body = probe.get("body")
        results: list[tuple[str, int, dict]] = []
        for tkey in keys:
            tcfg = tracks_cfg[tkey]
            url = tcfg["base"].rstrip("/") + path
            st, raw, _ = http(url, method=method, body=body, timeout=12)
            env = _envelope_slice(raw, env_keys)
            results.append((tkey, st, env))
            add("L7", f"{pid}@{tkey}", f"{expect_st}+信封", f"{st} {env}",
                "PASS" if st == expect_st else "FAIL", tcfg["base"])
        if len(results) == 2:
            (_, st_a, env_a), (_, st_b, env_b) = results
            same = st_a == st_b == expect_st and env_a == env_b
            add("L7", f"{pid} 两轨信封相等", "逐字相同",
                "相等" if same else f"cn={env_a} | overseas={env_b}",
                "PASS" if same else "FAIL")
        else:
            add("L7", f"{pid} 两轨信封相等", "两轨比对", "单轨模式，跳过", "SKIP",
                f"只验收 {', '.join(keys)}")


# ── 报告 ────────────────────────────────────────────────────────────────────


def report(mode: str, strict: bool = False, tracks: list[str] | None = None) -> int:
    fails = [c for c in CHECKS if c["verdict"] == "FAIL"]
    warns = [c for c in CHECKS if c["verdict"] == "WARN"]
    unvs = [c for c in CHECKS if c["verdict"] == "UNVERIFIED"]
    skips = [c for c in CHECKS if c["verdict"] == "SKIP"]
    passed = [c for c in CHECKS if c["verdict"] == "PASS"]

    lines = [
        "# 三端一致性验收报告",
        "",
        f"- 时间：{datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')}",
        f"- manifest：`{MANIFEST_PATH}`",
        f"- 入口：`{MANIFEST['gateway']}`（模式：{mode}）",
        *(["- 验收轨：" + "，".join(
            f"{k}=`{((MANIFEST.get('tracks') or {}).get(k) or {}).get('base')}`" for k in tracks
        )] if tracks else []),
        f"- 结论：**{'FAIL' if fails else 'PASS'}** — {len(passed)} 通过 / {len(warns)} 警告 / "
        f"{len(unvs)} 本地不可验证 / {len(skips)} 跳过 / {len(fails)} 失败",
        "",
        "> 判定口径：`FAIL` = 真缺口（404/连不通）；`UNVERIFIED` = 被 :5200 桩吞掉、本地无法判定，"
        "需真 looma 或生产冒烟兜住；`WARN` = 下游服务未启动。只有 FAIL 影响退出码。",
        "",
        "| 层 | 检查项 | 期望 | 实际 | 结论 | 备注 |",
        "|---|---|---|---|---|---|",
    ]
    for c in CHECKS:
        lines.append(f"| {c['layer']} | {c['target']} | {c['expect']} | {c['actual']} | "
                     f"{c['verdict']} | {c['note']} |")
    md = "\n".join(lines) + "\n"

    (HERE / "report.md").write_text(md, encoding="utf-8")
    (HERE / "report.json").write_text(
        json.dumps({"generated_at": datetime.now().isoformat(), "gateway": MANIFEST["gateway"],
                    "mode": mode, "strict": strict, "verdict": "FAIL" if (fails or (strict and unvs)) else "PASS",
                    "checks": CHECKS}, indent=2, ensure_ascii=False), encoding="utf-8")
    print(md)
    return 1 if (fails or (strict and unvs)) else 0


def main() -> int:
    global MANIFEST, MANIFEST_PATH
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="L0,L1,L2,L3,L4,L5,L6,L7")
    ap.add_argument("--record", action="store_true", help="用本次探测结果覆盖 baseline.json")
    ap.add_argument("--purge", action="store_true", help="结束后删除夹具账号")
    ap.add_argument("--strict", action="store_true", help="把 UNVERIFIED（落桩）也视为失败，用于真 looma 就绪后")
    ap.add_argument("--prod", action="store_true",
                    help="强制只读生产模式：不读本机树、跳过 L4/L6 写库（发布后置门禁用）")
    ap.add_argument("--tracks", default="cn,overseas",
                    help="只验收指定轨（cn / overseas / cn,overseas）；单轨时跳过同源与信封相等断言")
    ap.add_argument("--manifest", default="", help="覆盖 manifest 路径（默认 CONFORMANCE_MANIFEST 或同目录 manifest.json）")
    ap.add_argument("--print-config", action="store_true", help="打印解析后的轨配置后退出，不发起任何请求")
    args = ap.parse_args()
    want = {x.strip() for x in args.only.split(",")}

    if args.manifest:
        MANIFEST_PATH = Path(args.manifest).resolve()
        MANIFEST = load_manifest(MANIFEST_PATH)

    tracks = [t.strip() for t in args.tracks.split(",") if t.strip()]
    bad_tracks = [t for t in tracks if t not in ("cn", "overseas")]
    if not tracks or bad_tracks:
        ap.error(f"--tracks 只接受 cn / overseas（收到 {args.tracks!r}）")

    if args.print_config:
        cfg = MANIFEST.get("tracks") or {}
        resolved = {
            k: {"base": (cfg.get(k) or {}).get("base"), "expect": (cfg.get(k) or {}).get("expect")}
            for k in tracks
        }
        print(json.dumps({"manifest": str(MANIFEST_PATH), "tracks": resolved}, ensure_ascii=False, indent=2))
        return 0

    if args.record and BASELINE.exists():
        BASELINE.unlink()

    # 模式判定提前：只读配置文件，不产生检查行。三端同指本机网关 = 联调态，否则收工/生产态。
    # --prod 跳过读取本机树：CI / 发布后置门禁没有那 4 棵树，也不该依赖它们。
    early_vals = [] if args.prod else [v for _, v in _entry_origins() if v]
    prod = args.prod or not (early_vals and len(set(early_vals)) == 1 and early_vals[0] == MANIFEST["gateway"])

    if "L0" in want:
        layer0(prod=prod,
               prod_origin=(early_vals[0] if prod and early_vals and len(set(early_vals)) == 1 else None),
               tracks=tracks)
    origin = None
    if "L1" in want:
        origins = layer1()
        vals = [v for _, v in origins if v != "(空)"]
        origin = vals[0] if vals and len(set(vals)) == 1 else None
    if "L2" in want or "L3" in want:
        layer2(origin if origin else MANIFEST["gateway"])
    token = None
    if "L4" in want:
        if prod:
            add("L4", "夹具登录取 token", "—", "SKIP", "SKIP",
                "生产态下夹具（register/login）会写现网数据，只读巡检另行执行")
        else:
            token = layer4()
    if "L6" in want:
        if prod:
            add("L6", "身份面", "—", "SKIP", "SKIP", "依赖 L4 token（生产态随 L4 跳过）")
        else:
            layer6(token)
    if "L5" in want:
        layer5()
    if "L7" in want:
        layer7(tracks)

    mode = "联调态" if origin == MANIFEST["gateway"] else "非联调态"
    if MANIFEST.get("tracks") and ("L0" in want or "L7" in want):
        mode = f"{mode}+{'双轨' if len(tracks) >= 2 else '单轨'}"
    mode = f"{mode} tracks={','.join(tracks)}"
    rc = report(mode, strict=args.strict, tracks=tracks)

    if args.purge and token:
        print("\n[--purge] 夹具账号需人工在库中清理：", MANIFEST["auth"]["email"], file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
