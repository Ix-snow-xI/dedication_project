import os
import unittest
import zlib
from datetime import date, datetime
from unittest.mock import AsyncMock

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("USER_IDS", "42,77")
os.environ.setdefault("DB_PATH", ":memory:")

import bot
import db
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendRichMessage, SendWidget
from aiogram.types import CallbackQuery, Chat, Message, Update, User, WidgetQuery, WidgetQueryTypeData

MON = date(2026, 11, 23)  # a Monday
TUE = date(2026, 11, 24)
WED = date(2026, 11, 25)
OWNER = User(id=42, is_bot=False, first_name="Owner")
FRIEND = User(id=77, is_bot=False, first_name="Friend")
STRANGER = User(id=99, is_bot=False, first_name="Stranger")


class DbTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.goal = db.add_goal(self.conn, OWNER.id, "Health")
        self.habit = db.add_habit(self.conn, self.goal, "Run", MON)

    def test_toggle_checkin(self):
        self.assertTrue(db.toggle_checkin(self.conn, self.habit, MON))
        self.assertEqual(db.today_habits(self.conn, OWNER.id, MON), [(self.habit, "Run", True)])
        self.assertFalse(db.toggle_checkin(self.conn, self.habit, MON))
        self.assertEqual(db.today_habits(self.conn, OWNER.id, MON), [(self.habit, "Run", False)])

    def test_schedule_filters_today(self):
        db.toggle_day(self.conn, self.habit, TUE.weekday())  # remove Tuesday
        self.assertEqual(len(db.today_habits(self.conn, OWNER.id, MON)), 1)
        self.assertEqual(db.today_habits(self.conn, OWNER.id, TUE), [])

    def test_toggle_day_keeps_at_least_one(self):
        for i in range(1, 7):
            self.assertTrue(db.toggle_day(self.conn, self.habit, i))
        self.assertFalse(db.toggle_day(self.conn, self.habit, 0))
        self.assertEqual(db.get_habit(self.conn, self.habit)["days"], 1)

    def test_set_days_validates_range(self):
        self.assertFalse(db.set_days(self.conn, self.habit, 0))
        self.assertFalse(db.set_days(self.conn, self.habit, 128))
        self.assertTrue(db.set_days(self.conn, self.habit, 31))
        self.assertEqual(db.get_habit(self.conn, self.habit)["days"], 31)

    def test_archived_goal_hides_habits(self):
        db.archive_goal(self.conn, OWNER.id, self.goal)
        self.assertEqual(db.today_habits(self.conn, OWNER.id, MON), [])

    def test_week_rate_ignores_days_before_creation(self):
        db.toggle_checkin(self.conn, self.habit, MON)
        self.assertEqual(db.week_rate(self.conn, self.habit, TUE), (1, 2))

    def test_habit_not_shown_before_creation(self):
        self.assertEqual(db.today_habits(self.conn, OWNER.id, date(2026, 11, 22)), [])

    def test_users_are_isolated(self):
        self.assertEqual(db.goals(self.conn, FRIEND.id), [])
        self.assertEqual(db.today_habits(self.conn, FRIEND.id, MON), [])
        self.assertFalse(db.archive_goal(self.conn, FRIEND.id, self.goal))

    def test_todo_until_tomorrow_and_overdue(self):
        tid = db.add_todo(self.conn, OWNER.id, "Отправить отчёт", MON)
        # Hidden before creation
        self.assertEqual(db.today_todos(self.conn, OWNER.id, date(2026, 11, 22)), [])
        # Visible on creation day (due tomorrow = TUE), due day (TUE), and after due day (WED, overdue)
        self.assertEqual(db.today_todos(self.conn, OWNER.id, MON), [(tid, "Отправить отчёт", TUE, False)])
        self.assertEqual(db.today_todos(self.conn, OWNER.id, TUE), [(tid, "Отправить отчёт", TUE, False)])
        self.assertEqual(db.today_todos(self.conn, OWNER.id, WED), [(tid, "Отправить отчёт", TUE, False)])
        # User isolation
        self.assertEqual(db.today_todos(self.conn, FRIEND.id, MON), [])
        self.assertFalse(db.archive_todo(self.conn, FRIEND.id, tid))
        # Completing on WED keeps it visible as done on WED (and uncheckable), then hides on THU
        self.assertTrue(db.toggle_todo(self.conn, tid, WED))
        self.assertEqual(db.today_todos(self.conn, OWNER.id, WED), [(tid, "Отправить отчёт", TUE, True)])
        self.assertEqual(db.todos(self.conn, OWNER.id), [])
        self.assertEqual(db.today_todos(self.conn, OWNER.id, date(2026, 11, 26)), [])
        # Unchecking restores pending state; manual archive hides immediately
        self.assertFalse(db.toggle_todo(self.conn, tid, WED))
        self.assertEqual(len(db.todos(self.conn, OWNER.id)), 1)
        self.assertTrue(db.archive_todo(self.conn, OWNER.id, tid))
        self.assertEqual(db.today_todos(self.conn, OWNER.id, WED), [])
        self.assertEqual(db.todos(self.conn, OWNER.id), [])

    def test_goal_deadline_crud_and_isolation(self):
        gid2 = db.add_goal(self.conn, OWNER.id, "Book", WED)
        self.assertEqual(db.get_goal(self.conn, gid2)["deadline"], WED.isoformat())
        self.assertIsNone(db.get_goal(self.conn, self.goal)["deadline"])
        self.assertFalse(db.set_goal_deadline(self.conn, FRIEND.id, self.goal, TUE))
        self.assertTrue(db.set_goal_deadline(self.conn, OWNER.id, self.goal, TUE))
        self.assertEqual(db.get_goal(self.conn, self.goal)["deadline"], TUE.isoformat())
        self.assertTrue(db.set_goal_deadline(self.conn, OWNER.id, self.goal, None))
        self.assertIsNone(db.get_goal(self.conn, self.goal)["deadline"])


class BotTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.conn = db.connect(":memory:")
        bot.UI_MODE = "rich"
        self.tg = AsyncMock()
        self.seq = 0

    def tearDown(self):
        bot.conn.close()

    async def send(self, text, user=OWNER):
        self.seq += 1
        chat = Chat(id=user.id, type="private")
        msg = Message(message_id=self.seq, date=datetime.now(), chat=chat, from_user=user, text=text)
        await bot.dp.feed_update(self.tg, Update(update_id=self.seq, message=msg))

    async def click(self, data, user=OWNER):
        self.seq += 1
        chat = Chat(id=user.id, type="private")
        msg = Message(message_id=self.seq, date=datetime.now(), chat=chat, from_user=user, text="...")
        cb = CallbackQuery(id=str(self.seq), from_user=user, chat_instance="1", message=msg, data=data)
        await bot.dp.feed_update(self.tg, Update(update_id=self.seq, callback_query=cb))

    async def query(self, data, user=OWNER, message_id=1):
        self.seq += 1
        chat = Chat(id=user.id, type="private")
        wq = WidgetQuery(
            id=str(self.seq),
            from_user=user,
            chat_instance="1",
            type=WidgetQueryTypeData(),
            data=data,
            chat=chat,
            message_id=message_id,
        )
        await bot.dp.feed_update(self.tg, Update(update_id=self.seq, widget_query=wq))

    def test_widget_bundle_and_state_limits(self):
        raw = bot.WIDGET_HTML.encode("utf-8")
        self.assertLessEqual(len(raw), 32768)
        self.assertLessEqual(len(zlib.compress(raw, 9)), 4096)

        for i in range(12):
            gid = db.add_goal(bot.conn, OWNER.id, f"Очень длинная цель дисциплины номер {i}")
            db.add_todo(bot.conn, OWNER.id, f"Очень длинная разовая цель до завтра номер {i}", MON)
            for j in range(3):
                db.add_habit(bot.conn, gid, f"Ежедневная полезная привычка номер {i}-{j}", MON)
        state_bytes = bot.widget_state(OWNER.id, MON).encode("utf-8")
        self.assertLessEqual(len(state_bytes), 1024)

    async def test_full_flow_and_owner_filter(self):
        # Stranger is ignored on messages, callback queries, and widget queries
        await self.send("/goal Secret", user=STRANGER)
        await self.click("ng", user=STRANGER)
        await self.query("ng", user=STRANGER)
        self.assertEqual(db.goals(bot.conn, STRANGER.id), [])

        # Owner opens RichMessage panel -> creates goal -> habit -> edits schedule -> checks in -> archives
        await self.send("/start")
        self.tg.send_rich_message.assert_awaited()

        await self.click("ng")
        await self.send("Спорт")
        goals = db.goals(bot.conn, OWNER.id)
        self.assertEqual(len(goals), 1)
        gid = goals[0]["id"]

        await self.click(f"nh:{gid}")
        await self.send("Бег")
        habits = db.habits(bot.conn, gid)
        self.assertEqual(len(habits), 1)
        hid = habits[0]["id"]

        d = bot.today().isoformat()
        await self.click(f"em:{hid}:31:{d}")
        await self.click(f"ds:{hid}:31:{d}")
        self.assertEqual(db.get_habit(bot.conn, hid)["days"], 31)

        await self.click(f"v:today:{d}")
        await self.click(f"t:{hid}:{d}")
        self.assertEqual(db.week_rate(bot.conn, hid, bot.today())[0], 1)

        await self.click(f"v:archive:{d}")
        await self.click(f"as:h:{hid}:{d}")
        await self.click(f"ac:h:{hid}:{d}")
        self.assertEqual(db.habits(bot.conn, gid), [])

    async def test_automatic_fallback_from_widget_to_rich_to_inline(self):
        bot.UI_MODE = "widget"
        self.tg.send_widget.side_effect = TelegramBadRequest(
            method=SendWidget(chat_id=OWNER.id, html="<p>x</p>"),
            message="Bad Request: INPUT_MEDIA_WIDGET_NOT_ALLOWED",
        )
        await self.send("/today")
        self.assertEqual(bot.UI_MODE, "rich")
        self.tg.send_rich_message.assert_awaited_once()

        self.tg.send_rich_message.side_effect = TelegramBadRequest(
            method=SendRichMessage(chat_id=OWNER.id, rich_message=bot.InputRichMessage(html="<p>x</p>")),
            message="Bad Request: RICH_MESSAGE_NOT_ALLOWED",
        )
        await self.send("/today")
        self.assertEqual(bot.UI_MODE, "inline")
        self.tg.send_message.assert_awaited_once()

    async def test_friend_notified_on_completion_only(self):
        gid = db.add_goal(bot.conn, OWNER.id, "Спорт")
        hid = db.add_habit(bot.conn, gid, "Бег", bot.today())
        d = bot.today().isoformat()

        # Friend cannot toggle owner's habit
        await self.click(f"t:{hid}:{d}", user=FRIEND)
        self.assertEqual(db.week_rate(bot.conn, hid, bot.today())[0], 0)
        self.tg.send_message.assert_not_awaited()

        # Owner completes habit -> friend gets notified
        await self.click(f"t:{hid}:{d}", user=OWNER)
        self.tg.send_message.assert_awaited_once_with(FRIEND.id, "✅ Owner выполнил(а): Бег")

        # Owner unchecks habit -> no second notification
        self.tg.send_message.reset_mock()
        await self.click(f"t:{hid}:{d}", user=OWNER)
        self.tg.send_message.assert_not_awaited()

    async def test_tomorrow_goal_flow_and_archive(self):
        await self.send("/tomorrow Купить билеты")
        d = bot.today().isoformat()
        todos = db.today_todos(bot.conn, OWNER.id, bot.today())
        self.assertEqual(len(todos), 1)
        tid = todos[0][0]

        # Friend cannot toggle owner's tomorrow goal
        self.tg.send_message.reset_mock()
        await self.click(f"tt:{tid}:{d}", user=FRIEND)
        self.assertFalse(db.today_todos(bot.conn, OWNER.id, bot.today())[0][3])
        self.tg.send_message.assert_not_awaited()

        # Owner checks -> friend notified; unchecks -> can archive manually
        await self.click(f"tt:{tid}:{d}", user=OWNER)
        self.assertTrue(db.today_todos(bot.conn, OWNER.id, bot.today())[0][3])
        self.tg.send_message.assert_awaited_once_with(FRIEND.id, "✅ Owner выполнил(а): Купить билеты")

        await self.click(f"tt:{tid}:{d}", user=OWNER)
        await self.click("nt", user=OWNER)
        await self.send("Позвонить врачу", user=OWNER)
        self.assertEqual(len(db.todos(bot.conn, OWNER.id)), 2)

        await self.click(f"as:t:{tid}:{d}", user=OWNER)
        await self.click(f"ac:t:{tid}:{d}", user=OWNER)
        self.assertEqual(len(db.todos(bot.conn, OWNER.id)), 1)

        # Widget queries for tomorrow goals (toggle + archive)
        tid2 = db.todos(bot.conn, OWNER.id)[0]["id"]
        await self.query(f"tt:{tid2}:{d}", user=OWNER)
        self.assertTrue(db.today_todos(bot.conn, OWNER.id, bot.today())[0][3])
        await self.query(f"tt:{tid2}:{d}", user=OWNER)
        await self.query(f"at:{tid2}", user=OWNER)
        self.assertEqual(db.todos(bot.conn, OWNER.id), [])

    def test_low_battery_alert(self):
        # Alerts once at <=15% unplugged, does not repeat, resets on plug or >=20%
        self.assertEqual(bot.low_battery_alert({"percentage": 16, "plugged": "UNPLUGGED"}, False), (False, False))
        self.assertEqual(bot.low_battery_alert({"percentage": 15, "plugged": "UNPLUGGED"}, False), (True, True))
        self.assertEqual(bot.low_battery_alert({"percentage": 14, "plugged": "UNPLUGGED"}, True), (False, True))
        self.assertEqual(bot.low_battery_alert({"percentage": 18, "plugged": "UNPLUGGED"}, True), (False, True))
        self.assertEqual(bot.low_battery_alert({"percentage": 15, "plugged": "PLUGGED_AC"}, True), (False, False))
        self.assertEqual(bot.low_battery_alert({"percentage": 20, "plugged": "UNPLUGGED"}, True), (False, False))

    def test_parse_deadline_and_badge(self):
        self.assertEqual(bot.parse_deadline("2026-12-31", MON), date(2026, 12, 31))
        self.assertEqual(bot.parse_deadline("01.12.2026", MON), date(2026, 12, 1))
        self.assertEqual(bot.parse_deadline("25.11", MON), date(2026, 11, 25))
        self.assertEqual(bot.parse_deadline("01.01", MON), date(2027, 1, 1))
        self.assertEqual(bot.parse_deadline("+7", MON), date(2026, 11, 30))
        self.assertIsNone(bot.parse_deadline("bad", MON))
        self.assertEqual(bot.deadline_badge(None, MON), ("", False))
        self.assertEqual(bot.deadline_badge(MON.isoformat(), TUE), ("⚠️ просрочено (23.11)", True))
        self.assertEqual(bot.deadline_badge(TUE.isoformat(), TUE), ("⏰ сегодня", False))
        self.assertEqual(bot.deadline_badge(WED.isoformat(), MON), ("📅 до 25.11 (2 дн.)", False))

    async def test_goal_deadline_flow_and_owner_filter(self):
        gid = db.add_goal(bot.conn, OWNER.id, "Марафон")
        d = bot.today().isoformat()

        # Friend cannot set or clear owner's goal deadline
        await self.click(f"sd:{gid}:{d}:{d}", user=FRIEND)
        await self.query(f"sd:{gid}:{d}", user=FRIEND)
        self.assertIsNone(db.get_goal(bot.conn, gid)["deadline"])

        # Owner sets via callback preset, then custom date input, then clears via widget
        await self.click(f"eg:{gid}:{d}")
        await self.click(f"sd:{gid}:{d}:{d}")
        self.assertEqual(db.get_goal(bot.conn, gid)["deadline"], d)

        await self.click(f"gd:{gid}")
        await self.send("bad-date")
        self.assertEqual(db.get_goal(bot.conn, gid)["deadline"], d)
        await self.send("2027-01-15")
        self.assertEqual(db.get_goal(bot.conn, gid)["deadline"], "2027-01-15")

        await self.query(f"sd:{gid}:none")
        self.assertIsNone(db.get_goal(bot.conn, gid)["deadline"])


if __name__ == "__main__":
    unittest.main()
