"""Migrate an installed bot without changing its analytics database."""
import asyncio
import fcntl
import getpass
import os
import sys
import warnings

from dotenv import set_key
from pydantic import SecretStr

from salesbot.config import Settings, normalize_playerok_api_key
from salesbot.integrations.playerok import PlayerokClient
from salesbot.vless_cli import (
    BOT_SERVICE,
    LOCK_FILE,
    protected_path,
    restore_file,
    secure_env,
    service_state,
    snapshot,
    systemctl,
)
from salesbot.vpn import INSTALL_ROOT


def read_key():
    with open("/dev/tty", "w", encoding="utf-8") as terminal:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass(
                "API-ключ Playerok (https://playerok.com/api-keys; ввод скрыт): ",
                stream=terminal,
            )


async def probe_identity(settings):
    client = PlayerokClient(settings.model_copy(update={"request_timeout": min(settings.request_timeout, 10)}))
    try:
        await client.check_connection()
        username = getattr(client.account, "username", None)
        if not isinstance(username, str) or not username or not username.isprintable():
            raise RuntimeError("Не удалось определить имя аккаунта.")
        return username
    finally:
        await client.close()


def confirm_identity(username):
    with open("/dev/tty", encoding="utf-8") as terminal_input, open(
        "/dev/tty", "w", encoding="utf-8", buffering=1
    ) as terminal_output:
        terminal_output.write(f"Аккаунт Playerok: {username}. Это тот же аккаунт бота? [д/Н]: ")
        terminal_output.flush()
        return terminal_input.readline().strip().casefold() in {"д", "да", "y", "yes"}


def migrate(path, raw, *, probe=probe_identity, confirm=None):
    key = normalize_playerok_api_key(raw)
    if not key:
        raise RuntimeError("API-ключ не задан; настройки не изменены.")
    path = protected_path(path)
    if not path.is_file():
        raise RuntimeError("Бот ещё не установлен.")
    settings = Settings(_env_file=path).model_copy(update={"playerok_api_key": SecretStr(key)})
    old = snapshot(path)
    # Probe does not modify the config or DB; never write a rejected key.
    try:
        username = asyncio.run(probe(settings))
    except Exception:
        raise RuntimeError("API-ключ или подключение не прошли проверку; настройки не изменены.") from None
    if confirm is not None and not confirm(username):
        raise RuntimeError("Смена аккаунта отменена; настройки не изменены.")
    state = service_state(BOT_SERVICE)
    if state == "unknown":
        raise RuntimeError("Не удалось определить состояние сервиса; настройки не изменены.")
    running = state in {"active", "activating", "reloading"}
    try:
        set_key(path, "PLAYEROK_API_KEY", key, quote_mode="always")
        secure_env(path)
        # Keep legacy values for recovery, but API key takes precedence. Do
        # not start an intentionally stopped service.
        if running:
            systemctl("restart", BOT_SERVICE)
            if service_state(BOT_SERVICE) != "active":
                raise RuntimeError("Бот не запустился с новой конфигурацией.")
    except BaseException:
        restore_file(path, old)
        if running:
            systemctl("restart", BOT_SERVICE)
        raise
    print("[buh] API-ключ сохранён и проверен. Данные и остальные настройки не изменены.")
    if not running:
        print("[buh] Бот остановлен. Запуск: sudo buh start")


def main():
    if os.geteuid() != 0:
        print("Нужны права root: sudo buh api-key", file=sys.stderr)
        raise SystemExit(1)
    try:
        raw = read_key()
        with LOCK_FILE.open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            migrate(INSTALL_ROOT / ".env", raw, confirm=confirm_identity)
    except (OSError, ValueError, RuntimeError, KeyboardInterrupt, getpass.GetPassWarning):
        print("[buh] Не удалось применить API-ключ. Проверьте доступность API и buh status.", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
