"""
doTERRA Bot — Моніторинг трафіку та контроль лімітів використання модуля Gemini AI.

Забезпечує:
1. Детальний лог у консоль кожного запиту до AI з ідентифікацією користувача (ім'я, username, user_id, джерело).
2. Відстеження частоти запитів на рівні окремого користувача (за хвилину, годину, добу).
3. Сповіщення в консоль та користувачу, коли "пішов ліміт" (rate limit exceeded або global budget limit).
4. Інтеграцію з глобальним менеджером бюджету звернень до Gemini API (GlobalLLMBudgetManager).
"""

from __future__ import annotations

import os
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from src.safety import redact
from src.LLMProvider.budget import budget_manager, MAX_LLM_CALLS_PER_HOUR, MAX_LLM_CALLS_PER_DAY


# Ліміти запитів до Gemini AI на одного користувача (налаштовуються через .env)
AI_RATE_LIMIT_PER_MINUTE = int(os.getenv("AI_RATE_LIMIT_PER_MINUTE", "8"))
AI_RATE_LIMIT_PER_HOUR = int(os.getenv("AI_RATE_LIMIT_PER_HOUR", "40"))
AI_RATE_LIMIT_PER_DAY = int(os.getenv("AI_RATE_LIMIT_PER_DAY", "150"))

# Повідомлення для користувача, коли спрацював індивідуальний ліміт
USER_AI_RATE_LIMIT_MESSAGE_UA = (
    "⏳ Ти надсилаєш запити до AI-асистента занадто часто.\n\n"
    "Будь ласка, зачекай 1 хвилину, щоб система встигла підготувати якісну відповідь 🌿"
)
USER_AI_RATE_LIMIT_MESSAGE_EN = (
    "⏳ You are sending requests to the AI assistant too quickly.\n\n"
    "Please wait 1 minute so the system can prepare a high-quality response 🌿"
)


@dataclass
class UserTrafficRecord:
    """Запис активності та історії запитів конкретного користувача."""
    user_id: int | str
    full_name: str = ""
    username: str = ""
    minute_hits: deque[float] = field(default_factory=deque)
    hour_hits: deque[float] = field(default_factory=deque)
    day_hits: deque[float] = field(default_factory=deque)
    total_requests: int = 0
    first_seen: float = field(default_factory=time.monotonic)
    last_seen: float = field(default_factory=time.monotonic)
    warned_at: float | None = None


class AITrafficMonitor:
    """Потокобезпечний менеджер моніторингу трафіку та лімітів до модуля Gemini AI."""

    def __init__(
        self,
        rate_limit_minute: int | None = None,
        rate_limit_hour: int | None = None,
        rate_limit_day: int | None = None,
        max_global_hour: int | None = None,
        max_global_day: int | None = None,
    ) -> None:
        self._lock = Lock()
        self._users: dict[int | str, UserTrafficRecord] = {}
        self._exempt_ids: set[int] = set()

        self.rate_limit_minute = rate_limit_minute if rate_limit_minute is not None else AI_RATE_LIMIT_PER_MINUTE
        self.rate_limit_hour = rate_limit_hour if rate_limit_hour is not None else AI_RATE_LIMIT_PER_HOUR
        self.rate_limit_day = rate_limit_day if rate_limit_day is not None else AI_RATE_LIMIT_PER_DAY
        self.max_global_hour = max_global_hour if max_global_hour is not None else MAX_LLM_CALLS_PER_HOUR
        self.max_global_day = max_global_day if max_global_day is not None else MAX_LLM_CALLS_PER_DAY

        raw_admins = os.getenv("ADMIN_IDS", "")
        for part in raw_admins.split(","):
            part = part.strip()
            if part.isdigit():
                self._exempt_ids.add(int(part))

    def set_exempt_ids(self, exempt_ids: set[int]) -> None:
        with self._lock:
            self._exempt_ids = set(exempt_ids)

    def reset(self) -> None:
        """Скидає накопичену історію лічильників користувачів (корисно для тестів)."""
        with self._lock:
            self._users.clear()

    def _format_user_str(self, full_name: str, username: str | None, user_id: int | str) -> str:
        """Форматує людинозрозумілий рядок ідентифікації користувача."""
        name = (full_name or "").strip()
        uname = (username or "").strip().lstrip("@")
        uid_str = str(user_id)

        if name and uname:
            return f"{name} (@{uname}, ID: {uid_str})"
        elif name:
            return f"{name} (ID: {uid_str})"
        elif uname:
            return f"@{uname} (ID: {uid_str})"
        return f"Користувач (ID: {uid_str})"

    def _format_query_preview(self, query: str, max_len: int = 55) -> str:
        """Створює компактний безпечний попередній перегляд запиту для одного рядка консолі."""
        clean = re.sub(r"\s+", " ", redact((query or "").strip()))
        if len(clean) > max_len:
            return clean[:max_len] + "..."
        return clean or "<порожній запит>"

    def check_and_log_traffic(
        self,
        user_id: int | str,
        full_name: str = "",
        username: str | None = None,
        query: str = "",
        channel: str = "Telegram Bot",
    ) -> tuple[bool, str | None, dict[str, Any]]:
        """Перевіряє доступний ліміт користувача та виводить докладний лог у консоль.

        Returns:
            (allowed: bool, rejection_reason: str | None, stats: dict)
        """
        now = time.monotonic()
        user_label = self._format_user_str(full_name, username, user_id)
        query_preview = self._format_query_preview(query)

        # Перевірка на адміна (без лімітів)
        is_exempt = False
        try:
            if int(user_id) in self._exempt_ids:
                is_exempt = True
        except (ValueError, TypeError):
            pass

        with self._lock:
            if user_id not in self._users:
                self._users[user_id] = UserTrafficRecord(
                    user_id=user_id,
                    full_name=full_name,
                    username=username or "",
                )
            record = self._users[user_id]
            if full_name:
                record.full_name = full_name
            if username:
                record.username = username
            record.last_seen = now

            # Очищуємо ковзні вікна користувача
            while record.minute_hits and now - record.minute_hits[0] > 60:
                record.minute_hits.popleft()
            while record.hour_hits and now - record.hour_hits[0] > 3600:
                record.hour_hits.popleft()
            while record.day_hits and now - record.day_hits[0] > 86400:
                record.day_hits.popleft()

            user_min_count = len(record.minute_hits)
            user_hour_count = len(record.hour_hits)
            user_day_count = len(record.day_hits)

            # Отримуємо поточні глобальні показники бюджету Gemini
            global_stats = budget_manager.get_stats()
            global_hour_calls = global_stats["generation_calls_past_hour"]
            global_day_calls = global_stats["generation_calls_past_24h"]

            stats = {
                "user_minute": user_min_count,
                "user_hour": user_hour_count,
                "user_day": user_day_count,
                "user_total": record.total_requests + 1,
                "global_hour": global_hour_calls,
                "global_day": global_day_calls,
            }

            # 1. Перевірка: чи перевищено глобальний бюджет Gemini
            if not budget_manager.is_sync_mode() and not is_exempt:
                if global_hour_calls >= self.max_global_hour:
                    print(
                        f"[AI_TRAFFIC] 🚨 ГЛОБАЛЬНИЙ ЛІМІТ GEMINI ПЕРЕВИЩЕНО! "
                        f"Використано {global_hour_calls}/{self.max_global_hour} за годину. "
                        f"Користувач {user_label} тимчасово заблокований глобальним захистом.",
                        flush=True,
                    )
                    return False, "global_limit_hour", stats

                if global_day_calls >= self.max_global_day:
                    print(
                        f"[AI_TRAFFIC] 🚨 ГЛОБАЛЬНИЙ ДОБОВИЙ ЛІМІТ GEMINI ПЕРЕВИЩЕНО! "
                        f"Використано {global_day_calls}/{self.max_global_day} за 24г. "
                        f"Користувач {user_label} тимчасово заблокований.",
                        flush=True,
                    )
                    return False, "global_limit_day", stats

            # 2. Перевірка: чи пішов індивідуальний ліміт користувача (хвилинний)
            if not is_exempt and user_min_count >= self.rate_limit_minute:
                if record.warned_at is None or (now - record.warned_at > 60):
                    record.warned_at = now
                    print(
                        f"[AI_TRAFFIC] ⚠️ ЛІМІТ ПО ЗАПИТАХ ПІШОВ! Користувач {user_label} "
                        f"перевищив(ла) ліміт AI-запитів ({user_min_count}/{self.rate_limit_minute} за 60с)! "
                        f"Джерело: {channel} | Ввімкнено обмеження трафіку (cooldown).",
                        flush=True,
                    )
                return False, "user_limit_minute", stats

            # 3. Перевірка: чи пішов індивідуальний ліміт користувача (годинний)
            if not is_exempt and user_hour_count >= self.rate_limit_hour:
                if record.warned_at is None or (now - record.warned_at > 300):
                    record.warned_at = now
                    print(
                        f"[AI_TRAFFIC] ⚠️ ГОДИННИЙ ЛІМІТ ПО ЗАПИТАХ ПІШОВ! Користувач {user_label} "
                        f"перевищив(ла) годинний ліміт AI-запитів ({user_hour_count}/{self.rate_limit_hour} за год)! "
                        f"Джерело: {channel}.",
                        flush=True,
                    )
                return False, "user_limit_hour", stats

            # Дозволено: фіксуємо виклик у лічильниках користувача
            record.minute_hits.append(now)
            record.hour_hits.append(now)
            record.day_hits.append(now)
            record.total_requests += 1

            # Виводимо структурований лог входу людини та використання AI модуля
            admin_badge = " 👑 [ADMIN]" if is_exempt else ""
            print(
                f"[AI_TRAFFIC] 👤 Вхід користувача: {user_label}{admin_badge} | "
                f"Джерело: {channel} | "
                f"Запитів: #{len(record.minute_hits)}/{self.rate_limit_minute} (хв), "
                f"#{len(record.hour_hits)}/{self.rate_limit_hour} (год) | "
                f"Gemini навантаження: {global_hour_calls + 1}/{self.max_global_hour}/год | "
                f"Запит: \"{query_preview}\"",
                flush=True,
            )
            return True, None, stats

    def log_gemini_429(
        self,
        user_id: int | str,
        full_name: str = "",
        username: str | None = None,
        error_details: str = "",
    ) -> None:
        """Логує отримання 429 Resource Exhausted від Google Gemini API."""
        user_label = self._format_user_str(full_name, username, user_id)
        print(
            f"[AI_TRAFFIC] 🛑 429 RESOURCE EXHAUSTED від Google Gemini API! "
            f"Користувач: {user_label} | "
            f"Деталі: {redact(error_details)} | "
            f"Задіюється автоматичний retry або перемикання fallback-моделі.",
            flush=True,
        )

    def log_bot_message_rate_limit(
        self,
        user_id: int | str,
        full_name: str = "",
        username: str | None = None,
        limit: int = 8,
        window: int = 60,
    ) -> None:
        """Логує спрацювання базового RateLimitMiddleware aiogram."""
        user_label = self._format_user_str(full_name, username, user_id)
        print(
            f"[AI_TRAFFIC] ⚠️ ЛІМІТ ПОВІДОМЛЕНЬ БОТА: Користувач {user_label} "
            f"надсилає повідомлення занадто швидко (перевищено ліміт {limit} за {window}с)! "
            f"Повідомлення тимчасово відхилено.",
            flush=True,
        )


# Глобальний екземпляр
traffic_monitor = AITrafficMonitor()
