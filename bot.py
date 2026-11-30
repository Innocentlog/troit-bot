#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Троицкий храм · Дмитров — бот-центр управления (v4)

Возможности:
  /schedule — ввод расписания на неделю (мастер: день/время/служба), превью,
              публикация одним нажатием: сайт + Telegram + VK + MAX.
  /notes    — список записок за неделю (новые помечены), отметить прочитанной/обработанной/удалить.
  /gallery  — подсказка по управлению галереей (через сайт).
  Автоуведомления: новые записки с сайта приходят в чат админам.

Публичный функционал (для всех пользователей):
  ⛪ Расписание богослужений — просмотр актуального расписания с сайта.
  ✍️ Подать записку — «О Здравии» / «Об Упокоении», записка поступает админам
     (та же обработка, что и с сайта), после подачи — информация о добровольном
     пожертвовании.

Запуск на хостинге/сервере:  python3 bot.py
(крон/системный сервис — см. DEPLOY.md)
"""

import asyncio
import functools
import html
import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, Message, ReplyKeyboardMarkup,
)
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession

import config as cfg

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("troit-bot")

# Подключение: реверс-прокси (API_BASE_URL) или SOCKS (PROXY_URL) — для доступа к Telegram из РФ
session = None
if getattr(cfg, "PROXY_URL", ""):
    session = AiohttpSession(proxy=cfg.PROXY_URL, base=getattr(cfg, "API_BASE_URL", "") or None)
    log.info("Используется прокси: %s", cfg.PROXY_URL)
elif getattr(cfg, "API_BASE_URL", ""):
    # мост задаётся через base сессии (иначе aiogram игнорирует base_url у Bot)
    session = AiohttpSession(base=cfg.API_BASE_URL)
    log.info("Используется мост: %s", cfg.API_BASE_URL)

bot = Bot(cfg.BOT_TOKEN, session=session, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher(storage=MemoryStorage())

DB_PATH = cfg.DB_PATH

# ---------------- локальное хранилище (записки-кэш, журнал публикаций) ---------------

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS publish_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            target TEXT NOT NULL,
            ok INTEGER NOT NULL,
            detail TEXT
        );
        """)

async def log_publish(target: str, ok: bool, detail: str = ""):
    with db() as c:
        c.execute("INSERT INTO publish_log(ts,target,ok,detail) VALUES (?,?,?,?)",
                  (datetime.now().isoformat(timespec="seconds"), target, int(ok), detail))

async def get_schedule_from_site() -> list:
    async with httpx.AsyncClient(timeout=15) as cl:
        r = await cl.get(f"{cfg.SITE_URL}/api.php")
        r.raise_for_status()
        return r.json() if isinstance(r.json(), list) else []

# ---------------- проверка админа ---------------

def admin_only(func):
    @functools.wraps(func)
    async def wrapper(event, *args, dispatcher=None, **kwargs):
        # aiogram 3.7+ передаёт dispatcher; wraps сохраняет сигнатуру func,
        # иначе внедрение state/прочих зависимостей ломается
        uid = event.from_user.id if event.from_user else 0
        if uid not in cfg.ADMIN_IDS:
            await event.answer("⛔ Доступ только для администраторов.")
            return
        return await func(event, *args, **kwargs)
    return wrapper

# ---------------- FSM: ввод расписания ---------------

class Sched(StatesGroup):
    day = State()
    time = State()
    service = State()
    confirm = State()
    edit_value = State()  # ввод нового значения при правке записи черновика

def sched_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📅 Новый день"), KeyboardButton(text="✅ Завершить ввод")],
                  [KeyboardButton(text="❌ Отмена")]],
        resize_keyboard=True)

def sched_more_kb():
    """Клавиатура после ввода службы: можно добавить ещё службу на этот же день."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="➕ Ещё служба на этот день")],
                  [KeyboardButton(text="📅 Новый день"), KeyboardButton(text="✅ Завершить ввод")],
                  [KeyboardButton(text="❌ Отмена")]],
        resize_keyboard=True)

def service_kb():
    """Пресеты названий служб при вводе."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Литургия"), KeyboardButton(text="Всенощное бдение")],
                  [KeyboardButton(text="Исповедь"), KeyboardButton(text="Молебен")],
                  [KeyboardButton(text="✍️ Другое…")],
                  [KeyboardButton(text="❌ Отмена")]],
        resize_keyboard=True)

def cancel_kb():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="❌ Отмена")]], resize_keyboard=True)

def main_menu_kb():
    """Постоянное меню: быстрые кнопки под полем ввода."""
    return ReplyKeyboardMarkup(
        keyboard=[[
            KeyboardButton(text="🏠 Меню"),
            KeyboardButton(text="📅 Расписание"),
            KeyboardButton(text="🕊 Записки"),
        ]],
        resize_keyboard=True)

# ---------------- публичная часть (для всех пользователей) ---------------

class Note(StatesGroup):
    type = State()
    names = State()

DONATE_TEXT = (
    "Записка подается бесплатно. Можно поддержать приход пожертвованием.\n"
    "Пожертвовать на номер: 8-915-360-74-01 (Сбербанк)")

@dp.message(Command("view_schedule"))
async def cmd_view_schedule(m: Message):
    await show_schedule(m)

@dp.message(F.text == "⛪ Расписание богослужений")
async def btn_view_schedule(m: Message):
    await show_schedule(m)

@dp.message(F.text == "✍️ Подать записку")
async def btn_public_note(m: Message, state: FSMContext):
    await state.set_state(Note.type)
    await m.answer(
        "Выберите тип записки:",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="🕊 О Здравии"), KeyboardButton(text="🕯 Об Упокоении")],
                      [KeyboardButton(text="❌ Отмена")]],
            resize_keyboard=True))

@dp.message(Note.type, F.text)
async def note_type(m: Message, state: FSMContext):
    t = m.text.strip()
    if t == "❌ Отмена":
        await state.clear()
        return await m.answer("Отменено.", reply_markup=public_menu_kb())
    note_type = "health" if "Здрав" in t or "здрав" in t else "repose" if "Упок" in t or "упок" in t else None
    if note_type is None:
        return await m.answer("Пожалуйста, выберите тип кнопкой: «🕊 О Здравии» или «🕯 Об Упокоении».")
    await state.update_data(note_type=note_type)
    await state.set_state(Note.names)
    await m.answer("Введите имена через запятую (в родительном падеже, например: «Иоанна, Анны»):",
                   reply_markup=ReplyKeyboardMarkup(
                       keyboard=[[KeyboardButton(text="❌ Отмена")]], resize_keyboard=True))

@dp.message(Note.names, F.text)
async def note_names(m: Message, state: FSMContext):
    t = m.text.strip()
    if t == "❌ Отмена":
        await state.clear()
        return await m.answer("Отменено.", reply_markup=public_menu_kb())
    if len(t) > 4000:
        return await m.answer("Текст слишком длинный, сократите список имён.")
    data = await state.get_data()
    note_type = data.get("note_type", "health")
    async with httpx.AsyncClient(timeout=15) as cl:
        r = await cl.post(f"{cfg.SITE_URL}/notes_api.php",
                          data={"note_type": note_type, "names": t})
    await state.clear()
    if r.status_code == 200 and r.json().get("ok"):
        await m.answer(
            "🕊 Записка принята. Спаси Господи!\n\n" + DONATE_TEXT,
            reply_markup=public_menu_kb())
    elif r.status_code == 429:
        await m.answer("Подождите минуту перед отправкой следующей записки.",
                       reply_markup=public_menu_kb())
    else:
        await m.answer("❌ Не удалось принять записку. Попробуйте позже или через сайт.",
                       reply_markup=public_menu_kb())

async def show_schedule(m: Message):
    try:
        items = await get_schedule_from_site()
    except Exception:
        return await m.answer("❌ Не удалось получить расписание. Попробуйте позже.")
    now = datetime.now()
    upcoming = [i for i in items
                if _day_sort_key(i.get("day_name", "")) >= (now.year, now.month, now.day)]
    if not upcoming:
        return await m.answer("Актуального расписания пока нет 🕊\n\nЗагляните на сайт: " + cfg.SITE_URL)
    header = re.sub(r"<[^>]+>", "", cfg.SCHEDULE_HEADER).strip()
    out = ["📅 <b>" + html.escape(header.splitlines()[0] if header else "Расписание") + "</b>"]
    last_day = None
    for i in sort_draft(upcoming)[:30]:
        day = html.escape(i.get("day_name", ""))
        t = html.escape((i.get("service_time") or "").strip())
        name = html.escape((i.get("service_name") or "").strip())
        if day != last_day:
            out.append(f"\n<b>{day}</b>")
            last_day = day
        out.append(f"{t} {name}".strip())
    out.append("\nℹ️ Полное расписание: " + cfg.SITE_URL)
    await m.answer("\n".join(out), disable_web_page_preview=True)

@dp.message(F.text == "🏠 Меню")
async def btn_menu(m: Message):
    await cmd_start(m)

@dp.message(F.text == "📅 Расписание")
@admin_only
async def btn_schedule(m: Message, state: FSMContext):
    await cmd_schedule(m, state)

@dp.message(F.text == "🕊 Записки")
@admin_only
async def btn_notes(m: Message):
    await cmd_notes(m)

_MONTHS = {"января":1, "февраля":2, "марта":3, "апреля":4, "мая":5, "июня":6,
           "июля":7, "августа":8, "сентября":9, "октября":10, "ноября":11, "декабря":12}

def _day_sort_key(day_name: str):
    """Ключ сортировки по дате из строки вида '25 марта, Сб' / '2026-03-25' / '25 марта'."""
    s = (day_name or "").strip().lower()
    iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if iso:
        return (int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
    m = re.search(r"(\d{1,2})\s*([а-яё]+)", s)
    if m and m.group(2) in _MONTHS:
        now = datetime.now()
        try:
            d = datetime(now.year, _MONTHS[m.group(2)], int(m.group(1)))
            if d.date() < now.date():
                d = datetime(now.year + 1, _MONTHS[m.group(2)], int(m.group(1)))
            return (d.year, d.month, d.day)
        except ValueError:
            pass
    return (9999, 12, 31)  # нераспознанные даты — в конец

def _time_sort_key(t: str):
    m = re.search(r"(\d{1,2}):(\d{2})", t or "")
    return (int(m.group(1)), int(m.group(2))) if m else (99, 99)

def sort_draft(items: list) -> list:
    """Сортировка черновика: по дате, затем по времени службы."""
    return sorted(items, key=lambda i: (_day_sort_key(i.get("day_name", "")),
                                        _time_sort_key(i.get("service_time", ""))))

def fmt_schedule(items: list) -> str:
    """Формат публикаций: дни сгруппированы (заголовок дня один раз), службы по времени."""
    out = [cfg.SCHEDULE_HEADER]
    last_day = None
    for i in sort_draft(items):
        t = (i.get("service_time") or "").strip()
        name = html.escape(i.get("service_name", ""))
        day = html.escape(i.get("day_name", ""))
        if day != last_day:
            out.append(f"<b><u>{day}</u></b>")
            last_day = day
        out.append(f"{html.escape(t)} {name}".strip())
    return "\n".join(out)


def fmt_schedule_plain(items: list) -> str:
    """Формат для VK/MAX: HTML-теги не поддерживаются, даты КАПСОМ, дни сгруппированы."""
    out = [re.sub(r"<[^>]+>", "", cfg.SCHEDULE_HEADER)]
    last_day = None
    for i in sort_draft(items):
        t = (i.get("service_time") or "").strip()
        name = (i.get("service_name") or "").strip()
        day = (i.get("day_name") or "").strip().upper()
        if day != last_day:
            out.append(day)
            last_day = day
        out.append(f"{t} {name}".strip())
    return "\n".join(out)

def sched_admin_kb():
    """Клавиатура превью: публикация, правка, очистка."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🚀 Опубликовать сейчас", callback_data="pub:now"),
        InlineKeyboardButton(text="🔁 Отложить на 1 час", callback_data="pub:delay3600"),
    ], [
        InlineKeyboardButton(text="✏️ Редактировать", callback_data="pub:edit"),
        InlineKeyboardButton(text="🗑 Очистить черновик", callback_data="pub:clear"),
    ]])

def edit_list_kb():
    """Список записей черновика для правки."""
    rows = [[InlineKeyboardButton(
        text=f"{i.get('day_name','')} {i.get('service_time','')} {i.get('service_name','')}".strip()[:60],
        callback_data=f"ed:{idx}")]
        for idx, i in enumerate(DRAFT)]
    rows.append([InlineKeyboardButton(text="↩️ Назад к превью", callback_data="ed:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def edit_item_kb(idx: int):
    """Действия над одной записью черновика."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ День", callback_data=f"edit:day:{idx}"),
         InlineKeyboardButton(text="⏰ Время", callback_data=f"edit:time:{idx}")],
        [InlineKeyboardButton(text="📛 Название", callback_data=f"edit:name:{idx}")],
        [InlineKeyboardButton(text="🗑 Удалить запись", callback_data=f"edit:del:{idx}")],
        [InlineKeyboardButton(text="↩️ К списку", callback_data="pub:edit")],
    ])

DRAFT: list = []  # черновик расписания (в памяти; после публикации очищается)

@dp.message(Command("start"))
async def cmd_start(m: Message):
    if m.from_user and m.from_user.id in cfg.ADMIN_IDS:
        await m.answer(
            "<b>Бот Троицкого храма</b>\n\n"
            "/schedule — ввести расписание на неделю и опубликовать\n"
            "/notes — записки за неделю\n"
            "/admin — ссылка на админку сайта\n"
            "/log — журнал публикаций\n\n"
            "Или используйте кнопки меню ниже.",
            reply_markup=main_menu_kb())
    else:
        await m.answer(
            "<b>Бот Троицкого храма, г. Дмитров</b>\n\n"
            "Доступно всем:\n"
            "📅 Расписание богослужений — кнопка ниже\n"
            "✍️ Подать записку — кнопка ниже\n\n"
            f"Сайт прихода: {cfg.SITE_URL}",
            reply_markup=public_menu_kb())

def public_menu_kb():
    """Меню для обычных прихожан (не админов)."""
    return ReplyKeyboardMarkup(
        keyboard=[[
            KeyboardButton(text="⛪ Расписание богослужений"),
            KeyboardButton(text="✍️ Подать записку"),
        ]],
        resize_keyboard=True)

@dp.message(Command("schedule"))
@admin_only
async def cmd_schedule(m: Message, state: FSMContext):
    await state.clear()
    DRAFT.clear()
    await m.answer("Введите <b>день</b> (например: «15 марта, Сб» или «2026-03-15»):",
                   reply_markup=sched_kb())
    await state.set_state(Sched.day)

@dp.message(Sched.day, F.text)
@admin_only
async def sched_day(m: Message, state: FSMContext):
    t = m.text.strip()
    if t == "❌ Отмена":
        await state.clear(); DRAFT.clear()
        return await m.answer("Отменено.", reply_markup=main_menu_kb())
    if t == "✅ Завершить ввод":
        if not DRAFT:
            return await m.answer("Черновик пуст. Добавьте хотя бы одну службу.")
        await state.set_state(Sched.confirm)
        return await m.answer(
            "<b>Превью расписания:</b>\n\n" + fmt_schedule(DRAFT) +
            "\n\nПубликуем на: сайт, Telegram, VK, MAX?\n"
            "Если что-то ввели с ошибкой — нажмите «✏️ Редактировать».",
            reply_markup=sched_admin_kb())
    if t == "➕ Ещё служба на этот день":
        await m.answer("Время следующей службы (например 10:00):",
                       reply_markup=sched_kb())
        DRAFT.append({"day_name": DRAFT[-1]["day_name"], "service_time": "", "service_name": ""})
        return await state.set_state(Sched.time)
    if t == "📅 Новый день":
        return await m.answer("Введите <b>день</b> (например: «15 марта, Сб» или «2026-03-15»):",
                              reply_markup=sched_kb())
    DRAFT.append({"day_name": t, "service_time": "", "service_name": ""})
    await m.answer(f"День: <b>{html.escape(t)}</b>\n\nВремя службы (например 09:00):")
    await state.set_state(Sched.time)

@dp.message(Sched.time, F.text)
@admin_only
async def sched_time(m: Message, state: FSMContext):
    t = m.text.strip()
    if t == "❌ Отмена":
        await state.clear(); DRAFT.clear()
        return await m.answer("Отменено.", reply_markup=main_menu_kb())
    DRAFT[-1]["service_time"] = "" if t in ("-", "") else t
    await m.answer("Название службы (можно выбрать пресетом или «✍️ Другое…»):",
                   reply_markup=service_kb())
    await state.set_state(Sched.service)

@dp.message(Sched.service, F.text)
@admin_only
async def sched_service(m: Message, state: FSMContext):
    t = m.text.strip()
    if t == "❌ Отмена":
        await state.clear(); DRAFT.clear()
        return await m.answer("Отменено.", reply_markup=main_menu_kb())
    data = await state.get_data()
    custom = data.get("service_custom", False)
    if t == "✍️ Другое…" and not custom:
        await state.update_data(service_custom=True)
        return await m.answer("Введите название службы вручную:", reply_markup=cancel_kb())
    if custom:
        await state.update_data(service_custom=False)
    DRAFT[-1]["service_name"] = t
    await m.answer(f"Добавлено: {DRAFT[-1]['day_name']} {DRAFT[-1]['service_time']} {t}\n\n"
                   "Что дальше? Можно добавить <b>ещё одну службу на этот же день</b>.",
                   reply_markup=sched_more_kb())
    await state.set_state(Sched.day)

@dp.callback_query(Sched.confirm, F.data.startswith("pub:"))
@admin_only
async def pub_confirm(c: CallbackQuery, state: FSMContext):
    action = c.data.split(":")[1]
    if action == "clear":
        DRAFT.clear(); await state.clear()
        await c.message.edit_text("Черновик очищен.")
        await c.message.answer("Быстрое меню:", reply_markup=main_menu_kb())
        return await c.answer()
    if action == "edit":
        if not DRAFT:
            return await c.answer("Черновик пуст", show_alert=True)
        await state.set_state(Sched.confirm)
        await c.message.edit_text("Какую запись поправить?", reply_markup=edit_list_kb())
        return await c.answer()
    if not DRAFT:
        return await c.answer("Черновик пуст", show_alert=True)

    if action == "delay3600":
        # отложенная публикация
        asyncio.get_event_loop().call_later(3600, lambda: asyncio.ensure_future(publish_all(c.message)))
        await c.message.edit_text("⏳ Публикация отложена на 1 час.")
        await state.clear()
        await c.message.answer("Быстрое меню:", reply_markup=main_menu_kb())
        return await c.answer()

    await c.message.edit_text("⏳ Публикую...")
    report = await publish_all(c.message)
    await c.message.edit_text(report)
    await state.clear()
    await c.message.answer("Готово. Быстрое меню:", reply_markup=main_menu_kb())
    await c.answer()

_FIELD_PROMPTS = {"day": "Введите новый <b>день</b>:",
                  "time": "Введите новое <b>время</b> (например 10:00, «-» — без времени):",
                  "name": "Введите новое <b>название службы</b>:"}
_FIELD_KEYS = {"day": "day_name", "time": "service_time", "name": "service_name"}

@dp.callback_query(Sched.confirm, F.data.startswith("ed:"))
@admin_only
async def edit_pick(c: CallbackQuery, state: FSMContext):
    idx = c.data.split(":")[1]
    if idx == "back":
        await state.set_state(Sched.confirm)
        await c.message.edit_text("<b>Превью расписания:</b>\n\n" + fmt_schedule(DRAFT) +
                                  "\n\nПубликуем на: сайт, Telegram, VK, MAX?",
                                  reply_markup=sched_admin_kb())
        return await c.answer()
    i = int(idx)
    if i < 0 or i >= len(DRAFT):
        return await c.answer("Запись не найдена", show_alert=True)
    it = DRAFT[i]
    await c.message.edit_text(
        f"Запись {i + 1}: <b>{html.escape(it['day_name'])}</b> "
        f"{html.escape(it.get('service_time') or '')} {html.escape(it.get('service_name') or '')}".rstrip(),
        reply_markup=edit_item_kb(i))
    await c.answer()

@dp.callback_query(Sched.confirm, F.data.startswith("edit:"))
@admin_only
async def edit_action(c: CallbackQuery, state: FSMContext):
    _, field, idx = c.data.split(":")
    i = int(idx)
    if i < 0 or i >= len(DRAFT):
        return await c.answer("Запись не найдена", show_alert=True)
    if field == "del":
        removed = DRAFT.pop(i)
        if DRAFT:
            await c.message.edit_text(f"Удалено: {removed['day_name']} {removed.get('service_time','')} {removed.get('service_name','')}".rstrip() +
                                      "\n\nКакую запись поправить дальше?", reply_markup=edit_list_kb())
        else:
            await c.message.edit_text("Черновик пуст.")
            await c.message.answer("Быстрое меню:", reply_markup=main_menu_kb())
            await state.clear()
        return await c.answer()
    await state.update_data(edit_idx=i, edit_field=field)
    await state.set_state(Sched.edit_value)
    await c.message.answer(_FIELD_PROMPTS[field])
    await c.answer()

@dp.message(Sched.edit_value, F.text)
@admin_only
async def edit_value(m: Message, state: FSMContext):
    t = m.text.strip()
    if t == "❌ Отмена":
        await state.set_state(Sched.confirm)
        return await m.answer("Правка отменена.", reply_markup=None)
    data = await state.get_data()
    i, field = data.get("edit_idx"), data.get("edit_field")
    key = _FIELD_KEYS.get(field)
    if key is None or i is None or i >= len(DRAFT):
        await state.set_state(Sched.confirm)
        return await m.answer("Не удалось применить правку.")
    if field == "time" and t in ("-", ""):
        t = ""
    DRAFT[i][key] = t
    await state.set_state(Sched.confirm)
    await m.answer(f"Обновлено: <b>{html.escape(DRAFT[i]['day_name'])}</b> "
                   f"{html.escape(DRAFT[i].get('service_time') or '')} {html.escape(DRAFT[i].get('service_name') or '')}".rstrip() +
                   "\n\nКакую запись поправить дальше?",
                   reply_markup=edit_list_kb())

# ---------------- кросспостинг ---------------

async def pub_site(items: list):
    """Очистить старые и вставить новые записи расписания на сайт (в хронологическом порядке)."""
    items = sort_draft(items)
    async with httpx.AsyncClient(timeout=20, headers={"X-Bot-Key": cfg.BOT_API_KEY}) as cl:
        # удалить все существующие
        existing = (await cl.get(f"{cfg.SITE_URL}/api.php")).json()
        for row in existing:
            await cl.delete(f"{cfg.SITE_URL}/api.php?id={row['id']}")
        for it in items:
            r = await cl.post(f"{cfg.SITE_URL}/api.php",
                              json={"day": it["day_name"], "time": it.get("service_time",""), "service": it.get("service_name","")})
            if r.status_code not in (200, 201):
                return False, f"site: {r.status_code}"
    return True, ""

async def _bot_username() -> str:
    """Кэшируемый username бота (без @) для ссылок вида t.me/<username>."""
    global _BOT_USERNAME
    if not _BOT_USERNAME:
        me = await bot.get_me()
        _BOT_USERNAME = me.username or ""
    return _BOT_USERNAME

_BOT_USERNAME = ""

async def pub_telegram(text: str):
    username = await _bot_username()
    full = text
    if username:
        full += f"\n\n✍️ <a href=\"https://t.me/{username}\">Подать записку</a>"
    await bot.send_message(cfg.CHANNEL_ID, full, disable_web_page_preview=True)
    return True, ""

async def pub_vk(text: str):
    if not cfg.VK_TOKEN:
        return False, "VK_TOKEN не задан"
    # VK не понимает HTML, но URL в тексте делает кликабельным автоматически
    username = await _bot_username()
    full = text + (f"\n\n✍️ Подать записку: https://t.me/{username}" if username else "")
    async with httpx.AsyncClient(timeout=15) as cl:
        r = await cl.get("https://api.vk.com/method/wall.post", params={
            "owner_id": cfg.VK_OWNER_ID, "message": full, "access_token": cfg.VK_TOKEN, "v": "5.199"})
        data = r.json()
        if "error" in data:
            err = data["error"]
            return False, f"vk: код {err.get('error_code')}: {err.get('error_msg', 'vk error')}"
    return True, ""

async def pub_max(text: str):
    if not cfg.MAX_TOKEN:
        return False, "MAX_TOKEN не задан"
    async with httpx.AsyncClient(timeout=15) as cl:
        r = await cl.post("https://botapi.max.ru/messages?access_token=" + cfg.MAX_TOKEN,
                          json={"text": text, "chat_id": cfg.MAX_CHAT_ID})
        if r.status_code >= 300:
            return False, f"max: {r.status_code}"
    return True, ""

async def publish_all(status_msg: Message) -> str:
    text = fmt_schedule(DRAFT)
    text_plain = fmt_schedule_plain(DRAFT)
    results = []

    ok, det = await safe(pub_site, list(DRAFT))
    results.append(("Сайт", ok, det)); await log_publish("site", ok, det)

    ok, det = await safe(pub_telegram, text)
    results.append(("Telegram", ok, det)); await log_publish("telegram", ok, det)

    ok, det = await safe(pub_vk, text_plain)
    results.append(("VK", ok, det)); await log_publish("vk", ok, det)

    ok, det = await safe(pub_max, text_plain)
    results.append(("MAX", ok, det)); await log_publish("max", ok, det)

    DRAFT.clear()
    lines = ["📋 <b>Результат публикации:</b>"]
    for name, ok, det in results:
        lines.append(f"{'✅' if ok else '❌'} {name}{(' — ' + det) if (det and not ok) else ''}")
    return "\n".join(lines)

async def safe(fn, *args):
    try:
        r = await fn(*args)
        if isinstance(r, tuple): return r
        return True, ""
    except Exception as e:
        log.exception("publish failed")
        return False, str(e)

# ---------------- записки ---------------

@dp.message(Command("notes"))
@admin_only
async def cmd_notes(m: Message):
    async with httpx.AsyncClient(timeout=15, headers={"X-Bot-Key": cfg.BOT_API_KEY}) as cl:
        r = await cl.get(f"{cfg.SITE_URL}/notes_api.php", params={"days": 7})
        if r.status_code != 200:
            return await m.answer("❌ Не удалось получить записки с сайта.")
        notes = r.json()

    if not notes:
        return await m.answer("Записок за неделю нет 🕊")

    type_lbl = {"health": "О здравии", "repose": "О упокоении"}
    status_lbl = {"new": "🆕", "read": "👁", "done": "✅"}
    for n in notes[:20]:  # Telegram: не более ~20 сообщений подряд
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="👁 Прочитано", callback_data=f"note:done:{n['id']}"),
        ]])
        created = (n.get("created_at") or "")[:16]
        await m.answer(
            f"{status_lbl.get(n['status'],'')} <b>{type_lbl.get(n['note_type'],'')}</b> · {created}\n"
            f"✝ <b>Имена:</b>\n{html.escape(n.get('names') or '')}",
            reply_markup=kb)

@dp.callback_query(F.data.startswith("note:"))
@admin_only
async def note_action(c: CallbackQuery):
    _, action, nid = c.data.split(":")
    async with httpx.AsyncClient(timeout=15, headers={"X-Bot-Key": cfg.BOT_API_KEY}) as cl:
        # Прочитано = пометить done и удалить с сайта (записка считается обработанной)
        r1 = await cl.post(f"{cfg.SITE_URL}/notes_api.php?do=status",
                          json={"id": int(nid), "status": "done"})
        r2 = await cl.delete(f"{cfg.SITE_URL}/notes_api.php?id={nid}")
        ok = r1.status_code == 200 and r1.json().get("ok") and r2.status_code == 200 and r2.json().get("ok")
    await c.answer("Готово" if ok else "Ошибка", show_alert=not ok)
    if ok:
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

# ---------------- уведомления о новых записках ---------------

async def poll_new_notes():
    """Каждые 60 сек проверяет новые записки и уведомляет админов."""
    seen = set()
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS seen_notes(id INTEGER PRIMARY KEY)")
        seen = {r[0] for r in c.execute("SELECT id FROM seen_notes").fetchall()}
    while True:
        try:
            async with httpx.AsyncClient(timeout=15, headers={"X-Bot-Key": cfg.BOT_API_KEY}) as cl:
                r = await cl.get(f"{cfg.SITE_URL}/notes_api.php", params={"days": 2, "status": "new"})
                if r.status_code == 200:
                    for n in r.json():
                        if n["id"] in seen:
                            continue
                        seen.add(n["id"])
                        with db() as c:
                            c.execute("INSERT OR IGNORE INTO seen_notes(id) VALUES (?)", (n["id"],))
                        type_lbl = {"health": "О здравии", "repose": "О упокоении"}
                        for admin in cfg.ADMIN_IDS:
                            try:
                                await bot.send_message(admin,
                                    f"🕊 <b>Новая записка</b> ({type_lbl.get(n['note_type'],'')})\n"
                                    f"✝ {html.escape((n.get('names') or '')[:500])}\n\n"
                                    f"/notes — все записки")
                            except Exception:
                                pass
        except Exception:
            log.exception("notes poll failed")
        await asyncio.sleep(60)

# ---------------- журнал ---------------

@dp.message(Command("log"))
@admin_only
async def cmd_log(m: Message):
    with db() as c:
        rows = c.execute("SELECT ts,target,ok,detail FROM publish_log ORDER BY id DESC LIMIT 20").fetchall()
    if not rows:
        return await m.answer("Журнал пуст.")
    lines = ["🗂 <b>Последние публикации:</b>"]
    for r in rows:
        lines.append(f"{'✅' if r['ok'] else '❌'} {r['ts']} · {r['target']}{(' · ' + r['detail']) if r['detail'] else ''}")
    await m.answer("\n".join(lines))

@dp.message(Command("clearlog"))
@admin_only
async def cmd_clearlog(m: Message):
    with db() as c:
        c.execute("DELETE FROM publish_log")
    await m.answer("Журнал публикаций очищен.")

@dp.message(Command("admin"))
@admin_only
async def cmd_admin(m: Message):
    await m.answer(
        "🔐 Авторизация администратора сайта:\n"
        f"{cfg.SITE_URL}/admin.html\n\n"
        "Введите пароль админа на открывшейся странице.")

# ---------------- main ---------------

async def main():
    init_db()
    asyncio.ensure_future(poll_new_notes())
    log.info("Бот запущен")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
