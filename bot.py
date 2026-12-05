


# ─────────────────────────────────────────────────────────────────────────────

BOT_TOKEN = "8984764340:AAFhybD2r7zC2WD_5zSQ_CKh1AGNukzM8xg"
ADMIN_ID = 1898005561
# ─────────────────────────────────────────────────────────────────────────────

"""Telegram-бот записи к мастеру маникюра. aiogram 3.x + SQLite, один файл."""

import asyncio
import html
import logging
import os
import re
import sqlite3
import threading
from collections import Counter
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter, Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    TelegramObject,
)

# ═══════════════════════════ НАСТРОЙКИ ═══════════════════════════

STUDIO_NAME = "Nail Atelier"
MASTER_NAME = "Анна"
ADDRESS = "г. Москва, ул. Примерная, д. 10, студия 5 (м. Центральная, 3 мин пешком)"
WORK_HOURS = "ежедневно, 10:00–21:00 (по записи)"
PHONE = "+7 (900) 000-00-00"

YANDEX_MAPS_URL = "https://yandex.ru/maps/"
TWOGIS_URL = "https://2gis.ru/"
PORTFOLIO_URL = "https://t.me/telegram"

TIMEZONE = "Europe/Moscow"
BOOKING_DAYS_AHEAD = 14
ADMIN_DAYS_AHEAD = 21
MIN_LEAD_MINUTES = 60
MAX_ACTIVE_BOOKINGS = 2

DB_PATH = "manicure_bot.db"

DEFAULT_SLOT_TIMES = ["10:00", "12:30", "15:00", "17:30"]

DEFAULT_SERVICES = [
    ("Маникюр с покрытием гель-лак", 2200, 120),
    ("Наращивание", 3500, 180),
    ("Снятие + маникюр", 1800, 90),
    ("Дизайн (за 2–4 ногтя)", 600, 30),
]

try:
    _TZ = ZoneInfo(TIMEZONE)
except Exception:
    _TZ = None


def now() -> datetime:
    """Текущее время студии (naive datetime)."""
    if _TZ:
        return datetime.now(_TZ).replace(tzinfo=None)
    return datetime.now()


# ═══════════════════════════ БАЗА ДАННЫХ ═══════════════════════════

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS services (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name     TEXT    NOT NULL,
    price    INTEGER NOT NULL,
    duration INTEGER NOT NULL,
    active   INTEGER NOT NULL DEFAULT 1,
    sort     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS slots (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    date   TEXT NOT NULL,
    time   TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'free',
    UNIQUE(date, time)
);
CREATE INDEX IF NOT EXISTS idx_slots_date ON slots(date);
CREATE TABLE IF NOT EXISTS bookings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    username     TEXT,
    client_name  TEXT    NOT NULL,
    phone        TEXT    NOT NULL,
    service_id   INTEGER,
    service_name TEXT    NOT NULL,
    price        INTEGER NOT NULL,
    duration     INTEGER NOT NULL,
    slot_id      INTEGER NOT NULL,
    date         TEXT    NOT NULL,
    time         TEXT    NOT NULL,
    status       TEXT    NOT NULL DEFAULT 'active',
    created_at   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bookings_date ON bookings(date, status);
CREATE INDEX IF NOT EXISTS idx_bookings_user ON bookings(user_id, status);
"""


class Database:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")

    async def _run(self, fn):
        def wrapper():
            with self._lock:
                try:
                    return fn(self._conn)
                except Exception:
                    self._conn.rollback()
                    raise

        return await asyncio.to_thread(wrapper)

    async def _one(self, sql: str, params: tuple = ()) -> Optional[dict]:
        def f(c):
            row = c.execute(sql, params).fetchone()
            return dict(row) if row else None

        return await self._run(f)

    async def _all(self, sql: str, params: tuple = ()) -> list:
        def f(c):
            return [dict(row) for row in c.execute(sql, params).fetchall()]

        return await self._run(f)

    async def _exec(self, sql: str, params: tuple = ()) -> int:
        def f(c):
            cur = c.execute(sql, params)
            c.commit()
            return cur.rowcount

        return await self._run(f)

    async def init(self):
        def f(c):
            c.executescript(SCHEMA)
            count = c.execute("SELECT COUNT(*) FROM services").fetchone()[0]
            if count == 0:
                for i, (name, price, duration) in enumerate(DEFAULT_SERVICES):
                    c.execute(
                        "INSERT INTO services(name, price, duration, sort) VALUES (?,?,?,?)",
                        (name, price, duration, i),
                    )
            c.commit()

        await self._run(f)

    async def get_template(self) -> list:
        row = await self._one("SELECT value FROM settings WHERE key='template'")
        if row and row["value"]:
            return row["value"].split(",")
        return list(DEFAULT_SLOT_TIMES)

    async def set_template(self, times: list):
        await self._exec(
            "INSERT INTO settings(key, value) VALUES('template', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (",".join(times),),
        )

    async def list_services(self) -> list:
        return await self._all(
            "SELECT * FROM services WHERE active=1 ORDER BY sort, id"
        )

    async def get_service(self, service_id: int) -> Optional[dict]:
        return await self._one("SELECT * FROM services WHERE id=?", (service_id,))

    async def add_service(self, name: str, price: int, duration: int) -> int:
        def f(c):
            max_sort = c.execute(
                "SELECT COALESCE(MAX(sort), -1) FROM services"
            ).fetchone()[0]
            cur = c.execute(
                "INSERT INTO services(name, price, duration, sort) VALUES (?,?,?,?)",
                (name, price, duration, max_sort + 1),
            )
            c.commit()
            return cur.lastrowid

        return await self._run(f)

    async def update_service(self, service_id: int, field: str, value):
        if field not in ("name", "price", "duration"):
            raise ValueError("bad field")
        await self._exec(
            f"UPDATE services SET {field}=? WHERE id=?",
            (value, service_id),
        )

    async def delete_service(self, service_id: int):
        await self._exec(
            "UPDATE services SET active=0 WHERE id=?",
            (service_id,),
        )

    async def get_slot(self, slot_id: int) -> Optional[dict]:
        return await self._one("SELECT * FROM slots WHERE id=?", (slot_id,))

    async def get_day_slots(self, d: str) -> list:
        return await self._all(
            "SELECT s.*, b.id AS booking_id, b.client_name AS client_name "
            "FROM slots s LEFT JOIN bookings b "
            "ON b.slot_id=s.id AND b.status='active' "
            "WHERE s.date=? ORDER BY s.time",
            (d,),
        )

    async def day_stats(self, start: str, end: str) -> dict:
        rows = await self._all(
            "SELECT date, "
            "SUM(CASE WHEN status='free' THEN 1 ELSE 0 END) AS free, "
            "SUM(CASE WHEN status IN ('free','booked') THEN 1 ELSE 0 END) AS total "
            "FROM slots WHERE date BETWEEN ? AND ? GROUP BY date",
            (start, end),
        )
        return {r["date"]: (r["free"] or 0, r["total"] or 0) for r in rows}

    async def free_slots(self, start: str, end: str, earliest: datetime) -> list:
        rows = await self._all(
            "SELECT * FROM slots "
            "WHERE date BETWEEN ? AND ? AND status='free' ORDER BY date, time",
            (start, end),
        )
        result = []
        for row in rows:
            dt = datetime.strptime(
                f"{row['date']} {row['time']}", "%Y-%m-%d %H:%M"
            )
            if dt >= earliest:
                result.append(row)
        return result

    async def toggle_slot(self, slot_id: int) -> Optional[str]:
        """free ↔ closed. Для занятого слота возвращает None."""
        def f(c):
            row = c.execute(
                "SELECT status FROM slots WHERE id=?", (slot_id,)
            ).fetchone()
            if not row or row["status"] == "booked":
                return None
            new_status = "closed" if row["status"] == "free" else "free"
            c.execute(
                "UPDATE slots SET status=? WHERE id=?",
                (new_status, slot_id),
            )
            c.commit()
            return new_status

        return await self._run(f)

    async def add_slot(self, d: str, t: str) -> str:
        def f(c):
            row = c.execute(
                "SELECT id, status FROM slots WHERE date=? AND time=?",
                (d, t),
            ).fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO slots(date, time, status) VALUES (?,?, 'free')",
                    (d, t),
                )
                c.commit()
                return "added"
            if row["status"] == "closed":
                c.execute(
                    "UPDATE slots SET status='free' WHERE id=?",
                    (row["id"],),
                )
                c.commit()
                return "reopened"
            return "exists"

        return await self._run(f)

    async def open_standard_day(self, d: str, times: list) -> int:
        def f(c):
            changed = 0
            for t in times:
                row = c.execute(
                    "SELECT id, status FROM slots WHERE date=? AND time=?",
                    (d, t),
                ).fetchone()
                if row is None:
                    c.execute(
                        "INSERT INTO slots(date, time, status) VALUES (?,?, 'free')",
                        (d, t),
                    )
                    changed += 1
                elif row["status"] == "closed":
                    c.execute(
                        "UPDATE slots SET status='free' WHERE id=?",
                        (row["id"],),
                    )
                    changed += 1
            c.commit()
            return changed

        return await self._run(f)

    async def make_day_off(self, d: str) -> tuple:
        """Закрывает все свободные слоты. Возвращает (закрыто, осталось занятых)."""
        def f(c):
            closed = c.execute(
                "UPDATE slots SET status='closed' WHERE date=? AND status='free'",
                (d,),
            ).rowcount
            booked = c.execute(
                "SELECT COUNT(*) FROM slots WHERE date=? AND status='booked'",
                (d,),
            ).fetchone()[0]
            c.commit()
            return closed, booked

        return await self._run(f)

    async def delete_closed(self, d: str) -> int:
        return await self._exec(
            "DELETE FROM slots WHERE date=? AND status='closed'",
            (d,),
        )

    async def copy_day(self, src: str, dst: str) -> int:
        """Копирует рабочие времена; занятые записи целевого дня сохраняются."""
        def f(c):
            times = [
                row["time"]
                for row in c.execute(
                    "SELECT time FROM slots "
                    "WHERE date=? AND status IN ('free','booked') ORDER BY time",
                    (src,),
                ).fetchall()
            ]
            if not times:
                return 0
            c.execute(
                "DELETE FROM slots WHERE date=? AND status!='booked'",
                (dst,),
            )
            for t in times:
                c.execute(
                    "INSERT OR IGNORE INTO slots(date, time, status) "
                    "VALUES (?,?, 'free')",
                    (dst, t),
                )
            c.commit()
            return len(times)

        return await self._run(f)

    async def create_booking(
        self,
        user_id: int,
        username: Optional[str],
        name: str,
        phone: str,
        service: dict,
        slot_id: int,
    ) -> Optional[dict]:
        """Атомарно занимает слот и создаёт запись."""
        def f(c):
            slot = c.execute(
                "SELECT * FROM slots WHERE id=?", (slot_id,)
            ).fetchone()
            if not slot:
                return None
            cur = c.execute(
                "UPDATE slots SET status='booked' "
                "WHERE id=? AND status='free'",
                (slot_id,),
            )
            if cur.rowcount == 0:
                c.rollback()
                return None
            cur = c.execute(
                "INSERT INTO bookings("
                "user_id, username, client_name, phone, service_id, service_name, "
                "price, duration, slot_id, date, time, status, created_at"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?, 'active', ?)",
                (
                    user_id,
                    username,
                    name,
                    phone,
                    service["id"],
                    service["name"],
                    service["price"],
                    service["duration"],
                    slot_id,
                    slot["date"],
                    slot["time"],
                    now().strftime("%Y-%m-%d %H:%M"),
                ),
            )
            c.commit()
            row = c.execute(
                "SELECT * FROM bookings WHERE id=?",
                (cur.lastrowid,),
            ).fetchone()
            return dict(row)

        return await self._run(f)

    async def get_booking(self, booking_id: int) -> Optional[dict]:
        return await self._one(
            "SELECT * FROM bookings WHERE id=?",
            (booking_id,),
        )

    async def user_bookings(self, user_id: int, from_date: str) -> list:
        return await self._all(
            "SELECT * FROM bookings "
            "WHERE user_id=? AND status='active' AND date>=? ORDER BY date, time",
            (user_id, from_date),
        )

    async def bookings_between(self, start: str, end: str) -> list:
        return await self._all(
            "SELECT * FROM bookings "
            "WHERE status='active' AND date BETWEEN ? AND ? ORDER BY date, time",
            (start, end),
        )

    async def cancel_booking(self, booking_id: int) -> Optional[dict]:
        """Отменяет запись и освобождает слот."""
        def f(c):
            booking = c.execute(
                "SELECT * FROM bookings WHERE id=? AND status='active'",
                (booking_id,),
            ).fetchone()
            if not booking:
                return None
            c.execute(
                "UPDATE bookings SET status='cancelled' WHERE id=?",
                (booking_id,),
            )
            c.execute(
                "UPDATE slots SET status='free' "
                "WHERE id=? AND status='booked'",
                (booking["slot_id"],),
            )
            c.commit()
            return dict(booking)

        return await self._run(f)

    async def move_booking(
        self, booking_id: int, new_slot_id: int
    ) -> Optional[tuple]:
        """Переносит запись в другой свободный слот."""
        def f(c):
            booking = c.execute(
                "SELECT * FROM bookings WHERE id=? AND status='active'",
                (booking_id,),
            ).fetchone()
            new_slot = c.execute(
                "SELECT * FROM slots WHERE id=? AND status='free'",
                (new_slot_id,),
            ).fetchone()
            if not booking or not new_slot:
                return None
            c.execute(
                "UPDATE slots SET status='booked' WHERE id=?",
                (new_slot["id"],),
            )
            c.execute(
                "UPDATE slots SET status='free' "
                "WHERE id=? AND status='booked'",
                (booking["slot_id"],),
            )
            c.execute(
                "UPDATE bookings SET slot_id=?, date=?, time=? WHERE id=?",
                (new_slot["id"], new_slot["date"], new_slot["time"], booking_id),
            )
            c.commit()
            new_booking = c.execute(
                "SELECT * FROM bookings WHERE id=?",
                (booking_id,),
            ).fetchone()
            return dict(booking), dict(new_booking)

        return await self._run(f)


# ═══════════════════════════ ИНИЦИАЛИЗАЦИЯ ═══════════════════════════

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("manicure_bot")
db = Database(DB_PATH)

LINE = "┄" * 16
WD = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
WD_FULL = [
    "понедельник", "вторник", "среда", "четверг",
    "пятница", "суббота", "воскресенье",
]
MON = ["янв", "фев", "мар", "апр", "мая", "июн",
       "июл", "авг", "сен", "окт", "ноя", "дек"]
MON_GEN = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]

esc = html.escape


def pd(s: str):
    return datetime.strptime(s, "%Y-%m-%d").date()


def iso(d) -> str:
    return d.isoformat()


def d_short(s: str) -> str:
    d = pd(s)
    return f"{d.day} {MON[d.month - 1]}"


def d_btn(s: str) -> str:
    d = pd(s)
    return f"{WD[d.weekday()]}, {d.day} {MON[d.month - 1]}"


def d_long(s: str) -> str:
    d = pd(s)
    return f"{WD_FULL[d.weekday()]}, {d.day} {MON_GEN[d.month - 1]}".capitalize()


def plural(n: int, forms: tuple) -> str:
    n = abs(n) % 100
    n1 = n % 10
    if 11 <= n <= 19:
        return forms[2]
    if n1 == 1:
        return forms[0]
    if 2 <= n1 <= 4:
        return forms[1]
    return forms[2]


def money(n: int) -> str:
    return f"{n:,}".replace(",", "\u202f") + " ₽"


def dur(m: int) -> str:
    h, mm = divmod(m, 60)
    if h and mm:
        return f"{h} ч {mm} мин"
    if h:
        return f"{h} ч"
    return f"{mm} мин"


def short(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def head(emoji: str, title: str, sub: Optional[str] = None) -> str:
    text = f"{emoji} <b>{title}</b>\n{LINE}\n"
    if sub:
        text += f"<i>{sub}</i>\n"
    return text


def btn(
    text: str,
    data: Optional[str] = None,
    url: Optional[str] = None,
) -> InlineKeyboardButton:
    if url:
        return InlineKeyboardButton(text=text, url=url)
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[list(row) for row in rows if row]
    )


def grid(buttons: list, per_row: int) -> list:
    return [
        buttons[i:i + per_row]
        for i in range(0, len(buttons), per_row)
    ]


def strip_tg_links(
    markup: Optional[InlineKeyboardMarkup],
) -> Optional[InlineKeyboardMarkup]:
    """Убирает tg://user?id=... ссылки на случай ограничений Telegram."""
    if not markup:
        return None
    rows = []
    for row in markup.inline_keyboard:
        new_row = [
            button for button in row
            if not (button.url and button.url.startswith("tg://"))
        ]
        if new_row:
            rows.append(new_row)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def edit_msg(
    bot: Bot,
    chat_id: int,
    msg_id: int,
    text: str,
    markup: Optional[InlineKeyboardMarkup] = None,
):
    """Редактирует сообщение; при ошибке использует безопасные фолбэки."""
    try:
        await bot.edit_message_text(
            text=text,
            chat_id=chat_id,
            message_id=msg_id,
            reply_markup=markup,
        )
        return
    except TelegramBadRequest as e:
        if "message is not modified" in str(e).lower():
            return
        log.warning("edit failed (%s), retry without tg-links", e)
    try:
        await bot.edit_message_text(
            text=text,
            chat_id=chat_id,
            message_id=msg_id,
            reply_markup=strip_tg_links(markup),
        )
        return
    except TelegramBadRequest as e:
        if "message is not modified" in str(e).lower():
            return
        log.warning("edit failed again (%s), sending new message", e)
    try:
        await bot.send_message(
            chat_id,
            text,
            reply_markup=strip_tg_links(markup),
        )
    except Exception:
        log.exception("cannot show screen")


async def show(
    cb: CallbackQuery,
    text: str,
    markup: Optional[InlineKeyboardMarkup] = None,
):
    await edit_msg(
        cb.bot,
        cb.message.chat.id,
        cb.message.message_id,
        text,
        markup,
    )


async def safe_delete(message: Message):
    try:
        await message.delete()
    except Exception:
        pass


async def notify_admin(
    bot: Bot,
    text: str,
    user_id: Optional[int] = None,
    rows: Optional[list] = None,
):
    markup_rows = []
    if user_id:
        markup_rows.append([
            InlineKeyboardButton(
                text="✍️ Написать клиенту",
                url=f"tg://user?id={user_id}",
            )
        ])
    markup_rows += rows or []
    markup = InlineKeyboardMarkup(
        inline_keyboard=markup_rows
    ) if markup_rows else None
    try:
        await bot.send_message(
            ADMIN_ID,
            text,
            reply_markup=markup,
        )
    except TelegramBadRequest:
        try:
            await bot.send_message(
                ADMIN_ID,
                text,
                reply_markup=strip_tg_links(markup),
            )
        except Exception:
            log.exception("admin notify failed")
    except Exception:
        log.exception("admin notify failed (мастер нажимал /start у бота?)")


async def notify_user(
    bot: Bot,
    user_id: int,
    text: str,
    markup: Optional[InlineKeyboardMarkup] = None,
):
    try:
        await bot.send_message(user_id, text, reply_markup=markup)
    except Exception as e:
        log.warning("cannot notify user %s: %s", user_id, e)


def normalize_phone(raw: str) -> Optional[str]:
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits[0] in "78":
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    if not 10 <= len(digits) <= 15:
        return None
    if digits.startswith("7") and len(digits) == 11:
        return f"+7 ({digits[1:4]}) {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"
    return "+" + digits


def parse_times(text: str) -> Optional[list]:
    found = re.findall(r"(\d{1,2})[:.](\d{2})", text or "")
    result = set()
    for h, m in found:
        h, m = int(h), int(m)
        if h > 23 or m > 59:
            return None
        result.add(f"{h:02d}:{m:02d}")
    return sorted(result) or None


def parse_int(text: str, lo: int, hi: int) -> Optional[int]:
    digits = re.sub(r"\D", "", text or "")
    if not digits:
        return None
    value = int(digits)
    return value if lo <= value <= hi else None


# ═══════════════════════════ FSM И РОУТЕРЫ ═══════════════════════════

class Book(StatesGroup):
    service = State()
    date = State()
    time = State()
    name = State()
    phone = State()
    confirm = State()


class AdminSt(StatesGroup):
    add_time = State()
    svc_name = State()
    svc_price = State()
    svc_duration = State()
    svc_edit = State()
    tpl = State()


class IsAdmin(BaseFilter):
    async def __call__(self, event: TelegramObject) -> bool:
        user = getattr(event, "from_user", None)
        return bool(user and user.id == ADMIN_ID)


class ClearStateMW(BaseMiddleware):
    """Нажатие кнопки админ-панели сбрасывает режим ввода текста."""
    async def __call__(self, handler, event, data):
        state: Optional[FSMContext] = data.get("state")
        if state:
            await state.clear()
        return await handler(event, data)


cmd = Router()
admin = Router()
client = Router()

admin.message.filter(IsAdmin())
admin.callback_query.filter(IsAdmin())
admin.callback_query.middleware(ClearStateMW())


async def drop_helper(bot: Bot, chat_id: int, state: FSMContext):
    """Убирает клавиатуру «Отправить контакт» и служебное сообщение."""
    data = await state.get_data()
    helper_id = data.get("helper_id")
    if not helper_id:
        return
    try:
        await bot.delete_message(chat_id, helper_id)
    except Exception:
        pass
    try:
        message = await bot.send_message(
            chat_id,
            "✨",
            reply_markup=ReplyKeyboardRemove(),
        )
        await message.delete()
    except Exception:
        pass
    await state.update_data(helper_id=None)


async def reset_state(bot: Bot, chat_id: int, state: FSMContext):
    await drop_helper(bot, chat_id, state)
    await state.clear()


# ═══════════════════════════ КЛИЕНТСКИЕ ЭКРАНЫ ═══════════════════════════

def main_text(name: str) -> str:
    return (
        head("💅", esc(STUDIO_NAME))
        + f"\nЗдравствуйте, {esc(name)}! ✨\n"
        + "Рады видеть вас в студии маникюра.\n"
        + f"Запишитесь к мастеру {esc(MASTER_NAME)} в несколько касаний.\n"
    )


def main_menu_kb(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [btn("💅 Записаться на маникюр", "book")],
        [btn("📋 Прайс и услуги", "price"), btn("🗓 Мои записи", "my")],
        [btn("📍 Адрес и контакты", "contacts")],
    ]
    if user_id == ADMIN_ID:
        rows.append([btn("⚙️ Панель мастера", "adm:home")])
    return kb(*rows)


def summary(data: dict) -> str:
    lines = []
    if data.get("service_name"):
        lines.append(f"💅 {esc(data['service_name'])}")
    if data.get("date"):
        lines.append(f"📅 {d_long(data['date'])}")
    if data.get("time"):
        lines.append(f"🕒 {data['time']}")
    if data.get("name"):
        lines.append(f"👤 {esc(data['name'])}")
    if data.get("phone"):
        lines.append(f"📱 {esc(data['phone'])}")
    return "\n".join(lines)


async def r_services():
    services = await db.list_services()
    text = head("💅", "Запись на маникюр", "Шаг 1 из 5 · Выберите услугу") + "\n"
    if not services:
        return (
            text + "Список услуг пока пуст. Загляните чуть позже 🤍",
            kb([btn("← В меню", "menu")]),
        )
    for service in services:
        text += (
            f"💅 <b>{esc(service['name'])}</b>\n"
            f"      {money(service['price'])} · {dur(service['duration'])}\n"
        )
    rows = [
        [btn(
            f"{short(service['name'], 32)} · {money(service['price'])}",
            f"svc:{service['id']}",
        )]
        for service in services
    ]
    rows.append([btn("← В меню", "menu")])
    return text, kb(*rows)


async def r_dates(data: dict):
    start = now().date()
    end = start + timedelta(days=BOOKING_DAYS_AHEAD - 1)
    earliest = now() + timedelta(minutes=MIN_LEAD_MINUTES)
    slots = await db.free_slots(iso(start), iso(end), earliest)
    counts = Counter(slot["date"] for slot in slots)
    text = (
        head("📅", "Выбор даты", "Шаг 2 из 5 · Когда вам удобно?")
        + "\n" + summary(data) + "\n\n"
    )
    back = [btn("← Назад", "back:service"), btn("🏠 В меню", "menu")]
    if not counts:
        text += (
            f"😔 На ближайшие {BOOKING_DAYS_AHEAD} дней свободных окошек пока нет.\n"
            f"Загляните позже или позвоните: {esc(PHONE)}"
        )
        return text, kb(back)
    text += "🟢 Показаны только дни со свободными окошками"
    buttons = [
        btn(
            f"{d_btn(d)} ({n} {plural(n, ('окошко', 'окошка', 'окошек'))})",
            f"date:{d}",
        )
        for d, n in sorted(counts.items())
    ]
    return text, kb(*grid(buttons, 2), back)


async def r_times(data: dict):
    d = data["date"]
    earliest = now() + timedelta(minutes=MIN_LEAD_MINUTES)
    slots = await db.free_slots(d, d, earliest)
    text = (
        head("🕒", "Выбор времени", "Шаг 3 из 5 · Свободные окошки")
        + "\n" + summary(data) + "\n\n"
    )
    back = [btn("← Назад", "back:date"), btn("🏠 В меню", "menu")]
    if not slots:
        text += "🔴 На этот день свободных окошек уже не осталось. Выберите другую дату."
        return text, kb(back)
    text += "🟢 Выберите удобное время:"
    buttons = [
        btn(f"🕒 {slot['time']}", f"time:{slot['id']}")
        for slot in slots
    ]
    return text, kb(*grid(buttons, 3), back)


def r_name(data: dict, tg_name: str, error: Optional[str] = None):
    text = (
        head("💅", "Запись на маникюр", "Шаг 4 из 5 · Контакты")
        + "\n" + summary(data) + "\n\n"
    )
    if error:
        text += f"⚠️ {error}\n\n"
    text += "Как к вам обращаться? Напишите имя сообщением 👇"
    markup = kb(
        [btn(f"👤 Я — {short(tg_name, 24)}", "name_tg")],
        [btn("← Назад", "back:time"), btn("❌ Отмена", "menu")],
    )
    return text, markup


async def go_phone(
    bot: Bot,
    chat_id: int,
    msg_id: int,
    state: FSMContext,
    error: Optional[str] = None,
):
    await state.set_state(Book.phone)
    data = await state.get_data()
    text = (
        head("💅", "Запись на маникюр", "Шаг 4 из 5 · Телефон")
        + "\n" + summary(data) + "\n\n"
    )
    if error:
        text += f"⚠️ {error}\n\n"
    text += (
        "Отправьте номер для связи: нажмите «📱 Отправить контакт» "
        "внизу или напишите его сообщением."
    )
    await edit_msg(
        bot,
        chat_id,
        msg_id,
        text,
        kb([btn("← Назад", "back:name"), btn("❌ Отмена", "menu")]),
    )
    if not data.get("helper_id"):
        message = await bot.send_message(
            chat_id,
            "👇 Быстрый способ",
            reply_markup=ReplyKeyboardMarkup(
                keyboard=[[
                    KeyboardButton(
                        text="📱 Отправить контакт",
                        request_contact=True,
                    )
                ]],
                resize_keyboard=True,
                one_time_keyboard=True,
                input_field_placeholder="+7 900 000-00-00",
            ),
        )
        await state.update_data(helper_id=message.message_id)


def r_confirm(data: dict):
    text = (
        head("✨", "Проверьте запись", "Шаг 5 из 5 · Подтверждение")
        + "\n"
        + f"💅 <b>{esc(data['service_name'])}</b>\n"
        + f"💰 {money(data['price'])} · ⏱ {dur(data['duration'])}\n\n"
        + f"📅 {d_long(data['date'])}\n"
        + f"🕒 <b>{data['time']}</b>\n\n"
        + f"👤 {esc(data['name'])}\n"
        + f"📱 {esc(data['phone'])}\n\n"
        + f"📍 {esc(ADDRESS)}\n"
        + f"{LINE}\nВсё верно?"
    )
    markup = kb(
        [btn("✅ Подтвердить запись", "confirm")],
        [btn("✏️ Изменить контакты", "back:name"), btn("❌ Отмена", "menu")],
    )
    return text, markup


def memo_text(booking: dict) -> str:
    return (
        head("✅", "Вы записаны!") + "\n"
        + f"💅 <b>{esc(booking['service_name'])}</b>\n"
        + f"💰 {money(booking['price'])} · ⏱ {dur(booking['duration'])}\n\n"
        + f"📅 {d_long(booking['date'])}\n"
        + f"🕒 <b>{booking['time']}</b>\n"
        + f"📍 {esc(ADDRESS)}\n"
        + f"{LINE}\n"
        + f"<i>Запись № {booking['id']}</i>\n\n"
        + "✨ <b>Памятка</b>\n"
        + "• Приходите за 5 минут до начала\n"
        + "• Если планы изменились, отмените запись в разделе «Мои записи»: "
        "окошко достанется другому гостю 🤍\n\n"
        + f"До встречи в студии! {esc(MASTER_NAME)} уже ждёт вас 💅"
    )


async def r_my(uid: int, notice: Optional[str] = None):
    items = await db.user_bookings(uid, iso(now().date()))
    text = head("🗓", "Мои записи") + "\n"
    if notice:
        text += f"{notice}\n\n"
    if not items:
        text += "У вас пока нет активных записей ✨"
        return text, kb(
            [btn("💅 Записаться", "book")],
            [btn("← В меню", "menu")],
        )
    rows = []
    for booking in items:
        text += (
            f"📅 <b>{d_long(booking['date'])}</b>\n"
            f"🕒 {booking['time']} · 💅 {esc(booking['service_name'])}\n"
            f"💰 {money(booking['price'])} · ⏱ {dur(booking['duration'])}\n"
            f"📍 {esc(ADDRESS)}\n\n"
        )
        label = (
            "❌ Отменить запись"
            if len(items) == 1
            else f"❌ Отменить · {d_short(booking['date'])} {booking['time']}"
        )
        rows.append([btn(label, f"my_x:{booking['id']}")])
    rows.append([btn("← В меню", "menu")])
    return text.rstrip(), kb(*rows)


# ═══════════════════════════ КЛИЕНТСКИЕ ХЕНДЛЕРЫ ═══════════════════════════

@cmd.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await reset_state(message.bot, message.chat.id, state)
    await safe_delete(message)
    await message.answer(
        main_text(message.from_user.first_name),
        reply_markup=main_menu_kb(message.from_user.id),
    )


@cmd.message(Command("admin"), IsAdmin())
async def cmd_admin(message: Message, state: FSMContext):
    await reset_state(message.bot, message.chat.id, state)
    await safe_delete(message)
    text, markup = await r_adm_home()
    await message.answer(text, reply_markup=markup)


@client.callback_query(F.data == "menu")
async def cb_menu(cb: CallbackQuery, state: FSMContext):
    await reset_state(cb.bot, cb.message.chat.id, state)
    await show(
        cb,
        main_text(cb.from_user.first_name),
        main_menu_kb(cb.from_user.id),
    )
    await cb.answer()


@client.callback_query(F.data == "price")
async def cb_price(cb: CallbackQuery):
    services = await db.list_services()
    text = head("📋", "Прайс и услуги") + "\n"
    if services:
        for service in services:
            text += (
                f"💅 <b>{esc(service['name'])}</b>\n"
                f"      {money(service['price'])} · {dur(service['duration'])}\n"
            )
    else:
        text += "Список услуг пока пуст."
    await show(
        cb,
        text,
        kb(
            [btn("💅 Записаться", "book")],
            [btn("← В меню", "menu")],
        ),
    )
    await cb.answer()


@client.callback_query(F.data == "contacts")
async def cb_contacts(cb: CallbackQuery):
    text = (
        head("📍", "Адрес и контакты") + "\n"
        + f"💅 <b>{esc(STUDIO_NAME)}</b>\n"
        + f"📍 {esc(ADDRESS)}\n"
        + f"🕒 {esc(WORK_HOURS)}\n"
        + f"📞 {esc(PHONE)}\n"
    )
    link_buttons = []
    if YANDEX_MAPS_URL:
        link_buttons.append(btn("🗺 Яндекс Карты", url=YANDEX_MAPS_URL))
    if TWOGIS_URL:
        link_buttons.append(btn("🧭 2ГИС", url=TWOGIS_URL))
    rows = [link_buttons] if link_buttons else []
    if PORTFOLIO_URL:
        rows.append([
            btn("✨ Портфолио / Telegram-канал", url=PORTFOLIO_URL)
        ])
    rows.append([btn("← В меню", "menu")])
    await show(cb, text, kb(*rows))
    await cb.answer()


@client.callback_query(F.data == "my")
async def cb_my(cb: CallbackQuery):
    text, markup = await r_my(cb.from_user.id)
    await show(cb, text, markup)
    await cb.answer()


@client.callback_query(F.data.startswith("my_x:"))
async def cb_my_cancel_ask(cb: CallbackQuery):
    booking = await db.get_booking(int(cb.data.split(":")[1]))
    if (
        not booking
        or booking["user_id"] != cb.from_user.id
        or booking["status"] != "active"
    ):
        await cb.answer("Запись не найдена", show_alert=True)
        return
    text = (
        head("❌", "Отменить запись?") + "\n"
        + f"📅 {d_long(booking['date'])}\n"
        + f"🕒 {booking['time']}\n"
        + f"💅 {esc(booking['service_name'])}\n\n"
        + "Окошко освободится для других гостей."
    )
    await show(
        cb,
        text,
        kb(
            [btn("✅ Да, отменить", f"my_xy:{booking['id']}")],
            [btn("← Назад", "my")],
        ),
    )
    await cb.answer()


@client.callback_query(F.data.startswith("my_xy:"))
async def cb_my_cancel_do(cb: CallbackQuery):
    booking_id = int(cb.data.split(":")[1])
    booking = await db.get_booking(booking_id)
    if not booking or booking["user_id"] != cb.from_user.id:
        await cb.answer("Запись не найдена", show_alert=True)
        return
    done = await db.cancel_booking(booking_id)
    if not done:
        await cb.answer("Эта запись уже отменена", show_alert=True)
    else:
        await notify_admin(
            cb.bot,
            head("❌", f"Клиент отменил запись #{booking['id']}") + "\n"
            + f"👤 <a href=\"tg://user?id={booking['user_id']}\">"
            f"{esc(booking['client_name'])}</a>\n"
            + f"📱 {esc(booking['phone'])}\n"
            + f"💅 {esc(booking['service_name'])}\n"
            + f"📅 {d_long(booking['date'])} · 🕒 {booking['time']}\n\n"
            + "🟢 Слот снова свободен",
            user_id=booking["user_id"],
            rows=[[
                btn("🗓 Открыть день", f"adm:day:{booking['date']}")
            ]],
        )
        await cb.answer("Запись отменена")
    text, markup = await r_my(
        cb.from_user.id,
        notice="✅ Запись отменена. Будем рады видеть вас снова 🤍",
    )
    await show(cb, text, markup)


@client.callback_query(F.data == "book")
async def book_start(cb: CallbackQuery, state: FSMContext):
    await reset_state(cb.bot, cb.message.chat.id, state)
    active = await db.user_bookings(
        cb.from_user.id,
        iso(now().date()),
    )
    if len(active) >= MAX_ACTIVE_BOOKINGS:
        text = (
            head("💅", "Запись на маникюр") + "\n"
            + f"У вас уже {len(active)} "
            + f"{plural(len(active), ('активная запись', 'активные записи', 'активных записей'))}.\n"
            + "Чтобы записаться снова, отмените одну из текущих "
            "или дождитесь визита ✨"
        )
        await show(
            cb,
            text,
            kb(
                [btn("🗓 Мои записи", "my")],
                [btn("← В меню", "menu")],
            ),
        )
        await cb.answer()
        return
    await state.set_state(Book.service)
    await state.update_data(panel_id=cb.message.message_id)
    text, markup = await r_services()
    await show(cb, text, markup)
    await cb.answer()


@client.callback_query(F.data.startswith("svc:"))
async def book_service(cb: CallbackQuery, state: FSMContext):
    service = await db.get_service(int(cb.data.split(":")[1]))
    if not service or not service["active"]:
        await cb.answer("Эта услуга больше недоступна", show_alert=True)
        return
    await state.update_data(
        service_id=service["id"],
        service_name=service["name"],
        price=service["price"],
        duration=service["duration"],
        panel_id=cb.message.message_id,
    )
    await state.set_state(Book.date)
    text, markup = await r_dates(await state.get_data())
    await show(cb, text, markup)
    await cb.answer()


@client.callback_query(F.data.startswith("date:"))
async def book_date(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("service_id"):
        await cb.answer(
            "Сессия устарела. Начните заново: /start",
            show_alert=True,
        )
        return
    await state.update_data(
        date=cb.data.split(":")[1],
        time=None,
        slot_id=None,
    )
    await state.set_state(Book.time)
    text, markup = await r_times(await state.get_data())
    await show(cb, text, markup)
    await cb.answer()


@client.callback_query(F.data.startswith("time:"))
async def book_time(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("service_id"):
        await cb.answer(
            "Сессия устарела. Начните заново: /start",
            show_alert=True,
        )
        return
    slot = await db.get_slot(int(cb.data.split(":")[1]))
    if not slot or slot["status"] != "free":
        await cb.answer(
            "Это время только что заняли 😔 Выберите другое",
            show_alert=True,
        )
        text, markup = await r_times(data)
        await show(cb, text, markup)
        return
    await state.update_data(
        slot_id=slot["id"],
        time=slot["time"],
        date=slot["date"],
    )
    await state.set_state(Book.name)
    text, markup = r_name(
        await state.get_data(),
        cb.from_user.first_name,
    )
    await show(cb, text, markup)
    await cb.answer()


@client.callback_query(F.data.startswith("back:"))
async def book_back(cb: CallbackQuery, state: FSMContext):
    step = cb.data.split(":")[1]
    await drop_helper(cb.bot, cb.message.chat.id, state)
    data = await state.get_data()
    await state.update_data(panel_id=cb.message.message_id)
    if step == "service":
        await state.set_state(Book.service)
        text, markup = await r_services()
    elif step == "date" or not data.get("date"):
        await state.set_state(Book.date)
        text, markup = await r_dates(data)
    elif step == "time":
        await state.set_state(Book.time)
        text, markup = await r_times(data)
    else:
        await state.set_state(Book.name)
        text, markup = r_name(data, cb.from_user.first_name)
    await show(cb, text, markup)
    await cb.answer()


@client.callback_query(F.data == "name_tg")
async def book_name_tg(cb: CallbackQuery, state: FSMContext):
    await state.update_data(
        name=cb.from_user.first_name[:40],
        panel_id=cb.message.message_id,
    )
    await go_phone(
        cb.bot,
        cb.message.chat.id,
        cb.message.message_id,
        state,
    )
    await cb.answer()


@client.message(Book.name)
async def book_name_input(message: Message, state: FSMContext):
    data = await state.get_data()
    text = (message.text or "").strip()
    await safe_delete(message)
    panel = data.get("panel_id")
    if not panel:
        return
    if not message.text or not 2 <= len(text) <= 40:
        screen, markup = r_name(
            data,
            message.from_user.first_name,
            error="Напишите имя текстом (от 2 до 40 символов).",
        )
        await edit_msg(
            message.bot,
            message.chat.id,
            panel,
            screen,
            markup,
        )
        return
    await state.update_data(name=text)
    await go_phone(message.bot, message.chat.id, panel, state)


@client.message(Book.phone)
async def book_phone_input(message: Message, state: FSMContext):
    data = await state.get_data()
    raw = (
        message.contact.phone_number
        if message.contact
        else (message.text or "")
    )
    await safe_delete(message)
    panel = data.get("panel_id")
    if not panel:
        return
    phone = normalize_phone(raw)
    if not phone:
        await go_phone(
            message.bot,
            message.chat.id,
            panel,
            state,
            error="Не получилось распознать номер. Пример: +7 900 123-45-67",
        )
        return
    await state.update_data(phone=phone)
    await drop_helper(message.bot, message.chat.id, state)
    await state.set_state(Book.confirm)
    text, markup = r_confirm(await state.get_data())
    await edit_msg(
        message.bot,
        message.chat.id,
        panel,
        text,
        markup,
    )


@client.callback_query(F.data == "confirm")
async def book_confirm(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not all(data.get(key) for key in (
        "service_id", "slot_id", "name", "phone"
    )):
        await cb.answer(
            "Сессия устарела. Начните заново: /start",
            show_alert=True,
        )
        return
    user_id = cb.from_user.id
    active = await db.user_bookings(user_id, iso(now().date()))
    if len(active) >= MAX_ACTIVE_BOOKINGS:
        await state.clear()
        await show(
            cb,
            head("💅", "Запись на маникюр")
            + "\nЛимит активных записей исчерпан.",
            kb(
                [btn("🗓 Мои записи", "my")],
                [btn("← В меню", "menu")],
            ),
        )
        await cb.answer()
        return
    slot = await db.get_slot(data["slot_id"])
    fail_markup = kb(
        [btn("🕒 Выбрать другое время", "back:date")],
        [btn("🏠 В меню", "menu")],
    )
    fail_text = (
        head("😔", "Окошко уже занято")
        + "\nПока вы оформляли запись, это время заняли. Выберите другое."
    )
    if (
        not slot
        or datetime.strptime(
            f"{slot['date']} {slot['time']}",
            "%Y-%m-%d %H:%M",
        ) < now()
    ):
        await show(cb, fail_text, fail_markup)
        await cb.answer()
        return
    service = await db.get_service(data["service_id"]) or {
        "id": data["service_id"],
        "name": data["service_name"],
        "price": data["price"],
        "duration": data["duration"],
    }
    booking = await db.create_booking(
        user_id,
        cb.from_user.username,
        data["name"],
        data["phone"],
        service,
        data["slot_id"],
    )
    if not booking:
        await show(cb, fail_text, fail_markup)
        await cb.answer()
        return
    await reset_state(cb.bot, cb.message.chat.id, state)
    await show(
        cb,
        memo_text(booking),
        kb(
            [btn("🗓 Мои записи", "my")],
            [btn("🏠 В меню", "menu")],
        ),
    )
    await cb.answer("Запись подтверждена ✅")

    username = (
        f" (@{esc(cb.from_user.username)})"
        if cb.from_user.username
        else ""
    )
    await notify_admin(
        cb.bot,
        head("🔔", f"Новая запись #{booking['id']}") + "\n"
        + f"👤 <a href=\"tg://user?id={user_id}\">"
        f"{esc(booking['client_name'])}</a>{username}\n"
        + f"📱 {esc(booking['phone'])}\n"
        + f"💅 {esc(booking['service_name'])}\n"
        + f"💰 {money(booking['price'])} · ⏱ {dur(booking['duration'])}\n\n"
        + f"📅 {d_long(booking['date'])}\n"
        + f"🕒 <b>{booking['time']}</b>",
        user_id=user_id,
        rows=[[
            btn("📋 Открыть запись", f"adm:bk:{booking['id']}:w")
        ]],
    )


# ═══════════════════════════ ЭКРАНЫ АДМИН-ПАНЕЛИ ═══════════════════════════

async def r_adm_home():
    today = now().date()
    today_bookings = await db.bookings_between(iso(today), iso(today))
    week_bookings = await db.bookings_between(
        iso(today),
        iso(today + timedelta(days=6)),
    )
    text = (
        head("⚙️", "Панель мастера") + "\n"
        + f"📅 Сегодня: <b>{len(today_bookings)}</b> "
        + f"{plural(len(today_bookings), ('запись', 'записи', 'записей'))}\n"
        + f"🗓 Ближайшие 7 дней: <b>{len(week_bookings)}</b>\n\n"
        + "Всё управляется кнопками ✨"
    )
    markup = kb(
        [btn("🗓 Управление графиком (Подвижный график)", "adm:cal")],
        [btn("📖 Записи на сегодня / неделю", "adm:list:today")],
        [btn("⚙️ Настройка услуг и шаблона слотов", "adm:set")],
        [btn("🏠 Клиентское меню", "menu")],
    )
    return text, markup


def day_label(d: str, stat) -> str:
    free, total = stat or (0, 0)
    if total == 0:
        return f"⚪ {d_short(d)} (вых.)"
    if free == 0:
        indicator = "🔴"
    elif free * 2 <= total:
        indicator = "🟡"
    else:
        indicator = "🟢"
    return f"{indicator} {d_short(d)} ({free}/{total})"


async def r_adm_cal(
    cb_prefix: str = "adm:day:",
    back: str = "adm:home",
    exclude: Optional[str] = None,
    title: str = "Управление графиком",
    sub: Optional[str] = None,
):
    start = now().date()
    days = [
        iso(start + timedelta(days=i))
        for i in range(ADMIN_DAYS_AHEAD)
    ]
    stats = await db.day_stats(days[0], days[-1])
    buttons = [
        btn(day_label(d, stats.get(d)), f"{cb_prefix}{d}")
        for d in days
        if d != exclude
    ]
    text = head("🗓", title, sub or "Выберите день") + (
        "\n🟢 есть места · 🟡 почти занято\n"
        "🔴 полная запись · ⚪ выходной\n"
        "<i>В скобках: свободно/всего</i>"
    )
    return text, kb(*grid(buttons, 3), [btn("← Назад", back)])


async def r_adm_day(d: str, notice: Optional[str] = None):
    slots = await db.get_day_slots(d)
    free = sum(1 for slot in slots if slot["status"] == "free")
    booked = sum(1 for slot in slots if slot["status"] == "booked")
    closed = sum(1 for slot in slots if slot["status"] == "closed")
    text = head("🗓", d_long(d))
    if notice:
        text += f"\n{notice}\n"
    text += "\n"
    if slots:
        text += (
            f"🟢 свободно: <b>{free}</b> · "
            f"🔴 записей: <b>{booked}</b> · "
            f"⚪ закрыто: <b>{closed}</b>\n\n"
            "<i>Нажмите на слот: откроется/закроется. "
            "По занятому покажу клиента.</i>"
        )
    else:
        text += "⚪ День закрыт: слотов нет.\nОткройте стандартный день или добавьте своё время."
    slot_buttons = []
    for slot in slots:
        if slot["status"] == "free":
            slot_buttons.append(
                btn(f"🟢 {slot['time']} · Свободно", f"adm:tg:{slot['id']}")
            )
        elif slot["status"] == "closed":
            slot_buttons.append(
                btn(f"⚪ {slot['time']} · Закрыто", f"adm:tg:{slot['id']}")
            )
        elif slot.get("booking_id"):
            slot_buttons.append(
                btn(
                    f"🔴 {slot['time']} · "
                    f"{short(slot['client_name'] or 'Занято', 12)}",
                    f"adm:bk:{slot['booking_id']}:d",
                )
            )
        else:
            slot_buttons.append(
                btn(f"🔴 {slot['time']} · Занято", f"adm:tg:{slot['id']}")
            )
    count = len(await db.get_template())
    rows = grid(slot_buttons, 2) + [
        [btn("➕ Добавить нестандартное время", f"adm:addt:{d}")],
        [btn(
            f"✅ Открыть стандартный день "
            f"({count} {plural(count, ('слот', 'слота', 'слотов'))})",
            f"adm:std:{d}",
        )],
        [btn(
            "🚫 Сделать день выходным (закрыть все свободные)",
            f"adm:off:{d}",
        )],
        [btn("📋 Скопировать график на другой день", f"adm:cp:{d}")],
    ]
    if closed:
        rows.append([
            btn("🗑 Убрать закрытые слоты из списка", f"adm:clr:{d}")
        ])
    rows.append([btn("← К календарю", "adm:cal")])
    return text, kb(*rows)


def r_adm_booking(
    booking: dict,
    src: str,
    notice: Optional[str] = None,
):
    back = {
        "d": f"adm:day:{booking['date']}",
        "t": "adm:list:today",
        "w": "adm:list:week",
    }[src]
    username = (
        f" · @{esc(booking['username'])}"
        if booking.get("username")
        else ""
    )
    text = head("📋", f"Запись #{booking['id']}")
    if notice:
        text += f"\n{notice}\n"
    text += (
        f"\n👤 <a href=\"tg://user?id={booking['user_id']}\">"
        f"{esc(booking['client_name'])}</a>{username}\n"
        f"📱 <code>{esc(booking['phone'])}</code>\n"
        f"💅 {esc(booking['service_name'])}\n"
        f"💰 {money(booking['price'])} · ⏱ {dur(booking['duration'])}\n\n"
        f"📅 {d_long(booking['date'])}\n"
        f"🕒 <b>{booking['time']}</b>\n\n"
        f"<i>Создана: {booking['created_at']}</i>"
    )
    cancel_label = "🔓 Освободить слот" if src == "d" else "❌ Отменить запись"
    markup = kb(
        [InlineKeyboardButton(
            text="✍️ Написать клиенту",
            url=f"tg://user?id={booking['user_id']}",
        )],
        [btn("🔁 Перенести", f"adm:mv:{booking['id']}:{src}")],
        [btn(
            cancel_label,
            f"adm:bkx:{booking['id']}:{src}",
        )],
        [btn("← Назад", back)],
    )
    return text, markup


async def r_adm_list(
    scope: str,
    notice: Optional[str] = None,
):
    today = now().date()
    end = today if scope == "today" else today + timedelta(days=6)
    items = await db.bookings_between(iso(today), iso(end))
    src = "t" if scope == "today" else "w"
    title = (
        "Записи · Сегодня"
        if scope == "today"
        else "Записи · Ближайшие 7 дней"
    )
    text = head("📖", title)
    if notice:
        text += f"\n{notice}\n"
    text += "\n"
    tabs = [
        btn(
            ("• " if scope == "today" else "") + "Сегодня",
            "adm:list:today",
        ),
        btn(
            ("• " if scope == "week" else "") + "Неделя",
            "adm:list:week",
        ),
    ]
    if not items:
        text += "Предстоящих записей нет ✨"
        return text, kb(tabs, [btn("← Назад", "adm:home")])
    rows = []
    shown = 0
    current = None
    for booking in items:
        block = ""
        if booking["date"] != current:
            current = booking["date"]
            block += f"\n<b>{d_btn(booking['date'])}</b>\n"
        block += (
            f"🕒 {booking['time']} · "
            f"<b>{esc(short(booking['client_name'], 20))}</b> · "
            f"{esc(booking['phone'])}\n"
            f"      💅 {esc(short(booking['service_name'], 30))}\n"
        )
        if shown >= 25 or len(text) + len(block) > 3500:
            break
        text += block
        shown += 1
        rows.append([
            btn(
                f"🕒 {d_short(booking['date'])} {booking['time']} · "
                f"{short(booking['client_name'], 10)}",
                f"adm:bk:{booking['id']}:{src}",
            ),
            btn("🔁", f"adm:mv:{booking['id']}:{src}"),
            btn("❌", f"adm:bkx:{booking['id']}:{src}"),
        ])
    if shown < len(items):
        text += (
            f"\n<i>…и ещё {len(items) - shown}. "
            "Откройте нужный день в календаре.</i>"
        )
    text += "\n\n<i>🔁 перенести · ❌ отменить</i>"
    return text, kb(
        tabs,
        *rows,
        [btn("← Назад", "adm:home")],
    )


async def r_adm_settings(notice: Optional[str] = None):
    services = await db.list_services()
    template = await db.get_template()
    text = head("⚙️", "Настройки")
    if notice:
        text += f"\n{notice}\n"
    text += "\n<b>Услуги</b>\n"
    if services:
        for service in services:
            text += (
                f"💅 {esc(service['name'])} — "
                f"{money(service['price'])} · {dur(service['duration'])}\n"
            )
    else:
        text += "Пока пусто\n"
    text += f"\n<b>Стандартные часы</b>\n🕒 {' · '.join(template)}"
    rows = [
        [btn(
            f"💅 {short(service['name'], 28)} · {money(service['price'])}",
            f"adm:svc:{service['id']}",
        )]
        for service in services
    ]
    rows += [
        [btn("➕ Добавить услугу", "adm:svcadd")],
        [btn("🕒 Стандартные часы приёма", "adm:tpl")],
        [btn("← Назад", "adm:home")],
    ]
    return text, kb(*rows)


async def r_adm_service(
    service_id: int,
    notice: Optional[str] = None,
):
    service = await db.get_service(service_id)
    if not service or not service["active"]:
        return None, None
    text = head("💅", esc(service["name"]))
    if notice:
        text += f"\n{notice}\n"
    text += (
        f"\n💰 Цена: <b>{money(service['price'])}</b>\n"
        f"⏱ Длительность: <b>{dur(service['duration'])}</b>"
    )
    markup = kb(
        [btn("💰 Изменить цену", f"adm:svce:price:{service_id}")],
        [btn("✏️ Изменить название", f"adm:svce:name:{service_id}")],
        [btn(
            "⏱ Изменить длительность",
            f"adm:svce:duration:{service_id}",
        )],
        [btn("🗑 Удалить услугу", f"adm:svcdel:{service_id}")],
        [btn("← Назад", "adm:set")],
    )
    return text, markup


async def r_adm_template(notice: Optional[str] = None):
    template = await db.get_template()
    text = head("🕒", "Стандартные часы приёма")
    if notice:
        text += f"\n{notice}\n"
    text += (
        f"\nСейчас: <b>{' · '.join(template)}</b>\n\n"
        "Этот набор применяется кнопкой «Открыть стандартный день» "
        "в календаре."
    )
    markup = kb(
        [btn("✏️ Изменить часы", "adm:tpled")],
        [btn("↩️ Вернуть по умолчанию", "adm:tplreset")],
        [btn("← Назад", "adm:set")],
    )
    return text, markup


def cancel_kb(back: str) -> InlineKeyboardMarkup:
    return kb([btn("← Отмена", back)])


# ═══════════════════════════ АДМИНСКИЕ ХЕНДЛЕРЫ: ГРАФИК ═══════════════════════════

@admin.callback_query(F.data == "adm:home")
async def a_home(cb: CallbackQuery):
    text, markup = await r_adm_home()
    await show(cb, text, markup)
    await cb.answer()


@admin.callback_query(F.data == "adm:cal")
async def a_cal(cb: CallbackQuery):
    text, markup = await r_adm_cal()
    await show(cb, text, markup)
    await cb.answer()


@admin.callback_query(F.data.startswith("adm:day:"))
async def a_day(cb: CallbackQuery):
    text, markup = await r_adm_day(cb.data.split(":")[2])
    await show(cb, text, markup)
    await cb.answer()


@admin.callback_query(F.data.startswith("adm:tg:"))
async def a_toggle(cb: CallbackQuery):
    slot = await db.get_slot(int(cb.data.split(":")[2]))
    if not slot:
        await cb.answer("Слот не найден", show_alert=True)
        return
    new_status = await db.toggle_slot(slot["id"])
    if new_status is None:
        await cb.answer("Слот занят клиентом", show_alert=True)
    else:
        await cb.answer(
            "🟢 Свободно" if new_status == "free" else "⚪ Закрыто"
        )
    text, markup = await r_adm_day(slot["date"])
    await show(cb, text, markup)


@admin.callback_query(F.data.startswith("adm:std:"))
async def a_std(cb: CallbackQuery):
    d = cb.data.split(":")[2]
    times = await db.get_template()
    await db.open_standard_day(d, times)
    text, markup = await r_adm_day(
        d,
        "✅ <i>Стандартный день открыт: "
        f"{len(times)} {plural(len(times), ('слот', 'слота', 'слотов'))}</i>",
    )
    await show(cb, text, markup)
    await cb.answer("Готово")


@admin.callback_query(F.data.startswith("adm:off:"))
async def a_off(cb: CallbackQuery):
    d = cb.data.split(":")[2]
    closed, booked = await db.make_day_off(d)
    notice = "🚫 <i>Свободные слоты закрыты, день выходной</i>"
    if booked:
        notice += (
            f"\n⚠️ <i>Остались записи клиентов: {booked}. "
            "Отмените или перенесите их отдельно.</i>"
        )
    text, markup = await r_adm_day(d, notice)
    await show(cb, text, markup)
    await cb.answer("День закрыт")


@admin.callback_query(F.data.startswith("adm:clr:"))
async def a_clear(cb: CallbackQuery):
    d = cb.data.split(":")[2]
    count = await db.delete_closed(d)
    text, markup = await r_adm_day(
        d,
        f"🗑 <i>Убрано закрытых слотов: {count}</i>",
    )
    await show(cb, text, markup)
    await cb.answer()


@admin.callback_query(F.data.startswith("adm:cp:"))
async def a_copy_pick(cb: CallbackQuery):
    src = cb.data.split(":")[2]
    text, markup = await r_adm_cal(
        cb_prefix=f"adm:cpt:{src}:",
        back=f"adm:day:{src}",
        exclude=src,
        title="Копирование графика",
        sub=(
            f"Куда перенести слоты с {d_btn(src)}? "
            "Свободные и закрытые слоты выбранного дня будут заменены, "
            "записи клиентов сохранятся."
        ),
    )
    await show(cb, text, markup)
    await cb.answer()


@admin.callback_query(F.data.startswith("adm:cpt:"))
async def a_copy_do(cb: CallbackQuery):
    _, _, src, dst = cb.data.split(":")
    count = await db.copy_day(src, dst)
    if count == 0:
        await cb.answer(
            "В исходном дне нет рабочих слотов",
            show_alert=True,
        )
        return
    text, markup = await r_adm_day(
        dst,
        f"📋 <i>График скопирован с {d_btn(src)}: "
        f"{count} {plural(count, ('слот', 'слота', 'слотов'))}</i>",
    )
    await show(cb, text, markup)
    await cb.answer("Скопировано ✅")


@admin.callback_query(F.data.startswith("adm:addt:"))
async def a_add_time(cb: CallbackQuery, state: FSMContext):
    d = cb.data.split(":")[2]
    await state.set_state(AdminSt.add_time)
    await state.update_data(
        date=d,
        panel_id=cb.message.message_id,
    )
    text = (
        head("➕", "Нестандартное время", d_long(d))
        + "\nНапишите время в формате <b>ЧЧ:ММ</b>, "
        "например <code>13:15</code>.\n"
        "Можно сразу несколько: <code>13:15, 16:40</code>"
    )
    await show(cb, text, cancel_kb(f"adm:day:{d}"))
    await cb.answer()


@admin.message(AdminSt.add_time)
async def a_add_time_input(message: Message, state: FSMContext):
    data = await state.get_data()
    d, panel = data["date"], data["panel_id"]
    times = parse_times(message.text or "")
    await safe_delete(message)
    if not times:
        text = (
            head("➕", "Нестандартное время", d_long(d))
            + "\n⚠️ Не получилось распознать время. "
            "Пример: <code>13:15</code>"
        )
        await edit_msg(
            message.bot,
            message.chat.id,
            panel,
            text,
            cancel_kb(f"adm:day:{d}"),
        )
        return
    added = 0
    for t in times:
        if await db.add_slot(d, t) in ("added", "reopened"):
            added += 1
    await state.clear()
    notice = (
        f"➕ <i>Добавлено: {added} из {len(times)} ({', '.join(times)})</i>"
        if added
        else "ℹ️ <i>Такие слоты уже есть</i>"
    )
    text, markup = await r_adm_day(d, notice)
    await edit_msg(message.bot, message.chat.id, panel, text, markup)


# ═══════════════════════════ АДМИНСКИЕ ХЕНДЛЕРЫ: ЗАПИСИ ═══════════════════════════

@admin.callback_query(F.data.startswith("adm:list:"))
async def a_list(cb: CallbackQuery):
    text, markup = await r_adm_list(cb.data.split(":")[2])
    await show(cb, text, markup)
    await cb.answer()


@admin.callback_query(F.data.startswith("adm:bk:"))
async def a_booking(cb: CallbackQuery):
    _, _, booking_id, src = cb.data.split(":")
    booking = await db.get_booking(int(booking_id))
    if not booking:
        await cb.answer("Запись не найдена", show_alert=True)
        return
    if booking["status"] != "active":
        await show(
            cb,
            head("📋", f"Запись #{booking['id']}")
            + "\n❌ Эта запись уже отменена.",
            kb([btn("← Назад", "adm:home")]),
        )
        await cb.answer()
        return
    text, markup = r_adm_booking(booking, src)
    await show(cb, text, markup)
    await cb.answer()


@admin.callback_query(F.data.startswith("adm:bkx:"))
async def a_cancel_ask(cb: CallbackQuery):
    _, _, booking_id, src = cb.data.split(":")
    booking = await db.get_booking(int(booking_id))
    if not booking or booking["status"] != "active":
        await cb.answer("Запись уже отменена", show_alert=True)
        return
    text = (
        head("❌", "Отменить запись?") + "\n"
        + f"👤 {esc(booking['client_name'])} · {esc(booking['phone'])}\n"
        + f"💅 {esc(booking['service_name'])}\n"
        + f"📅 {d_long(booking['date'])} · 🕒 {booking['time']}\n\n"
        + "Слот освободится, клиент получит уведомление."
    )
    await show(
        cb,
        text,
        kb(
            [btn(
                "✅ Да, отменить и освободить слот",
                f"adm:bkxy:{booking['id']}:{src}",
            )],
            [btn("← Назад", f"adm:bk:{booking['id']}:{src}")],
        ),
    )
    await cb.answer()


@admin.callback_query(F.data.startswith("adm:bkxy:"))
async def a_cancel_do(cb: CallbackQuery):
    _, _, booking_id, src = cb.data.split(":")
    booking = await db.cancel_booking(int(booking_id))
    if not booking:
        await cb.answer("Запись уже отменена", show_alert=True)
        return
    await notify_user(
        cb.bot,
        booking["user_id"],
        head("❌", "Запись отменена") + "\n"
        + "К сожалению, мастеру пришлось отменить вашу запись:\n"
        + f"📅 {d_long(booking['date'])} · 🕒 {booking['time']}\n"
        + f"💅 {esc(booking['service_name'])}\n\n"
        + "Приносим извинения 🤍 Выберите другое удобное время.",
        kb([btn("💅 Записаться заново", "book")]),
    )
    notice = "🔓 <i>Запись отменена, слот свободен</i>"
    if src == "d":
        text, markup = await r_adm_day(booking["date"], notice)
    else:
        text, markup = await r_adm_list(
            "today" if src == "t" else "week",
            notice,
        )
    await show(cb, text, markup)
    await cb.answer("Слот освобождён")


@admin.callback_query(F.data.startswith("adm:mv:"))
async def a_move_dates(cb: CallbackQuery):
    _, _, booking_id, src = cb.data.split(":")
    booking = await db.get_booking(int(booking_id))
    if not booking or booking["status"] != "active":
        await cb.answer("Запись не найдена", show_alert=True)
        return
    start = now().date()
    end = start + timedelta(days=ADMIN_DAYS_AHEAD - 1)
    slots = await db.free_slots(iso(start), iso(end), now())
    counts = Counter(slot["date"] for slot in slots)
    text = (
        head(
            "🔁",
            "Перенос записи",
            f"{esc(booking['client_name'])} · "
            f"сейчас {d_btn(booking['date'])}, {booking['time']}",
        )
        + "\nВыберите новую дату:"
    )
    back = [btn("← Назад", f"adm:bk:{booking['id']}:{src}")]
    if not counts:
        text += "\n\n🔴 Свободных окошек нет. Сначала откройте слоты в графике."
        await show(cb, text, kb(back))
    else:
        buttons = [
            btn(
                f"{d_btn(d)} ({n})",
                f"adm:mvd:{booking['id']}:{d}:{src}",
            )
            for d, n in sorted(counts.items())
        ]
        await show(cb, text, kb(*grid(buttons, 2), back))
    await cb.answer()


@admin.callback_query(F.data.startswith("adm:mvd:"))
async def a_move_times(cb: CallbackQuery):
    _, _, booking_id, d, src = cb.data.split(":")
    booking = await db.get_booking(int(booking_id))
    if not booking or booking["status"] != "active":
        await cb.answer("Запись не найдена", show_alert=True)
        return
    slots = await db.free_slots(d, d, now())
    text = head("🔁", "Перенос записи", d_long(d)) + "\nВыберите новое время:"
    back = [btn("← Назад", f"adm:mv:{booking['id']}:{src}")]
    if not slots:
        text += "\n\n🔴 На этот день свободных окошек нет. Выберите другую дату."
        await show(cb, text, kb(back))
        await cb.answer()
        return
    buttons = [
        btn(
            f"🕒 {slot['time']}",
            f"adm:mvt:{booking['id']}:{slot['id']}:{src}",
        )
        for slot in slots
    ]
    await show(cb, text, kb(*grid(buttons, 3), back))
    await cb.answer()


@admin.callback_query(F.data.startswith("adm:mvt:"))
async def a_move_do(cb: CallbackQuery):
    _, _, booking_id, slot_id, src = cb.data.split(":")
    result = await db.move_booking(int(booking_id), int(slot_id))
    if not result:
        await cb.answer(
            "Не удалось перенести: слот занят или запись не найдена",
            show_alert=True,
        )
        if src in ("t", "w"):
            text, markup = await r_adm_list(
                "today" if src == "t" else "week"
            )
        else:
            text, markup = await r_adm_home()
        await show(cb, text, markup)
        return
    old_booking, new_booking = result
    await notify_user(
        cb.bot,
        new_booking["user_id"],
        head("🔁", "Запись перенесена") + "\n"
        + "Мастер перенёс вашу запись на другое время:\n\n"
        + f"❌ Было: {d_long(old_booking['date'])} · {old_booking['time']}\n"
        + f"✅ Стало: <b>{d_long(new_booking['date'])} · "
        f"{new_booking['time']}</b>\n\n"
        + f"💅 {esc(new_booking['service_name'])}\n"
        + f"📍 {esc(ADDRESS)}\n\n"
        + "Если новое время не подходит, отмените запись в разделе "
        "«Мои записи» или свяжитесь с мастером 🤍",
        kb([btn("🗓 Мои записи", "my")]),
    )
    notice = (
        f"🔁 <i>Запись перенесена: "
        f"{d_btn(old_booking['date'])} {old_booking['time']} → "
        f"{d_btn(new_booking['date'])} {new_booking['time']}. "
        "Клиент уведомлён.</i>"
    )
    text, markup = r_adm_booking(new_booking, src, notice)
    await show(cb, text, markup)
    await cb.answer("Перенесено ✅")


# ═══════════════════════════ АДМИНСКИЕ ХЕНДЛЕРЫ: УСЛУГИ ═══════════════════════════

@admin.callback_query(F.data == "adm:set")
async def a_settings(cb: CallbackQuery):
    text, markup = await r_adm_settings()
    await show(cb, text, markup)
    await cb.answer()


@admin.callback_query(F.data.startswith("adm:svc:"))
async def a_service(cb: CallbackQuery):
    text, markup = await r_adm_service(int(cb.data.split(":")[2]))
    if not text:
        await cb.answer("Услуга не найдена", show_alert=True)
        text, markup = await r_adm_settings()
    await show(cb, text, markup)
    await cb.answer()


def svc_add_screen(
    step: int,
    prompt: str,
    data: dict,
    error: Optional[str] = None,
):
    text = head("➕", "Новая услуга", f"Шаг {step} из 3")
    lines = []
    if data.get("svc_name"):
        lines.append(f"💅 {esc(data['svc_name'])}")
    if data.get("svc_price") is not None:
        lines.append(f"💰 {money(data['svc_price'])}")
    if lines:
        text += "\n" + "\n".join(lines) + "\n"
    text += "\n"
    if error:
        text += f"⚠️ {error}\n\n"
    text += prompt
    return text, cancel_kb("adm:set")


@admin.callback_query(F.data == "adm:svcadd")
async def a_svc_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminSt.svc_name)
    await state.update_data(panel_id=cb.message.message_id)
    text, markup = svc_add_screen(
        1,
        "Напишите <b>название</b> услуги сообщением 👇",
        {},
    )
    await show(cb, text, markup)
    await cb.answer()


@admin.message(AdminSt.svc_name)
async def a_svc_name_input(message: Message, state: FSMContext):
    data = await state.get_data()
    panel = data.get("panel_id")
    name = (message.text or "").strip()
    await safe_delete(message)
    if not panel:
        return
    if not 2 <= len(name) <= 60:
        text, markup = svc_add_screen(
            1,
            "Напишите <b>название</b> услуги сообщением 👇",
            data,
            error="Название должно быть от 2 до 60 символов.",
        )
        await edit_msg(message.bot, message.chat.id, panel, text, markup)
        return
    await state.update_data(svc_name=name)
    await state.set_state(AdminSt.svc_price)
    text, markup = svc_add_screen(
        2,
        "Напишите <b>цену</b> в рублях, например <code>2200</code> 👇",
        await state.get_data(),
    )
    await edit_msg(message.bot, message.chat.id, panel, text, markup)


@admin.message(AdminSt.svc_price)
async def a_svc_price_input(message: Message, state: FSMContext):
    data = await state.get_data()
    panel = data.get("panel_id")
    price = parse_int(message.text or "", 1, 1_000_000)
    await safe_delete(message)
    if not panel:
        return
    if price is None:
        text, markup = svc_add_screen(
            2,
            "Напишите <b>цену</b> в рублях, например <code>2200</code> 👇",
            data,
            error="Введите число от 1 до 1 000 000.",
        )
        await edit_msg(message.bot, message.chat.id, panel, text, markup)
        return
    await state.update_data(svc_price=price)
    await state.set_state(AdminSt.svc_duration)
    text, markup = svc_add_screen(
        3,
        "Напишите <b>длительность</b> в минутах, например <code>90</code> 👇",
        await state.get_data(),
    )
    await edit_msg(message.bot, message.chat.id, panel, text, markup)


@admin.message(AdminSt.svc_duration)
async def a_svc_duration_input(message: Message, state: FSMContext):
    data = await state.get_data()
    panel = data.get("panel_id")
    minutes = parse_int(message.text or "", 5, 720)
    await safe_delete(message)
    if not panel:
        return
    if minutes is None:
        text, markup = svc_add_screen(
            3,
            "Напишите <b>длительность</b> в минутах, например <code>90</code> 👇",
            data,
            error="Введите число минут от 5 до 720.",
        )
        await edit_msg(message.bot, message.chat.id, panel, text, markup)
        return
    await db.add_service(data["svc_name"], data["svc_price"], minutes)
    await state.clear()
    text, markup = await r_adm_settings(
        f"✅ <i>Услуга «{esc(data['svc_name'])}» добавлена</i>"
    )
    await edit_msg(message.bot, message.chat.id, panel, text, markup)


SVC_FIELD_PROMPT = {
    "name": (
        "✏️",
        "Новое название",
        "Напишите новое <b>название</b> услуги сообщением 👇",
    ),
    "price": (
        "💰",
        "Новая цена",
        "Напишите новую <b>цену</b> в рублях, например <code>2500</code> 👇",
    ),
    "duration": (
        "⏱",
        "Новая длительность",
        "Напишите новую <b>длительность</b> в минутах, "
        "например <code>120</code> 👇",
    ),
}


@admin.callback_query(F.data.startswith("adm:svce:"))
async def a_svc_edit(cb: CallbackQuery, state: FSMContext):
    _, _, field, service_id = cb.data.split(":")
    service = await db.get_service(int(service_id))
    if (
        field not in SVC_FIELD_PROMPT
        or not service
        or not service["active"]
    ):
        await cb.answer("Услуга не найдена", show_alert=True)
        return
    await state.set_state(AdminSt.svc_edit)
    await state.update_data(
        field=field,
        sid=int(service_id),
        panel_id=cb.message.message_id,
    )
    emoji, title, prompt = SVC_FIELD_PROMPT[field]
    text = head(emoji, title, service["name"]) + "\n" + prompt
    await show(cb, text, cancel_kb(f"adm:svc:{service_id}"))
    await cb.answer()


@admin.message(AdminSt.svc_edit)
async def a_svc_edit_input(message: Message, state: FSMContext):
    data = await state.get_data()
    panel = data.get("panel_id")
    field = data.get("field")
    service_id = data.get("sid")
    raw = (message.text or "").strip()
    await safe_delete(message)
    if not panel or not field:
        return
    value = None
    error = None
    if field == "name":
        if 2 <= len(raw) <= 60:
            value = raw
        else:
            error = "Название должно быть от 2 до 60 символов."
    elif field == "price":
        value = parse_int(raw, 1, 1_000_000)
        if value is None:
            error = "Введите число от 1 до 1 000 000."
    else:
        value = parse_int(raw, 5, 720)
        if value is None:
            error = "Введите число минут от 5 до 720."
    if error:
        emoji, title, prompt = SVC_FIELD_PROMPT[field]
        text = head(emoji, title) + f"\n⚠️ {error}\n\n" + prompt
        await edit_msg(
            message.bot,
            message.chat.id,
            panel,
            text,
            cancel_kb(f"adm:svc:{service_id}"),
        )
        return
    await db.update_service(service_id, field, value)
    await state.clear()
    text, markup = await r_adm_service(
        service_id,
        "✅ <i>Сохранено</i>",
    )
    if not text:
        text, markup = await r_adm_settings()
    await edit_msg(message.bot, message.chat.id, panel, text, markup)


@admin.callback_query(F.data.startswith("adm:svcdel:"))
async def a_svc_del_ask(cb: CallbackQuery):
    service = await db.get_service(int(cb.data.split(":")[2]))
    if not service or not service["active"]:
        await cb.answer("Услуга не найдена", show_alert=True)
        return
    text = (
        head("🗑", "Удалить услугу?") + "\n"
        + f"💅 <b>{esc(service['name'])}</b>\n"
        + f"💰 {money(service['price'])} · ⏱ {dur(service['duration'])}\n\n"
        + "Услуга исчезнет из списка для клиентов. "
        "История прошлых записей сохранится."
    )
    await show(
        cb,
        text,
        kb(
            [btn("✅ Да, удалить", f"adm:svcdely:{service['id']}")],
            [btn("← Назад", f"adm:svc:{service['id']}")],
        ),
    )
    await cb.answer()


@admin.callback_query(F.data.startswith("adm:svcdely:"))
async def a_svc_del_do(cb: CallbackQuery):
    service_id = int(cb.data.split(":")[2])
    service = await db.get_service(service_id)
    await db.delete_service(service_id)
    name = esc(service["name"]) if service else "Услуга"
    text, markup = await r_adm_settings(f"🗑 <i>«{name}» удалена</i>")
    await show(cb, text, markup)
    await cb.answer("Удалено")


# ═══════════════════════════ АДМИНСКИЕ ХЕНДЛЕРЫ: ШАБЛОН ВРЕМЕНИ ═══════════════════════════

@admin.callback_query(F.data == "adm:tpl")
async def a_tpl(cb: CallbackQuery):
    text, markup = await r_adm_template()
    await show(cb, text, markup)
    await cb.answer()


@admin.callback_query(F.data == "adm:tpled")
async def a_tpl_edit(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminSt.tpl)
    await state.update_data(panel_id=cb.message.message_id)
    text = (
        head("🕒", "Стандартные часы приёма")
        + "\nНапишите времена через запятую или пробел, например:\n"
        + "<code>10:00, 12:30, 15:00, 17:30</code>"
    )
    await show(cb, text, cancel_kb("adm:tpl"))
    await cb.answer()


@admin.message(AdminSt.tpl)
async def a_tpl_input(message: Message, state: FSMContext):
    data = await state.get_data()
    panel = data.get("panel_id")
    times = parse_times(message.text or "")
    await safe_delete(message)
    if not panel:
        return
    if not times or len(times) > 20:
        text = (
            head("🕒", "Стандартные часы приёма")
            + "\n⚠️ Не получилось распознать время "
            "(допускается от 1 до 20 значений). "
            "Пример: <code>10:00, 12:30, 15:00</code>"
        )
        await edit_msg(
            message.bot,
            message.chat.id,
            panel,
            text,
            cancel_kb("adm:tpl"),
        )
        return
    await db.set_template(times)
    await state.clear()
    text, markup = await r_adm_template(
        "✅ <i>Стандартные часы сохранены</i>"
    )
    await edit_msg(message.bot, message.chat.id, panel, text, markup)


@admin.callback_query(F.data == "adm:tplreset")
async def a_tpl_reset(cb: CallbackQuery):
    await db.set_template(list(DEFAULT_SLOT_TIMES))
    text, markup = await r_adm_template(
        "↩️ <i>Возвращены часы по умолчанию</i>"
    )
    await show(cb, text, markup)
    await cb.answer("Готово")


# ═══════════════════════════ ЗАПАСНЫЕ ХЕНДЛЕРЫ ═══════════════════════════

@client.message(StateFilter(Book.service, Book.date, Book.time, Book.confirm))
async def stray_in_booking(message: Message):
    """Во время выбора кнопками лишние сообщения удаляются."""
    await safe_delete(message)


@client.message(StateFilter(None))
async def stray_message(message: Message):
    await safe_delete(message)
    await message.answer(
        main_text(message.from_user.first_name),
        reply_markup=main_menu_kb(message.from_user.id),
    )


@client.callback_query()
async def stale_callback(cb: CallbackQuery):
    await cb.answer(
        "Кнопка устарела. Откройте меню: /start",
        show_alert=True,
    )


# ═══════════════════════════ ЗАПУСК ═══════════════════════════

async def setup_commands(bot: Bot):
    await bot.set_my_commands([
        BotCommand(command="start", description="Главное меню")
    ])
    if ADMIN_ID:
        try:
            await bot.set_my_commands(
                [
                    BotCommand(command="start", description="Главное меню"),
                    BotCommand(command="admin", description="Панель мастера"),
                ],
                scope=BotCommandScopeChat(chat_id=ADMIN_ID),
            )
        except Exception as e:
            log.warning("cannot set admin commands: %s", e)


async def main():
    if not BOT_TOKEN or BOT_TOKEN.startswith("ВСТАВЬ"):
        raise SystemExit("Укажите BOT_TOKEN в начале файла bot.py")
    if not ADMIN_ID:
        log.warning(
            "ADMIN_ID не задан: панель мастера и уведомления будут недоступны"
        )

    await db.init()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(cmd)
    dp.include_router(admin)
    dp.include_router(client)

    await setup_commands(bot)
    await bot.delete_webhook(drop_pending_updates=True)
    log.info("Бот запущен")
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Бот остановлен")