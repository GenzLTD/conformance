#!/usr/bin/env python3
"""把 Looma SQLite 账本里 4 个名册账号的 id 对齐到 TEST-IDENTITY.md 的名册 id。

背景
----
`TEST-IDENTITY.md` 第 41 行：主体编号写死，`principal_sub` 必须等于名册 id
（`00000000-0000-4000-8000-00000000000N`）。但 `seed_beta_users()`（manager.py:3016）
用 `uuid.uuid4()` 播种，文档 §2 的「种完必须手工改 id」这一步没补做，于是这 4 行
在 SQLite 里是 uuid4，在 PG 里是名册 id。

后果（2026-11-14 实测）：JIT 投影按 `sub` 插入 PG 时撞 `users_email_key`（同邮箱异 id），
四个账号的 `/v1/resume/*` 全线 500；PG 挂在名册 id 上的 9 条旧 documents 也永远看不见。

本脚本做方向 A：**改 SQLite 到名册 id**。PG 与 FlexJob MySQL 一行不动。
（反方向「改 PG 到 uuid4」会破坏四机 id 契约、分享码绑定与 MySQL 的 …0001/…0003。）

用法
----
    python3 align_roster_ids.py                 # dry-run，只报命中面
    python3 align_roster_ids.py --apply         # 自动备份后单事务执行
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import time

DEFAULT_DB = "/Applications/ServBay/www/looma-zervi-dev/backend/data/looma.db"

# 名册（TEST-IDENTITY.md §名册）。只做 email -> 名册 id 的映射，旧 id 从库里按邮箱读。
ROSTER = [
    ("beta_free@looma.test", "00000000-0000-4000-8000-000000000001", "承揽人"),
    ("beta_supporter@looma.test", "00000000-0000-4000-8000-000000000002", "支持者"),
    ("beta_pro@looma.test", "00000000-0000-4000-8000-000000000003", "发包企业"),
    ("beta_admin@looma.test", "00000000-0000-4000-8000-000000000004", "运营"),
]

SKIP_TABLES = {"sqlite_sequence", "sqlite_stat1", "sqlite_stat4"}


def user_tables(cur) -> list[str]:
    rows = cur.execute(
        "select name, sql from sqlite_master where type='table' order by name"
    ).fetchall()
    out = []
    for name, sql in rows:
        if name in SKIP_TABLES or (sql or "").lstrip().upper().startswith("CREATE VIRTUAL"):
            continue
        out.append(name)
    return out


def text_columns(cur, table: str) -> list[str]:
    return [r[1] for r in cur.execute(f'pragma table_info("{table}")')]


def scan(cur, tables: list[str], olds: list[str]) -> list[dict]:
    """逐表逐列找这 4 个旧 id。返回 [{table, column, kind, per_id:{old:n}}]。"""
    hits = []
    for t in tables:
        cols = text_columns(cur, t)
        if not cols:
            continue
        for c in cols:
            q = f'select count(*) from "{t}" where instr("{c}", ?) > 0'
            per = {}
            for o in olds:
                try:
                    n = cur.execute(q, (o,)).fetchone()[0]
                except Exception:
                    n = 0
                if n:
                    per[o] = n
            if not per:
                continue
            # 判断是「整列等于」还是「包含于更长的文本」
            exact = 0
            for o in per:
                exact += cur.execute(
                    f'select count(*) from "{t}" where "{c}" = ?', (o,)
                ).fetchone()[0]
            kind = "exact" if exact == sum(per.values()) else "contains"
            hits.append({"table": t, "column": c, "kind": kind, "per_id": per})
    return hits


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--apply", action="store_true", help="真正写入（默认 dry-run）")
    ap.add_argument(
        "--backup-file", default=None, help="复用已校验的备份，跳过重新备份"
    )
    args = ap.parse_args()

    if not os.path.exists(args.db):
        print(f"库不存在: {args.db}")
        return 2

    con = sqlite3.connect(args.db)
    con.isolation_level = None
    cur = con.cursor()

    print(f"库: {args.db}")
    print(f"模式: {'APPLY' if args.apply else 'DRY-RUN'}\n")

    # 1) 读出当前旧 id
    mapping = []
    for email, new_id, label in ROSTER:
        row = cur.execute("select id, email, role, tier from users where email=?", (email,)).fetchone()
        if not row:
            print(f"[!] 库里没有 {email}，中止")
            return 2
        old_id = row[0]
        mapping.append({"email": email, "old": old_id, "new": new_id, "label": label, "row": row})
        flag = "已是名册 id" if old_id == new_id else "需改"
        print(f"{label:6s} {email:26s} {old_id} -> {new_id}   [{flag}]")

    todo = [m for m in mapping if m["old"] != m["new"]]
    if not todo:
        print("\n四个账号已经都是名册 id，无需改动。")
        return 0

    olds = [m["old"] for m in todo]
    news = [m["new"] for m in todo]

    # 2) 名册 id 是否已被别的行占用
    for m in todo:
        clash = cur.execute(
            "select id, email from users where id=? and email is not ?", (m["new"], m["email"])
        ).fetchone()
        if clash:
            print(f"[!] 名册 id {m['new']} 已被另一行占用: {clash}，中止")
            return 2
        if cur.execute("select count(*) from users where id=?", (m["new"],)).fetchone()[0]:
            print(f"[!] SQLite 里已存在 id={m['new']}，中止")
            return 2

    # 3) 扫描命中面
    tables = user_tables(cur)
    print(f"\n扫描 {len(tables)} 张表、{sum(len(text_columns(cur, t)) for t in tables)} 个列 ...")
    hits = scan(cur, tables, olds)
    total = sum(sum(h["per_id"].values()) for h in hits)
    print(f"命中 {len(hits)} 个「表.列」，合计 {total} 个单元格\n")
    print(f"{'表.列':52s} {'类型':9s} 命中")
    print("-" * 76)
    for h in hits:
        print(f"{h['table'] + '.' + h['column']:52s} {h['kind']:9s} {sum(h['per_id'].values())}")

    users_hit = [h for h in hits if h["table"] == "users" and h["column"] == "id"]
    if len(users_hit) != 1:
        print("[!] users.id 命中数异常，中止")
        return 2

    if not args.apply:
        print("\nDRY-RUN 结束，未写入。确认无误后加 --apply。")
        return 0

    # 4) 备份。注意：`sqlite3.Connection.backup()` 与 `sqlite3 db ".backup <数据目录路径>"`
    #    在这台机器上都会以 disk I/O error 失败（同目录 dd 200MB 正常，故非磁盘/权限问题），
    #    但备份到 /tmp 正常。因此：先备份到 /tmp、校验、再整文件复制回来。
    ts = time.strftime("%Y%m%d%H%M%S")
    bak = args.backup_file or f"{args.db}.bak-pre-roster-align-{ts}"
    if args.backup_file:
        if not os.path.exists(bak):
            print(f"[!] 指定的备份不存在: {bak}")
            return 2
        print(f"\n复用已有备份: {bak}")
    else:
        tmp_bak = f"/tmp/looma-roster-align-{ts}.db"
        rc = subprocess.run(
            ["sqlite3", args.db, f".backup '{tmp_bak}'"], capture_output=True, text=True
        )
        if rc.returncode != 0:
            print(f"[!] 备份失败: {rc.stderr.strip()}")
            return 2
        chk = subprocess.run(
            ["sqlite3", tmp_bak, "pragma integrity_check;"],
            capture_output=True, text=True,
        )
        if chk.stdout.strip() != "ok":
            print(f"[!] 备份 integrity_check 未通过: {chk.stdout.strip()} {chk.stderr.strip()}")
            return 2
        shutil.copyfile(tmp_bak, bak)
        print(f"\n备份: {bak}  ({os.path.getsize(bak)} bytes, integrity_check ok)")

    # 备份必须可读、且用户数一致，否则不算备份
    chk = subprocess.run(
        ["sqlite3", bak, "select count(*) from users;"], capture_output=True, text=True
    )
    if chk.returncode != 0:
        print(f"[!] 备份不可读: {chk.stderr.strip()}")
        return 2
    live_users = cur.execute("select count(*) from users").fetchone()[0]
    if int(chk.stdout.strip() or -1) != live_users:
        print(f"[!] 备份用户数 {chk.stdout.strip()} != 现库 {live_users}，拒绝执行")
        return 2
    print(f"备份校验通过：users={live_users}")

    # 5) 单事务改
    cur.execute("pragma foreign_keys=OFF")
    cur.execute("BEGIN IMMEDIATE")
    try:
        changed = 0
        for h in hits:
            # users.id 是主键，放到所有子表之后再改（下面的显式步骤），这里跳过
            if h["table"] == "users" and h["column"] == "id":
                continue
            for m in todo:
                if m["old"] not in h["per_id"]:
                    continue
                q_tbl = f'"{h["table"]}"'
                q_col = f'"{h["column"]}"'
                if h["kind"] == "exact":
                    n = cur.execute(
                        f"update {q_tbl} set {q_col} = ? where {q_col} = ?", (m["new"], m["old"])
                    ).rowcount
                else:
                    n = cur.execute(
                        f"update {q_tbl} set {q_col} = replace({q_col}, ?, ?) where instr({q_col}, ?) > 0",
                        (m["old"], m["new"], m["old"]),
                    ).rowcount
                changed += n
        # 主键最后改
        for m in todo:
            n = cur.execute("update users set id = ? where id = ?", (m["new"], m["old"])).rowcount
            if n != 1:
                raise RuntimeError(f"users.id 更新影响 {n} 行（期望 1）: {m['email']}")
            changed += n
        cur.execute("COMMIT")
        print(f"提交完成，共更新 {changed} 行")
    except Exception as e:
        cur.execute("ROLLBACK")
        print(f"[!] 回滚: {e}")
        return 1

    # 6) 校验
    print("\n=== 校验 ===")
    left = scan(cur, user_tables(cur), olds)
    print(f"残留旧 id 的「表.列」: {len(left)}  （应为 0）")
    for h in left:
        print(f"  {h['table']}.{h['column']} = {sum(h['per_id'].values())}")

    print("\n名册行现状:")
    for email, new_id, label in ROSTER:
        r = cur.execute("select id, email, role, tier from users where email=?", (email,)).fetchone()
        print(f"  {label:6s} {r}")

    print("\n新 id 上的子表行数（应与改动前同列计数一致）:")
    for h in hits:
        if h["table"] == "users" and h["column"] == "id":
            continue
        n = cur.execute(
            f'select count(*) from "{h["table"]}" where "{h["column"]}" in (?,?,?,?)', tuple(news)
        ).fetchone()[0]
        print(f"  {h['table']}.{h['column']} = {n}")

    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
