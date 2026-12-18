"""Интерактивный вход в Telegram: печатает StringSession для переменной TG_SESSION.

Запуск: uv run python login.py (или docker run -it --rm --entrypoint python <образ> login.py)
С --env-file PATH значения TG_API_ID, TG_API_HASH и TG_SESSION записываются в PATH, на экран
сессия не выводится.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from getpass import getpass
from pathlib import Path

from telethon import TelegramClient
from telethon.sessions import StringSession


def ask(prompt: str, env: str, *, secret: bool = False) -> str:
    value = os.environ.get(env, "").strip()
    if value:
        return value
    while not value:
        value = (getpass(prompt) if secret else input(prompt)).strip()
    return value


def upsert_env(text: str, values: dict[str, str]) -> str:
    lines = text.splitlines()
    pending = dict(values)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if "=" in line and key in pending:
            lines[i] = f"{key}={pending.pop(key)}"
    lines += [f"{key}={value}" for key, value in pending.items()]
    return "\n".join(lines) + "\n"


def write_env_file(path: Path, values: dict[str, str]) -> None:
    # In place, not via rename: the file may be a single-file bind mount into a container.
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(upsert_env(text, values))


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Вход в Telegram и получение TG_SESSION")
    parser.add_argument("--env-file", type=Path, help="записать TG_API_ID, TG_API_HASH и TG_SESSION в этот файл")
    args = parser.parse_args(argv)

    try:
        api_id = int(ask("api_id (my.telegram.org): ", "TG_API_ID"))
    except ValueError:
        print("api_id должен быть числом", file=sys.stderr)
        return 2
    api_hash = ask("api_hash (my.telegram.org): ", "TG_API_HASH", secret=True)

    client = TelegramClient(StringSession(), api_id, api_hash, receive_updates=False)
    try:
        await client.start(
            phone=lambda: input("Телефон в международном формате (+7...): ").strip(),
            code_callback=lambda: input("Код из Telegram: ").strip(),
            password=lambda: getpass("Пароль 2FA (облачный пароль): "),
        )
        me = await client.get_me()
        session = client.session.save()
    finally:
        await client.disconnect()

    print(f"\nВход выполнен: {me.first_name} (id {me.id}).", file=sys.stderr)
    if args.env_file:
        write_env_file(args.env_file, {"TG_API_ID": str(api_id), "TG_API_HASH": api_hash, "TG_SESSION": session})
        print(f"TG_API_ID, TG_API_HASH и TG_SESSION записаны в {args.env_file}.", file=sys.stderr)
        return 0
    print("Строка ниже даёт полный доступ к аккаунту. Храните её как пароль, только в .env:\n", file=sys.stderr)
    print(f"TG_SESSION={session}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
