#!/usr/bin/env python3
"""Local recovery and administration CLI for NEXUS.

Examples:
    sudo python3 /root/web_maner/manage.py reset-password
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys

from core.auth import AuthError, AuthStore
from core.settings import load_settings


def reset_password() -> int:
    settings = load_settings()
    store = AuthStore(settings.auth_file)
    print("NEXUS 管理员密码重置")
    print(f"凭据文件: {settings.auth_file}")
    if os.geteuid() != 0:
        print("提示: 当前不是 root，若文件不可写请使用 sudo 执行。", file=sys.stderr)
    try:
        first = getpass.getpass("请输入新密码 (至少 8 位): ")
        second = getpass.getpass("请再次输入新密码: ")
    except (KeyboardInterrupt, EOFError):
        print("\n已取消。")
        return 1
    if first != second:
        print("两次输入的密码不一致。", file=sys.stderr)
        return 1
    try:
        if not settings.auth_file.exists():
            store.initialize()
        store.reset_password(first)
    except AuthError as exc:
        print(f"重置失败: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"无法写入凭据文件: {exc}", file=sys.stderr)
        return 1
    print("密码已重置。所有已登录网页会话均已失效，请使用新密码登录。")
    return 0


def show_status() -> int:
    settings = load_settings()
    store = AuthStore(settings.auth_file)
    print(f"配置路径: {settings.base_dir / 'config.json'}")
    print(f"凭据路径: {settings.auth_file} ({'存在' if settings.auth_file.exists() else '不存在'})")
    if settings.auth_file.exists():
        try:
            version = store.version()
            print(f"凭据版本: {version}")
            print(f"仍为默认密码: {'是' if store.is_default_password() else '否'}")
        except AuthError as exc:
            print(f"凭据状态异常: {exc}", file=sys.stderr)
            return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="NEXUS 管理工具")
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("reset-password", help="在系统本地重置管理员密码")
    subparsers.add_parser("status", help="查看凭据状态")
    args = parser.parse_args()
    if args.command == "reset-password":
        return reset_password()
    if args.command == "status":
        return show_status()
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())