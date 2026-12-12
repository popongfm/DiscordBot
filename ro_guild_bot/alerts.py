"""Send the bot's errors and restarts to a private Discord channel.

bot-hosting.net restarts a crashed bot by itself but tells no one; the error
only stays in its console. This module forwards every ERROR/CRITICAL log line
(with its traceback) to a Discord webhook, plus a short note whenever the
process starts, so a phone notification arrives when something goes wrong.

Design goals:
- Never block the event loop: records are queued and posted by a background
  thread, using only the standard library.
- Never break the bot: a missing or bad webhook URL just turns alerts off, and
  a failed post is dropped quietly.
- Never spam: the same error repeated within REPEAT_WINDOW_SECONDS is sent
  once, followed by a single "repeated N more times" summary, and the total
  number of posts per minute is capped.

Configure with the ERROR_WEBHOOK_URL environment variable. The URL is a secret
(anyone holding it can post to the channel), so it is never logged.
"""
from __future__ import annotations

import atexit
import json
import logging
import queue
import re
import ssl
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

WEBHOOK_ENV_VAR = "ERROR_WEBHOOK_URL"
ALERT_TIMEZONE = ZoneInfo("Asia/Bangkok")

DISCORD_MESSAGE_LIMIT = 2000     # Discord's max characters in one message
MESSAGE_BUDGET = 1900            # stay a little under it
REPEAT_WINDOW_SECONDS = 600.0    # identical errors within 10 min are collapsed
MAX_POSTS_PER_MINUTE = 10        # hard cap across all alerts
QUEUE_MAX = 200                  # alerts waiting to be sent; extra ones are dropped
HTTP_TIMEOUT_SECONDS = 10.0
FLUSH_TIMEOUT_SECONDS = 5.0      # how long shutdown waits for pending alerts

_WEBHOOK_URL_RE = re.compile(
    r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/\d+/[\w-]+/?$"
)

# Sends one JSON payload. Returns None on success, or seconds to wait when
# Discord answers 429 (rate limited). Raises on any other failure.
Sender = Callable[[dict], "float | None"]


def is_valid_webhook_url(url: str) -> bool:
    return bool(_WEBHOOK_URL_RE.match(url.strip()))


def _now_text() -> str:
    return datetime.now(ALERT_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S (GMT+7)")


def _fence_safe(text: str) -> str:
    # A stray ``` would close our code block early.
    return text.replace("```", "'''")


def _trim_tail(text: str, limit: int) -> str:
    """Keep the end of a traceback: the last frames and the error line matter most."""
    if len(text) <= limit:
        return text
    marker = "...(earlier lines trimmed)\n"
    return marker + text[-(limit - len(marker)):]


def format_record(record: logging.LogRecord) -> str:
    """Build the Discord message for one log record, within Discord's limit."""
    icon = "🔴" if record.levelno >= logging.CRITICAL else "🟠"
    header = f"{icon} **{record.levelname}** · `{record.name}` · {_now_text()}"
    try:
        message = record.getMessage()
    except Exception:  # a bad %-format must never break alerting
        message = str(record.msg)
    message = message.strip()
    if len(message) > 500:
        message = message[:497] + "..."

    tb = ""
    if record.exc_info and record.exc_info[0] is not None:
        tb = "".join(traceback.format_exception(*record.exc_info)).strip()
    elif record.exc_text:
        tb = record.exc_text.strip()

    text = f"{header}\n{message}"
    if tb:
        room = MESSAGE_BUDGET - len(text) - len("\n```py\n\n```")
        if room > 200:
            text += f"\n```py\n{_trim_tail(_fence_safe(tb), room)}\n```"
    return text[:DISCORD_MESSAGE_LIMIT]


def fingerprint(record: logging.LogRecord) -> str:
    """Errors that are 'the same problem' share a fingerprint.

    Uses the unformatted message template, so "sync failed for user A" and
    "sync failed for user B" count as one problem when Sheets is down.
    """
    exc_type = ""
    if record.exc_info and record.exc_info[0] is not None:
        exc_type = record.exc_info[0].__name__
    return f"{record.name}|{record.msg}|{exc_type}"


@dataclass
class _RepeatState:
    first_seen: float
    suppressed: int = 0
    sample: str = ""  # short description used in the summary line


@dataclass
class AlertDispatcher:
    """Queues alerts and posts them from one background thread."""

    sender: Sender
    clock: Callable[[], float] = time.monotonic
    repeat_window: float = REPEAT_WINDOW_SECONDS
    max_per_minute: int = MAX_POSTS_PER_MINUTE
    _queue: "queue.Queue[tuple[str, str | None]]" = field(init=False)
    _repeats: dict = field(init=False, default_factory=dict)
    _sent_times: deque = field(init=False, default_factory=deque)
    _dropped: int = field(init=False, default=0)
    _lock: threading.Lock = field(init=False, default_factory=threading.Lock)
    _thread: threading.Thread | None = field(init=False, default=None)
    _stopping: threading.Event = field(init=False, default_factory=threading.Event)

    def __post_init__(self) -> None:
        self._queue = queue.Queue(maxsize=QUEUE_MAX)

    # --- producer side (any thread, never blocks) ------------------------
    def submit(self, text: str, key: str | None = None, sample: str | None = None) -> None:
        """Queue one alert. `key` enables repeat-collapsing; None always sends.

        `sample` is the short line quoted in a later "repeated N times" summary.
        """
        if key is not None and not self._admit_repeat(key, sample or text):
            return
        try:
            self._queue.put_nowait((text, key))
        except queue.Full:
            with self._lock:
                self._dropped += 1

    def _admit_repeat(self, key: str, sample: str) -> bool:
        now = self.clock()
        with self._lock:
            state = self._repeats.get(key)
            if state is not None and now - state.first_seen < self.repeat_window:
                state.suppressed += 1
                return False
            first_line = sample.strip().split("\n", 1)[0]
            self._repeats[key] = _RepeatState(first_seen=now, sample=first_line[:150])
            return True

    # --- consumer side (background thread) -------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._worker, name="error-alerts", daemon=True)
        self._thread.start()

    def flush(self, timeout: float = FLUSH_TIMEOUT_SECONDS) -> None:
        """Wait (briefly) for queued alerts to go out, e.g. right before exit."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.05)

    def stop(self) -> None:
        self.flush()
        self._stopping.set()

    def _worker(self) -> None:
        while not self._stopping.is_set():
            try:
                text, _key = self._queue.get(timeout=5.0)
            except queue.Empty:
                self.process_summaries()
                continue
            except Exception:  # keep the worker alive no matter what
                continue
            try:
                self._send(text)
            finally:
                self._queue.task_done()
            self.process_summaries()

    def process_summaries(self) -> None:
        """Send 'repeated N more times' once a collapsed error's window closes."""
        now = self.clock()
        due: list[str] = []
        with self._lock:
            for key, state in list(self._repeats.items()):
                if now - state.first_seen < self.repeat_window:
                    continue
                if state.suppressed:
                    minutes = round(self.repeat_window / 60)
                    due.append(
                        f"🔁 This error happened **{state.suppressed} more time(s)** "
                        f"in the {minutes} minutes after its first alert:\n> {state.sample}"
                    )
                del self._repeats[key]
            if self._dropped:
                due.append(f"⚠️ {self._dropped} alert(s) were dropped because too many arrived at once. Check the console log.")
                self._dropped = 0
        for text in due:
            self._send(text)

    def _send(self, text: str) -> None:
        if not self._take_rate_slot():
            with self._lock:
                self._dropped += 1
            return
        payload = {
            "content": text[:DISCORD_MESSAGE_LIMIT],
            "allowed_mentions": {"parse": []},  # an error text can never ping @everyone
        }
        for _attempt in range(2):
            try:
                wait = self.sender(payload)
            except Exception as exc:
                # Log at WARNING so this never loops back into the ERROR handler.
                logger.warning("Could not send an error alert to Discord: %s", type(exc).__name__)
                return
            if wait is None:
                return
            time.sleep(min(max(wait, 0.5), 30.0))

    def _take_rate_slot(self) -> bool:
        now = self.clock()
        while self._sent_times and now - self._sent_times[0] >= 60.0:
            self._sent_times.popleft()
        if len(self._sent_times) >= self.max_per_minute:
            return False
        self._sent_times.append(now)
        return True


class WebhookAlertHandler(logging.Handler):
    """logging.Handler that forwards ERROR+ records to an AlertDispatcher."""

    def __init__(self, dispatcher: AlertDispatcher, level: int = logging.ERROR):
        super().__init__(level=level)
        self.dispatcher = dispatcher

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == __name__:  # never alert about alerting
            return
        try:
            self.dispatcher.submit(
                format_record(record), key=fingerprint(record), sample=record.getMessage()
            )
        except Exception:
            self.handleError(record)


def _make_ssl_context() -> ssl.SSLContext:
    try:
        import certifi  # already a dependency of the bot; some hosts lack CA certs

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def make_webhook_sender(url: str) -> Sender:
    context = _make_ssl_context()
    target = url.strip()

    def send(payload: dict) -> float | None:
        request = urllib.request.Request(
            target,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                # Discord's edge rejects the default Python-urllib agent.
                "User-Agent": "ro_guild_bot-alerts (python urllib, 1.0)",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS, context=context):
                return None
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                try:
                    return float(json.loads(exc.read() or b"{}").get("retry_after", 2.0))
                except Exception:
                    return 2.0
            raise

    return send


# --- Module-level wiring used by bot.py ------------------------------------
_dispatcher: AlertDispatcher | None = None


def setup_alerts(webhook_url: str | None) -> bool:
    """Attach the webhook handler to the root logger. Safe to call once at startup.

    Returns True when alerts are on. A missing or malformed URL leaves them off
    and the bot runs exactly as before.
    """
    global _dispatcher
    if _dispatcher is not None:
        return True
    if not webhook_url or not webhook_url.strip():
        logger.info("Error alerts are off: %s is not set.", WEBHOOK_ENV_VAR)
        return False
    if not is_valid_webhook_url(webhook_url):
        logger.warning(
            "Error alerts are off: %s does not look like a Discord webhook URL.", WEBHOOK_ENV_VAR
        )
        return False

    dispatcher = AlertDispatcher(sender=make_webhook_sender(webhook_url))
    dispatcher.start()
    logging.getLogger().addHandler(WebhookAlertHandler(dispatcher))
    atexit.register(dispatcher.stop)
    _dispatcher = dispatcher
    logger.info("Error alerts are on: errors will be posted to the Discord webhook.")
    return True


def notify(text: str, key: str | None = None) -> None:
    """Post a plain status note (start, online, startup trouble). No-op when alerts are off."""
    if _dispatcher is not None:
        _dispatcher.submit(f"{text}\n-# {_now_text()}", key=key, sample=text)


def flush(timeout: float = FLUSH_TIMEOUT_SECONDS) -> None:
    if _dispatcher is not None:
        _dispatcher.flush(timeout)
