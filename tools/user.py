"""CLI management for optional server users and OPDS/API tokens."""

import argparse
import getpass
import sqlite3
import sys

from modules.auth import (
    create_user,
    list_users,
    rotate_opds_token,
    set_user_active,
    set_user_password,
)
from modules.config import AppPaths
from modules.database import init_local_db


def _prompt_password(confirm: bool = True) -> str:
    pw = getpass.getpass("Password: ")
    if confirm:
        pw2 = getpass.getpass("Confirm password: ")
        if pw != pw2:
            print("[ERROR] Passwords do not match.", file=sys.stderr)
            sys.exit(1)
    return pw


def run_user_cli(paths: AppPaths, args: argparse.Namespace) -> None:
    conn = init_local_db(paths.local_db)
    try:
        action = args.user_action
        if action == "list":
            users = list_users(conn)
            if not users:
                print(
                    "No users configured yet. Create one with: pandashelf_cli.py user create <username>"
                )
                return
            for u in users:
                status = "active" if u["is_active"] else "disabled"
                tok = u["opds_token"] if args.show_tokens else f"{u['opds_token'][:8]}..."
                print(
                    f"#{u['id']:<3} {u['username']:<18} role={u['role']:<6} "
                    f"status={status:<8} token={tok}"
                )
        elif action == "create":
            pw = args.password if args.password is not None else _prompt_password(confirm=True)
            try:
                user = create_user(conn, args.username, pw, role=args.role)
            except (ValueError, sqlite3.IntegrityError) as exc:
                print(f"[ERROR] {exc}", file=sys.stderr)
                sys.exit(1)
            print(f"[✓] Created {user.role} user '{user.username}' (id={user.id})")
            print(f"    OPDS / API token: {user.opds_token}")
        elif action == "passwd":
            pw = args.password if args.password is not None else _prompt_password(confirm=True)
            try:
                ok = set_user_password(conn, args.username, pw)
            except ValueError as exc:
                print(f"[ERROR] {exc}", file=sys.stderr)
                sys.exit(1)
            if not ok:
                print(f"[ERROR] User '{args.username}' not found.", file=sys.stderr)
                sys.exit(1)
            print(f"[✓] Password updated for '{args.username}' (existing sessions revoked).")
        elif action == "rotate-token":
            tok = rotate_opds_token(conn, args.username)
            if tok is None:
                print(f"[ERROR] User '{args.username}' not found.", file=sys.stderr)
                sys.exit(1)
            print(f"[✓] Rotated OPDS/API token for '{args.username}': {tok}")
        elif action in ("enable", "disable"):
            active = action == "enable"
            if not set_user_active(conn, args.username, active=active):
                print(f"[ERROR] User '{args.username}' not found.", file=sys.stderr)
                sys.exit(1)
            print(f"[✓] User '{args.username}' is now {'active' if active else 'disabled'}.")
    finally:
        conn.close()
