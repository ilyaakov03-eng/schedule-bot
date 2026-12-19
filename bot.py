"""
Телеграм-бот расписания ДВЮИ МВД России.

Умеет показывать расписание и находить задания из планов семинарских
и практических занятий по дисциплине, дате и номеру темы из расписания.
"""

import asyncio
import json
import logging
import os
import re
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

import pytz
from aiohttp import web
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from materials import (
    find_lessons,
    find_material_for_lesson,
    find_subject_id,
    format_material_message,
    load_materials,
    parse_requested_date,
    split_telegram_message,
    subject_discipline,
)
from scraper import MONTHS_MAP, WEEKDAYS_RUS, VLAD_TZ, format_lesson, shorten_discipline


TELEGRAM_TOKEN = (
    os.getenv("TELEGRAM_TOKEN")
    or os.getenv("BOT_TOKEN")
    or os.getenv("API_TOKEN")
    or ""
).strip()
SCHEDULE_PATH = Path(__file__).with_name("schedule.json")
STUDY_END_DATE = os.getenv("STUDY_END_DATE", "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

_schedule_cache: dict = {}
_materials_cache: dict = {}
_schedule_meta: dict = {}


def get_schedule() -> dict:
    return _schedule_cache


def load_local_schedule() -> tuple[dict, dict]:
    payload = json.loads(SCHEDULE_PATH.read_text(encoding="utf-8"))
    return payload.get("schedule", {}), {
        key: value for key, value in payload.items() if key != "schedule"
    }


def is_direct_command(text: str) -> bool:
    text = text.lower().strip()
    return text.startswith(
        (
            "пары",
            "расписание",
            "когда",
            "следующая",
            "следующий",
            "обновить",
            "обнови",
            "задания",
            "задание",
            "дз",
            "вопросы",
            "сколько осталось",
        )
    )


def is_materials_command(text: str) -> bool:
    text = text.lower().strip()
    return text.startswith(("задания", "задание", "дз", "вопросы")) or text.startswith(("/tasks", "/questions"))


def lesson_text(lesson, lesson_num: int | None = None) -> str:
    if isinstance(lesson, dict):
        text = lesson.get("text") or format_lesson(lesson, lesson_num)
        subgroup = lesson.get("subgroup")
        if subgroup and subgroup != "16":
            text += f" · группа {subgroup}"
        if lesson.get("classroom"):
            text += f" · {lesson['classroom']}"
        return text
    return str(lesson)


async def health_check(request):
    return web.Response(text="OK", status=200)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return

    text = update.message.text.lower().strip()
    if not is_direct_command(text):
        return

    if is_materials_command(text):
        await handle_materials_request(update, text)
        return

    if "сколько осталось" in text:
        await send_days_left(update)
        return

    if any(w in text for w in ["обновить расписание", "обнови расписание", "refresh", "/refresh"]):
        await update.message.reply_text("Проверяю расписание в файле проекта...")
        await refresh_now(update)
        return

    sched = get_schedule()
    now = datetime.now(VLAD_TZ)

    if "когда" in text or "следующая" in text or "следующий" in text:
        await send_next_lesson(update, text, sched, now)
        return

    if any(w in text for w in ["пары", "расписание"]):
        target_date = parse_schedule_date(text, now)
        wants_week = is_week_request(text)
        if target_date is None and wants_week and "следующ" in text:
            monday = now.date() - timedelta(days=now.weekday()) + timedelta(days=7)
            await send_week(update, sched, monday, "Следующая неделя")
            return
        if target_date is None and wants_week:
            monday = now.date() - timedelta(days=now.weekday())
            await send_week(update, sched, monday, "Текущая неделя")
            return
        await send_day(update, sched, target_date or now.date())


async def handle_materials_request(update: Update, text: str):
    sched = get_schedule()
    materials = _materials_cache or load_materials()
    now = datetime.now(VLAD_TZ)

    subject_id = find_subject_id(text, materials)
    if not subject_id:
        await update.message.reply_text(
            "Укажи дисциплину: например\n"
            "• <code>задания коррупция 13.01</code>\n"
            "• <code>/questions ИСОД 22.01</code>\n"
            "• <code>вопросы МЧП 20.01</code>\n"
            "Можно не указывать дату — тогда найду ближайшее занятие.",
            parse_mode="HTML",
        )
        return

    target_date = parse_requested_date(text, now)
    lessons = find_lessons(sched, subject_id, materials, target_date)
    discipline = subject_discipline(subject_id, materials)

    if not lessons:
        if target_date:
            await update.message.reply_text(
                f"Не нашёл пару по дисциплине «{discipline}» на {target_date.strftime('%d.%m')}."
            )
        else:
            await update.message.reply_text(
                f"Не нашёл ближайшую пару по дисциплине «{discipline}» в загруженном расписании."
            )
        return

    sent_any = False
    missing = []
    seen = set()

    for lesson in lessons:
        if not isinstance(lesson, dict):
            continue

        lesson_date = date.fromisoformat(lesson["date"])
        material = find_material_for_lesson(lesson, materials)
        dedupe_key = (
            lesson.get("discipline"),
            lesson.get("class_type"),
            lesson.get("topic_code"),
            lesson_date.isoformat(),
        )
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)

        if not material:
            missing.append(lesson)
            continue

        msg = format_material_message(lesson, material, lesson_date)
        for chunk in split_telegram_message(msg):
            await update.message.reply_text(chunk, parse_mode="HTML")
        sent_any = True

    if not sent_any:
        lines = [f"Пара найдена, но заданий в базе пока нет: <b>{discipline}</b>"]
        for lesson in missing:
            lines.append(
                f"• {lesson.get('date')} · {lesson.get('lesson_time')} · "
                f"{lesson.get('class_type')} · тема {lesson.get('topic_code') or 'не указана'}"
            )
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def refresh_now(update: Update):
    global _schedule_cache, _schedule_meta
    try:
        _schedule_cache, _schedule_meta = load_local_schedule()
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("Не удалось перечитать %s: %s", SCHEDULE_PATH, exc)
        await update.message.reply_text("Не удалось прочитать локальный файл schedule.json.")
        return
    await update.message.reply_text(f"✅ Локальное расписание перечитано: {len(get_schedule())} дней.")


def parse_schedule_date(text: str, now: datetime) -> date | None:
    if is_week_request(text):
        return None

    parsed = parse_requested_date(text, now)
    if parsed:
        return parsed

    match = re.search(r"(\d{1,2})\s+([а-яё]+)", text)
    if match:
        day = int(match.group(1))
        month = MONTHS_MAP.get(match.group(2))
        if month:
            target = date(now.year, month, day)
            return date(now.year + 1, month, day) if target < now.date() else target

    return None


def is_week_request(text: str) -> bool:
    normalized = text.lower().replace("ё", "е")
    return bool(re.search(r"\b(на\s+)?неделю\b|\bнеделя\b|\bследующая\s+неделя\b", normalized))


async def send_next_lesson(update: Update, text: str, sched: dict, now: datetime):
    materials = _materials_cache or load_materials()
    subject_id = find_subject_id(text, materials)

    if subject_id:
        lessons = find_lessons(sched, subject_id, materials, None)
        if lessons:
            lesson = lessons[0]
            d = date.fromisoformat(lesson["date"])
            day_name = WEEKDAYS_RUS[d.weekday()]
            await update.message.reply_text(
                f"🔎 <b>Ближайшая пара — {lesson.get('discipline')}:</b>\n"
                f"📅 {d.strftime('%d.%m')} ({day_name}) · {lesson.get('lesson_time')}\n"
                f"{lesson_text(lesson)}",
                parse_mode="HTML",
                reply_markup=questions_keyboard(sched, [d]),
            )
            return

        await update.message.reply_text("Не нашёл эту дисциплину в ближайшем расписании.")
        return

    for i in range(0, 90):
        d = (now + timedelta(days=i)).date()
        day_lessons = sched.get(d.strftime("%Y-%m-%d"), [])
        if day_lessons:
            day_name = WEEKDAYS_RUS[d.weekday()]
            msg = f"📅 <b>Ближайший учебный день — {d.strftime('%d.%m')} ({day_name}):</b>\n\n"
            msg += "\n".join(lesson_text(lesson, idx + 1) for idx, lesson in enumerate(day_lessons))
            await update.message.reply_text(
                msg,
                parse_mode="HTML",
                reply_markup=questions_keyboard(sched, [d]),
            )
            return

    await update.message.reply_text("📭 В ближайшие 2 недели пар не нашёл.")


async def send_day(update: Update, sched: dict, target_date: date):
    day_name = WEEKDAYS_RUS[target_date.weekday()]
    date_fmt = target_date.strftime("%d.%m")
    lessons = sched.get(target_date.strftime("%Y-%m-%d"), [])

    msg = f"📅 <b>Расписание на {date_fmt} ({day_name}):</b>\n\n"
    if _schedule_meta.get("approved") is False:
        msg += "⚠️ <i>Предварительное расписание, ещё не утверждено.</i>\n\n"
    if lessons:
        msg += "\n".join(lesson_text(lesson, idx + 1) for idx, lesson in enumerate(lessons))
    elif target_date.strftime("%Y-%m-%d") in sched:
        msg += "Пар нет — отдыхаем! ✨"
    elif sched:
        msg += "Нет данных о расписании на эту дату в загруженном файле."

    if not sched:
        msg += "\n\n⚠️ <i>Расписание не загружено. Напиши «обновить расписание»</i>"

    await update.message.reply_text(
        msg,
        parse_mode="HTML",
        reply_markup=questions_keyboard(sched, [target_date]),
    )


def questions_keyboard(sched: dict, target_dates: list[date]) -> InlineKeyboardMarkup | None:
    materials = _materials_cache or load_materials()
    buttons = []
    for target_date in target_dates:
        date_key = target_date.isoformat()
        for index, lesson in enumerate(sched.get(date_key, [])):
            if not isinstance(lesson, dict) or not find_material_for_lesson(lesson, materials):
                continue
            name = shorten_discipline(lesson.get("discipline", "Пара"))
            label = f"Вопросы: {name} · {target_date.strftime('%d.%m')} {lesson.get('lesson_time', '')}"
            buttons.append(
                InlineKeyboardButton(
                    label,
                    callback_data=f"questions:{date_key}:{index}",
                )
            )
    if not buttons:
        return None
    return InlineKeyboardMarkup([[button] for button in buttons])


async def send_lesson_questions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    try:
        _, date_key, index_text = query.data.split(":", 2)
        index = int(index_text)
        lesson = get_schedule()[date_key][index]
        material = find_material_for_lesson(lesson, _materials_cache or load_materials())
    except (AttributeError, KeyError, ValueError, IndexError):
        await query.message.reply_text("Не удалось найти эту пару в расписании. Открой актуальное расписание и попробуй ещё раз.")
        return

    if not material:
        await query.message.reply_text("Для этой пары вопросы в базе не найдены.")
        return

    lesson_date = date.fromisoformat(date_key)
    message = format_material_message(lesson, material, lesson_date)
    for chunk in split_telegram_message(message):
        await query.message.reply_text(chunk, parse_mode="HTML")


async def send_week(update: Update, sched: dict, monday: date, title: str):
    lines = [f"📆 <b>{title}:</b>\n"]
    if _schedule_meta.get("approved") is False:
        lines.append("⚠️ <i>Предварительное расписание, ещё не утверждено.</i>\n")
    has_any = False
    for i in range(6):
        d = monday + timedelta(days=i)
        lessons = sched.get(d.strftime("%Y-%m-%d"), [])
        day_name = WEEKDAYS_RUS[d.weekday()]
        lines.append(f"<b>— {d.strftime('%d.%m')} {day_name}:</b>")
        if lessons:
            has_any = True
            lines.extend(lesson_text(lesson, idx + 1) for idx, lesson in enumerate(lessons))
        elif d.strftime("%Y-%m-%d") in sched:
            lines.append("  Пар нет")
        elif _schedule_meta.get("available_from") and _schedule_meta.get("available_to"):
            start = date.fromisoformat(_schedule_meta["available_from"])
            end = date.fromisoformat(_schedule_meta["available_to"])
            lines.append("  Пар нет" if start <= d <= end else "  Нет данных в файле")
        else:
            lines.append("  Нет данных в файле")
        lines.append("")

    if not has_any:
        lines.append("⚠️ Расписание на эту неделю не загружено.")

    days = [monday + timedelta(days=i) for i in range(6)]
    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=questions_keyboard(sched, days),
    )


async def send_days_left(update: Update):
    today = datetime.now(VLAD_TZ).date()
    end_date = None
    source = ""

    if STUDY_END_DATE:
        try:
            end_date = date.fromisoformat(STUDY_END_DATE)
            source = "STUDY_END_DATE"
        except ValueError:
            await update.message.reply_text("Дата окончания учёбы задана неверно в STUDY_END_DATE. Нужен формат YYYY-MM-DD.")
            return

    if end_date is None:
        await update.message.reply_text(
            "Я не знаю дату окончания учёбы. Добавь в Render переменную "
            "<code>STUDY_END_DATE</code> в формате <code>YYYY-MM-DD</code>.",
            parse_mode="HTML",
        )
        return

    if end_date < today:
        await update.message.reply_text(
            f"Дата окончания учёбы сейчас стоит <b>{end_date.strftime('%d.%m.%Y')}</b>, "
            "она уже прошла. Обнови переменную <code>STUDY_END_DATE</code> в Render.",
            parse_mode="HTML",
        )
        return

    days_left = (end_date - today).days
    await update.message.reply_text(
        f"До конца учёбы осталось: <b>{days_left}</b> дней.\n"
        f"Ориентир: {end_date.strftime('%d.%m.%Y')}\n"
        f"<i>Источник: {source}</i>",
        parse_mode="HTML",
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    approval_note = "\n⚠️ Расписание предварительное, ещё не утверждено." if _schedule_meta.get("approved") is False else ""
    message = (
        f"👋 Привет! Я бот расписания группы <b>Ю 16 ПОНБ 2022</b>.{approval_note}\n\n"
        "Что умею:\n"
        "• <code>пары сегодня</code> / <code>пары завтра</code>\n"
        "• <code>расписание на неделю</code> / <code>расписание следующая неделя</code>\n"
        "• <code>когда [название дисциплины]</code>\n"
        "• <code>задания коррупция 13.01</code>\n"
        "• <code>/questions ИСОД 22.01</code>\n"
        "• <code>вопросы международное частное право 20.01</code>\n"
        "• После расписания нажми кнопку <b>«Вопросы»</b> под нужной парой\n"
        "• Сокращения: <code>МЧП</code>, <code>ИСОД</code>, <code>ДТП</code>, <code>УИП</code>, <code>эк. преступления</code>\n"
        "• <code>сколько осталось учиться</code>\n\n"
        f"Расписание загружено: <b>{len(get_schedule())} дней</b>",
    )
    await update.message.reply_text(
        message,
        parse_mode="HTML",
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_start(update, context)


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_day(update, get_schedule(), datetime.now(VLAD_TZ).date())


async def cmd_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_day(update, get_schedule(), datetime.now(VLAD_TZ).date() + timedelta(days=1))


async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    today = datetime.now(VLAD_TZ).date()
    monday = today - timedelta(days=today.weekday())
    await send_week(update, get_schedule(), monday, "Текущая неделя")


async def cmd_next_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    today = datetime.now(VLAD_TZ).date()
    monday = today - timedelta(days=today.weekday()) + timedelta(days=7)
    await send_week(update, get_schedule(), monday, "Следующая неделя")


async def cmd_refresh(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Проверяю локальное расписание...")
    await refresh_now(update)


async def cmd_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = "задания " + " ".join(context.args)
    await handle_materials_request(update, text)


async def cmd_questions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = "вопросы " + " ".join(context.args)
    await handle_materials_request(update, text)


async def post_init(application):
    global _schedule_cache, _materials_cache, _schedule_meta

    _materials_cache = load_materials()
    logger.info("Материалы загружены: %s записей", len(_materials_cache.get("items", [])))

    logger.info("Загружаю локальное расписание...")
    try:
        _schedule_cache, _schedule_meta = load_local_schedule()
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("Не удалось загрузить %s: %s", SCHEDULE_PATH, exc)
        _schedule_cache = {}
        _schedule_meta = {}
    logger.info("Расписание загружено: %s дней", len(_schedule_cache))
    try:
        await application.bot.set_my_commands(
            [
                BotCommand("start", "Показать помощь"),
                BotCommand("help", "Команды и примеры"),
                BotCommand("today", "Расписание на сегодня"),
                BotCommand("tomorrow", "Расписание на завтра"),
                BotCommand("week", "Расписание на неделю"),
                BotCommand("nextweek", "Расписание на следующую неделю"),
                BotCommand("tasks", "Вопросы к занятиям"),
                BotCommand("questions", "Вопросы к занятиям"),
                BotCommand("refresh", "Перечитать расписание из файла"),
            ]
        )
    except Exception:
        logger.warning("Не удалось обновить меню команд Telegram", exc_info=True)


def run_web_server():
    async def web_app():
        port = int(os.getenv("PORT", 8080))
        app_web = web.Application()
        app_web.router.add_get("/health", health_check)
        runner = web.AppRunner(app_web)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()
        logger.info("Health check сервер запущен на порту %s", port)
        await asyncio.Event().wait()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(web_app())


if __name__ == "__main__":
    if not TELEGRAM_TOKEN:
        raise RuntimeError("Задай TELEGRAM_TOKEN в переменных окружения Render")

    web_thread = threading.Thread(target=run_web_server, daemon=True)
    web_thread.start()

    app = (
        ApplicationBuilder()
        .token(TELEGRAM_TOKEN)
        .post_init(post_init)
        .connect_timeout(60.0)
        .read_timeout(120.0)
        .write_timeout(60.0)
        .pool_timeout(60.0)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("tomorrow", cmd_tomorrow))
    app.add_handler(CommandHandler("week", cmd_week))
    app.add_handler(CommandHandler("nextweek", cmd_next_week))
    app.add_handler(CommandHandler("refresh", cmd_refresh))
    app.add_handler(CommandHandler("tasks", cmd_tasks))
    app.add_handler(CommandHandler("questions", cmd_questions))
    app.add_handler(CallbackQueryHandler(send_lesson_questions, pattern=r"^questions:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("✅ Бот запущен!")
    app.run_polling(drop_pending_updates=True, timeout=60)
