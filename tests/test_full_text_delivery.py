import os
import unittest
from html import unescape
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

# bot.py validates its configuration at import time. These values are fake;
# all Telegram and Sheets calls in the tests below are mocked.
with patch.dict(os.environ, {"BOT_TOKEN": "test-token", "MODERATOR_GROUP_ID": "-100123"}):
    import bot
    import sheets


class FullTextDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.state = AsyncMock()
        self.state.get_data.return_value = {
            "work_type": "конспект",
            "pages": "3",
            "topic": "Тема <тест>",
            "handwriting_photo": "handwriting-file",
        }
        self.telegram = AsyncMock()
        self.telegram.send_message.return_value = SimpleNamespace(message_id=55)
        self.message = SimpleNamespace(
            from_user=SimpleNamespace(id=123, full_name="Имя <пользователя>", username=None),
            chat=SimpleNamespace(id=123),
            message_id=77,
            text=None,
            photo=None,
            document=None,
            send_copy=AsyncMock(),
            answer=AsyncMock(),
        )
        next_id_patch = patch.object(bot, "get_next_order_id", return_value="#42")
        self.next_id = next_id_patch.start()
        self.addCleanup(next_id_patch.stop)
        save_patch = patch.object(bot, "add_order_to_sheet", return_value=True)
        self.save = save_patch.start()
        self.addCleanup(save_patch.stop)

    async def test_short_text_is_complete_in_summary(self):
        text = "<не HTML> & " + "a" * 88
        self.assertEqual(len(text), 100)
        self.message.text = text
        await bot.process_final_text(self.message, self.state, self.telegram)
        summary = self.telegram.send_message.await_args.kwargs["text"]
        self.assertIn("&lt;не HTML&gt; &amp;", summary)
        self.assertIn("&lt;пользователя&gt;", summary)
        self.assertIn("&lt;тест&gt;", summary)
        self.assertIn(text, unescape(summary))
        self.assertNotIn("полный текст — отдельным", summary)
        self.telegram.copy_message.assert_not_awaited()
        self.save.assert_called_once()
        self.assertEqual(self.save.call_args.kwargs["text_preview"], text)
        self.message.answer.assert_awaited_once()
        self.assertIn("принята", self.message.answer.await_args.args[0])
        self.state.clear.assert_awaited_once()

    async def test_long_text_is_copied_as_reply_to_summary(self):
        self.message.text = "x" * 101
        await bot.process_final_text(self.message, self.state, self.telegram)
        summary = self.telegram.send_message.await_args.kwargs["text"]
        self.assertIn("x" * 100 + "...", summary)
        self.assertIn("полный текст — отдельным", summary)
        self.telegram.copy_message.assert_awaited_once_with(
            chat_id=-100123, from_chat_id=123, message_id=77, reply_to_message_id=55
        )
        self.telegram.send_photo.assert_awaited_once_with(
            chat_id=-100123, photo="handwriting-file",
            caption="✍️ Почерк (Заявка #42)", reply_to_message_id=55,
        )
        self.message.send_copy.assert_not_awaited()
        self.assertEqual(self.save.call_args.kwargs["text_preview"], self.message.text)
        self.message.answer.assert_awaited_once()
        self.assertIn("принята", self.message.answer.await_args.args[0])

    async def test_maximum_length_text_passes_by_message_id_not_reserialized(self):
        self.message.text = "<x>&" * 1024
        self.assertEqual(len(self.message.text), 4096)
        await bot.process_final_text(self.message, self.state, self.telegram)
        self.telegram.copy_message.assert_awaited_once_with(
            chat_id=-100123, from_chat_id=123, message_id=77, reply_to_message_id=55
        )
        self.assertEqual(self.save.call_args.kwargs["text_preview"], self.message.text)
        summary = self.telegram.send_message.await_args.kwargs["text"]
        self.assertLess(len(summary), 4096)
        self.assertIn("&lt;x&gt;&amp;", summary)
        self.assertNotIn("<x>", summary)
        self.assertIn("принята", self.message.answer.await_args.args[0])

    async def test_photo_delivery_remains_unchanged(self):
        self.message.photo = [SimpleNamespace(file_id="photo-file")]
        await bot.process_final_text(self.message, self.state, self.telegram)
        self.message.send_copy.assert_awaited_once_with(chat_id=-100123, reply_to_message_id=55)
        self.telegram.copy_message.assert_not_awaited()
        self.assertEqual(self.save.call_args.kwargs["text_preview"], "[Фото текста]")

    async def test_document_delivery_remains_unchanged(self):
        self.message.document = SimpleNamespace(file_name="a<&>.txt")
        await bot.process_final_text(self.message, self.state, self.telegram)
        self.message.send_copy.assert_awaited_once_with(chat_id=-100123, reply_to_message_id=55)
        self.telegram.copy_message.assert_not_awaited()
        summary = self.telegram.send_message.await_args.kwargs["text"]
        self.assertIn("a&lt;&amp;&gt;.txt", summary)
        self.assertEqual(self.save.call_args.kwargs["text_preview"], "[Файл: a<&>.txt]")

    async def test_copy_failure_does_not_confirm_order(self):
        self.message.text = "x" * 101
        self.telegram.copy_message.side_effect = RuntimeError("delivery failed")
        with self.assertLogs(level="ERROR"):
            await bot.process_final_text(self.message, self.state, self.telegram)
        self.message.answer.assert_awaited_once()
        self.assertIn("ошибка", self.message.answer.await_args.args[0])
        self.assertNotIn("принята", self.message.answer.await_args.args[0])
        self.state.clear.assert_awaited_once()

    def test_sheets_continues_to_store_the_documented_preview(self):
        worksheet = Mock()
        text = "a" * 4000
        with patch.object(sheets, "get_sheet", return_value=worksheet):
            self.assertTrue(sheets.add_order_to_sheet("#42", 123, "Имя", None, "конспект", "3", "Тема", text))
        row = worksheet.append_row.call_args.args[0]
        self.assertEqual(row[-1], text[:200])


if __name__ == "__main__":
    unittest.main()
