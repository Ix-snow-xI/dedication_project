"""Dedication bot: goals -> habits -> interactive Telegram widget + evening reminder."""
import asyncio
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
from aiogram.types import ForceReply, Message, WidgetQuery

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

WIDGET_HTML = (ROOT / "widget.html").read_text(encoding="utf-8")
CAPTION = "Дисциплина • цели и привычки прямо в этом сообщении"
HELP = (
    "/start или /today — интерактивная панель привычек\n"
    "/goals — вкладка целей и расписания\n"
    "/goal [название] — новая цель\n"
    "/habit — добавить привычку\n"
    "/archive — вкладка архива\n"
    "/cancel — отменить ввод названия\n"
    f"Вечернее напоминание: {REMIND_AT:%H:%M}"
)

conn = db.connect(os.environ.get("DB_PATH") or ROOT / "dedication.db")
dp = Dispatcher()
# The bot is publicly reachable: ignore everyone except allowed users.
dp.message.filter(F.from_user.id.in_(USER_IDS))
dp.widget_query.filter(F.from_user.id.in_(USER_IDS))


class Form(StatesGroup):
    goal = State()
    habit = State()


def today():
    return datetime.now(TZ).date()


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def cut(text: str, limit: int):
    return text if len(text) <= limit else text[: limit - 1] + "…"


def widget_state(user_id: int, day: date, view: str = "today", edit_hid: int = 0) -> str:
    today_map = {hid: int(done) for hid, _, done in db.today_habits(conn, user_id, day)}
    raw_goals = [
        [
            g["id"],
            g["title"],
            [
                [h["id"], h["title"], h["days"], today_map.get(h["id"], -1), *db.week_rate(conn, h["id"], day)]
                for h in db.habits(conn, g["id"])
            ],
        ]
        for g in db.goals(conn, user_id)
    ]
    # shortcut: Telegram caps widget chat_data at 1024 UTF-8 bytes; shorten titles/tail only if exceeded.
    for limit in (64, 22, 12):
        goals = [[gid, cut(gt, limit), [[hid, cut(ht, limit), *rest] for hid, ht, *rest in hs]] for gid, gt, hs in raw_goals]
        payload = jdump({"v": view, "d": day.isoformat(), "l": f"{day:%d.%m}", "e": edit_hid, "g": goals})
        if len(payload.encode("utf-8")) <= 1024:
            return payload
    while goals and len(payload.encode("utf-8")) > 1024:
        if goals[-1][2]:
            goals[-1][2].pop()
        else:
            goals.pop()
        payload = jdump({"v": view, "d": day.isoformat(), "l": f"{day:%d.%m}", "e": edit_hid, "g": goals})
    return payload


async def send_panel(bot: Bot, chat_id: int, user_id: int, view: str = "today", edit_hid: int = 0, day: date | None = None, caption: str = CAPTION):
    d = day or today()
    await bot.send_widget(
        chat_id=chat_id,
        html=WIDGET_HTML,
        chat_data=widget_state(user_id, d, view, edit_hid),
        caption=caption,
        allow_queries=True,
    )


async def refresh_widget(bot: Bot, chat_id: int, message_id: int, data: str):
    try:
        await bot.edit_message_widget_data(chat_id=chat_id, message_id=message_id, chat_data=data)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise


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
    db.add_goal(conn, m.from_user.id, title)
    await send_panel(bot, m.chat.id, m.from_user.id, "goals")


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
    prev = (await state.get_data()).get("msg")
    await state.clear()
    db.add_goal(conn, m.from_user.id, m.text.strip())
    if prev:
        try:
            await refresh_widget(bot, *prev, widget_state(m.from_user.id, today(), "goals"))
        except Exception:
            pass
    await send_panel(bot, m.chat.id, m.from_user.id, "goals")


@dp.message(Form.habit, F.text, ~F.text.startswith("/"))
async def habit_title(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    await state.clear()
    if not any(g["id"] == data["goal_id"] for g in db.goals(conn, m.from_user.id)):
        return await m.answer("Цель не найдена.")
    hid = db.add_habit(conn, data["goal_id"], m.text.strip(), today())
    if data.get("msg"):
        try:
            await refresh_widget(bot, *data["msg"], widget_state(m.from_user.id, today(), "goals"))
        except Exception:
            pass
    await send_panel(bot, m.chat.id, m.from_user.id, "goals", edit_hid=hid)


@dp.widget_query()
async def on_widget(wq: WidgetQuery, state: FSMContext, bot: Bot):
    uid = wq.from_user.id
    msg_ref = (wq.chat.id, wq.message_id) if wq.chat and wq.message_id else None
    parts = (wq.data or "").split(":")
    kind = parts[0]

    try:
        if kind == "ng":
            await state.set_state(Form.goal)
            await state.update_data(msg=msg_ref)
            await bot.send_message(uid, "✏️ Название новой цели:", reply_markup=ForceReply(input_field_placeholder="Например: Спорт"))
            return await wq.answer(jdump({"msg": "Напиши название цели в чат 👇"}))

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

        if kind == "t" and len(parts) == 3:
            hid, day = int(parts[1]), date.fromisoformat(parts[2])
            h = db.get_habit(conn, hid)
            if not h or h["user_id"] != uid:
                return await wq.answer(jdump({"err": "Это не твоя задача"}))
            done = db.toggle_checkin(conn, hid, day)
            new_data = widget_state(uid, day, "today")
            if msg_ref:
                await refresh_widget(bot, *msg_ref, new_data)
            await wq.answer(new_data)
            if done:
                for other in USER_IDS - {uid}:
                    try:
                        await bot.send_message(other, f"✅ {wq.from_user.first_name} выполнил(а): {h['title']}")
                    except Exception:
                        logging.exception("Notify failed for %s", other)
            return

        if kind == "d" and len(parts) == 3:
            hid, mask = int(parts[1]), int(parts[2])
            h = db.get_habit(conn, hid)
            if not h or h["user_id"] != uid:
                return await wq.answer(jdump({"err": "Это не твоя привычка"}))
            if not db.set_days(conn, hid, mask):
                return await wq.answer(jdump({"err": "Нужен хотя бы 1 день"}))
            new_data = widget_state(uid, today(), "goals")
            if msg_ref:
                await refresh_widget(bot, *msg_ref, new_data)
            return await wq.answer(new_data)

        if kind in ("ag", "ah") and len(parts) == 2:
            ok = (db.archive_goal if kind == "ag" else db.archive_habit)(conn, uid, int(parts[1]))
            if not ok:
                return await wq.answer(jdump({"err": "Это не твоя задача"}))
            new_data = widget_state(uid, today(), "archive")
            if msg_ref:
                await refresh_widget(bot, *msg_ref, new_data)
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
            if db.today_habits(conn, uid, day):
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
