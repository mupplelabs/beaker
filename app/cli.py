"""Emergency admin CLI commands for BEAKER (`python -m app.cli ...`)."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import sys

from sqlalchemy import func, select

from app.database import get_session_factory
from app.models import User
from app.services.auth_service import AuthError, AuthService


async def _find_user_by_username(username: str) -> User | None:
    clean = (username or "").strip().lower()
    if not clean:
        return None
    session_factory = get_session_factory()
    async with session_factory() as session:
        row = (
            await session.execute(select(User).where(func.lower(User.username) == clean))
        ).scalar_one_or_none()
        return row


async def cmd_reset_password(username: str, password: str | None = None) -> int:
    new_pw = password
    if new_pw is None:
        new_pw = getpass.getpass(f"New password for '{username}': ")
        confirm = getpass.getpass("Confirm new password: ")
        if new_pw != confirm:
            print("Error: Passwords do not match.", file=sys.stderr)
            return 1

    try:
        AuthService.validate_password(new_pw)
    except AuthError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    session_factory = get_session_factory()
    async with session_factory() as session:
        user = (
            await session.execute(
                select(User).where(func.lower(User.username) == username.strip().lower())
            )
        ).scalar_one_or_none()
        if user is None:
            print(f"Error: User '{username}' not found.", file=sys.stderr)
            return 1
        user.password_hash = AuthService.hash_secret(new_pw)
        session.add(user)
        await session.commit()
    print(f"Password updated for user '{user.username}'.")
    return 0


async def cmd_disable_mfa(username: str) -> int:
    session_factory = get_session_factory()
    async with session_factory() as session:
        user = (
            await session.execute(
                select(User).where(func.lower(User.username) == username.strip().lower())
            )
        ).scalar_one_or_none()
        if user is None:
            print(f"Error: User '{username}' not found.", file=sys.stderr)
            return 1
        await AuthService.disable_user_mfa(session, user=user, require_password=False)
    print(f"MFA disabled for user '{user.username}'.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="BEAKER admin CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_reset = sub.add_parser("reset-password", help="Emergency password reset for a user")
    p_reset.add_argument("username", help="Username to reset")
    p_reset.add_argument("--password", default=None, help="New password (prompts if omitted)")

    p_mfa = sub.add_parser("disable-mfa", help="Emergency 2FA/TOTP disable for a user")
    p_mfa.add_argument("username", help="Username to disable MFA for")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "reset-password":
        return asyncio.run(cmd_reset_password(args.username, args.password))
    if args.command == "disable-mfa":
        return asyncio.run(cmd_disable_mfa(args.username))
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
