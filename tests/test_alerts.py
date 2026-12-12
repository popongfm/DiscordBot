"""Tests for the Discord error alerts (no Discord or network access needed)."""
from __future__ import annotations

import logging
import unittest
from unittest import mock

from ro_guild_bot import alerts


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class RecordingSender:
    def __init__(self, replies=None) -> None:
        self.payloads: list[dict] = []
        self.replies = list(replies or [])

    def __call__(self, payload: dict):
        self.payloads.append(payload)
        if self.replies:
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return None


def _drain(dispatcher: alerts.AlertDispatcher) -> None:
    """Send everything queued, synchronously (instead of the worker thread)."""
    while not dispatcher._queue.empty():
        text, _key = dispatcher._queue.get_nowait()
        dispatcher._send(text)
        dispatcher._queue.task_done()


def _error_record(msg: str, *args, exc: BaseException | None = None) -> logging.LogRecord:
    exc_info = None
    if exc is not None:
        try:
            raise exc
        except BaseException as caught:  # noqa: BLE001 - building a real exc_info
            exc_info = (type(caught), caught, caught.__traceback__)
    return logging.LogRecord(
        name="ro_guild_bot.bot", level=logging.ERROR, pathname=__file__, lineno=1,
        msg=msg, args=args, exc_info=exc_info,
    )


class FormatRecordTest(unittest.TestCase):
    def test_includes_message_and_traceback(self):
        text = alerts.format_record(_error_record("sync failed for %s", "Grey", exc=ValueError("boom")))
        self.assertIn("**ERROR**", text)
        self.assertIn("sync failed for Grey", text)
        self.assertIn("ValueError: boom", text)
        self.assertIn("```py", text)

    def test_long_traceback_keeps_the_end_and_fits_discord(self):
        long_error = RuntimeError("x" * 5000 + " THE-END")
        text = alerts.format_record(_error_record("failed", exc=long_error))
        self.assertLessEqual(len(text), alerts.DISCORD_MESSAGE_LIMIT)
        self.assertIn("THE-END", text)
        self.assertIn("earlier lines trimmed", text)
        self.assertTrue(text.endswith("```"))

    def test_backticks_in_error_cannot_break_the_code_block(self):
        text = alerts.format_record(_error_record("failed", exc=ValueError("a ``` b")))
        self.assertEqual(text.count("```"), 2)


class WebhookUrlTest(unittest.TestCase):
    def test_accepts_discord_webhooks(self):
        self.assertTrue(alerts.is_valid_webhook_url("https://discord.com/api/webhooks/123/abc_DEF-9"))
        self.assertTrue(alerts.is_valid_webhook_url("https://discordapp.com/api/webhooks/123/abc"))

    def test_rejects_other_urls(self):
        self.assertFalse(alerts.is_valid_webhook_url("http://discord.com/api/webhooks/123/abc"))
        self.assertFalse(alerts.is_valid_webhook_url("https://example.com/api/webhooks/123/abc"))
        self.assertFalse(alerts.is_valid_webhook_url("https://discord.com.evil.io/api/webhooks/1/a"))

    def test_missing_url_leaves_alerts_off(self):
        self.assertFalse(alerts.setup_alerts(None))
        self.assertFalse(alerts.setup_alerts("   "))
        self.assertFalse(alerts.setup_alerts("not a url"))
        alerts.notify("nothing should happen")  # no dispatcher: must be a no-op


class DispatcherTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.sender = RecordingSender()
        self.dispatcher = alerts.AlertDispatcher(sender=self.sender, clock=self.clock)
        self.handler = alerts.WebhookAlertHandler(self.dispatcher)

    def test_payload_never_pings_anyone(self):
        self.handler.emit(_error_record("@everyone broke"))
        _drain(self.dispatcher)
        self.assertEqual(self.sender.payloads[0]["allowed_mentions"], {"parse": []})

    def test_repeated_error_is_sent_once_then_summarised(self):
        for user in ("A", "B", "C"):
            self.handler.emit(_error_record("Google Sheet sync UNSUCCESSFUL for %s", user))
        _drain(self.dispatcher)
        self.assertEqual(len(self.sender.payloads), 1)

        self.clock.now += alerts.REPEAT_WINDOW_SECONDS + 1
        self.dispatcher.process_summaries()
        self.assertEqual(len(self.sender.payloads), 2)
        summary = self.sender.payloads[1]["content"]
        self.assertIn("2 more time(s)", summary)
        self.assertIn("sync UNSUCCESSFUL for A", summary)

        # After the window, the same error alerts again.
        self.handler.emit(_error_record("Google Sheet sync UNSUCCESSFUL for %s", "D"))
        _drain(self.dispatcher)
        self.assertEqual(len(self.sender.payloads), 3)

    def test_no_summary_when_error_did_not_repeat(self):
        self.handler.emit(_error_record("one-off"))
        _drain(self.dispatcher)
        self.clock.now += alerts.REPEAT_WINDOW_SECONDS + 1
        self.dispatcher.process_summaries()
        self.assertEqual(len(self.sender.payloads), 1)

    def test_rate_cap_drops_extra_alerts_and_reports_the_count(self):
        for i in range(alerts.MAX_POSTS_PER_MINUTE + 5):
            self.handler.emit(_error_record(f"distinct error {i}"))
        _drain(self.dispatcher)
        self.assertEqual(len(self.sender.payloads), alerts.MAX_POSTS_PER_MINUTE)

        self.clock.now += 61
        self.dispatcher.process_summaries()
        self.assertIn("5 alert(s) were dropped", self.sender.payloads[-1]["content"])

    def test_retries_once_when_discord_rate_limits(self):
        self.sender.replies = [1.0, None]
        with mock.patch.object(alerts.time, "sleep") as fake_sleep:
            self.handler.emit(_error_record("rate limited"))
            _drain(self.dispatcher)
        self.assertEqual(len(self.sender.payloads), 2)
        fake_sleep.assert_called_once()

    def test_send_failure_is_swallowed(self):
        self.sender.replies = [OSError("network down")]
        self.handler.emit(_error_record("failed"))
        with self.assertLogs("ro_guild_bot.alerts", level="WARNING") as logs:
            _drain(self.dispatcher)
        self.assertIn("OSError", logs.output[0])

    def test_handler_ignores_its_own_logger(self):
        record = _error_record("loop?")
        record.name = "ro_guild_bot.alerts"
        self.handler.emit(record)
        self.assertTrue(self.dispatcher._queue.empty())

    def test_worker_thread_sends_and_flushes(self):
        dispatcher = alerts.AlertDispatcher(sender=self.sender)
        dispatcher.start()
        dispatcher.submit("hello")
        dispatcher.flush(timeout=2.0)
        dispatcher.stop()
        self.assertEqual(self.sender.payloads[0]["content"], "hello")


if __name__ == "__main__":
    unittest.main()
