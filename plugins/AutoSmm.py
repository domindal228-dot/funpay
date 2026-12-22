from __future__ import annotations

import configparser
import html
import json
import logging
import os
import re
import threading
import time
from datetime import datetime
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

import requests
import telebot
from bs4 import BeautifulSoup
from telebot import types
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from FunPayAPI.common.enums import OrderStatuses
from FunPayAPI.types import MessageTypes
from FunPayAPI.updater.events import NewMessageEvent, NewOrderEvent
from locales.localizer import Localizer
from tg_bot.utils import load_authorized_users

if TYPE_CHECKING:
    from cardinal import Cardinal

logger = logging.getLogger("FPC.AutoSmm")
localizer = Localizer()
_ = localizer.translate

LOGGER_PREFIX = "AutoSmm Plugin"
NAME = "AUTOSMM"
VERSION = "1.3.1"
CREDITS = "@StockHostBot (patched for FPC 0.1.18+ & TwiBoost + AutoTicket)"
UUID = "7aa412ab-0840-455d-9513-6f51bf83d43b"
DESCRIPTION = "Автоматическая накрутка SMM через API v2 (TwiBoost) + авто-тикеты и ежечасное обновление лотов."
SETTINGS_PAGE = False

PLUGIN_DIR = f"storage/plugins/{UUID}"
ORDERS_FILE = f"{PLUGIN_DIR}/orders.json"
PAYORDERS_FILE = f"{PLUGIN_DIR}/payorders.json"
SETTINGS_FILE = f"{PLUGIN_DIR}/settings.json"
CASHLIST_FILE = f"{PLUGIN_DIR}/cashlist.json"
COMPLETED_FILE = f"{PLUGIN_DIR}/completed_orders.json"

POLL_SERVICE_IDS = {2812}  # TwiBoost TG Polls (requires answer_number)
TICKET_DELAY_CHOICES = [1, 6, 12, 24, 48]
LOT_SYNC_INTERVAL = 3600  # Проверка новых лотов и категорий раз в 1 час
COMPLETED_MSG_RE = re.compile(r"заказ\s+#?([A-Z0-9]{8})\s+выполнен", flags=re.IGNORECASE)
ORDER_ID_RE = re.compile(r"#([A-Z0-9]{8})")

_FILE_LOCK = threading.RLock()
_CHECKER_STARTED = False
_CHECKER_LOCK = threading.Lock()
_RAISE_LOOP_ACTIVE = False

DEFAULT_SETTINGS = {
    "api_url": "https://twiboost.com/api/v2",
    "api_key": "",
    "api_url_2": "",
    "api_key_2": "",
    "set_alert_neworder": True,
    "set_alert_errororder": True,
    "set_alert_smmbalance_new": False,
    "set_alert_smmbalance": True,
    "set_refund_smm": True,
    "set_auto_refund_min": True,
    "set_start_mess": True,
    "set_auto_refill": False,
    "set_tg_private": True,
    "set_recreated_order": False,
    "set_auto_ticket": True,
    "auto_ticket_delay_hours": 24,
    "set_confirm_reminder": True,
    "set_auto_sync_lots": True,
    "support_phpsessid": "",
}


# ---------------------------------------------------------------------------
# Thread-safe JSON storage helpers
# ---------------------------------------------------------------------------

def _read_json(path: str, default):
    with _FILE_LOCK:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as ex:
                logger.error(f"[{LOGGER_PREFIX}] Ошибка чтения {path}: {ex}")
        return default() if callable(default) else default


def _write_json(path: str, payload) -> None:
    with _FILE_LOCK:
        os.makedirs(PLUGIN_DIR, exist_ok=True)
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=4, ensure_ascii=False)
        os.replace(tmp_path, path)


def load_orders() -> dict:
    return _read_json(ORDERS_FILE, dict)


def save_orders(orders: dict) -> None:
    _write_json(ORDERS_FILE, orders)


def load_payorders() -> List[Dict]:
    return _read_json(PAYORDERS_FILE, list)


def save_payorders(orders: List[Dict]) -> None:
    _write_json(PAYORDERS_FILE, orders)


def load_cashlist() -> dict:
    return _read_json(CASHLIST_FILE, dict)


def save_cashlist(orders: dict) -> None:
    _write_json(CASHLIST_FILE, orders)


def load_completed_orders() -> dict:
    return _read_json(COMPLETED_FILE, dict)


def save_completed_orders(data: dict) -> None:
    _write_json(COMPLETED_FILE, data)


def register_completed_order(order_id: str, chat_id: str | int, buyer: str = "") -> None:
    oid = str(order_id).lstrip("#").strip().upper()
    if not oid:
        return
    with _FILE_LOCK:
        completed = load_completed_orders()
        if oid in completed:
            return
        completed[oid] = {
            "order_id": oid,
            "chat_id": chat_id,
            "buyer": str(buyer or ""),
            "completed_at": time.time(),
            "reminded": False,
            "ticket_sent": False,
            "ticket_id": "",
            "ticket_sent_at": 0.0,
            "retry_count": 0,
            "next_retry_at": 0.0,
        }
        save_completed_orders(completed)
        logger.info(f"[{LOGGER_PREFIX}] Заказ #{oid} поставлен на таймер авто-тикета.")


def remove_completed_order(order_id: str) -> None:
    oid = str(order_id).lstrip("#").strip().upper()
    if not oid:
        return
    with _FILE_LOCK:
        completed = load_completed_orders()
        if oid in completed:
            completed.pop(oid, None)
            save_completed_orders(completed)


def load_settings() -> dict:
    with _FILE_LOCK:
        if not os.path.exists(SETTINGS_FILE):
            settings = DEFAULT_SETTINGS.copy()
            env_url = os.getenv("TWIBOOST_API_URL", "").strip()
            env_key = os.getenv("TWIBOOST_API_KEY", "").strip()
            if env_url:
                settings["api_url"] = env_url
            if env_key:
                settings["api_key"] = env_key
            save_settings(settings)
            return settings

        settings = _read_json(SETTINGS_FILE, lambda: DEFAULT_SETTINGS.copy())
        changed = False
        for k, v in DEFAULT_SETTINGS.items():
            if k not in settings:
                settings[k] = v
                changed = True

        # Auto-fill API key from environment variable if still blank
        env_key = os.getenv("TWIBOOST_API_KEY", "").strip()
        if env_key and not settings.get("api_key"):
            settings["api_key"] = env_key
            changed = True
        env_url = os.getenv("TWIBOOST_API_URL", "").strip()
        if env_url and not settings.get("api_url"):
            settings["api_url"] = env_url
            changed = True

        if changed:
            save_settings(settings)
        return settings


def save_settings(settings: dict) -> None:
    _write_json(SETTINGS_FILE, settings)


def get_api_credentials(api_type: Optional[str] = "API_1") -> Tuple[str, str]:
    settings = load_settings()
    if api_type and api_type != "API_1":
        return settings.get("api_url_2", "").strip(), settings.get("api_key_2", "").strip()
    return settings.get("api_url", "").strip(), settings.get("api_key", "").strip()


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def extract_links(text: str) -> List[str]:
    if not text:
        return []
    link_pattern = r"https?://[^\s<>\"']+"
    return [u.rstrip(".,);!") for u in re.findall(link_pattern, text)]


def parse_min_quantity(description: str) -> int:
    """
    Парсит минимальный заказ из описания лота (например: 'МИНИМАЛЬНЫЙ ЗАКАЗ — ОТ 500 ШТ.',
    'ОТ 100 ДО 50 000 ШТ.', 'ОТ 1 000 ШТ.').
    """
    if not description:
        return 1
    patterns = [
        r"МИНИМАЛЬН\w*\s+ЗАКАЗ[^0-9\n]{0,20}(\d[\d\s]{0,7})\s*ШТ",
        r"ЗАКАЗЫ\s+МЕНЬШЕ\s+(\d[\d\s]{0,7})\s*ШТ",
        r"\(ОТ\s+(\d[\d\s]{0,7})(?:\s+ДО\s+[\d\s]+)?\s*ШТ",
        r"ОТ\s+(\d[\d\s]{0,7})\s*ШТ",
        r"MIN(?:IMUM)?\s*(?:ORDER)?\s*[:\-—]?\s*(\d[\d\s]{0,7})",
    ]
    for pat in patterns:
        m = re.search(pat, description, flags=re.IGNORECASE)
        if m:
            raw = re.sub(r"\s+", "", m.group(1))
            if raw.isdigit():
                val = int(raw)
                if val >= 1:
                    return val
    return 1


def parse_poll_answer(text: str, link: str) -> Optional[int]:
    """Извлекает номер варианта ответа для голосования в опросе Telegram."""
    remainder = text.replace(link, " ").strip()
    m = re.search(r"\b(\d{1,2})\b", remainder)
    if m:
        num = int(m.group(1))
        if 1 <= num <= 10:
            return num
    return None


def find_order_by_buyer(orders: List[Dict], buyer: str) -> Optional[Dict]:
    if not buyer:
        return None
    buyer_low = buyer.lower()
    for order in orders:
        if str(order.get("buyer", "")).lower() == buyer_low:
            return order
    return None


def remove_payorder_by_id(order_id: str) -> None:
    with _FILE_LOCK:
        orders_data = load_payorders()
        new_orders = [o for o in orders_data if str(o.get("OrderID")) != str(order_id)]
        if len(new_orders) != len(orders_data):
            save_payorders(new_orders)


def upsert_payorder(order: Dict) -> None:
    with _FILE_LOCK:
        orders_data = load_payorders()
        oid = str(order.get("OrderID"))
        for idx, existing in enumerate(orders_data):
            if str(existing.get("OrderID")) == oid:
                orders_data[idx] = order
                save_payorders(orders_data)
                return
        orders_data.append(order)
        save_payorders(orders_data)


# ---------------------------------------------------------------------------
# SMM Panel API v2 Client (POST-based, URL-safe, timeouts)
# ---------------------------------------------------------------------------

class SocTypeAPI:
    TIMEOUT = 20

    @staticmethod
    def _post(api_url: str, payload: dict) -> Tuple[Optional[dict], Optional[str]]:
        if not api_url:
            return None, "API URL не настроен в /autosmm."
        try:
            response = requests.post(api_url, data=payload, timeout=SocTypeAPI.TIMEOUT)
            try:
                data = response.json()
            except ValueError:
                logger.error(f"[{LOGGER_PREFIX}] Не-JSON ответ ({response.status_code}): {response.text[:300]}")
                return None, f"HTTP {response.status_code}: некорректный ответ SMM-сервиса."
            if response.status_code >= 400:
                if isinstance(data, dict) and "error" in data:
                    return None, str(data["error"])
                return None, f"HTTP ошибка {response.status_code}"
            return data, None
        except requests.exceptions.RequestException as ex:
            logger.error(f"[{LOGGER_PREFIX}] Ошибка сети SMM API: {ex}")
            return None, f"Сетевая ошибка SMM-сервиса: {ex}"

    @staticmethod
    def create_order(
        service_id: int,
        link: str,
        quantity: int,
        api_url: str,
        api_key: str,
        answer_number: Optional[int] = None,
    ) -> int | str:
        if not api_key:
            return "API KEY не настроен в /autosmm."
        payload = {
            "key": api_key,
            "action": "add",
            "service": int(service_id),
            "link": link,
            "quantity": int(quantity),
        }
        if answer_number is not None:
            payload["answer_number"] = int(answer_number)

        data, err = SocTypeAPI._post(api_url, payload)
        if err:
            return err
        if isinstance(data, dict):
            if "order" in data:
                return data["order"]
            if "error" in data:
                return str(data["error"])
        logger.error(f"[{LOGGER_PREFIX}] Неожиданный ответ create_order: {data}")
        return "Неизвестная ошибка при создании заказа."

    @staticmethod
    def get_order_status(order_id: int, api_url: str, api_key: str) -> Optional[dict]:
        if not api_url or not api_key:
            return None
        data, err = SocTypeAPI._post(
            api_url,
            {"key": api_key, "action": "status", "order": int(order_id)},
        )
        if err or not isinstance(data, dict):
            return None
        return data

    @staticmethod
    def refill_order(order_id: int, api_url: str, api_key: str) -> Optional[str]:
        if not api_url or not api_key:
            return None
        data, err = SocTypeAPI._post(
            api_url,
            {"key": api_key, "action": "refill", "order": int(order_id)},
        )
        if err or not isinstance(data, dict):
            return None
        return data.get("refill")

    @staticmethod
    def get_balance(api_url: str, api_key: str) -> Optional[Tuple[float, str]]:
        if not api_url or not api_key:
            return None
        data, err = SocTypeAPI._post(api_url, {"key": api_key, "action": "balance"})
        if err or not isinstance(data, dict) or "balance" not in data:
            return None
        try:
            raw_bal = str(data["balance"]).replace(",", ".").strip()
            match = re.search(r"-?\d+(?:\.\d+)?", raw_bal)
            if not match:
                return None
            balance = float(match.group())
            currency = str(data.get("currency", "RUB"))
            return balance, currency
        except Exception as ex:
            logger.error(f"[{LOGGER_PREFIX}] Ошибка парсинга баланса: {ex}")
            return None

    @staticmethod
    def cancel_order(order_id: int, api_url: str, api_key: str) -> Optional[str]:
        if not api_url or not api_key:
            return None
        data, err = SocTypeAPI._post(
            api_url,
            {"key": api_key, "action": "cancel", "order": int(order_id)},
        )
        if err or not isinstance(data, dict):
            return None
        return data.get("cancel")


# ---------------------------------------------------------------------------
# Telegram admin notifications
# ---------------------------------------------------------------------------

def _notify_admins(c: Cardinal, text: str, reply_markup=None) -> None:
    if not c.telegram:
        return
    try:
        users = load_authorized_users()
        if not users:
            return
        for user_id in users:
            try:
                c.telegram.bot.send_message(
                    user_id,
                    text,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
            except Exception as ex:
                logger.error(f"[{LOGGER_PREFIX}] Не удалось отправить TG уведомление {user_id}: {ex}")
    except Exception as ex:
        logger.error(f"[{LOGGER_PREFIX}] Ошибка рассылки TG уведомлений: {ex}")


def _get_coingate_rate(from_currency: str = "USD", to_currency: str = "RUB") -> Optional[float]:
    try:
        url = f"https://api.coingate.com/v2/rates/merchant/{from_currency}/{to_currency}"
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        return float(resp.text.strip())
    except Exception as ex:
        logger.error(f"[{LOGGER_PREFIX}] Ошибка получения курса {from_currency}->{to_currency}: {ex}")
        return None


def send_order_info(c: Cardinal, order: Dict, smm_order_id: int, api_url: str, api_key: str) -> None:
    try:
        fp_bal_str = "н/д"
        try:
            fp_balance = c.get_balance()
            fp_bal_str = f"{fp_balance.total_rub}₽, {fp_balance.available_usd}$, {fp_balance.total_eur}€"
        except Exception:
            pass

        status_data = SocTypeAPI.get_order_status(smm_order_id, api_url, api_key) or {}
        price_smm_order = float(status_data.get("charge") or 0.0)
        currency = str(status_data.get("currency") or "RUB")

        bal_info = SocTypeAPI.get_balance(api_url, api_key)
        bal_str = f"{bal_info[0]:.2f} {bal_info[1]}" if bal_info else "н/д"
        if bal_info:
            currency = bal_info[1]

        fp_currency = str(order.get("OrderCurrency", "₽"))
        converted_charge = price_smm_order
        if fp_currency == "₽" and currency == "USD":
            rate = _get_coingate_rate("USD", "RUB")
            if rate:
                converted_charge = price_smm_order * rate
        elif fp_currency == "$" and currency == "RUB":
            rate = _get_coingate_rate("RUB", "USD")
            if rate:
                converted_charge = price_smm_order * rate

        order_price = float(order.get("OrderPrice") or 0.0)
        profit_gross = order_price - converted_charge
        profit_3 = order_price * 0.97 - converted_charge
        profit_6 = order_price * 0.94 - converted_charge

        order_info = (
            f"<b>✅ Создан заказ <code>{html.escape(NAME)}</code>:</b> <code>{html.escape(str(order['Order']))}</code>\n\n"
            f"<b><i>🙍‍♂️ Покупатель:</i></b> <code>{html.escape(str(order['buyer']))}</code>\n"
            f"<b><i>💵 Сумма заказа:</i></b> <code>{order_price:.2f} {html.escape(fp_currency)}</code>\n"
            f"<b><i>💸 Потрачено на SMM:</i></b> <code>{converted_charge:.2f} {html.escape(fp_currency)}</code>\n"
            f"<b><i>📈 Прибыль (без/3%/6% вывода):</i></b> <code>{profit_gross:.2f} / {profit_3:.2f} / {profit_6:.2f}</code>\n"
            f"<b><i>💰 Баланс SMM:</i></b> <code>{html.escape(bal_str)}</code>\n"
            f"<b><i>💰 Баланс FunPay:</i></b> <code>{html.escape(fp_bal_str)}</code>\n\n"
            f"<b><i>📇 Заказ FunPay:</i></b> <code>#{html.escape(str(order['OrderID']))}</code>\n"
            f"<b><i>🆔 Заказ SMM:</i></b> <code>{smm_order_id}</code>\n"
            f"<b><i>🔍 Сервис ID:</i></b> <code>{order['service_id']}</code>\n"
            f"<b><i>🔢 Кол-во:</i></b> <code>{order['Amount']}</code>\n"
            f"<b><i>🔗 Ссылка:</i></b> <code>{html.escape(str(order.get('url', '')))}</code>"
        )

        kb = InlineKeyboardMarkup().add(
            InlineKeyboardButton(
                text="🌐 Открыть заказ на FunPay",
                url=f"https://funpay.com/orders/{order['OrderID']}/",
            )
        )
        _notify_admins(c, order_info, reply_markup=kb)
    except Exception as ex:
        logger.error(f"[{LOGGER_PREFIX}] Ошибка формирования send_order_info: {ex}")


def send_order_error_info(c: Cardinal, error_text: str, order: Dict) -> None:
    text_error = (
        f"<b>❌ Ошибка при создании заказа <code>{html.escape(NAME)}</code> "
        f"#{html.escape(str(order['OrderID']))}:</b>\n"
        f"<code>{html.escape(str(error_text))}</code>\n\n"
        f"👤 Покупатель: <code>{html.escape(str(order.get('buyer', '')))}</code>\n"
        f"🔍 Сервис ID: <code>{order.get('service_id')}</code> | Кол-во: <code>{order.get('Amount')}</code>"
    )
    kb = InlineKeyboardMarkup().add(
        InlineKeyboardButton(
            text="🌐 Открыть заказ на FunPay",
            url=f"https://funpay.com/orders/{order['OrderID']}/",
        )
    )
    _notify_admins(c, text_error, reply_markup=kb)


def build_smm_balance_text(c: Cardinal) -> str:
    lines = []
    for label, api_type in (("API 1", "API_1"), ("API 2", "API_2")):
        url, key = get_api_credentials(api_type)
        if not url or not key:
            continue
        host = url.replace("https://", "").replace("http://", "").split("/")[0]
        bal = SocTypeAPI.get_balance(url, key)
        if bal:
            lines.append(f"<b>💰 Баланс {html.escape(host)} ({label}):</b> <code>{bal[0]:.2f} {html.escape(bal[1])}</code>")
        else:
            lines.append(f"<b>⚠️ {html.escape(host)} ({label}):</b> <code>не удалось получить баланс</code>")

    if not lines:
        lines.append("⚠️ SMM API не настроены — откройте /autosmm и укажите API KEY.")

    try:
        fp_balance = c.get_balance()
        lines.append(
            f"<b>💰 Баланс FunPay:</b> <code>{fp_balance.total_rub}₽, "
            f"{fp_balance.available_usd}$, {fp_balance.total_eur}€</code>"
        )
    except Exception:
        pass

    return "\n".join(lines)


def send_smm_balance_info(c: Cardinal) -> None:
    _notify_admins(c, build_smm_balance_text(c))


def send_smm_start_info(c: Cardinal) -> None:
    url1, key1 = get_api_credentials("API_1")
    api_status = "✅ API KEY задан" if (url1 and key1) else "⚠️ Укажите API KEY в /autosmm"
    text_start = (
        f"<b><u>✅ AutoSmm запущен!</u></b>\n\n"
        f"<b><i>ℹ️ Версия:</i></b> <code>{VERSION}</code>\n"
        f"<b><i>🔗 API 1:</i></b> <code>{html.escape(url1 or 'не задан')}</code> ({api_status})\n"
        f"<b><i>⚙️ Панель управления:</i></b> /autosmm\n"
        f"<b><i>💰 Проверить баланс:</i></b> /check_balance"
    )
    _notify_admins(c, text_start)


# ---------------------------------------------------------------------------
# FunPay order & message hooks
# ---------------------------------------------------------------------------

def send_welcome_message(c: Cardinal, order: Dict) -> None:
    chat_id = order.get("chat_id")
    if not chat_id:
        logger.warning(f"[{LOGGER_PREFIX}] Невозможно отправить приветствие по заказу #{order.get('OrderID')}: пустой chat_id")
        return

    extra_poll_hint = ""
    if int(order.get("service_id", 0)) in POLL_SERVICE_IDS:
        extra_poll_hint = "\n🗳️ Для опроса укажите ссылку и номер варианта ответа через пробел (например: ссылка 1)."

    welcome_text = (
        f"📌 Благодарим за оплату заказа #{order['OrderID']}!\n\n"
        f"🔴 Лот: {order['Order']}\n"
        f"🔴 Количество: {order['Amount']} шт.\n"
        f"🔴 Сумма: {order['OrderPrice']} {order['OrderCurrency']}\n\n"
        f"🔗 Отправьте в этот чат прямую ссылку на нужный объект (канал, пост, профиль, видео, историю или стрим)."
        f"{extra_poll_hint}\n"
        f"⚠️ Убедитесь, что аккаунт / канал / видео открыты. Отправьте ссылку одним сообщением 👇"
    )
    try:
        c.send_message(chat_id, welcome_text, chat_name=order.get("buyer"))
    except Exception as ex:
        logger.error(f"[{LOGGER_PREFIX}] Ошибка отправки приветствия в чат {chat_id}: {ex}")


def bind_to_new_order(c: Cardinal, e: NewOrderEvent) -> None:
    try:
        order_short = e.order
        order_id = order_short.id
        full_order = c.account.get_order(order_id)

        # Ignore our own purchases if we ever buy something on this account
        if full_order.buyer_id == c.account.id:
            return

        full_desc = full_order.full_description or ""
        buyer_username = full_order.buyer_username or order_short.buyer_username or ""

        settings = load_settings()
        if settings.get("set_alert_smmbalance_new", False):
            send_smm_balance_info(c)

        match_id = re.search(r"\bID:\s*(\d+)", full_desc)
        match_id2 = re.search(r"\bID2:\s*(\d+)", full_desc)
        match_quan = re.search(r"#Quan:\s*(\d+)", full_desc, flags=re.IGNORECASE)

        if match_id:
            service_id = int(match_id.group(1))
            api_type = "API_1"
        elif match_id2:
            service_id = int(match_id2.group(1))
            api_type = "API_2"
        else:
            logger.info(f"[{LOGGER_PREFIX}] Заказ #{order_id} не содержит ID:/ID2:, пропускаем.")
            return

        quan_mult = int(match_quan.group(1)) if match_quan else 1
        base_amount = int(full_order.amount or order_short.amount or 1)
        total_amount = base_amount * quan_mult
        min_qty = parse_min_quantity(full_desc)
        chat_id = full_order.chat_id or order_short.chat_id or ""

        order_data = {
            "OrderID": str(order_id),
            "Amount": int(total_amount),
            "MinQty": int(min_qty),
            "OrderPrice": float(full_order.sum if full_order.sum is not None else order_short.price),
            "OrderCurrency": str(full_order.currency or order_short.currency),
            "Order": str(full_order.short_description or order_short.description),
            "service_id": service_id,
            "buyer": str(buyer_username),
            "url": "",
            "answer_number": None,
            "chat_id": chat_id,
            "OrderDateTime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "api_type": api_type,
            "awaiting_confirm": False,
        }

        # Minimum quantity guard!
        if total_amount < min_qty:
            logger.warning(
                f"[{LOGGER_PREFIX}] Заказ #{order_id}: куплено {total_amount} < мин. {min_qty}."
            )
            if settings.get("set_auto_refund_min", True):
                refunded = False
                try:
                    c.account.refund(str(order_id))
                    refunded = True
                except Exception as ex:
                    logger.error(f"[{LOGGER_PREFIX}] Ошибка автовозврата по минималке #{order_id}: {ex}")

                if chat_id:
                    msg = (
                        f"❌ Минимальный заказ для этого лота — от {min_qty} шт., а вы оплатили {total_amount} шт.\n"
                        + (
                            "💸 Средства автоматически возвращены. Пожалуйста, оформите заказ от "
                            f"{min_qty} шт. 📌"
                            if refunded
                            else "Пожалуйста, напишите в чат для оформления возврата или докупите недостающее количество."
                        )
                    )
                    try:
                        c.send_message(chat_id, msg, chat_name=buyer_username)
                    except Exception as ex:
                        logger.error(f"[{LOGGER_PREFIX}] Ошибка отправки сообщения о минималке: {ex}")

                send_order_error_info(
                    c,
                    f"Покупатель заказал {total_amount} шт. при минимуме {min_qty} шт. "
                    f"({'Автовозврат выполнен' if refunded else 'Требуется возврат вручную'})",
                    order_data,
                )
                return

        upsert_payorder(order_data)
        send_welcome_message(c, order_data)

    except Exception as ex:
        logger.error(f"[{LOGGER_PREFIX}] Ошибка в bind_to_new_order: {ex}", exc_info=True)


def handle_order_link(c: Cardinal, order: Dict, links: List[str], raw_text: str) -> None:
    if not links:
        c.send_message(
            order["chat_id"],
            "⚠️ Не вижу ссылку в сообщении. Пожалуйста, отправьте полную ссылку, начинающуюся с https://",
            chat_name=order.get("buyer"),
        )
        return

    link = links[0]
    settings = load_settings()

    if not settings.get("set_tg_private", True):
        if "t.me" in link.lower() and ("/c/" in link or "+" in link):
            c.send_message(
                order["chat_id"],
                "❌ Приватные ссылки Telegram для этого лота не поддерживаются. Отправьте публичную ссылку.",
                chat_name=order.get("buyer"),
            )
            return

    answer_num = None
    if int(order.get("service_id", 0)) in POLL_SERVICE_IDS:
        answer_num = parse_poll_answer(raw_text, link)
        if answer_num is None:
            c.send_message(
                order["chat_id"],
                "⚠️ Для голосования в опросе укажите ссылку и номер варианта ответа через пробел (например: ссылка 1).",
                chat_name=order.get("buyer"),
            )
            return

    order["url"] = link
    order["answer_number"] = answer_num
    order["awaiting_confirm"] = True
    upsert_payorder(order)

    display_link = link.replace("https://", "").replace("http://", "")
    poll_line = f"\n🗳️ Вариант ответа: №{answer_num}" if answer_num is not None else ""
    confirmation_text = (
        f"✅ Ссылка получена! Проверьте детали заказа:\n\n"
        f"🛒 Лот: {order['Order']}\n"
        f"🔢 Количество: {order['Amount']} шт.\n"
        f"💰 Сумма: {order['OrderPrice']} {order['OrderCurrency']}\n"
        f"🔗 Ссылка: {display_link}{poll_line}\n\n"
        f"✅ Всё верно — отправьте: +\n"
        f"❌ Отмена и возврат — отправьте: -\n"
        f"🔄 Изменить ссылку — отправьте новую ссылку"
    )
    c.send_message(order["chat_id"], confirmation_text, chat_name=order.get("buyer"))


def confirm_order(c: Cardinal, order: Dict, decision: str) -> None:
    settings = load_settings()
    chat_id = order["chat_id"]
    buyer = order.get("buyer")
    api_type = order.get("api_type", "API_1")
    api_url, api_key = get_api_credentials(api_type)

    if decision == "+":
        smm_order_id = SocTypeAPI.create_order(
            service_id=int(order["service_id"]),
            link=order["url"],
            quantity=int(order["Amount"]),
            api_url=api_url,
            api_key=api_key,
            answer_number=order.get("answer_number"),
        )

        if isinstance(smm_order_id, (int, str)) and str(smm_order_id).isdigit():
            smm_id_str = str(smm_order_id)
            with _FILE_LOCK:
                orders = load_orders()
                orders[smm_id_str] = {
                    "service_id": int(order["service_id"]),
                    "chat_id": chat_id,
                    "buyer": buyer,
                    "order_id": str(order["OrderID"]),
                    "order_url": order["url"],
                    "order_amount": int(order["Amount"]),
                    "partial_amount": 0,
                    "orderdatetime": order["OrderDateTime"],
                    "api_type": api_type,
                    "status": "Pending",
                }
                save_orders(orders)

            if settings.get("set_alert_neworder", True):
                send_order_info(c, order, int(smm_id_str), api_url, api_key)

            status_cmd = "#статус" if api_type == "API_1" else "#инфо"
            c.send_message(
                chat_id,
                (
                    f"🚀 Ваш заказ принят и отправлен в работу!\n"
                    f"🆔 ID заказа: {smm_id_str}\n\n"
                    f"📋 Команды:\n"
                    f"▸ Статус: {status_cmd} {smm_id_str}\n"
                    f"▸ Рефилл (если есть гарантия): #рефилл {smm_id_str}\n\n"
                    f"⏳ Срок выполнения указан в описании лота. Как только заказ завершится, я сразу напишу!"
                ),
                chat_name=buyer,
            )
        else:
            err_str = str(smm_order_id)
            c.send_message(
                chat_id,
                f"❌ Не удалось запустить заказ автоматически ({err_str}). "
                + ("Средства будут возвращены автоматически." if settings.get("set_refund_smm", True) else "Продавец скоро проверит заказ вручную."),
                chat_name=buyer,
            )
            if settings.get("set_alert_errororder", True):
                send_order_error_info(c, err_str, order)
            if settings.get("set_alert_smmbalance", True):
                send_smm_balance_info(c)
            if settings.get("set_refund_smm", True):
                try:
                    c.account.refund(str(order["OrderID"]))
                except Exception as ex:
                    logger.error(f"[{LOGGER_PREFIX}] Ошибка автовозврата #{order['OrderID']}: {ex}")

    elif decision == "-":
        c.send_message(chat_id, "❌ Заказ отменён. Оформляю возврат средств.", chat_name=buyer)
        try:
            c.account.refund(str(order["OrderID"]))
        except Exception as ex:
            logger.error(f"[{LOGGER_PREFIX}] Ошибка возврата при отмене #{order['OrderID']}: {ex}")

    remove_payorder_by_id(str(order["OrderID"]))


def _is_system_or_service_message(msg) -> bool:
    """Возвращает True для любых системных сообщений FunPay, ботов, автоответов и сотрудников."""
    if getattr(msg, "type", MessageTypes.NON_SYSTEM) != MessageTypes.NON_SYSTEM:
        return True

    author_id = getattr(msg, "author_id", None)
    if author_id is None or author_id == 0:
        return True

    author_name = (getattr(msg, "author", None) or "").strip().lower()
    if author_name == "funpay":
        return True

    if (
        getattr(msg, "by_bot", False)
        or getattr(msg, "by_vertex", False)
        or getattr(msg, "is_employee", False)
        or getattr(msg, "is_support", False)
        or getattr(msg, "is_moderation", False)
        or getattr(msg, "is_arbitration", False)
        or getattr(msg, "is_autoreply", False)
    ):
        return True

    raw_html = getattr(msg, "html", "") or ""
    if 'role="alert"' in raw_html or "role='alert'" in raw_html:
        return True

    return False


def msg_hook(c: Cardinal, e: NewMessageEvent) -> None:
    msg = e.message
    message_text = (msg.text or "").strip()
    chat_name = msg.chat_name or ""
    is_system_author = getattr(msg, "author_id", None) in (None, 0) or (
        (getattr(msg, "author", None) or "").strip().lower() == "funpay"
    )

    # Системная очистка при возврате или подтверждении заказа
    if msg.type in (
        MessageTypes.REFUND,
        MessageTypes.REFUND_BY_ADMIN,
        MessageTypes.ORDER_CONFIRMED,
        MessageTypes.ORDER_CONFIRMED_BY_ADMIN,
    ) or (
        is_system_author
        and (
            "вернул деньги покупателю" in message_text.lower()
            or "has refunded the buyer" in message_text.lower()
            or "подтвердил успешное выполнение заказа" in message_text.lower()
            or "has confirmed that order" in message_text.lower()
        )
    ):
        for oid_match in ORDER_ID_RE.findall(message_text):
            remove_completed_order(oid_match)
        if msg.type in (MessageTypes.REFUND, MessageTypes.REFUND_BY_ADMIN) or (
            "вернул деньги покупателю" in message_text.lower()
            or "has refunded the buyer" in message_text.lower()
        ):
            orders_data = load_payorders()
            order = find_order_by_buyer(orders_data, chat_name)
            if order:
                remove_payorder_by_id(str(order["OrderID"]))
        return

    # Триггер авто-тикета на наше сообщение «✅ Заказ #XXXX выполнен!» (от бота или продавца)
    if message_text and (msg.author_id == c.account.id or getattr(msg, "by_bot", False)):
        m_done = COMPLETED_MSG_RE.search(message_text)
        if m_done:
            register_completed_order(m_done.group(1), msg.chat_id, chat_name)

    # Игнорируем любые системные сообщения FunPay (Discord, оповещения, саппорт, модерацию, ботов и т.д.)
    if _is_system_or_service_message(msg) or not message_text:
        return

    # Chat commands: #статус / #инфо / #рефилл (работают и для покупателя, и для продавца)
    parts = message_text.split()
    cmd = parts[0].lower()
    if len(parts) >= 2 and parts[1].isdigit() and cmd in ("#статус", "#инфо", "#рефилл"):
        smm_id = int(parts[1])
        api_type = "API_2" if cmd == "#инфо" else "API_1"

        # If order is tracked in orders.json, prefer its stored api_type
        tracked = load_orders().get(str(smm_id))
        if tracked and tracked.get("api_type"):
            api_type = tracked["api_type"]

        api_url, api_key = get_api_credentials(api_type)

        if cmd in ("#статус", "#инфо"):
            st = SocTypeAPI.get_order_status(smm_id, api_url, api_key)
            if st and "status" in st:
                start_cnt = st.get("start_count", "*")
                if str(start_cnt) == "0":
                    start_cnt = "*"
                status_text = (
                    f"📈 Статус заказа {smm_id}:\n"
                    f"▸ Статус: {st.get('status')}\n"
                    f"▸ Было: {start_cnt}\n"
                    f"▸ Осталось: {st.get('remains', '?')}"
                )
                c.send_message(msg.chat_id, status_text, chat_name=chat_name)
            else:
                c.send_message(msg.chat_id, "🔴 Не удалось получить статус заказа.", chat_name=chat_name)
            return

        if cmd == "#рефилл":
            res = SocTypeAPI.refill_order(smm_id, api_url, api_key)
            if res is not None:
                c.send_message(msg.chat_id, "✅ Запрос на рефилл отправлен!", chat_name=chat_name)
            else:
                c.send_message(
                    msg.chat_id,
                    "🔴 Рефилл сейчас недоступен (услуга без гарантии или ещё не прошло нужное время).",
                    chat_name=chat_name,
                )
            return

    # Обычные сообщения самого продавца игнорируем, чтобы бот не просил ссылку у нас самих
    if msg.author_id == c.account.id:
        return

    # Pending order flow (link & +/- confirmation)
    orders_data = load_payorders()
    order = find_order_by_buyer(orders_data, chat_name)
    if not order:
        return

    order["chat_id"] = msg.chat_id
    upsert_payorder(order)

    if order.get("awaiting_confirm"):
        if message_text in ("+", "-"):
            confirm_order(c, order, message_text)
        elif "http://" in message_text or "https://" in message_text:
            links = extract_links(message_text)
            handle_order_link(c, order, links, message_text)
        else:
            c.send_message(
                msg.chat_id,
                "⚪️ Отправьте + чтобы запустить заказ, - для отмены и возврата, или новую ссылку.",
                chat_name=chat_name,
            )
        return

    links = extract_links(message_text)
    handle_order_link(c, order, links, message_text)


# ---------------------------------------------------------------------------
# FunPay Support AutoTicket client (SSO via golden_key, zero spam)
# ---------------------------------------------------------------------------

class FunPaySupportClient:
    SUPPORT_CREATE_URL = "https://support.funpay.com/tickets/create/1"
    SUPPORT_NEW_URL = "https://support.funpay.com/tickets/new/1"
    SSO_URL = "https://funpay.com/support/sso?return_to=%2Ftickets%2Fnew"
    DEFAULT_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )

    @classmethod
    def _get_golden_key(cls, c: Cardinal) -> str:
        gk = getattr(c.account, "golden_key", "") or ""
        if len(gk) >= 20:
            return gk
        try:
            cfg = configparser.ConfigParser(delimiters=(":", "="), interpolation=None)
            cfg.read("configs/_main.cfg", encoding="utf-8")
            return cfg.get("FunPay", "golden_key", fallback="").strip()
        except Exception:
            return ""

    @classmethod
    def _make_session(cls, c: Cardinal) -> Tuple[requests.Session, str]:
        sess = requests.Session()
        proxy = getattr(c.account, "proxy", None)
        if isinstance(proxy, dict) and proxy:
            sess.proxies.update(proxy)
        ua = getattr(c.account, "user_agent", None) or cls.DEFAULT_UA
        return sess, ua

    @classmethod
    def _extract_phpsessid(cls, c: Cardinal, sess: requests.Session, ua: str) -> str:
        gk = cls._get_golden_key(c)
        if len(gk) < 20:
            raise RuntimeError("Не найден действительный golden_key для SSO поддержки FunPay.")

        sess.cookies.clear()
        sess.headers.clear()
        sess.headers.update({
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "accept-language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            "referer": "https://funpay.com/",
            "user-agent": ua,
        })
        sess.cookies.set("golden_key", gk, domain="funpay.com")

        resp = sess.get(cls.SSO_URL, allow_redirects=False, timeout=20)
        if resp.status_code != 302:
            raise RuntimeError(f"FunPay SSO вернул статус {resp.status_code}")

        loc = resp.headers.get("Location", "")
        if "jwt=" not in loc:
            raise RuntimeError("JWT-токен не найден в ответе FunPay SSO")
        jwt_token = loc.split("jwt=", 1)[1].split("&", 1)[0]

        access_url = f"https://support.funpay.com/access/jwt?jwt={jwt_token}&return_to=%2Ftickets%2Fnew"
        resp2 = sess.get(access_url, allow_redirects=False, timeout=20)
        if resp2.status_code not in (200, 302):
            raise RuntimeError(f"support.funpay.com JWT вернул статус {resp2.status_code}")

        phpsessid = ""
        for ck in sess.cookies:
            if ck.name == "PHPSESSID" and "support.funpay.com" in (ck.domain or ""):
                phpsessid = ck.value
                break
        if not phpsessid:
            phpsessid = sess.cookies.get("PHPSESSID", "")
        if not phpsessid:
            raise RuntimeError("Не удалось получить cookie PHPSESSID от support.funpay.com")

        s = load_settings()
        s["support_phpsessid"] = phpsessid
        save_settings(s)
        return phpsessid

    @classmethod
    def _extract_csrf(cls, html_text: str) -> str:
        soup = BeautifulSoup(html_text, "html.parser")
        tok_input = soup.find("input", {"id": "ticket__token"})
        if tok_input and tok_input.get("value"):
            return str(tok_input["value"])
        tok_attr = soup.find(attrs={"data-csrf-token": True})
        if tok_attr and tok_attr.get("data-csrf-token"):
            return str(tok_attr["data-csrf-token"])
        m = re.search(r'"csrfToken"\s*:\s*"([^"]+)"', html_text)
        return m.group(1) if m else ""

    @classmethod
    def send_confirm_ticket(cls, c: Cardinal, order_id: str, custom_text: Optional[str] = None) -> Tuple[bool, str]:
        oid = str(order_id).lstrip("#").strip().upper()
        if not oid:
            return False, "Пустой ID заказа"

        sess, ua = cls._make_session(c)
        s = load_settings()
        phpsessid = (s.get("support_phpsessid") or "").strip()

        for attempt in range(2):
            try:
                if not phpsessid or attempt > 0:
                    phpsessid = cls._extract_phpsessid(c, sess, ua)

                sess.headers.update({
                    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "user-agent": ua,
                    "cookie": f"PHPSESSID={phpsessid}",
                })
                page_resp = sess.get(cls.SUPPORT_NEW_URL, timeout=20, allow_redirects=True)
                if page_resp.status_code in (401, 403) or "/login" in page_resp.url:
                    phpsessid = ""
                    continue
                page_resp.raise_for_status()

                csrf = cls._extract_csrf(page_resp.text)
                if not csrf:
                    phpsessid = ""
                    continue

                delay_h = int(s.get("auto_ticket_delay_hours", 24) or 24)
                body = custom_text or (
                    f"Здравствуйте! Заказ #{oid} был полностью выполнен (уведомление о выполнении "
                    f"отправлено покупателю в чате более {delay_h} ч. назад), но покупатель забыл "
                    f"подтвердить выполнение. Пожалуйста, подтвердите заказ #{oid}."
                )
                payload = {
                    "ticket[fields][1]": c.account.username or "",
                    "ticket[fields][2]": oid,
                    "ticket[fields][3]": "2",
                    "ticket[fields][5]": "201",
                    "ticket[comment][body_html]": f'<p dir="auto">{html.escape(body)}</p>',
                    "ticket[comment][attachments]": "",
                    "ticket[_token]": csrf,
                    "ticket[submit]": "Отправить",
                }
                post_headers = {
                    "accept": "application/json, text/javascript, */*; q=0.01",
                    "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "origin": "https://support.funpay.com",
                    "referer": cls.SUPPORT_NEW_URL,
                    "user-agent": ua,
                    "x-requested-with": "XMLHttpRequest",
                    "cookie": f"PHPSESSID={phpsessid}",
                }
                post_resp = sess.post(cls.SUPPORT_CREATE_URL, headers=post_headers, data=payload, timeout=20)
                if post_resp.status_code in (401, 403):
                    phpsessid = ""
                    continue
                post_resp.raise_for_status()

                # Проверяем ответ (JSON или редирект на /tickets/<id>)
                ticket_id = ""
                if "/tickets/" in post_resp.url and "/create" not in post_resp.url and "/new" not in post_resp.url:
                    ticket_id = post_resp.url.rstrip("/").split("/")[-1]
                else:
                    try:
                        j = post_resp.json()
                        if isinstance(j, dict):
                            if j.get("error") or j.get("errors"):
                                return False, f"Поддержка вернула ошибку: {j.get('error') or j.get('errors')}"
                            ticket_id = str(j.get("ticket_id") or j.get("id") or j.get("url") or "OK")
                    except ValueError:
                        m_tid = re.search(r"/tickets/(\d+)", post_resp.text)
                        ticket_id = m_tid.group(1) if m_tid else "OK"

                logger.info(f"[{LOGGER_PREFIX}] Тикет в поддержку отправлен по заказу #{oid} (ID: {ticket_id})")
                return True, ticket_id or "OK"
            except Exception as ex:
                logger.error(f"[{LOGGER_PREFIX}] Ошибка отправки тикета #{oid} (попытка {attempt + 1}): {ex}")
                if attempt == 1:
                    return False, str(ex)
                phpsessid = ""
        return False, "Не удалось авторизоваться на support.funpay.com"


# ---------------------------------------------------------------------------
# Background status poller & AutoTicket scheduler
# ---------------------------------------------------------------------------

def process_completed_tickets(c: Cardinal) -> None:
    completed = load_completed_orders()
    if not completed:
        return

    settings = load_settings()
    auto_ticket_on = bool(settings.get("set_auto_ticket", True))
    reminder_on = bool(settings.get("set_confirm_reminder", True))
    delay_hours = max(1, int(settings.get("auto_ticket_delay_hours", 24) or 24))
    delay_sec = delay_hours * 3600
    reminder_sec = min(delay_sec / 2.0, 12 * 3600)
    now = time.time()

    updated = {}
    changed = False

    for oid, entry in completed.items():
        # Удаляем старые уже отправленные записи старше 7 дней
        if entry.get("ticket_sent"):
            sent_at = float(entry.get("ticket_sent_at") or entry.get("completed_at") or 0)
            if now - sent_at < 7 * 86400:
                updated[oid] = entry
            else:
                changed = True
            continue

        completed_at = float(entry.get("completed_at") or now)
        elapsed = now - completed_at
        need_remind = reminder_on and (not entry.get("reminded")) and elapsed >= reminder_sec
        need_ticket = (
            auto_ticket_on
            and elapsed >= delay_sec
            and int(entry.get("retry_count", 0)) < 3
            and now >= float(entry.get("next_retry_at", 0))
        )

        if not (need_remind or need_ticket):
            updated[oid] = entry
            continue

        # Проверяем актуальный статус заказа на FunPay
        try:
            fp_order = c.account.get_order(oid)
            status = getattr(fp_order, "status", None)
        except Exception as ex:
            logger.warning(f"[{LOGGER_PREFIX}] Не удалось проверить статус #{oid} для авто-тикета: {ex}")
            updated[oid] = entry
            continue

        if status != OrderStatuses.PAID:
            logger.info(f"[{LOGGER_PREFIX}] Заказ #{oid} уже не в статусе PAID ({status}), убираю из очереди тикетов.")
            changed = True
            continue

        new_entry = dict(entry)

        if need_remind and not need_ticket:
            chat_id = new_entry.get("chat_id") or getattr(fp_order, "chat_id", "")
            buyer = new_entry.get("buyer") or getattr(fp_order, "buyer_username", "")
            if chat_id:
                try:
                    c.send_message(
                        chat_id,
                        (
                            f"📌 Напоминание: ваш заказ #{oid} уже полностью выполнен!\n"
                            f"Пожалуйста, подтвердите выполнение на странице заказа https://funpay.com/orders/{oid}/ "
                            f"— будем рады отзыву 🔴"
                        ),
                        chat_name=buyer,
                    )
                    new_entry["reminded"] = True
                    changed = True
                except Exception as ex:
                    logger.warning(f"[{LOGGER_PREFIX}] Ошибка отправки напоминания #{oid}: {ex}")

        if need_ticket:
            ok, res_info = FunPaySupportClient.send_confirm_ticket(c, oid)
            if ok:
                new_entry["ticket_sent"] = True
                new_entry["ticket_id"] = str(res_info)
                new_entry["ticket_sent_at"] = now
                changed = True
                _notify_admins(
                    c,
                    f"📬 <b>Авто-тикет отправлен в поддержку FunPay!</b>\n"
                    f"🆔 Заказ: <code>#{html.escape(oid)}</code>\n"
                    f"🎫 Тикет: <code>{html.escape(str(res_info))}</code>\n"
                    f"⏱ Прошло после выполнения: <b>{int(elapsed // 3600)} ч.</b>",
                )
            else:
                retries = int(new_entry.get("retry_count", 0)) + 1
                new_entry["retry_count"] = retries
                new_entry["next_retry_at"] = now + 3600
                changed = True
                if retries == 1 or retries >= 3:
                    _notify_admins(
                        c,
                        f"⚠️ <b>Не удалось отправить авто-тикет по заказу #{html.escape(oid)}</b> "
                        f"(попытка {retries}/3):\n<code>{html.escape(str(res_info))}</code>",
                    )

        updated[oid] = new_entry

    if changed:
        save_completed_orders(updated)


def sync_profile_lots_and_raise(c: Cardinal) -> None:
    """Раз в час подтягивает новые лоты/категории профиля и запускает автоподнятие, если оно не стартовало при 0 лотах."""
    global _RAISE_LOOP_ACTIVE
    settings = load_settings()
    if not settings.get("set_auto_sync_lots", True):
        return
    if getattr(c, "account_paused", False):
        return

    try:
        old_profile = getattr(c, "curr_profile", None) or getattr(c, "profile", None)
        old_lots = old_profile.get_lots() if old_profile else []
        old_lot_ids = {lot.id for lot in old_lots}
        old_cat_ids = {
            subcat.category.id
            for subcat in (old_profile.get_sorted_lots(2).keys() if old_profile else [])
            if getattr(subcat, "category", None)
        }

        fresh_profile = c.account.get_user(c.account.id)
        if not fresh_profile:
            return

        new_lots = fresh_profile.get_lots()
        new_lot_ids = {lot.id for lot in new_lots}
        new_subcats = fresh_profile.get_sorted_lots(2)
        new_cat_ids = {
            subcat.category.id
            for subcat in new_subcats.keys()
            if getattr(subcat, "category", None)
        }

        # Обновляем профили Cardinal (основной + для поднятия + для TG-панели)
        c.profile = fresh_profile
        c.curr_profile = fresh_profile
        c.tg_profile = fresh_profile
        c.lots_ids = [lot.id for lot in new_lots]
        c.last_telegram_lots_update = datetime.now()

        if new_lot_ids == old_lot_ids and new_cat_ids == old_cat_ids:
            return

        logger.info(
            f"[{LOGGER_PREFIX}] Автообновление профиля: лотов {len(old_lot_ids)} -> {len(new_lot_ids)}, "
            f"категорий {len(old_cat_ids)} -> {len(new_cat_ids)}."
        )

        # Случай 1: при старте бота было 0 лотов и поток lots_raise_loop не запустился — запускаем его сейчас!
        if new_lots and not _RAISE_LOOP_ACTIVE:
            _RAISE_LOOP_ACTIVE = True
            threading.Thread(target=c.lots_raise_loop, daemon=True, name="AutoSmmRaiseLoop").start()
            logger.info(f"[{LOGGER_PREFIX}] Обнаружены новые лоты после пустого старта — цикл автоподнятия запущен!")
            _notify_admins(
                c,
                f"🔄 <b>Обнаружены новые лоты ({len(new_lot_ids)} шт., категорий: {len(new_cat_ids)})!</b>\n"
                f"Цикл автоподнятия автоматически запущен 🚀",
            )
            return

        # Случай 2: цикл уже работал, но добавились новые категории — поднимаем новые категории сразу
        added_cats = new_cat_ids - old_cat_ids
        if added_cats and c.MAIN_CFG["FunPay"].getboolean("autoRaise", fallback=False):
            for subcat in new_subcats.keys():
                cat = getattr(subcat, "category", None)
                if not cat or cat.id not in added_cats:
                    continue
                if hasattr(c, "raise_time") and c.raise_time.get(cat.id, 0) > time.time():
                    continue
                try:
                    wait_t = c.account.raise_lots(cat.id)
                    if hasattr(c, "raise_time"):
                        c.raise_time[cat.id] = time.time() + (wait_t or 300) + 1
                    logger.info(f"[{LOGGER_PREFIX}] Поднял новую категорию «{cat.name}» после автообновления лотов.")
                    time.sleep(3)
                except Exception as rex:
                    wait_t = getattr(rex, "wait_time", None)
                    if wait_t and hasattr(c, "raise_time"):
                        c.raise_time[cat.id] = time.time() + wait_t + 1
                    logger.warning(f"[{LOGGER_PREFIX}] Не удалось сразу поднять новую категорию «{cat.name}»: {rex}")

        if len(new_lot_ids) != len(old_lot_ids) or added_cats:
            _notify_admins(
                c,
                f"🔄 <b>Автообновление лотов (1ч):</b> было <b>{len(old_lot_ids)}</b> ➔ стало <b>{len(new_lot_ids)}</b> "
                f"(категорий: <b>{len(new_cat_ids)}</b>).",
            )
    except Exception as ex:
        logger.warning(f"[{LOGGER_PREFIX}] Ошибка ежечасного автообновления лотов: {ex}")


def checkbox(cardinal: Cardinal) -> None:
    global _CHECKER_STARTED, _RAISE_LOOP_ACTIVE
    with _CHECKER_LOCK:
        if _CHECKER_STARTED:
            return
        _CHECKER_STARTED = True
        prof = getattr(cardinal, "profile", None)
        _RAISE_LOOP_ACTIVE = bool(prof and prof.get_lots())
    t = threading.Thread(target=process_orders, args=(cardinal,), daemon=True, name="AutoSmmChecker")
    t.start()


def process_orders(c: Cardinal) -> None:
    last_ticket_check = 0.0
    last_lot_sync = time.time()
    while True:
        try:
            orders = load_orders()
            if orders:
                settings = load_settings()
                updated_orders = {}
                to_complete = []
                to_cancel = []
                to_partial = []

                for smm_id, info in orders.items():
                    api_type = info.get("api_type", "API_1")
                    api_url, api_key = get_api_credentials(api_type)
                    if not api_url or not api_key:
                        updated_orders[smm_id] = info
                        continue

                    st = SocTypeAPI.get_order_status(int(smm_id), api_url, api_key)
                    if not st or "status" not in st:
                        updated_orders[smm_id] = info
                        continue

                    try:
                        remains = int(float(st.get("remains") or 0))
                    except (TypeError, ValueError):
                        remains = 0

                    new_info = dict(info)
                    new_info["partial_amount"] = remains
                    new_info["status"] = str(st.get("status", "unknown"))
                    updated_orders[smm_id] = new_info

                    st_low = new_info["status"].lower()
                    if st_low == "completed":
                        to_complete.append((smm_id, new_info))
                    elif st_low in ("canceled", "cancelled", "refunded"):
                        to_cancel.append((smm_id, new_info))
                    elif st_low == "partial":
                        to_partial.append((smm_id, new_info))

                for smm_id, info in to_complete:
                    try:
                        c.send_message(
                            info["chat_id"],
                            (
                                f"✅ Заказ #{info['order_id']} выполнен!\n"
                                f"Пожалуйста, перейдите на страницу заказа https://funpay.com/orders/{info['order_id']}/ "
                                f"и подтвердите выполнение. Будем рады отзыву 📌"
                            ),
                            chat_name=info.get("buyer"),
                        )
                    except Exception as ex:
                        logger.error(f"[{LOGGER_PREFIX}] Ошибка отправки завершения #{info['order_id']}: {ex}")
                    register_completed_order(str(info["order_id"]), info.get("chat_id", ""), info.get("buyer", ""))
                    updated_orders.pop(smm_id, None)

                for smm_id, info in to_cancel:
                    try:
                        c.send_message(
                            info["chat_id"],
                            f"❌ Заказ #{info['order_id']} отменён сервисом. Оформляю возврат средств.",
                            chat_name=info.get("buyer"),
                        )
                        if settings.get("set_refund_smm", True):
                            c.account.refund(str(info["order_id"]))
                    except Exception as ex:
                        logger.error(f"[{LOGGER_PREFIX}] Ошибка обработки отмены #{info['order_id']}: {ex}")
                    updated_orders.pop(smm_id, None)

                for smm_id, info in to_partial:
                    remains = int(info.get("partial_amount", 0))
                    if settings.get("set_recreated_order", False) and remains > 0:
                        api_type = info.get("api_type", "API_1")
                        api_url, api_key = get_api_credentials(api_type)
                        new_smm_id = SocTypeAPI.create_order(
                            int(info["service_id"]),
                            info["order_url"],
                            remains,
                            api_url,
                            api_key,
                        )
                        if isinstance(new_smm_id, (int, str)) and str(new_smm_id).isdigit():
                            updated_orders[str(new_smm_id)] = {
                                **info,
                                "order_amount": remains,
                                "partial_amount": 0,
                                "status": "Pending",
                            }
                            try:
                                c.send_message(
                                    info["chat_id"],
                                    f"📈 Заказ #{info['order_id']} частично выполнен — остаток ({remains} шт.) "
                                    f"автоматически перезапущен (новый ID: {new_smm_id}).",
                                    chat_name=info.get("buyer"),
                                )
                            except Exception:
                                pass
                        else:
                            _notify_admins(
                                c,
                                f"⚠️ Заказ #{html.escape(str(info['order_id']))} (SMM {smm_id}) получил статус Partial "
                                f"(остаток {remains}), пересоздать не удалось: <code>{html.escape(str(new_smm_id))}</code>",
                            )
                    else:
                        _notify_admins(
                            c,
                            f"⚠️ Заказ #{html.escape(str(info['order_id']))} (SMM {smm_id}) получил статус <b>Partial</b> "
                            f"(остаток: {remains} шт.). Проверьте вручную!",
                        )
                    updated_orders.pop(smm_id, None)

                save_orders(updated_orders)

            # Проверяем таймеры авто-напоминаний и авто-тикетов раз в 5 минут
            if time.time() - last_ticket_check >= 300:
                last_ticket_check = time.time()
                process_completed_tickets(c)

            # Раз в час проверяем появление новых лотов/категорий и при необходимости запускаем автоподнятие
            if time.time() - last_lot_sync >= LOT_SYNC_INTERVAL:
                last_lot_sync = time.time()
                sync_profile_lots_and_raise(c)
        except Exception as ex:
            logger.error(f"[{LOGGER_PREFIX}] Ошибка в цикле process_orders: {ex}", exc_info=True)

        time.sleep(60)


# ---------------------------------------------------------------------------
# Telegram control panel (/autosmm, /check_balance)
# ---------------------------------------------------------------------------

def init_commands(cardinal: Cardinal, *args) -> None:
    settings = load_settings()
    if settings.get("set_start_mess", True):
        send_smm_start_info(cardinal)

    if not cardinal.telegram:
        return
    tg = cardinal.telegram
    bot = tg.bot

    def main_keyboard() -> InlineKeyboardMarkup:
        kb = InlineKeyboardMarkup(row_width=2)
        kb.row(
            InlineKeyboardButton("🔗 API URL 1", callback_data="set_api"),
            InlineKeyboardButton("🔐 API KEY 1", callback_data="set_api_key"),
        )
        kb.row(
            InlineKeyboardButton("🔗 API URL 2", callback_data="set_api_2"),
            InlineKeyboardButton("🔐 API KEY 2", callback_data="set_api_key_2"),
        )
        kb.row(
            InlineKeyboardButton("🧾 Ожидают ссылку", callback_data="pay_orders"),
            InlineKeyboardButton("📋 Активные в SMM", callback_data="active_orders"),
        )
        kb.add(InlineKeyboardButton("📬 Авто-тикеты в поддержку", callback_data="autoticket_menu"))
        kb.add(InlineKeyboardButton("🛠 Переключатели", callback_data="set_usersm_settings"))
        kb.add(InlineKeyboardButton("💰 Баланс SMM и FunPay", callback_data="autosmm_balance_btn"))
        kb.add(InlineKeyboardButton("📖 Инструкция", callback_data="instructions_autosmm"))
        return kb

    def autoticket_text() -> str:
        s = load_settings()
        completed = load_completed_orders()
        pending_cnt = sum(1 for v in completed.values() if not v.get("ticket_sent"))
        sent_cnt = sum(1 for v in completed.values() if v.get("ticket_sent"))
        delay_h = int(s.get("auto_ticket_delay_hours", 24) or 24)
        return (
            f"📬 <b>Авто-тикеты в поддержку FunPay</b>\n\n"
            f"• Авто-тикеты: <b>{'🟢 Вкл' if s.get('set_auto_ticket', True) else '🔴 Выкл'}</b>\n"
            f"• Задержка после «✅ Заказ выполнен!»: <b>{delay_h} ч.</b>\n"
            f"• Мягкое напоминание в чат: <b>{'🟢 Вкл' if s.get('set_confirm_reminder', True) else '🔴 Выкл'}</b>\n\n"
            f"⏳ На таймере: <b>{pending_cnt}</b> | 📨 Тикетов отправлено: <b>{sent_cnt}</b>\n\n"
            f"<i>Бот автоматически ловит сообщение «✅ Заказ #XXXX выполнен!», ждёт {delay_h} ч. и, "
            f"если покупатель не подтвердил заказ, шлёт строго 1 тикет в поддержку FunPay (0% спама).</i>"
        )

    def autoticket_keyboard() -> InlineKeyboardMarkup:
        s = load_settings()
        delay_h = int(s.get("auto_ticket_delay_hours", 24) or 24)
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(InlineKeyboardButton(
            f"{'🟢' if s.get('set_auto_ticket', True) else '🔴'} Авто-тикеты в поддержку",
            callback_data="toggle_auto_ticket",
        ))
        kb.add(InlineKeyboardButton(
            f"⏱ Задержка: {delay_h} ч. (нажми чтобы сменить)",
            callback_data="cycle_ticket_delay",
        ))
        kb.add(InlineKeyboardButton(
            f"{'🟢' if s.get('set_confirm_reminder', True) else '🔴'} Напоминание покупателю в чат",
            callback_data="toggle_confirm_reminder",
        ))
        kb.add(InlineKeyboardButton("⏳ Очередь на таймере", callback_data="ticket_queue"))
        kb.add(InlineKeyboardButton("📨 Отправить тикет вручную по ID", callback_data="manual_ticket_prompt"))
        kb.add(InlineKeyboardButton("⬅️ Назад", callback_data="set_back_butt"))
        return kb

    def toggles_keyboard() -> InlineKeyboardMarkup:
        s = load_settings()
        items = [
            ("set_alert_neworder", "Увед. о новом заказе", "🔔", "🔕"),
            ("set_alert_errororder", "Увед. об ошибке заказа", "🔔", "🔕"),
            ("set_alert_smmbalance_new", "Баланс до создания", "🔔", "🔕"),
            ("set_alert_smmbalance", "Баланс при ошибке", "🔔", "🔕"),
            ("set_refund_smm", "Автовозврат при ошибке SMM", "🟢", "🔴"),
            ("set_auto_refund_min", "Автовозврат если меньше мин.", "🟢", "🔴"),
            ("set_start_mess", "Сообщение при старте FPC", "🟢", "🔴"),
            ("set_tg_private", "Инвайт/приват ссылки TG", "🟢", "🔴"),
            ("set_recreated_order", "Автопересоздание Partial", "🟢", "🔴"),
            ("set_auto_sync_lots", "Автопроверка новых лотов (1ч)", "🟢", "🔴"),
        ]
        kb = InlineKeyboardMarkup(row_width=1)
        for key, label, on_ico, off_ico in items:
            ico = on_ico if s.get(key, False) else off_ico
            kb.add(InlineKeyboardButton(f"{ico} {label}", callback_data=key))
        kb.add(InlineKeyboardButton("⬅️ Назад", callback_data="set_back_butt"))
        return kb

    def header_text() -> str:
        url1, key1 = get_api_credentials("API_1")
        url2, key2 = get_api_credentials("API_2")
        s = load_settings()
        completed = load_completed_orders()
        ticket_pending = sum(1 for v in completed.values() if not v.get("ticket_sent"))
        return (
            f"🚀 <b>{NAME}</b> <code>v{VERSION}</code>\n\n"
            f"⚙️ <b>Панель управления AutoSmm</b>\n"
            f"• API 1 (<code>ID:</code>): <code>{html.escape(url1 or 'не задан')}</code> | "
            f"{'🔐 ключ задан' if key1 else '⚠️ ключ не задан'}\n"
            f"• API 2 (<code>ID2:</code>): <code>{html.escape(url2 or 'не задан')}</code> | "
            f"{'🔐 ключ задан' if key2 else 'не задан'}\n"
            f"• Авто-тикеты: {'🟢 Вкл' if s.get('set_auto_ticket', True) else '🔴 Выкл'} "
            f"({int(s.get('auto_ticket_delay_hours', 24) or 24)}ч)\n\n"
            f"📦 Ожидают ссылку: <b>{len(load_payorders())}</b> | В работе: <b>{len(load_orders())}</b> | "
            f"На тикет: <b>{ticket_pending}</b>"
        )

    def send_settings_cmd(m: types.Message) -> None:
        bot.reply_to(m, header_text(), reply_markup=main_keyboard(), parse_mode="HTML")

    def send_balance_cmd(m: types.Message) -> None:
        bot.reply_to(m, build_smm_balance_text(cardinal), parse_mode="HTML")

    def send_instructions(call: telebot.types.CallbackQuery) -> None:
        instructions_text = (
            f"📖 <b>Инструкция {NAME} v{VERSION}</b>\n\n"
            f"1️⃣ Нажмите <b>API URL 1</b> → <code>https://twiboost.com/api/v2</code>\n"
            f"2️⃣ Нажмите <b>API KEY 1</b> → вставьте ключ из профиля TwiBoost\n"
            f"3️⃣ В описании лотов на FunPay уже стоят <code>ID: XXXX</code> и <code>#Quan: 1</code> — бот ловит их сам!\n"
            f"4️⃣ Минимальный заказ парсится автоматически из описания (<code>ОТ N ШТ.</code>).\n\n"
            f"⚙️ <b>Команды для покупателей в чате FunPay:</b>\n"
            f"• <code>#статус &lt;id&gt;</code> — статус заказа\n"
            f"• <code>#рефилл &lt;id&gt;</code> — запрос рефилла\n"
            f"• <code>#инфо &lt;id&gt;</code> — статус для API 2"
        )
        kb = InlineKeyboardMarkup().add(InlineKeyboardButton("⬅️ Назад", callback_data="set_back_butt"))
        bot.edit_message_text(
            instructions_text,
            call.message.chat.id,
            call.message.message_id,
            reply_markup=kb,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        bot.answer_callback_query(call.id)

    toggle_keys = {
        "set_alert_neworder",
        "set_alert_errororder",
        "set_alert_smmbalance_new",
        "set_alert_smmbalance",
        "set_refund_smm",
        "set_auto_refund_min",
        "set_start_mess",
        "set_tg_private",
        "set_recreated_order",
        "set_auto_sync_lots",
    }

    prompt_map = {
        "set_api": ("api_url", "URL 1", "setting_url"),
        "set_api_key": ("api_key", "API KEY 1", "setting_api_key"),
        "set_api_2": ("api_url_2", "URL 2", "setting_url_2"),
        "set_api_key_2": ("api_key_2", "API KEY 2", "setting_api_key_2"),
    }

    def edit_cb(call: telebot.types.CallbackQuery) -> None:
        data = call.data
        if data == "set_usersm_settings":
            bot.edit_message_text(
                "🛠 <b>Переключатели AutoSmm:</b>",
                call.message.chat.id,
                call.message.message_id,
                reply_markup=toggles_keyboard(),
                parse_mode="HTML",
            )
        elif data in toggle_keys:
            s = load_settings()
            s[data] = not s.get(data, False)
            save_settings(s)
            bot.edit_message_reply_markup(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                reply_markup=toggles_keyboard(),
            )
        elif data == "set_back_butt":
            bot.edit_message_text(
                header_text(),
                call.message.chat.id,
                call.message.message_id,
                reply_markup=main_keyboard(),
                parse_mode="HTML",
            )
        elif data == "autosmm_balance_btn":
            kb = InlineKeyboardMarkup().add(InlineKeyboardButton("⬅️ Назад", callback_data="delete_back_butt"))
            bot.send_message(call.message.chat.id, build_smm_balance_text(cardinal), reply_markup=kb, parse_mode="HTML")
        elif data in prompt_map:
            cfg_key, label, state_name = prompt_map[data]
            s = load_settings()
            cur = s.get(cfg_key) or "Не установлено"
            kb = InlineKeyboardMarkup().add(InlineKeyboardButton("❌ Отмена", callback_data="delete_back_butt"))
            msg = bot.send_message(
                call.message.chat.id,
                f'<b>Текущий {label}:</b> <span class="tg-spoiler">{html.escape(str(cur))}</span>\n\n'
                f"<i>⬇️ Отправьте новое значение ⬇️</i>",
                reply_markup=kb,
                parse_mode="HTML",
            )
            tg.set_state(
                chat_id=call.message.chat.id,
                message_id=msg.id,
                user_id=call.from_user.id,
                state=state_name,
            )
        elif data == "delete_back_butt":
            try:
                bot.delete_message(call.message.chat.id, call.message.message_id)
            except Exception:
                pass
            tg.clear_state(call.message.chat.id, call.from_user.id)
        elif data == "pay_orders":
            kb = InlineKeyboardMarkup().add(InlineKeyboardButton("⬅️ Назад", callback_data="delete_back_butt"))
            orders_data = load_payorders()
            if not orders_data:
                txt = "📝 Заказов в ожидании ссылки нет."
            else:
                chunks = ["📝 <b>Ожидают ссылку / подтверждение:</b>\n"]
                for o in orders_data[:15]:
                    chunks.append(
                        f"🆔 <code>#{html.escape(str(o['OrderID']))}</code> | "
                        f"👤 {html.escape(str(o['buyer']))} | 🔢 {o['Amount']} шт. | "
                        f"🔗 {html.escape(str(o.get('url') or 'нет ссылки'))}"
                    )
                txt = "\n".join(chunks)
            bot.send_message(call.message.chat.id, txt, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
        elif data == "active_orders":
            kb = InlineKeyboardMarkup().add(InlineKeyboardButton("⬅️ Назад", callback_data="delete_back_butt"))
            orders_data = load_orders()
            if not orders_data:
                txt = "📋 Активных заказов в SMM нет."
            else:
                chunks = ["📋 <b>Активные заказы в SMM:</b>\n"]
                for smm_id, o in list(orders_data.items())[:15]:
                    chunks.append(
                        f"🆔 SMM <code>{html.escape(str(smm_id))}</code> (FP #{html.escape(str(o['order_id']))}) | "
                        f"🔢 {o['order_amount']} шт. | 📊 {html.escape(str(o['status']))}"
                    )
                txt = "\n".join(chunks)
            bot.send_message(call.message.chat.id, txt, reply_markup=kb, parse_mode="HTML")
        elif data == "autoticket_menu":
            bot.edit_message_text(
                autoticket_text(),
                call.message.chat.id,
                call.message.message_id,
                reply_markup=autoticket_keyboard(),
                parse_mode="HTML",
            )
        elif data == "toggle_auto_ticket":
            s = load_settings()
            s["set_auto_ticket"] = not s.get("set_auto_ticket", True)
            save_settings(s)
            bot.edit_message_text(
                autoticket_text(),
                call.message.chat.id,
                call.message.message_id,
                reply_markup=autoticket_keyboard(),
                parse_mode="HTML",
            )
        elif data == "toggle_confirm_reminder":
            s = load_settings()
            s["set_confirm_reminder"] = not s.get("set_confirm_reminder", True)
            save_settings(s)
            bot.edit_message_text(
                autoticket_text(),
                call.message.chat.id,
                call.message.message_id,
                reply_markup=autoticket_keyboard(),
                parse_mode="HTML",
            )
        elif data == "cycle_ticket_delay":
            s = load_settings()
            cur_h = int(s.get("auto_ticket_delay_hours", 24) or 24)
            next_idx = (TICKET_DELAY_CHOICES.index(cur_h) + 1) % len(TICKET_DELAY_CHOICES) if cur_h in TICKET_DELAY_CHOICES else 3
            s["auto_ticket_delay_hours"] = TICKET_DELAY_CHOICES[next_idx]
            save_settings(s)
            bot.edit_message_text(
                autoticket_text(),
                call.message.chat.id,
                call.message.message_id,
                reply_markup=autoticket_keyboard(),
                parse_mode="HTML",
            )
        elif data == "ticket_queue":
            kb = InlineKeyboardMarkup().add(InlineKeyboardButton("⬅️ Назад", callback_data="delete_back_butt"))
            completed = load_completed_orders()
            s = load_settings()
            delay_sec = max(1, int(s.get("auto_ticket_delay_hours", 24) or 24)) * 3600
            now = time.time()
            pending = [(oid, v) for oid, v in completed.items() if not v.get("ticket_sent")]
            if not pending:
                txt = "⏳ Заказов на таймере авто-тикета сейчас нет."
            else:
                chunks = ["⏳ <b>Заказы на таймере авто-тикета:</b>\n"]
                for oid, v in pending[:15]:
                    rem_h = max(0.0, (delay_sec - (now - float(v.get("completed_at") or now))) / 3600.0)
                    rem_flag = "🔔 напомнили" if v.get("reminded") else "🕒 ждёт"
                    chunks.append(
                        f"🆔 <code>#{html.escape(oid)}</code> | 👤 {html.escape(str(v.get('buyer') or '-'))} | "
                        f"{rem_flag} | до тикета: <b>{rem_h:.1f}ч</b>"
                    )
                txt = "\n".join(chunks)
            bot.send_message(call.message.chat.id, txt, reply_markup=kb, parse_mode="HTML")
        elif data == "manual_ticket_prompt":
            kb = InlineKeyboardMarkup().add(InlineKeyboardButton("❌ Отмена", callback_data="delete_back_butt"))
            msg = bot.send_message(
                call.message.chat.id,
                "📨 <b>Отправка тикета в поддержку FunPay</b>\n\n"
                "Отправьте ID заказа (например: <code>AZR6TR7M</code> или <code>#AZR6TR7M</code>):",
                reply_markup=kb,
                parse_mode="HTML",
            )
            tg.set_state(
                chat_id=call.message.chat.id,
                message_id=msg.id,
                user_id=call.from_user.id,
                state="manual_ticket_order_id",
            )
        bot.answer_callback_query(call.id)

    state_to_key = {
        "setting_url": ("api_url", "URL 1"),
        "setting_api_key": ("api_key", "API KEY 1"),
        "setting_url_2": ("api_url_2", "URL 2"),
        "setting_api_key_2": ("api_key_2", "API KEY 2"),
    }

    def handle_text_input(message: telebot.types.Message) -> None:
        state_data = tg.get_state(message.chat.id, message.from_user.id)
        if not state_data:
            return
        st_name = state_data.get("state")
        if st_name == "manual_ticket_order_id":
            raw_oid = (message.text or "").strip().lstrip("#").upper()
            tg.clear_state(message.chat.id, message.from_user.id, del_msg=True)
            if not re.fullmatch(r"[A-Z0-9]{8}", raw_oid):
                bot.send_message(
                    message.chat.id,
                    "❌ Неверный формат ID заказа. Ожидается 8 символов (например <code>AZR6TR7M</code>).",
                    parse_mode="HTML",
                )
                return
            bot.send_message(message.chat.id, f"⏳ Отправляю тикет в поддержку по заказу <code>#{raw_oid}</code>...", parse_mode="HTML")
            ok, info = FunPaySupportClient.send_confirm_ticket(cardinal, raw_oid)
            if ok:
                with _FILE_LOCK:
                    completed = load_completed_orders()
                    entry = completed.get(raw_oid, {"order_id": raw_oid, "chat_id": "", "buyer": "", "completed_at": time.time(), "reminded": True})
                    entry["ticket_sent"] = True
                    entry["ticket_id"] = str(info)
                    entry["ticket_sent_at"] = time.time()
                    completed[raw_oid] = entry
                    save_completed_orders(completed)
                bot.send_message(
                    message.chat.id,
                    f"✅ Тикет в поддержку FunPay отправлен по заказу <code>#{raw_oid}</code>!\n"
                    f"🎫 Тикет: <code>{html.escape(str(info))}</code>",
                    parse_mode="HTML",
                )
            else:
                bot.send_message(
                    message.chat.id,
                    f"❌ Не удалось отправить тикет по <code>#{raw_oid}</code>:\n<code>{html.escape(str(info))}</code>",
                    parse_mode="HTML",
                )
            return

        if st_name not in state_to_key:
            return
        cfg_key, label = state_to_key[st_name]
        val = (message.text or "").strip()
        s = load_settings()
        s[cfg_key] = val
        save_settings(s)
        bot.send_message(
            message.chat.id,
            f'✅ {label} обновлён: <span class="tg-spoiler">{html.escape(val)}</span>\n'
            f"Настройка применилась сразу (перезапуск не обязателен).",
            parse_mode="HTML",
        )
        try:
            bot.delete_message(message.chat.id, message.message_id)
        except Exception:
            pass
        tg.clear_state(message.chat.id, message.from_user.id, del_msg=True)

    all_cbs = list(toggle_keys | set(prompt_map.keys()) | {
        "set_usersm_settings",
        "set_back_butt",
        "autosmm_balance_btn",
        "pay_orders",
        "active_orders",
        "delete_back_butt",
        "autoticket_menu",
        "toggle_auto_ticket",
        "toggle_confirm_reminder",
        "cycle_ticket_delay",
        "ticket_queue",
        "manual_ticket_prompt",
    })
    all_states = set(state_to_key.keys()) | {"manual_ticket_order_id"}
    tg.cbq_handler(edit_cb, lambda c: c.data in all_cbs)
    tg.cbq_handler(send_instructions, lambda c: c.data == "instructions_autosmm")
    tg.msg_handler(
        handle_text_input,
        func=lambda m: any(tg.check_state(m.chat.id, m.from_user.id, st) for st in all_states),
    )
    tg.msg_handler(send_settings_cmd, commands=["autosmm"])
    tg.msg_handler(send_balance_cmd, commands=["check_balance"])
    cardinal.add_telegram_commands(
        UUID,
        [
            ("autosmm", f"настройки {NAME}", True),
            ("check_balance", f"баланс {NAME}", True),
        ],
    )


logger.info(f"$MAGENTA{LOGGER_PREFIX} v{VERSION} загружен.$RESET")

BIND_TO_PRE_INIT = [init_commands]
BIND_TO_POST_INIT = [checkbox]
BIND_TO_NEW_ORDER = [bind_to_new_order]
BIND_TO_NEW_MESSAGE = [msg_hook]
BIND_TO_DELETE = None
