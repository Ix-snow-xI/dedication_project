"""Dedication bot: goals -> habits -> interactive in-bubble Telegram UI + evening reminder."""
import asyncio
import html
import json
import logging
import os
import shutil
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton as Btn,
    InlineKeyboardMarkup,
    InputRichMessage,
    Message,
    WidgetQuery,
)

import db

ROOT = Path(__file__).resolve().parent


def load_env(path):
    # Minimal .env reader: same setup on Windows and Linux, no extra dependency.
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())


load_env(ROOT / ".env")
TOKEN = os.environ["BOT_TOKEN"]
USERS = [int(x) for x in (os.environ.get("USER_IDS") or os.environ["OWNER_ID"]).split(",") if x.strip()]
ADMIN_ID = USERS[0]
USER_IDS = set(USERS)
TZ = ZoneInfo(os.environ.get("BOT_TZ", "Asia/Baku"))
REMIND_AT = time.fromisoformat(os.environ.get("REMIND_AT", "21:00"))
# Telegram currently blocks sendWidget for non-allowlisted production bots (INPUT_MEDIA_WIDGET_NOT_ALLOWED).
# Default to Bot API 10.3 RichMessage in-bubble UI, with automatic fallback to styled InlineKeyboard.
UI_MODE = os.environ.get("UI_MODE", "rich")

DAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
TABS = [("today", "Сегодня"), ("goals", "Цели"), ("archive", "Архив")]
WIDGET_HTML = (ROOT / "widget.html").read_text(encoding="utf-8")
CAPTION = "Дисциплина • цели и привычки прямо в этом сообщении"
HELP = (
    "/start или /today — интерактивная панель привычек\n"
    "/goals — вкладка целей и расписания\n"
    "/goal [название] — новая цель\n"
    "/tomorrow [название] — цель до завтра\n"
    "/habit — добавить привычку\n"
    "/archive — вкладка архива\n"
    "/cancel — отменить ввод названия\n"
    f"Вечернее напоминание: {REMIND_AT:%H:%M}"
)

conn = db.connect(os.environ.get("DB_PATH") or ROOT / "dedication.db")
dp = Dispatcher()
# The bot is publicly reachable: ignore everyone except allowed users.
dp.message.filter(F.from_user.id.in_(USER_IDS))
dp.callback_query.filter(F.from_user.id.in_(USER_IDS))
dp.widget_query.filter(F.from_user.id.in_(USER_IDS))


class Form(StatesGroup):
    goal = State()
    goal_deadline = State()
    habit = State()
    todo = State()


def parse_deadline(text: str, ref: date) -> date | None:
    s = text.strip()
    if s.startswith("+") and s[1:].isdigit():
        days = int(s[1:])
        return ref + timedelta(days=days) if 1 <= days <= 3650 else None
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    try:
        d = datetime.strptime(s, "%d.%m").date().replace(year=ref.year)
        return d if d >= ref else d.replace(year=ref.year + 1)
    except ValueError:
        return None


def deadline_badge(dl_str: str | None, day: date) -> tuple[str, bool]:
    if not dl_str:
        return "", False
    dl = date.fromisoformat(dl_str)
    diff = (dl - day).days
    fmt = f"{dl:%d.%m}" if dl.year == day.year else f"{dl:%d.%m.%y}"
    if diff < 0:
        return f"⚠️ просрочено ({fmt})", True
    if diff == 0:
        return "⏰ сегодня", False
    return f"📅 до {fmt} ({diff} дн.)", False


def today():
    return datetime.now(TZ).date()


def esc(s: str) -> str:
    return html.escape(str(s), quote=True)


def jdump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def days_str(days: int) -> str:
    return "каждый день" if days == 127 else " ".join(d for i, d in enumerate(DAYS) if days >> i & 1)


def pbar(done: int, total: int, width: int = 10) -> str:
    filled = round(done * width / total) if total else 0
    return "▰" * filled + "▱" * (width - filled)


def rbtn(text: str, data: str | None = None, style: str | None = None) -> str:
    st = f' style="{style}"' if style else ""
    if data is None:
        return f'<tg-button type="disabled"{st}>{esc(text)}</tg-button>'
    return f'<tg-button type="callback_data"{st} data="{esc(data)}">{esc(text)}</tg-button>'


def rrow(*btns: str) -> str:
    return f"<tg-button-row>{''.join(btns)}</tg-button-row>"


def ibtn(text: str, data: str | None = None, style: str | None = None) -> Btn:
    istyle = style if style in ("primary", "success", "danger") else None
    return Btn(text=text, callback_data=data or "noop", style=istyle)


def render_panel(
    user_id: int,
    day: date,
    view: str = "today",
    edit_hid: int = 0,
    edit_mask: int | None = None,
    edit_gid: int = 0,
    arch_sel: str = "",
    footer: str = CAPTION,
) -> tuple[InputRichMessage, str, InlineKeyboardMarkup]:
    d = day.isoformat()
    goals = db.goals(conn, user_id)
    today_map = {hid: done for hid, _, done in db.today_habits(conn, user_id, day)}

    rich_parts = [rrow(*(rbtn(lbl, f"v:{k}:{d}", "primary" if view == k else None) for k, lbl in TABS))]
    kb_rows = [[ibtn(lbl, f"v:{k}:{d}", "primary" if view == k else None) for k, lbl in TABS]]
    text_lines = []

    def add_quote(lines: list[str]):
        rich_parts.append(f"<blockquote>{'<br>'.join(lines)}</blockquote>")
        text_lines.append(f"<blockquote>{chr(10).join(lines)}</blockquote>")

    def add_btn_row(specs: list[tuple[str, str | None, str | None]]):
        rich_parts.append(rrow(*(rbtn(t, cb, st) for t, cb, st in specs)))
        kb_rows.append([ibtn(t, cb, st) for t, cb, st in specs])

    if view == "goals" and edit_hid:
        h = db.get_habit(conn, edit_hid)
        goal = next((g for g in goals if h and g["id"] == h["goal_id"]), None)
        if h and goal:
            mask = h["days"] if edit_mask is None else edit_mask
            add_quote([f"<b>«{esc(h['title'])}»</b>", f"Цель: <b>{esc(goal['title'])}</b> • выбери дни недели"])
            add_btn_row([
                (name, f"em:{edit_hid}:{mask ^ (1 << i)}:{d}", "primary" if (mask >> i) & 1 else None)
                for i, name in enumerate(DAYS)
            ])
            add_btn_row([
                (lbl, f"em:{edit_hid}:{pm}:{d}", "primary" if mask == pm else None)
                for lbl, pm in (("Все дни", 127), ("Будни", 31), ("Выходные", 96))
            ])
            add_btn_row([("← Назад", f"v:goals:{d}", None), ("✓ Сохранить", f"ds:{edit_hid}:{mask}:{d}", "success")])
            rich_parts.append(f"<footer>{esc(footer)}</footer>")
            return (
                InputRichMessage(html="".join(rich_parts), skip_entity_detection=True),
                "\n\n".join(text_lines),
                InlineKeyboardMarkup(inline_keyboard=kb_rows),
            )

    if view == "goals" and edit_gid:
        goal = next((g for g in goals if g["id"] == edit_gid), None)
        if goal:
            dl_txt, _ = deadline_badge(goal["deadline"], day)
            add_quote([f"<b>🎯 {esc(goal['title'])}</b>", f"Дедлайн: <b>{esc(dl_txt) if dl_txt else 'не задан'}</b>"])
            add_btn_row([
                (f"+{n} дн.", f"sd:{edit_gid}:{(day + timedelta(days=n)).isoformat()}:{d}", None)
                for n in (7, 14, 30)
            ])
            row = [("✏️ Своя дата", f"gd:{edit_gid}", "primary")]
            if goal["deadline"]:
                row.append(("✕ Убрать", f"sd:{edit_gid}:none:{d}", "danger"))
            add_btn_row(row)
            add_btn_row([("← Назад", f"v:goals:{d}", None)])
            rich_parts.append(f"<footer>{esc(footer)}</footer>")
            return (
                InputRichMessage(html="".join(rich_parts), skip_entity_detection=True),
                "\n\n".join(text_lines),
                InlineKeyboardMarkup(inline_keyboard=kb_rows),
            )

    if view == "today":
        today_todos = db.today_todos(conn, user_id, day)
        groups = []
        total = len(today_todos)
        done = sum(int(is_done) for _, _, _, is_done in today_todos)
        for g in goals:
            due = []
            for h in db.habits(conn, g["id"]):
                if h["id"] in today_map:
                    is_done = today_map[h["id"]]
                    total += 1
                    done += int(is_done)
                    wd, wt = db.week_rate(conn, h["id"], day)
                    due.append((h["id"], h["title"], is_done, wd, wt))
            if due:
                groups.append((g["title"], g["deadline"], due))

        if total and done == total:
            add_quote([
                f"<b>🔥 Всё сделано!</b> • {day:%d.%m}",
                f"Выполнено <b>{done} из {total}</b> • <b>100%</b>",
                f"<code>{pbar(done, total)}</code>",
            ])
        elif total:
            pct = round(done * 100 / total)
            add_quote([
                f"<b>⚡ План на {day:%d.%m}</b>",
                f"Выполнено <b>{done} из {total}</b> • <b>{pct}%</b>",
                f"<code>{pbar(done, total)}</code>",
            ])
        else:
            sub = "По расписанию задач нет" if goals else "Создай первую цель и привычку"
            add_quote([f"<b>⚡ На сегодня пусто</b> • {day:%d.%m}", sub])

        if today_todos:
            rich_parts.append("<h5>⏳ ДО ЗАВТРА</h5>")
            text_lines.append("<b>⏳ До завтра</b>")
            for tid, ttitle, due_d, is_done in today_todos:
                if is_done:
                    lbl, st = f"✓ {cut(ttitle, 38)}", "success"
                elif due_d < day:
                    lbl, st = f"⚠️ {cut(ttitle, 28)}  •  просрочено", "danger"
                elif due_d == day:
                    lbl, st = f"○ {cut(ttitle, 31)}  •  сегодня", None
                else:
                    lbl, st = f"○ {cut(ttitle, 29)}  •  до завтра", None
                add_btn_row([(lbl, f"tt:{tid}:{d}", st)])

        for gtitle, g_dl, due in groups:
            dl_txt, _ = deadline_badge(g_dl, day)
            rich_parts.append(f"<h5>🎯 {esc(gtitle.upper())}{esc(f' · {dl_txt}' if dl_txt else '')}</h5>")
            text_lines.append(f"<b>🎯 {esc(gtitle)}</b>{f' ({esc(dl_txt)})' if dl_txt else ''}")
            for hid, htitle, is_done, wd, wt in due:
                stat = f"  •  {wd}/{wt}" if wt else ""
                lbl = f"{'✓' if is_done else '○'} {cut(htitle, 34)}{stat}"
                add_btn_row([(lbl, f"t:{hid}:{d}", "success" if is_done else None)])

        if not total:
            if goals:
                add_btn_row([("Открыть цели →", f"v:goals:{d}", "primary"), ("+ До завтра", "nt", None)])
            else:
                add_btn_row([("+ Первая цель", "ng", "primary"), ("+ До завтра", "nt", None)])
        else:
            rich_parts.append("<hr/>")
            add_btn_row([("+ Цель до завтра", "nt", None)])

    elif view == "goals":
        if not goals:
            add_quote(["<b>🎯 Целей пока нет</b>", "Добавь первую цель, а к ней — привычки."])
        else:
            add_quote(["<b>🎯 Цели и прогресс за 7 дней</b>", "Нажми на привычку, чтобы изменить дни недели."])
            for g in goals:
                dl_txt, overdue = deadline_badge(g["deadline"], day)
                rich_parts.append(f"<h5>🎯 {esc(g['title'].upper())}</h5>")
                hs = db.habits(conn, g["id"])
                lines = [f"<b>🎯 {esc(g['title'])}</b>{f' · {esc(dl_txt)}' if dl_txt else ''}"]
                for h in hs:
                    wd, wt = db.week_rate(conn, h["id"], day)
                    pct = f"{wd * 100 // wt}%" if wt else "—"
                    sched = days_str(h["days"])
                    lines.append(f"  • {esc(h['title'])} ({sched}) — {wd}/{wt}, {pct}")
                    add_btn_row([(f"• {cut(h['title'], 24)} · {sched} · {wd}/{wt} ({pct})", f"eh:{h['id']}:{d}", None)])
                text_lines.append("\n".join(lines))
                add_btn_row([
                    (f"+ Привычка к «{cut(g['title'], 16)}»", f"nh:{g['id']}", "link"),
                    (dl_txt or "📅 Дедлайн", f"eg:{g['id']}:{d}", "danger" if overdue else None),
                ])
        rich_parts.append("<hr/>")
        add_btn_row([("+ Новая цель", "ng", "primary"), ("+ До завтра", "nt", None)])

    else:  # archive
        todos = db.todos(conn, user_id)
        if not goals and not todos:
            add_quote(["<b>🗂 Архивировать нечего</b>", "Активных целей и привычек пока нет."])
        else:
            add_quote(["<b>🗂 Архив</b>", "Выбери цель или привычку — история отметок сохранится."])
            for t in todos:
                tk = f"t:{t['id']}"
                due_d = date.fromisoformat(t["due"])
                tag = "просрочено" if due_d < day else f"до {due_d:%d.%m}"
                add_btn_row([(f"⏳ {cut(t['title'], 30)} ({tag})", f"as:{tk}:{d}", "danger" if arch_sel == tk else None)])
            for g in goals:
                gk = f"g:{g['id']}"
                dl_txt, _ = deadline_badge(g["deadline"], day)
                g_tag = f"{dl_txt} · целиком" if dl_txt else "целиком"
                add_btn_row([(f"🎯 {cut(g['title'], 28)} ({g_tag})", f"as:{gk}:{d}", "danger" if arch_sel == gk else None)])
                for h in db.habits(conn, g["id"]):
                    hk = f"h:{h['id']}"
                    add_btn_row([(f"   • {cut(h['title'], 36)}", f"as:{hk}:{d}", "danger" if arch_sel == hk else None)])
            if arch_sel:
                add_btn_row([("Убрать в архив", f"ac:{arch_sel}:{d}", "danger")])
            else:
                add_btn_row([("Выбери элемент выше", None, None)])

    rich_parts.append(f"<footer>{esc(footer)}</footer>")
    return (
        InputRichMessage(html="".join(rich_parts), skip_entity_detection=True),
        "\n\n".join(text_lines),
        InlineKeyboardMarkup(inline_keyboard=kb_rows),
    )


def widget_state(user_id: int, day: date, view: str = "today", edit_hid: int = 0, edit_gid: int = 0) -> str:
    today_map = {hid: int(done) for hid, _, done in db.today_habits(conn, user_id, day)}
    raw_todos = [
        [tid, ttitle, int(is_done), 2 if due_d < day else int(due_d == day)]
        for tid, ttitle, due_d, is_done in db.today_todos(conn, user_id, day)
    ]
    raw_goals = [
        [
            g["id"],
            g["title"],
            [
                [h["id"], h["title"], h["days"], today_map.get(h["id"], -1), *db.week_rate(conn, h["id"], day)]
                for h in db.habits(conn, g["id"])
            ],
            g["deadline"] and deadline_badge(g["deadline"], day)[0] or "",
        ]
        for g in db.goals(conn, user_id)
    ]
    # shortcut: Telegram caps widget chat_data at 1024 UTF-8 bytes; shorten titles/tail only if exceeded.
    for limit in (64, 22, 12):
        todos = [[tid, cut(tt, limit), st, u] for tid, tt, st, u in raw_todos]
        goals = [
            [gid, cut(gt, limit), [[hid, cut(ht, limit), *rest] for hid, ht, *rest in hs], dl]
            for gid, gt, hs, dl in raw_goals
        ]
        payload = jdump({"v": view, "d": day.isoformat(), "l": f"{day:%d.%m}", "e": edit_hid, "eg": edit_gid, "g": goals, "t": todos})
        if len(payload.encode("utf-8")) <= 1024:
            return payload
    while (goals or todos) and len(payload.encode("utf-8")) > 1024:
        if goals and goals[-1][2]:
            goals[-1][2].pop()
        elif goals:
            goals.pop()
        else:
            todos.pop()
        payload = jdump({"v": view, "d": day.isoformat(), "l": f"{day:%d.%m}", "e": edit_hid, "eg": edit_gid, "g": goals, "t": todos})
    return payload


async def send_panel(
    bot: Bot,
    chat_id: int,
    user_id: int,
    view: str = "today",
    edit_hid: int = 0,
    edit_gid: int = 0,
    day: date | None = None,
    caption: str = CAPTION,
):
    global UI_MODE
    d = day or today()
    if UI_MODE == "widget":
        try:
            return await bot.send_widget(
                chat_id=chat_id,
                html=WIDGET_HTML,
                chat_data=widget_state(user_id, d, view, edit_hid, edit_gid),
                caption=caption,
                allow_queries=True,
            )
        except TelegramBadRequest as e:
            logging.warning("sendWidget unavailable (%s); falling back to RichMessage UI", e)
            UI_MODE = "rich"

    rich_msg, plain_html, kb = render_panel(user_id, d, view, edit_hid=edit_hid, edit_gid=edit_gid, footer=caption)
    if UI_MODE == "rich":
        try:
            return await bot.send_rich_message(chat_id=chat_id, rich_message=rich_msg)
        except TelegramBadRequest as e:
            logging.warning("sendRichMessage unavailable (%s); falling back to InlineKeyboard UI", e)
            UI_MODE = "inline"

    return await bot.send_message(chat_id=chat_id, text=plain_html, parse_mode="HTML", reply_markup=kb)


async def edit_panel(
    bot: Bot,
    chat_id: int,
    message_id: int,
    user_id: int,
    day: date,
    view: str = "today",
    edit_hid: int = 0,
    edit_mask: int | None = None,
    edit_gid: int = 0,
    arch_sel: str = "",
    prefer_rich: bool | None = None,
):
    global UI_MODE
    if UI_MODE == "widget" and prefer_rich is None:
        try:
            return await bot.edit_message_widget_data(
                chat_id=chat_id,
                message_id=message_id,
                chat_data=widget_state(user_id, day, view, edit_hid, edit_gid),
            )
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return

    rich_msg, plain_html, kb = render_panel(
        user_id, day, view, edit_hid=edit_hid, edit_mask=edit_mask, edit_gid=edit_gid, arch_sel=arch_sel
    )
    use_rich = UI_MODE == "rich" if prefer_rich is None else prefer_rich
    if use_rich:
        try:
            return await bot.edit_message_text(chat_id=chat_id, message_id=message_id, rich_message=rich_msg)
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return
            logging.warning("editMessageText(rich_message) failed (%s); trying HTML+InlineKeyboard", e)

    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=plain_html, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise


async def notify_friends(bot: Bot, actor_id: int, actor_name: str, habit_title: str):
    for other in USER_IDS - {actor_id}:
        try:
            await bot.send_message(other, f"✅ {actor_name} выполнил(а): {habit_title}")
        except Exception:
            logging.exception("Notify failed for %s", other)


@dp.message(Command("help"))
async def help_cmd(m: Message):
    await m.answer(HELP)


@dp.message(Command("cancel"))
async def cancel_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.")


@dp.message(Command("start", "today"))
async def today_cmd(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await send_panel(bot, m.chat.id, m.from_user.id, "today")


@dp.message(Command("goals"))
async def goals_cmd(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await send_panel(bot, m.chat.id, m.from_user.id, "goals")


@dp.message(Command("archive"))
async def archive_cmd(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await send_panel(bot, m.chat.id, m.from_user.id, "archive")


@dp.message(Command("goal"))
async def goal_cmd(m: Message, command: CommandObject, state: FSMContext, bot: Bot):
    await state.clear()
    title = (command.args or "").strip()
    if not title:
        await state.set_state(Form.goal)
        return await m.answer("✏️ Название новой цели:", reply_markup=ForceReply(input_field_placeholder="Например: Спорт"))
    gid = db.add_goal(conn, m.from_user.id, title)
    await send_panel(bot, m.chat.id, m.from_user.id, "goals", edit_gid=gid)


@dp.message(Command("tomorrow"))
async def tomorrow_cmd(m: Message, command: CommandObject, state: FSMContext, bot: Bot):
    await state.clear()
    title = (command.args or "").strip()
    if not title:
        await state.set_state(Form.todo)
        return await m.answer(
            "⏳ Цель до завтра:",
            reply_markup=ForceReply(input_field_placeholder="Например: Отправить отчёт"),
        )
    db.add_todo(conn, m.from_user.id, title, today())
    await send_panel(bot, m.chat.id, m.from_user.id, "today")


@dp.message(Command("habit"))
async def habit_cmd(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    goals = db.goals(conn, m.from_user.id)
    if not goals:
        await state.set_state(Form.goal)
        return await m.answer("Сначала создадим цель. Название цели:", reply_markup=ForceReply(input_field_placeholder="Например: Спорт"))
    await send_panel(bot, m.chat.id, m.from_user.id, "goals", caption="Выбери цель и нажми «+ Привычка»")


@dp.message(Form.goal, F.text, ~F.text.startswith("/"))
async def goal_title(m: Message, state: FSMContext, bot: Bot):
    title = m.text.strip()
    if not title:
        return
    prev = (await state.get_data()).get("msg")
    await state.clear()
    gid = db.add_goal(conn, m.from_user.id, title)
    if prev:
        try:
            await edit_panel(bot, *prev, m.from_user.id, today(), "goals")
        except Exception:
            pass
    await send_panel(bot, m.chat.id, m.from_user.id, "goals", edit_gid=gid)


@dp.message(Form.goal_deadline, F.text, ~F.text.startswith("/"))
async def goal_deadline_input(m: Message, state: FSMContext, bot: Bot):
    txt = m.text.strip().lower()
    clear = txt in ("нет", "-", "убрать", "none")
    dl = None if clear else parse_deadline(txt, today())
    if not clear and dl is None:
        return await m.answer("Неверный формат даты. Введи ДД.ММ, ДД.ММ.ГГГГ, ГГГГ-ММ-ДД, +N или «нет» (или /cancel):")
    data = await state.get_data()
    await state.clear()
    if not db.set_goal_deadline(conn, m.from_user.id, data["goal_id"], dl):
        return await m.answer("Цель не найдена.")
    if data.get("msg"):
        try:
            await edit_panel(bot, *data["msg"], m.from_user.id, today(), "goals")
        except Exception:
            pass
    await send_panel(bot, m.chat.id, m.from_user.id, "goals")


@dp.message(Form.todo, F.text, ~F.text.startswith("/"))
async def todo_title(m: Message, state: FSMContext, bot: Bot):
    title = m.text.strip()
    if not title:
        return
    prev = (await state.get_data()).get("msg")
    await state.clear()
    db.add_todo(conn, m.from_user.id, title, today())
    if prev:
        try:
            await edit_panel(bot, *prev, m.from_user.id, today(), "today")
        except Exception:
            pass
    await send_panel(bot, m.chat.id, m.from_user.id, "today")


@dp.message(Form.habit, F.text, ~F.text.startswith("/"))
async def habit_title(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    await state.clear()
    if not any(g["id"] == data["goal_id"] for g in db.goals(conn, m.from_user.id)):
        return await m.answer("Цель не найдена.")
    hid = db.add_habit(conn, data["goal_id"], m.text.strip(), today())
    if data.get("msg"):
        try:
            await edit_panel(bot, *data["msg"], m.from_user.id, today(), "goals")
        except Exception:
            pass
    await send_panel(bot, m.chat.id, m.from_user.id, "goals", edit_hid=hid)


@dp.callback_query()
async def on_callback(cb: CallbackQuery, state: FSMContext, bot: Bot):
    uid = cb.from_user.id
    raw = cb.data or ""
    if raw == "noop":
        return await cb.answer("Выбери элемент выше")

    msg = cb.message
    msg_ref = (msg.chat.id, msg.message_id) if msg else None
    is_rich = bool(msg and getattr(msg, "rich_message", None) is not None) or (
        UI_MODE == "rich" and bool(msg and getattr(msg, "reply_markup", None) is None)
    )
    parts = raw.split(":")
    kind = parts[0]

    try:
        if kind == "v" and len(parts) == 3 and parts[1] in ("today", "goals", "archive"):
            if msg_ref:
                await edit_panel(bot, *msg_ref, uid, date.fromisoformat(parts[2]), parts[1], prefer_rich=is_rich)
            return await cb.answer()

        if kind == "ng":
            await state.set_state(Form.goal)
            await state.update_data(msg=msg_ref)
            await bot.send_message(uid, "✏️ Название новой цели:", reply_markup=ForceReply(input_field_placeholder="Например: Спорт"))
            return await cb.answer()

        if kind == "nt":
            await state.set_state(Form.todo)
            await state.update_data(msg=msg_ref)
            await bot.send_message(
                uid,
                "⏳ Цель до завтра:",
                reply_markup=ForceReply(input_field_placeholder="Например: Отправить отчёт"),
            )
            return await cb.answer()

        if kind == "nh" and len(parts) == 2:
            gid = int(parts[1])
            goal = next((g for g in db.goals(conn, uid) if g["id"] == gid), None)
            if not goal:
                return await cb.answer("Это не твоя цель")
            await state.set_state(Form.habit)
            await state.update_data(goal_id=gid, msg=msg_ref)
            await bot.send_message(
                uid,
                f"✏️ Название привычки для «{goal['title']}»:",
                reply_markup=ForceReply(input_field_placeholder="Например: Бег"),
            )
            return await cb.answer()

        if kind in ("t", "tt") and len(parts) == 3:
            item_id, day = int(parts[1]), date.fromisoformat(parts[2])
            item = (db.get_habit if kind == "t" else db.get_todo)(conn, item_id)
            if not item or item["user_id"] != uid:
                return await cb.answer("Это не твоя задача")
            done = (db.toggle_checkin if kind == "t" else db.toggle_todo)(conn, item_id, day)
            if msg_ref:
                await edit_panel(bot, *msg_ref, uid, day, "today", prefer_rich=is_rich)
            await cb.answer("Выполнено! 🔥" if done else "Снято")
            if done:
                await notify_friends(bot, uid, cb.from_user.first_name, item["title"])
            return

        if kind == "eh" and len(parts) == 3:
            hid, day = int(parts[1]), date.fromisoformat(parts[2])
            h = db.get_habit(conn, hid)
            if not h or h["user_id"] != uid:
                return await cb.answer("Это не твоя привычка")
            if msg_ref:
                await edit_panel(bot, *msg_ref, uid, day, "goals", edit_hid=hid, prefer_rich=is_rich)
            return await cb.answer()

        if kind == "em" and len(parts) == 4:
            hid, mask, day = int(parts[1]), int(parts[2]), date.fromisoformat(parts[3])
            h = db.get_habit(conn, hid)
            if not h or h["user_id"] != uid:
                return await cb.answer("Это не твоя привычка")
            if not 1 <= mask <= 127:
                return await cb.answer("Нужен хотя бы один день")
            if msg_ref:
                await edit_panel(bot, *msg_ref, uid, day, "goals", edit_hid=hid, edit_mask=mask, prefer_rich=is_rich)
            return await cb.answer()

        if kind == "ds" and len(parts) == 4:
            hid, mask, day = int(parts[1]), int(parts[2]), date.fromisoformat(parts[3])
            h = db.get_habit(conn, hid)
            if not h or h["user_id"] != uid:
                return await cb.answer("Это не твоя привычка")
            if not db.set_days(conn, hid, mask):
                return await cb.answer("Нужен хотя бы один день")
            if msg_ref:
                await edit_panel(bot, *msg_ref, uid, day, "goals", prefer_rich=is_rich)
            return await cb.answer("Расписание сохранено ✓")

        if kind == "eg" and len(parts) == 3:
            gid, day = int(parts[1]), date.fromisoformat(parts[2])
            goal = db.get_goal(conn, gid)
            if not goal or goal["user_id"] != uid or goal["archived"]:
                return await cb.answer("Это не твоя цель")
            if msg_ref:
                await edit_panel(bot, *msg_ref, uid, day, "goals", edit_gid=gid, prefer_rich=is_rich)
            return await cb.answer()

        if kind == "sd" and len(parts) == 4:
            gid, raw_dl, day = int(parts[1]), parts[2], date.fromisoformat(parts[3])
            dl = None if raw_dl == "none" else date.fromisoformat(raw_dl)
            if not db.set_goal_deadline(conn, uid, gid, dl):
                return await cb.answer("Это не твоя цель")
            if msg_ref:
                await edit_panel(bot, *msg_ref, uid, day, "goals", prefer_rich=is_rich)
            return await cb.answer("Дедлайн сохранён ✓" if dl else "Дедлайн убран")

        if kind == "gd" and len(parts) == 2:
            gid = int(parts[1])
            goal = db.get_goal(conn, gid)
            if not goal or goal["user_id"] != uid or goal["archived"]:
                return await cb.answer("Это не твоя цель")
            await state.set_state(Form.goal_deadline)
            await state.update_data(goal_id=gid, msg=msg_ref)
            await bot.send_message(
                uid,
                f"📅 Дедлайн для «{goal['title']}» (ДД.ММ, ДД.ММ.ГГГГ или ГГГГ-ММ-ДД):",
                reply_markup=ForceReply(input_field_placeholder="Например: 31.12 или +14"),
            )
            return await cb.answer()

        if kind == "as" and len(parts) == 4 and parts[1] in ("g", "h", "t"):
            sel, day = f"{parts[1]}:{int(parts[2])}", date.fromisoformat(parts[3])
            if msg_ref:
                await edit_panel(bot, *msg_ref, uid, day, "archive", arch_sel=sel, prefer_rich=is_rich)
            return await cb.answer()

        if kind in ("ag", "ah", "at") and len(parts) == 2:
            # Backward-compatible support for any older archive buttons in chat history.
            arch_fn = {"ag": db.archive_goal, "ah": db.archive_habit, "at": db.archive_todo}[kind]
            if not arch_fn(conn, uid, int(parts[1])):
                return await cb.answer("Это не твоя задача")
            if msg_ref:
                await edit_panel(bot, *msg_ref, uid, today(), "archive", prefer_rich=is_rich)
            return await cb.answer("Убрано в архив")

        if kind == "ac" and len(parts) == 4 and parts[1] in ("g", "h", "t"):
            target_kind, item_id, day = parts[1], int(parts[2]), date.fromisoformat(parts[3])
            arch_fn = {"g": db.archive_goal, "h": db.archive_habit, "t": db.archive_todo}[target_kind]
            if not arch_fn(conn, uid, item_id):
                return await cb.answer("Это не твоя задача")
            if msg_ref:
                await edit_panel(bot, *msg_ref, uid, day, "archive", prefer_rich=is_rich)
            return await cb.answer("Убрано в архив ✓")
    except ValueError:
        pass

    await cb.answer("Неверный запрос")


@dp.widget_query()
async def on_widget(wq: WidgetQuery, state: FSMContext, bot: Bot):
    uid = wq.from_user.id
    msg_ref = (wq.chat.id, wq.message_id) if wq.chat and wq.message_id else None
    parts = (wq.data or "").split(":")
    kind = parts[0]

    async def push(data: str):
        if msg_ref:
            try:
                await bot.edit_message_widget_data(chat_id=msg_ref[0], message_id=msg_ref[1], chat_data=data)
            except TelegramBadRequest as e:
                if "message is not modified" not in str(e).lower():
                    raise

    try:
        if kind == "ng":
            await state.set_state(Form.goal)
            await state.update_data(msg=msg_ref)
            await bot.send_message(uid, "✏️ Название новой цели:", reply_markup=ForceReply(input_field_placeholder="Например: Спорт"))
            return await wq.answer(jdump({"msg": "Напиши название цели в чат 👇"}))

        if kind == "nt":
            await state.set_state(Form.todo)
            await state.update_data(msg=msg_ref)
            await bot.send_message(
                uid,
                "⏳ Цель до завтра:",
                reply_markup=ForceReply(input_field_placeholder="Например: Отправить отчёт"),
            )
            return await wq.answer(jdump({"msg": "Напиши цель до завтра в чат 👇"}))

        if kind == "nh" and len(parts) == 2:
            gid = int(parts[1])
            goal = next((g for g in db.goals(conn, uid) if g["id"] == gid), None)
            if not goal:
                return await wq.answer(jdump({"err": "Это не твоя цель"}))
            await state.set_state(Form.habit)
            await state.update_data(goal_id=gid, msg=msg_ref)
            await bot.send_message(
                uid,
                f"✏️ Название привычки для «{goal['title']}»:",
                reply_markup=ForceReply(input_field_placeholder="Например: Бег"),
            )
            return await wq.answer(jdump({"msg": f"Напиши привычку для «{goal['title']}» в чат 👇"}))

        if kind in ("t", "tt") and len(parts) == 3:
            item_id, day = int(parts[1]), date.fromisoformat(parts[2])
            item = (db.get_habit if kind == "t" else db.get_todo)(conn, item_id)
            if not item or item["user_id"] != uid:
                return await wq.answer(jdump({"err": "Это не твоя задача"}))
            done = (db.toggle_checkin if kind == "t" else db.toggle_todo)(conn, item_id, day)
            new_data = widget_state(uid, day, "today")
            await push(new_data)
            await wq.answer(new_data)
            if done:
                await notify_friends(bot, uid, wq.from_user.first_name, item["title"])
            return

        if kind == "d" and len(parts) == 3:
            hid, mask = int(parts[1]), int(parts[2])
            h = db.get_habit(conn, hid)
            if not h or h["user_id"] != uid:
                return await wq.answer(jdump({"err": "Это не твоя привычка"}))
            if not db.set_days(conn, hid, mask):
                return await wq.answer(jdump({"err": "Нужен хотя бы 1 день"}))
            new_data = widget_state(uid, today(), "goals")
            await push(new_data)
            return await wq.answer(new_data)

        if kind == "sd" and len(parts) == 3:
            gid, raw_dl = int(parts[1]), parts[2]
            dl = None if raw_dl == "none" else date.fromisoformat(raw_dl)
            if not db.set_goal_deadline(conn, uid, gid, dl):
                return await wq.answer(jdump({"err": "Это не твоя цель"}))
            new_data = widget_state(uid, today(), "goals")
            await push(new_data)
            return await wq.answer(new_data)

        if kind == "gd" and len(parts) == 2:
            gid = int(parts[1])
            goal = db.get_goal(conn, gid)
            if not goal or goal["user_id"] != uid or goal["archived"]:
                return await wq.answer(jdump({"err": "Это не твоя цель"}))
            await state.set_state(Form.goal_deadline)
            await state.update_data(goal_id=gid, msg=msg_ref)
            await bot.send_message(
                uid,
                f"📅 Дедлайн для «{goal['title']}» (ДД.ММ, ДД.ММ.ГГГГ или ГГГГ-ММ-ДД):",
                reply_markup=ForceReply(input_field_placeholder="Например: 31.12 или +14"),
            )
            return await wq.answer(jdump({"msg": "Введи дату дедлайна в чат 👇"}))

        if kind in ("ag", "ah", "at") and len(parts) == 2:
            arch_fn = {"ag": db.archive_goal, "ah": db.archive_habit, "at": db.archive_todo}[kind]
            if not arch_fn(conn, uid, int(parts[1])):
                return await wq.answer(jdump({"err": "Это не твоя задача"}))
            new_data = widget_state(uid, today(), "archive")
            await push(new_data)
            return await wq.answer(new_data)
    except ValueError:
        pass

    await wq.answer(jdump({"err": "Неверный запрос"}))


def next_remind(now: datetime):
    target = datetime.combine(now.date(), REMIND_AT, TZ)
    return target if target > now else target + timedelta(days=1)


async def reminder(bot: Bot):
    target = next_remind(datetime.now(TZ))
    while True:
        # Short sleeps instead of one long one: survives laptop sleep/suspend.
        await asyncio.sleep(min(60, max(0, (target - datetime.now(TZ)).total_seconds())))
        if datetime.now(TZ) < target:
            continue
        day = target.date()
        for uid in USER_IDS:
            if db.today_habits(conn, uid, day) or db.today_todos(conn, uid, day):
                try:
                    await send_panel(bot, uid, uid, "today", day=day, caption=f"🌙 Вечерняя проверка ({day:%d.%m})")
                except Exception:
                    logging.exception("Reminder failed for %s", uid)
        target = next_remind(datetime.now(TZ))


def low_battery_alert(info: dict, alerted: bool):
    pct = info["percentage"]
    unplugged = info.get("plugged") == "UNPLUGGED"
    if unplugged and pct <= 15:
        return not alerted, True
    if not unplugged or pct >= 20:
        return False, False
    return False, alerted


async def battery_watch(bot: Bot):
    if not shutil.which("termux-battery-status"):
        return
    alerted = False
    while True:
        try:
            proc = await asyncio.create_subprocess_exec("termux-battery-status", stdout=asyncio.subprocess.PIPE)
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                raise
            info = json.loads(out)
            should_alert, alerted = low_battery_alert(info, alerted)
            if should_alert:
                await bot.send_message(ADMIN_ID, f"🪫 Заряд сервера: {info['percentage']}%")
        except Exception:
            logging.exception("Battery check failed")
        await asyncio.sleep(300)


async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(TOKEN)
    tasks = [asyncio.create_task(reminder(bot)), asyncio.create_task(battery_watch(bot))]
    try:
        await dp.start_polling(bot)
    finally:
        for t in tasks:
            t.cancel()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
