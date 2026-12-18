"""Интерактивный вход в Telegram: печатает StringSession для переменной TG_SESSION.

Запуск: uv run python login.py (или docker run -it --rm --entrypoint python <образ> login.py)
"""

from __future__ import annotations

import asyncio
import os
import sys
from getpass import getpass

from telethon import TelegramClient
from telethon.sessions import StringSession


def ask(prompt: str, env: str, *, secret: bool = False) -> str:
    value = os.environ.get(env, "").strip()
    if value:
        return value
    while not value:
        value = (getpass(prompt) if secret else input(prompt)).strip()
    return value


async def main() -> int:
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
    print("Строка ниже даёт полный доступ к аккаунту. Храните её как пароль, только в .env:\n", file=sys.stderr)
    print(f"TG_SESSION={session}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
