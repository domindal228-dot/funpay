from __future__ import annotations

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
from telebot import types
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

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
VERSION = "1.2.0"
CREDITS = "@StockHostBot (patched for FPC 0.1.18+ & TwiBoost)"
UUID = "7aa412ab-0840-455d-9513-6f51bf83d43b"
DESCRIPTION = "Автоматическая накрутка SMM через API v2 (TwiBoost и аналоги) с автопроверкой минималок и рефиллом."
SETTINGS_PAGE = False

PLUGIN_DIR = f"storage/plugins/{UUID}"
ORDERS_FILE = f"{PLUGIN_DIR}/orders.json"
PAYORDERS_FILE = f"{PLUGIN_DIR}/payorders.json"
SETTINGS_FILE = f"{PLUGIN_DIR}/settings.json"
CASHLIST_FILE = f"{PLUGIN_DIR}/cashlist.json"

POLL_SERVICE_IDS = {2812}  # TwiBoost TG Polls (requires answer_number)

_FILE_LOCK = threading.RLock()
_CHECKER_STARTED = False
_CHECKER_LOCK = threading.Lock()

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
        f"💜 Благодарим за оплату заказа #{order['OrderID']}!\n\n"
        f"📋 Лот: {order['Order']}\n"
        f"🔢 Количество: {order['Amount']} шт.\n"
        f"💰 Сумма: {order['OrderPrice']} {order['OrderCurrency']}\n\n"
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
                            f"{min_qty} шт. 💜"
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


def msg_hook(c: Cardinal, e: NewMessageEvent) -> None:
    msg = e.message
    message_text = (msg.text or "").strip()
    chat_name = msg.chat_name or ""

    # System refund cleanup
    if "вернул деньги покупателю" in message_text.lower() or msg.type in (
        MessageTypes.REFUND,
        MessageTypes.REFUND_BY_ADMIN,
    ):
        orders_data = load_payorders()
        order = find_order_by_buyer(orders_data, chat_name)
        if order:
            remove_payorder_by_id(str(order["OrderID"]))
        return

    if msg.type != MessageTypes.NON_SYSTEM:
        return

    if msg.author_id == c.account.id or not message_text:
        return

    # Buyer chat commands: #статус / #инфо / #рефилл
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
# Background status poller
# ---------------------------------------------------------------------------

def checkbox(cardinal: Cardinal) -> None:
    global _CHECKER_STARTED
    with _CHECKER_LOCK:
        if _CHECKER_STARTED:
            return
        _CHECKER_STARTED = True
    t = threading.Thread(target=process_orders, args=(cardinal,), daemon=True, name="AutoSmmChecker")
    t.start()


def process_orders(c: Cardinal) -> None:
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
                                f"и подтвердите выполнение. Будем рады отзыву 💜"
                            ),
                            chat_name=info.get("buyer"),
                        )
                    except Exception as ex:
                        logger.error(f"[{LOGGER_PREFIX}] Ошибка отправки завершения #{info['order_id']}: {ex}")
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
        kb.add(InlineKeyboardButton("🛠 Переключатели", callback_data="set_usersm_settings"))
        kb.add(InlineKeyboardButton("💰 Баланс SMM и FunPay", callback_data="autosmm_balance_btn"))
        kb.add(InlineKeyboardButton("📖 Инструкция", callback_data="instructions_autosmm"))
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
        return (
            f"🚀 <b>{NAME}</b> <code>v{VERSION}</code>\n\n"
            f"⚙️ <b>Панель управления AutoSmm</b>\n"
            f"• API 1 (<code>ID:</code>): <code>{html.escape(url1 or 'не задан')}</code> | "
            f"{'🔐 ключ задан' if key1 else '⚠️ ключ не задан'}\n"
            f"• API 2 (<code>ID2:</code>): <code>{html.escape(url2 or 'не задан')}</code> | "
            f"{'🔐 ключ задан' if key2 else 'не задан'}\n\n"
            f"📦 Ожидают ссылку: <b>{len(load_payorders())}</b> | В работе: <b>{len(load_orders())}</b>"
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
        bot.answer_callback_query(call.id)

    state_to_key = {
        "setting_url": ("api_url", "URL 1"),
        "setting_api_key": ("api_key", "API KEY 1"),
        "setting_url_2": ("api_url_2", "URL 2"),
        "setting_api_key_2": ("api_key_2", "API KEY 2"),
    }

    def handle_text_input(message: telebot.types.Message) -> None:
        state_data = tg.get_state(message.chat.id, message.from_user.id)
        if not state_data or state_data.get("state") not in state_to_key:
            return
        cfg_key, label = state_to_key[state_data["state"]]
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
    })
    tg.cbq_handler(edit_cb, lambda c: c.data in all_cbs)
    tg.cbq_handler(send_instructions, lambda c: c.data == "instructions_autosmm")
    tg.msg_handler(
        handle_text_input,
        func=lambda m: any(tg.check_state(m.chat.id, m.from_user.id, st) for st in state_to_key),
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
