"""
Telegram-бот для старосты: утренняя перекличка, сводки и сборы денег.

Переменные окружения:
  BOT_TOKEN  токен от @BotFather
  OWNER_ID   твой Telegram ID (бот ответит на любое сообщение, если OWNER_ID не задан)
  DB_PATH    путь к файлу базы (по умолчанию class_bot.db)
"""
import asyncio
import logging
import os
import sqlite3
from datetime import date, datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

# ===================== НАСТРОЙКИ =====================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "class_bot.db")
TZ = ZoneInfo("Europe/Minsk")

MORNING_HOUR, MORNING_MINUTE = 8, 25      # утренняя перекличка, Пн-Пт
WEEKLY_DAY, WEEKLY_HOUR = "fri", 16       # недельная сводка: пятница 16:00
MONTHLY_DAY, MONTHLY_HOUR = 1, 9          # месячная сводка: 1-го числа в 9:00 (за прошлый месяц)

# Список класса, который записывается в базу при первом запуске.
# Дальше менять его можно командами /add и /remove прямо в боте.
DEFAULT_STUDENTS = [
    "Барыко Полина",
    "Бельтюкова Надежда",
    "Буева Ксения",
    "Витковская Кристина",
    "Доганай Айшен",
    "Жмуро Александр",
    "Жмуро Максим",
    "Журавский Кирилл",
    "Захарченко Полина",
    "Ильюшенко Алексей",
    "Сафронов Кирилл",
    "Малахович Кирилл",
    "Кужелькова Дарья",
    "Шалашков Яков",
]
# =====================================================

WEEKDAYS = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]

BTN_ATT = "📋 Перекличка"
BTN_MONEY = "💰 Сборы"
BTN_REPORT = "📊 Сводка"
BTN_CLASS = "👥 Класс"
MENU = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=BTN_ATT), KeyboardButton(text=BTN_MONEY)],
              [KeyboardButton(text=BTN_REPORT), KeyboardButton(text=BTN_CLASS)]],
    resize_keyboard=True,
)

# ===================== БАЗА ДАННЫХ =====================
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row


def init_db():
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS students(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS days(
            date TEXT PRIMARY KEY,
            done INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS absent(
            date TEXT NOT NULL,
            student_id INTEGER NOT NULL,
            PRIMARY KEY(date, student_id));
        CREATE TABLE IF NOT EXISTS funds(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            amount REAL,
            closed INTEGER NOT NULL DEFAULT 0,
            created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS paid(
            fund_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            PRIMARY KEY(fund_id, student_id));
        """
    )
    if db.execute("SELECT COUNT(*) FROM students").fetchone()[0] == 0:
        db.executemany("INSERT INTO students(name) VALUES (?)", [(n,) for n in DEFAULT_STUDENTS])
    db.commit()


def students():
    return db.execute("SELECT id, name FROM students WHERE active=1 ORDER BY name").fetchall()


def today_str():
    return datetime.now(TZ).date().isoformat()


def absent_ids(d):
    return {r[0] for r in db.execute("SELECT student_id FROM absent WHERE date=?", (d,))}


# ===================== ИМЕНА =====================
def short(name):
    parts = name.split()
    return f"{parts[0]} {parts[1][0]}." if len(parts) > 1 else name


def label(name, all_names):
    """Фамилия; если в классе есть однофамильцы, добавляем инициал."""
    parts = name.split()
    dup = sum(1 for n in all_names if n.split()[0] == parts[0]) > 1
    return f"{parts[0]} {parts[1][0]}." if dup and len(parts) > 1 else parts[0]


def fmt_money(x):
    return str(int(x)) if x == int(x) else f"{x:.2f}"


def chunk(buttons, n=2):
    return [buttons[i:i + n] for i in range(0, len(buttons), n)]


# ===================== ПЕРЕКЛИЧКА =====================
def attendance_kb(d):
    absent = absent_ids(d)
    btns = [
        InlineKeyboardButton(
            text=("❌ " if s["id"] in absent else "") + short(s["name"]),
            callback_data=f"att:{d}:{s['id']}",
        )
        for s in students()
    ]
    rows = chunk(btns)
    rows.append([InlineKeyboardButton(text="✅ Готово", callback_data=f"attdone:{d}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_attendance(bot: Bot, d: str):
    db.execute("INSERT OR IGNORE INTO days(date, done) VALUES (?, 0)", (d,))
    db.commit()
    dt = date.fromisoformat(d)
    await bot.send_message(
        OWNER_ID,
        f"<b>Перекличка · {WEEKDAYS[dt.weekday()]}, {dt.strftime('%d.%m')}</b>\n"
        "Нажми на отсутствующих, затем «Готово».",
        reply_markup=attendance_kb(d),
    )


def day_summary(d):
    dt = date.fromisoformat(d)
    studs = students()
    names = [s["name"] for s in studs]
    absent = absent_ids(d)
    gone = [escape(label(s["name"], names)) for s in studs if s["id"] in absent]
    total = len(studs)
    head = f"<b>{WEEKDAYS[dt.weekday()]}, {dt.strftime('%d.%m')}</b>"
    if not gone:
        return f"{head}\nОтсутствующих нет. Присутствуют: {total} из {total}"
    return f"{head}\nОтсутствуют ({len(gone)}): {', '.join(gone)}\nПрисутствуют: {total - len(gone)} из {total}"


# ===================== СВОДКИ =====================
def report_text(title, d1, d2, with_dates):
    days = [r[0] for r in db.execute("SELECT date FROM days WHERE done=1 AND date BETWEEN ? AND ?", (d1, d2))]
    counts = {}
    rows = db.execute(
        "SELECT a.student_id, a.date FROM absent a JOIN days d ON d.date=a.date "
        "WHERE d.done=1 AND a.date BETWEEN ? AND ? ORDER BY a.date",
        (d1, d2),
    )
    for r in rows:
        counts.setdefault(r[0], []).append(r[1])

    studs = students()
    names = [s["name"] for s in studs]
    lines = [f"<b>{title}</b>", f"Дней с отметкой: {len(days)}"]
    if not days:
        lines.append("Данных пока нет.")
        return "\n".join(lines)

    missed = sorted(
        [(s, counts[s["id"]]) for s in studs if s["id"] in counts],
        key=lambda x: (-len(x[1]), x[0]["name"]),
    )
    lines.append(f"Всего пропусков: {sum(len(v) for _, v in missed)}")
    if missed:
        lines += ["", "<b>Пропуски:</b>"]
        for s, ds in missed:
            extra = ""
            if with_dates:
                extra = " (" + ", ".join(date.fromisoformat(x).strftime("%d.%m") for x in ds) + ")"
            lines.append(f"• {escape(label(s['name'], names))} — {len(ds)}{extra}")
    clean = [escape(label(s["name"], names)) for s in studs if s["id"] not in counts]
    if clean:
        lines += ["", "Без пропусков: " + ", ".join(clean)]
    return "\n".join(lines)


def week_report():
    today = datetime.now(TZ).date()
    monday = today - timedelta(days=today.weekday())
    title = f"Сводка за неделю {monday:%d.%m}–{today:%d.%m}"
    return report_text(title, monday.isoformat(), today.isoformat(), True)


def month_report_current():
    today = datetime.now(TZ).date()
    first = today.replace(day=1)
    title = f"Сводка за {MONTHS[today.month - 1]} (на сегодня)"
    return report_text(title, first.isoformat(), today.isoformat(), False)


def month_report_previous():
    today = datetime.now(TZ).date()
    last = today.replace(day=1) - timedelta(days=1)
    first = last.replace(day=1)
    title = f"Сводка за {MONTHS[last.month - 1]} {last.year}"
    return report_text(title, first.isoformat(), last.isoformat(), False)


# ===================== СБОРЫ =====================
def funds_kb(closed=0):
    total = len(students())
    rows = []
    for f in db.execute("SELECT * FROM funds WHERE closed=? ORDER BY id DESC", (closed,)):
        n = db.execute(
            "SELECT COUNT(*) FROM paid p JOIN students s ON s.id=p.student_id "
            "WHERE p.fund_id=? AND s.active=1",
            (f["id"],),
        ).fetchone()[0]
        rows.append([InlineKeyboardButton(text=f"{f['title']} · {n}/{total}", callback_data=f"fund:{f['id']}")])
    if closed:
        rows.append([InlineKeyboardButton(text="⬅️ К активным", callback_data="fund_list")])
    else:
        rows.append([InlineKeyboardButton(text="➕ Новый сбор", callback_data="fund_new")])
        rows.append([InlineKeyboardButton(text="📁 Закрытые сборы", callback_data="fund_closed")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def fund_text(fid):
    f = db.execute("SELECT * FROM funds WHERE id=?", (fid,)).fetchone()
    studs = students()
    names = [s["name"] for s in studs]
    paid = {r[0] for r in db.execute("SELECT student_id FROM paid WHERE fund_id=?", (fid,))}
    n = sum(1 for s in studs if s["id"] in paid)
    lines = [f"<b>{escape(f['title'])}</b>" + (" 🔒" if f["closed"] else "")]
    if f["amount"] is not None:
        lines.append(f"С человека: {fmt_money(f['amount'])} руб.")
        lines.append(f"Собрано: {fmt_money(f['amount'] * n)} из {fmt_money(f['amount'] * len(studs))} руб. ({n}/{len(studs)})")
    else:
        lines.append(f"Сдали: {n} из {len(studs)}")
    left = [escape(label(s["name"], names)) for s in studs if s["id"] not in paid]
    lines.append("")
    lines.append("Не сдали: " + ", ".join(left) if left else "Все сдали 🎉")
    return "\n".join(lines)


def fund_kb(fid):
    f = db.execute("SELECT * FROM funds WHERE id=?", (fid,)).fetchone()
    paid = {r[0] for r in db.execute("SELECT student_id FROM paid WHERE fund_id=?", (fid,))}
    btns = [
        InlineKeyboardButton(
            text=("✅ " if s["id"] in paid else "⬜ ") + short(s["name"]),
            callback_data=f"pay:{fid}:{s['id']}",
        )
        for s in students()
    ]
    rows = chunk(btns)
    rows.append([InlineKeyboardButton(
        text="🔓 Открыть снова" if f["closed"] else "🔒 Закрыть сбор",
        callback_data=f"fclose:{fid}",
    )])
    rows.append([
        InlineKeyboardButton(text="🗑 Удалить", callback_data=f"fdelask:{fid}"),
        InlineKeyboardButton(text="⬅️ Назад", callback_data="fund_list"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


class NewFund(StatesGroup):
    title = State()
    amount = State()


# ===================== ХЕНДЛЕРЫ ВЛАДЕЛЬЦА =====================
router = Router()
router.message.filter(F.from_user.id == OWNER_ID)
router.callback_query.filter(F.from_user.id == OWNER_ID)


@router.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(
        "Привет! Перекличка приходит по будням в "
        f"{MORNING_HOUR}:{MORNING_MINUTE:02d}.\n"
        "Меню внизу: перекличка, сборы, сводки и список класса.",
        reply_markup=MENU,
    )


@router.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.", reply_markup=MENU)


# --- перекличка ---
@router.message(Command("today"))
@router.message(F.text == BTN_ATT)
async def show_attendance(m: Message, state: FSMContext):
    await state.clear()
    await send_attendance(m.bot, today_str())


@router.callback_query(F.data.startswith("att:"))
async def toggle_absent(cb: CallbackQuery):
    _, d, sid = cb.data.split(":")
    sid = int(sid)
    if db.execute("SELECT 1 FROM absent WHERE date=? AND student_id=?", (d, sid)).fetchone():
        db.execute("DELETE FROM absent WHERE date=? AND student_id=?", (d, sid))
    else:
        db.execute("INSERT INTO absent(date, student_id) VALUES (?, ?)", (d, sid))
    db.commit()
    await cb.message.edit_reply_markup(reply_markup=attendance_kb(d))
    await cb.answer()


@router.callback_query(F.data.startswith("attdone:"))
async def finish_attendance(cb: CallbackQuery):
    d = cb.data.split(":", 1)[1]
    db.execute("INSERT OR IGNORE INTO days(date, done) VALUES (?, 1)", (d,))
    db.execute("UPDATE days SET done=1 WHERE date=?", (d,))
    db.commit()
    await cb.message.edit_text(day_summary(d) + "\n\n<i>Изменить: /today</i>", reply_markup=None)
    await cb.answer("Сохранено")


# --- сводки ---
@router.message(F.text == BTN_REPORT)
async def report_menu(m: Message, state: FSMContext):
    await state.clear()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="За неделю", callback_data="sum:week"),
         InlineKeyboardButton(text="За месяц", callback_data="sum:month")],
        [InlineKeyboardButton(text="За прошлый месяц", callback_data="sum:prev")],
    ])
    await m.answer("Какая сводка нужна?", reply_markup=kb)


@router.callback_query(F.data.startswith("sum:"))
async def report_show(cb: CallbackQuery):
    kind = cb.data.split(":")[1]
    text = {"week": week_report, "month": month_report_current, "prev": month_report_previous}[kind]()
    await cb.message.answer(text)
    await cb.answer()


# --- класс ---
@router.message(F.text == BTN_CLASS)
async def show_class(m: Message, state: FSMContext):
    await state.clear()
    studs = students()
    body = "\n".join(f"{i}. {escape(s['name'])}" for i, s in enumerate(studs, 1))
    await m.answer(
        f"<b>Класс ({len(studs)})</b>\n{body}\n\n"
        "Добавить: <code>/add Фамилия Имя</code>\n"
        "Убрать: <code>/remove Фамилия</code>"
    )


@router.message(Command("add"))
async def cmd_add(m: Message, command: CommandObject):
    name = " ".join((command.args or "").split())
    if len(name.split()) < 2:
        await m.answer("Напиши так: <code>/add Фамилия Имя</code>")
        return
    row = db.execute("SELECT id FROM students WHERE name=?", (name,)).fetchone()
    if row:
        db.execute("UPDATE students SET active=1 WHERE id=?", (row["id"],))
    else:
        db.execute("INSERT INTO students(name) VALUES (?)", (name,))
    db.commit()
    await m.answer(f"Добавлено: {escape(name)}")


@router.message(Command("remove"))
async def cmd_remove(m: Message, command: CommandObject):
    q = (command.args or "").strip().lower()
    if not q:
        await m.answer("Напиши так: <code>/remove Фамилия</code>")
        return
    found = [s for s in students() if q in s["name"].lower()]
    if not found:
        await m.answer("Такого ученика нет.")
    elif len(found) > 1:
        await m.answer("Подходит несколько, уточни:\n" + "\n".join(escape(s["name"]) for s in found))
    else:
        db.execute("UPDATE students SET active=0 WHERE id=?", (found[0]["id"],))
        db.commit()
        await m.answer(f"Убрано из списка: {escape(found[0]['name'])}\nИстория пропусков сохранится.")


# --- сборы ---
@router.message(F.text == BTN_MONEY)
async def money_menu(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("<b>Сборы</b>", reply_markup=funds_kb(0))


@router.callback_query(F.data == "fund_list")
async def fund_list(cb: CallbackQuery):
    await cb.message.edit_text("<b>Сборы</b>", reply_markup=funds_kb(0))
    await cb.answer()


@router.callback_query(F.data == "fund_closed")
async def fund_closed(cb: CallbackQuery):
    await cb.message.edit_text("<b>Закрытые сборы</b>", reply_markup=funds_kb(1))
    await cb.answer()


@router.callback_query(F.data == "fund_new")
async def fund_new(cb: CallbackQuery, state: FSMContext):
    await state.set_state(NewFund.title)
    await cb.message.answer("Как назвать сбор? (например: «Подарок на 8 марта»)\nОтмена: /cancel")
    await cb.answer()


@router.message(NewFund.title)
async def fund_title(m: Message, state: FSMContext):
    title = (m.text or "").strip()
    if not title or len(title) > 60:
        await m.answer("Название должно быть от 1 до 60 символов.")
        return
    await state.update_data(title=title)
    await state.set_state(NewFund.amount)
    await m.answer("Сколько с человека (руб.)? Напиши число или «-», если сумма не нужна.")


@router.message(NewFund.amount)
async def fund_amount(m: Message, state: FSMContext):
    raw = (m.text or "").strip().replace(",", ".")
    amount = None
    if raw != "-":
        try:
            amount = float(raw)
            if amount <= 0:
                raise ValueError
        except ValueError:
            await m.answer("Не понял. Напиши число (например 15) или «-».")
            return
    data = await state.get_data()
    cur = db.execute(
        "INSERT INTO funds(title, amount, created) VALUES (?, ?, ?)",
        (data["title"], amount, today_str()),
    )
    db.commit()
    await state.clear()
    fid = cur.lastrowid
    await m.answer("Сбор создан.", reply_markup=MENU)
    await m.answer(fund_text(fid), reply_markup=fund_kb(fid))


@router.callback_query(F.data.startswith("fund:"))
async def fund_open(cb: CallbackQuery):
    fid = int(cb.data.split(":")[1])
    await cb.message.edit_text(fund_text(fid), reply_markup=fund_kb(fid))
    await cb.answer()


@router.callback_query(F.data.startswith("pay:"))
async def fund_toggle(cb: CallbackQuery):
    _, fid, sid = cb.data.split(":")
    fid, sid = int(fid), int(sid)
    if db.execute("SELECT 1 FROM paid WHERE fund_id=? AND student_id=?", (fid, sid)).fetchone():
        db.execute("DELETE FROM paid WHERE fund_id=? AND student_id=?", (fid, sid))
    else:
        db.execute("INSERT INTO paid(fund_id, student_id) VALUES (?, ?)", (fid, sid))
    db.commit()
    await cb.message.edit_text(fund_text(fid), reply_markup=fund_kb(fid))
    await cb.answer()


@router.callback_query(F.data.startswith("fclose:"))
async def fund_close(cb: CallbackQuery):
    fid = int(cb.data.split(":")[1])
    db.execute("UPDATE funds SET closed = 1 - closed WHERE id=?", (fid,))
    db.commit()
    await cb.message.edit_text(fund_text(fid), reply_markup=fund_kb(fid))
    await cb.answer()


@router.callback_query(F.data.startswith("fdelask:"))
async def fund_delete_ask(cb: CallbackQuery):
    fid = int(cb.data.split(":")[1])
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Да, удалить", callback_data=f"fdel:{fid}"),
        InlineKeyboardButton(text="Отмена", callback_data=f"fund:{fid}"),
    ]])
    await cb.message.edit_text("Удалить этот сбор вместе с отметками? Это нельзя отменить.", reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("fdel:"))
async def fund_delete(cb: CallbackQuery):
    fid = int(cb.data.split(":")[1])
    db.execute("DELETE FROM paid WHERE fund_id=?", (fid,))
    db.execute("DELETE FROM funds WHERE id=?", (fid,))
    db.commit()
    await cb.message.edit_text("<b>Сборы</b>", reply_markup=funds_kb(0))
    await cb.answer("Удалено")


# ===================== ЧУЖИЕ ПОЛЬЗОВАТЕЛИ =====================
guest = Router()


@guest.message()
async def guest_message(m: Message):
    # Пока OWNER_ID не задан, бот просто называет ID, чтобы ты мог его вписать.
    if OWNER_ID == 0:
        await m.answer(
            f"Твой Telegram ID: <code>{m.from_user.id}</code>\n"
            "Впиши его в переменную OWNER_ID и перезапусти бота."
        )


@guest.callback_query()
async def guest_callback(cb: CallbackQuery):
    await cb.answer()


# ===================== РАСПИСАНИЕ ЗАДАЧ =====================
async def job_morning(bot: Bot):
    await send_attendance(bot, today_str())


async def job_weekly(bot: Bot):
    await bot.send_message(OWNER_ID, week_report())


async def job_monthly(bot: Bot):
    await bot.send_message(OWNER_ID, month_report_previous())


async def main():
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN")
    init_db()

    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    dp.include_router(guest)

    scheduler = AsyncIOScheduler(timezone=TZ)
    scheduler.add_job(
        job_morning,
        CronTrigger(day_of_week="mon-fri", hour=MORNING_HOUR, minute=MORNING_MINUTE, timezone=TZ),
        args=[bot], misfire_grace_time=600,
    )
    scheduler.add_job(
        job_weekly,
        CronTrigger(day_of_week=WEEKLY_DAY, hour=WEEKLY_HOUR, minute=0, timezone=TZ),
        args=[bot], misfire_grace_time=3600,
    )
    scheduler.add_job(
        job_monthly,
        CronTrigger(day=MONTHLY_DAY, hour=MONTHLY_HOUR, minute=0, timezone=TZ),
        args=[bot], misfire_grace_time=3600,
    )
    scheduler.start()

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
