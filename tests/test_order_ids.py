"""Regression tests: no live Telegram or Google Sheets credentials required."""

import asyncio
import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import sheets

# bot.py validates its configuration on import. Supply test-only dummy values,
# not the developer's credentials or a real moderator chat.
with patch.dict(os.environ, {"BOT_TOKEN": "123456:test-token", "MODERATOR_GROUP_ID": "-1001"}):
    import bot as app

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import Message, Update


def order_args(user_id=101):
    return dict(
        user_id=user_id, full_name="Тест", username="tester",
        work_type="конспект", pages="4", topic="Тема", text_preview="Текст"
    )


class FakeSheet:
    def __init__(self):
        self.rows = [["ID", "Date", "User ID"], ["#5", "date", "500"]]
        self.fail_before_append = False
        self.fail_after_append = False
        self.fail_read = False

    def col_values(self, col):
        if self.fail_read:
            raise OSError("Sheets read unavailable")
        result = [str(row[col - 1]) for row in self.rows]
        time.sleep(0.01)  # Make the old read-max/append race observable.
        return result

    def append_row(self, row, **kwargs):
        if self.fail_before_append:
            self.fail_before_append = False
            raise OSError("Request failed")
        self.rows.append(list(row))
        if self.fail_after_append:
            self.fail_after_append = False
            raise OSError("Response lost after write")

    def cell(self, row, col):
        return SimpleNamespace(value=str(self.rows[row - 1][col - 1]))


class SheetTests(unittest.TestCase):
    def setUp(self):
        self.sheet = FakeSheet()
        self.reserve_patch = patch.object(sheets, "_last_reserved_order_number", 0)
        self.reserve_patch.start()
        self.addCleanup(self.reserve_patch.stop)

    def test_concurrent_allocations_are_distinct(self):
        gate = Barrier(2)

        def save(user_id):
            gate.wait(timeout=2)
            return sheets.save_order_to_sheet(**order_args(user_id))

        with patch.object(sheets, "get_sheet", return_value=self.sheet):
            with ThreadPoolExecutor(max_workers=2) as pool:
                ids = list(pool.map(save, (101, 202)))
        self.assertEqual(set(ids), {"#6", "#7"})
        self.assertEqual(len(self.sheet.rows), 4)
        self.assertEqual({row[2] for row in self.sheet.rows[2:]}, {"101", "202"})

    def test_unavailable_connection_never_assigns_first_id(self):
        with patch.object(sheets, "get_sheet", return_value=None):
            with self.assertRaises(sheets.OrderSaveError) as ctx:
                sheets.save_order_to_sheet(**order_args())
        self.assertIsNone(ctx.exception.order_id)
        self.assertEqual(len(self.sheet.rows), 2)

    def test_failed_id_read_never_assigns_first_id(self):
        self.sheet.fail_read = True
        with patch.object(sheets, "get_sheet", return_value=self.sheet):
            with self.assertRaises(sheets.OrderSaveError) as ctx:
                sheets.save_order_to_sheet(**order_args())
        self.assertIsNone(ctx.exception.order_id)
        self.assertEqual(len(self.sheet.rows), 2)

    def test_failed_append_never_reuses_id_after_retry(self):
        self.sheet.fail_before_append = True
        with patch.object(sheets, "get_sheet", return_value=self.sheet):
            with self.assertRaises(sheets.OrderSaveError) as ctx:
                sheets.save_order_to_sheet(**order_args())
            reserved = ctx.exception.order_id
            other = sheets.save_order_to_sheet(**order_args(202))
            retried = sheets.save_order_to_sheet(
                **order_args(), reserved_order_id=reserved
            )
        self.assertEqual((reserved, other, retried), ("#6", "#7", "#8"))
        self.assertEqual(len(self.sheet.rows), 4)

    def test_lost_append_response_does_not_duplicate_row(self):
        self.sheet.fail_after_append = True
        with patch.object(sheets, "get_sheet", return_value=self.sheet):
            with self.assertRaises(sheets.OrderSaveError) as ctx:
                sheets.save_order_to_sheet(**order_args())
            retried = sheets.save_order_to_sheet(
                **order_args(), reserved_order_id=ctx.exception.order_id
            )
        self.assertEqual(retried, "#6")
        self.assertEqual(len(self.sheet.rows), 3)

    def test_lookup_matches_only_order_column_and_whole_value(self):
        self.sheet.rows.extend([["#50", "date", "wrong", "#7"], ["#7", "date", "707"]])
        with patch.object(sheets, "get_sheet", return_value=self.sheet):
            self.assertEqual(sheets.get_user_id_by_order_text("Заявка #7"), 707)
            self.assertIsNone(sheets.get_user_id_by_order_text("Заявка #77"))

    def test_existing_duplicate_id_is_not_routed(self):
        self.sheet.rows.append(["#5", "date", "999"])
        with patch.object(sheets, "get_sheet", return_value=self.sheet):
            self.assertIsNone(sheets.get_user_id_by_order_text("Заявка #5"))


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.data = {"work_type": "конспект", "pages": "4", "topic": "Тема"}
        self.cleared = False

        async def get_data():
            return dict(self.data)

        async def update_data(**updates):
            self.data.update(updates)

        async def clear():
            self.cleared = True
            self.data.clear()

        self.state = SimpleNamespace(get_data=get_data, update_data=update_data, clear=clear)
        self.message = SimpleNamespace(
            text="Текст", photo=None, document=None,
            from_user=SimpleNamespace(id=101, full_name="Тест", username="tester"),
            answer=AsyncMock(), send_copy=AsyncMock(),
        )
        self.telegram = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=55)),
            send_photo=AsyncMock()
        )

    async def test_sheet_failure_preserves_fsm_without_notifying_moderator(self):
        with patch.object(app, "save_order_to_sheet", side_effect=sheets.OrderSaveError()):
            await app.process_final_text(self.message, self.state, self.telegram)
        self.assertFalse(self.cleared)
        self.assertEqual(self.data["topic"], "Тема")
        self.telegram.send_message.assert_not_awaited()
        self.assertIn("Не удалось подтвердить", self.message.answer.await_args.args[0])

    async def test_retry_after_delivery_error_reuses_saved_id_and_summary(self):
        self.data["handwriting_photo"] = "mock-photo"
        self.telegram.send_photo.side_effect = [OSError("Temporary Telegram error"), None]
        with patch.object(app, "save_order_to_sheet", return_value="#6") as save:
            await app.process_final_text(self.message, self.state, self.telegram)
            self.assertFalse(self.cleared)
            self.assertEqual(self.data["saved_order_id"], "#6")
            self.assertEqual(self.data["moderator_summary_message_id"], 55)
            await app.process_final_text(self.message, self.state, self.telegram)
            save.assert_called_once()
        self.telegram.send_message.assert_awaited_once()
        self.assertEqual(self.telegram.send_photo.await_count, 2)
        self.assertTrue(self.cleared)


    async def test_unconfirmed_append_retries_same_input_and_id(self):
        sheet = FakeSheet()
        sheet.fail_after_append = True
        with patch.object(sheets, "get_sheet", return_value=sheet), patch.object(
            sheets, "_last_reserved_order_number", 0
        ):
            await app.process_final_text(self.message, self.state, self.telegram)
            self.assertEqual(self.data["pending_order_id"], "#6")
            self.telegram.send_message.assert_not_awaited()
            self.message.text = "Другой текст"
            await app.process_final_text(self.message, self.state, self.telegram)
            self.telegram.send_message.assert_not_awaited()
            self.message.text = "Текст"
            await app.process_final_text(self.message, self.state, self.telegram)
        self.assertEqual(len(sheet.rows), 3)
        self.telegram.send_message.assert_awaited_once()
        self.assertIn("#6", self.telegram.send_message.await_args.kwargs["text"])
        self.assertTrue(self.cleared)



class DispatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_final_updates_processed_only_once(self):
        # Actual aiogram middleware, FSM, filters, and registered handler; only
        # outgoing API calls and the spreadsheet are mocked.
        async def send(bot, method, timeout=None):
            return Message(
                message_id=200, date=datetime.now(timezone.utc),
                chat={"id": int(method.chat_id), "type": "private"}
            )

        telegram = Bot(token="123456:test-token", session=AsyncMock(side_effect=send))
        dp = Dispatcher(events_isolation=SimpleEventIsolation())
        dp.include_router(app.router)
        state = dp.fsm.get_context(bot=telegram, chat_id=101, user_id=101)
        await state.set_state(app.OrderForm.waiting_text)
        await state.update_data(work_type="конспект", pages="4", topic="Тема")

        update = Update.model_validate({
            "update_id": 1,
            "message": {
                "message_id": 1, "date": 1700000000,
                "chat": {"id": 101, "type": "private"},
                "from": {"id": 101, "is_bot": False, "first_name": "Тест"},
                "text": "Текст",
            }
        })
        sheet = FakeSheet()
        with patch.object(sheets, "get_sheet", return_value=sheet), patch.object(
            sheets, "_last_reserved_order_number", 0
        ):
            await asyncio.gather(dp.feed_update(telegram, update), dp.feed_update(telegram, update))
        self.assertEqual(len(sheet.rows), 3)
        self.assertEqual(sheet.rows[2][0], "#6")
        self.assertIsNone(await state.get_state())
        await dp.fsm.close()


if __name__ == "__main__":
    unittest.main()
