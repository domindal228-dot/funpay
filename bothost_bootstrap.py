"""
Автоматическая адаптация FunPay Cardinal под контейнерный хостинг Bothost:
1. Подключает постоянный диск Volume (/app/data) через симлинки для configs, storage, logs, plugins.
2. Генерирует configs/_main.cfg из переменных окружения без интерактивного ввода input().
"""

from __future__ import annotations

import os
import shutil
import sys
import time
from configparser import ConfigParser


def _copy_missing_or_update(src: str, dst: str, overwrite_files: set[str] | None = None) -> None:
    os.makedirs(dst, exist_ok=True)
    for root, dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        dst_root = dst if rel == "." else os.path.join(dst, rel)
        os.makedirs(dst_root, exist_ok=True)
        for fname in files:
            src_file = os.path.join(root, fname)
            dst_file = os.path.join(dst_root, fname)
            should_overwrite = overwrite_files is not None and fname in overwrite_files
            if should_overwrite or not os.path.exists(dst_file):
                shutil.copy2(src_file, dst_file)


def setup_persistent_volume(app_dir: str) -> str | None:
    """Связывает configs, storage, logs, plugins с постоянным томом Bothost (/app/data)."""
    data_dir = os.getenv("DATA_DIR", "").strip()
    if not data_dir and os.path.isdir("/app/data"):
        data_dir = "/app/data"

    if not data_dir:
        return None

    try:
        os.makedirs(data_dir, exist_ok=True)
    except OSError as ex:
        print(f"[Bothost] Не удалось создать DATA_DIR={data_dir}: {ex}")
        return None

    persistent_folders = {
        "configs": set(),
        "storage": set(),
        "logs": set(),
        "plugins": {"AutoSmm.py"},  # всегда подтягиваем свежий AutoSmm.py из архива
    }

    for folder, overwrite_set in persistent_folders.items():
        local_path = os.path.join(app_dir, folder)
        vol_path = os.path.join(data_dir, folder)
        os.makedirs(vol_path, exist_ok=True)

        if os.path.islink(local_path):
            if os.path.realpath(local_path) != os.path.realpath(vol_path):
                os.unlink(local_path)
                os.symlink(vol_path, local_path)
            continue

        if os.path.isdir(local_path):
            _copy_missing_or_update(local_path, vol_path, overwrite_files=overwrite_set)
            shutil.rmtree(local_path)

        os.symlink(vol_path, local_path)

    print(f"[Bothost] Постоянный диск Volume подключён: {data_dir}")
    return data_dir


def ensure_main_config() -> bool:
    """
    Создаёт configs/_main.cfg из переменных окружения, если файла ещё нет.
    Возвращает True, если конфиг готов к запуску Cardinal, иначе False.
    """
    cfg_path = "configs/_main.cfg"
    if os.path.exists(cfg_path):
        if os.getenv("FORCE_ENV_SYNC", "0").strip() == "1":
            _sync_env_into_existing_config(cfg_path)
        return True

    golden_key = os.getenv("FUNPAY_GOLDEN_KEY", "").strip()
    bot_token = (os.getenv("BOT_TOKEN") or os.getenv("TG_BOT_TOKEN") or "").strip()
    tg_password = os.getenv("TG_PASSWORD", "").strip()

    if not (golden_key and bot_token and tg_password):
        if sys.stdin and sys.stdin.isatty():
            # Локальный интерактивный терминал — даём отработать обычному first_setup()
            return False

        missing = []
        if not golden_key:
            missing.append("FUNPAY_GOLDEN_KEY (32 символа из cookie golden_key на FunPay)")
        if not bot_token:
            missing.append("BOT_TOKEN (токен Telegram-бота от @BotFather, юзернейм должен начинаться с funpay)")
        if not tg_password:
            missing.append("TG_PASSWORD (пароль для входа в Telegram-панель, от 8 символов: A-Z, a-z, 0-9)")

        print("\n" + "=" * 68)
        print("[Bothost] Не заданы обязательные переменные окружения для первого запуска!")
        print("Откройте настройки бота на Bothost -> «Переменные окружения» и добавьте:")
        for item in missing:
            print(f"  - {item}")
        print("Опционально также можно сразу добавить:")
        print("  - TWIBOOST_API_KEY (API-ключ из профиля TwiBoost)")
        print("  - FUNPAY_PROXY (если когда-нибудь понадобится прокси для FunPay)")
        print("=" * 68 + "\n", flush=True)
        time.sleep(30)
        sys.exit(1)

    if len(golden_key) != 32:
        print(f"[Bothost] ОШИБКА: FUNPAY_GOLDEN_KEY должен быть длиной ровно 32 символа (сейчас {len(golden_key)}).", flush=True)
        time.sleep(30)
        sys.exit(1)

    from first_setup import default_config
    from Utils.cardinal_tools import build_proxy, hash_password, validate_proxy

    settings = {sec: dict(vals) for sec, vals in default_config.items()}
    settings["FunPay"]["golden_key"] = golden_key
    settings["FunPay"]["autoRaise"] = "1"
    settings["FunPay"]["keepSentMessagesUnread"] = "0"
    settings["FunPay"]["locale"] = "ru"

    ua = os.getenv("FUNPAY_USER_AGENT", "").strip()
    if ua:
        settings["FunPay"]["user_agent"] = ua

    settings["Telegram"]["enabled"] = "1"
    settings["Telegram"]["token"] = bot_token
    settings["Telegram"]["secretKeyHash"] = hash_password(tg_password)

    tg_proxy = os.getenv("TG_PROXY", "").strip()
    if tg_proxy:
        try:
            scheme, login, password, ip, port = validate_proxy(tg_proxy)
            settings["Telegram"]["proxy"] = build_proxy(scheme, login, password, ip, port)
        except Exception as ex:
            print(f"[Bothost] Предупреждение: неверный TG_PROXY ({ex}), пропускаю.")

    fp_proxy = os.getenv("FUNPAY_PROXY", "").strip()
    if fp_proxy:
        try:
            scheme, login, password, ip, port = validate_proxy(fp_proxy)
            settings["Proxy"]["proxy"] = build_proxy(scheme, login, password, ip, port)
            settings["Proxy"]["enable"] = "1"
            settings["Proxy"]["check"] = "0"
        except Exception as ex:
            print(f"[Bothost] Предупреждение: неверный FUNPAY_PROXY ({ex}), пропускаю.")

    settings["Other"]["watermark"] = os.getenv("FPC_WATERMARK", "💜").strip()
    settings["Other"]["language"] = "ru"

    config = ConfigParser(delimiters=(":",), interpolation=None)
    config.optionxform = str
    config.read_dict(settings)

    os.makedirs("configs", exist_ok=True)
    with open(cfg_path, "w", encoding="utf-8") as f:
        config.write(f)

    print("[Bothost] Конфиг configs/_main.cfg успешно создан из переменных окружения!", flush=True)
    return True


def _sync_env_into_existing_config(cfg_path: str) -> None:
    from Utils.cardinal_tools import hash_password

    config = ConfigParser(delimiters=(":",), interpolation=None)
    config.optionxform = str
    config.read(cfg_path, encoding="utf-8")

    changed = False
    gk = os.getenv("FUNPAY_GOLDEN_KEY", "").strip()
    if len(gk) == 32 and config.get("FunPay", "golden_key", fallback="") != gk:
        config.set("FunPay", "golden_key", gk)
        changed = True

    tok = (os.getenv("BOT_TOKEN") or os.getenv("TG_BOT_TOKEN") or "").strip()
    if tok and config.get("Telegram", "token", fallback="") != tok:
        config.set("Telegram", "token", tok)
        changed = True

    pwd = os.getenv("TG_PASSWORD", "").strip()
    if pwd:
        config.set("Telegram", "secretKeyHash", hash_password(pwd))
        changed = True

    if changed:
        with open(cfg_path, "w", encoding="utf-8") as f:
            config.write(f)
        print("[Bothost] Обновил ключи в configs/_main.cfg из переменных окружения (FORCE_ENV_SYNC=1).", flush=True)
