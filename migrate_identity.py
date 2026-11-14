#!/usr/bin/env python3
"""把网关注册的账号（PostgreSQL users）并入 looma 的 SQLite users。

背景：网关在 ZERVI_DEV_AUTH=1 时自己签 token、写 PG；looma 读 SQLite。
两边 JWT_SECRET 相同，签名能过，但 `sub` 在 SQLite 里不存在 →
/v1/quota 401 user not found、/v1/game/profile 返回 id="" 的静默降级。

本脚本只做「补差集」：SQLite 里没有的 PG 账号按原 id / 原 bcrypt hash 插入，
因此迁移后旧 token 仍然有效（sub 不变）、旧密码仍能登录。

用法：
    python3 migrate_identity.py            # dry-run，只打印计划
    python3 migrate_identity.py --apply    # 实际写入（自动备份 SQLite）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST = json.loads((HERE / "manifest.json").read_text(encoding="utf-8"))


def env_value(env_file: str, key: str) -> str:
    for line in Path(env_file).read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def email_hash(email: str | None) -> str | None:
    if not email:
        return None
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()


def sqlite_path() -> Path:
    db = env_value(MANIFEST["identity"]["sqlite_env"], "DATABASE_PATH")
    base = Path(MANIFEST["identity"]["sqlite_env"]).parent
    return (base / db).resolve() if db else Path()


def pg_rows() -> list[dict]:
    url = env_value(MANIFEST["identity"]["pg_env"], "DATABASE_URL")
    cols = "id, email, password_hash, name, tier, created_at"
    sql = f"select coalesce(id::text,''), coalesce(email,''), coalesce(password_hash,''), coalesce(name,''), coalesce(tier,'free'), coalesce(created_at::text,'') from users where email is not null order by created_at"
    out = subprocess.run(["psql", url, "-tAF", "\x1f", "-c", sql],
                         capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        raise SystemExit(f"读取 PG 失败：{out.stderr.strip()[:200]}")
    rows = []
    for line in out.stdout.splitlines():
        if not line.strip():
            continue
        p = line.split("\x1f")
        if len(p) < 6:
            continue
        rows.append({"id": p[0], "email": p[1], "password_hash": p[2],
                     "name": p[3], "tier": p[4] or "free", "created_at": p[5]})
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="实际写入（默认只 dry-run）")
    args = ap.parse_args()

    db = sqlite_path()
    if not db.exists():
        raise SystemExit(f"SQLite 不存在：{db}")

    rows = pg_rows()
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    existing_email = {r["e"].lower(): r["id"] for r in conn.execute(
        "select id, lower(email) as e from users where email is not null")}
    existing_id = {r["id"] for r in conn.execute("select id from users")}

    to_insert, skipped, id_clash = [], [], []
    for r in rows:
        key = r["email"].strip().lower()
        if key in existing_email:
            skipped.append(r["email"])
            continue
        if r["id"] in existing_id:
            id_clash.append(r["email"])
            continue
        to_insert.append(r)

    print(f"PG 账号 {len(rows)} 个；SQLite 现有 {len(existing_id)} 个用户")
    print(f"待插入 {len(to_insert)} / 已存在跳过 {len(skipped)} / id 冲突 {len(id_clash)}")
    if id_clash:
        print("  id 冲突（需人工）：" + "、".join(id_clash))
    print("\n待插入清单：")
    for r in to_insert:
        print(f"  {r['email']:<42} tier={r['tier']:<10} hash={'有' if r['password_hash'] else '无'}")

    if not args.apply:
        print("\n[dry-run] 未写入。确认后加 --apply。")
        return 0
    if not to_insert:
        print("无需写入。")
        return 0

    backup = db.with_suffix(f".db.bak-pre-identity-merge-{datetime.now():%Y%m%d%H%M%S}")
    shutil.copy2(db, backup)
    print(f"\n已备份 → {backup}")

    with conn:
        for r in to_insert:
            conn.execute(
                """INSERT INTO users (id, email, email_hash, password_hash, name, tier, role, is_early_adopter, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'user', 0, coalesce(nullif(?,''), datetime('now')), datetime('now'))""",
                (r["id"], r["email"], email_hash(r["email"]), r["password_hash"] or None,
                 r["name"], r["tier"], r["created_at"]),
            )
    total = conn.execute("select count(*) from users").fetchone()[0]
    conn.close()
    print(f"写入完成，SQLite users 现有 {total} 个")
    return 0


if __name__ == "__main__":
    sys.exit(main())
