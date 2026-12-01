"""Тести для модуля моніторингу трафіку та лімітів Gemini AI (AITrafficMonitor)."""

from unittest.mock import patch
import pytest

from src.agent.traffic_monitor import (
    AITrafficMonitor,
    traffic_monitor,
    USER_AI_RATE_LIMIT_MESSAGE_UA,
    USER_AI_RATE_LIMIT_MESSAGE_EN,
)


def test_traffic_monitor_normal_user_entry(capsys):
    monitor = AITrafficMonitor()
    allowed, reason, stats = monitor.check_and_log_traffic(
        user_id=12345,
        full_name="Олена Бадовська",
        username="ElenaBadovska",
        query="Що можна взяти для гарного сну?",
        channel="Telegram (private)",
    )
    assert allowed is True
    assert reason is None
    assert stats["user_minute"] == 0  # було 0 до цього виклику
    assert stats["user_total"] == 1

    captured = capsys.readouterr().out
    assert "[AI_TRAFFIC] 👤 Вхід користувача: Олена Бадовська (@ElenaBadovska, ID: 12345)" in captured
    assert "Telegram (private)" in captured
    assert "Що можна взяти для гарного сну?" in captured


def test_traffic_monitor_user_rate_limit_triggered(capsys):
    monitor = AITrafficMonitor(rate_limit_minute=3)

    # Перші 3 запити дозволені
    for i in range(3):
        allowed, reason, _ = monitor.check_and_log_traffic(
            user_id=55555,
            full_name="Тестовий Користувач",
            username="test_user",
            query=f"Запит {i}",
        )
        assert allowed is True
        assert reason is None

    # 4-й запит має спрацювати як перевищення ліміту ("пішов ліміт")
    allowed, reason, stats = monitor.check_and_log_traffic(
        user_id=55555,
        full_name="Тестовий Користувач",
        username="test_user",
        query="Запит 4",
    )
    assert allowed is False
    assert reason == "user_limit_minute"

    captured = capsys.readouterr().out
    assert "[AI_TRAFFIC] ⚠️ ЛІМІТ ПО ЗАПИТАХ ПІШОВ!" in captured
    assert "Тестовий Користувач (@test_user, ID: 55555)" in captured
    assert "перевищив(ла) ліміт AI-запитів" in captured


def test_traffic_monitor_admin_bypass(capsys):
    monitor = AITrafficMonitor(rate_limit_minute=2)
    monitor.set_exempt_ids({777})

    for i in range(5):
        allowed, reason, _ = monitor.check_and_log_traffic(
            user_id=777,
            full_name="Адмін",
            username="admin_user",
            query=f"Адмінський запит {i}",
        )
        assert allowed is True
        assert reason is None

    captured = capsys.readouterr().out
    assert "👑 [ADMIN]" in captured


def test_traffic_monitor_global_gemini_limit(capsys):
    monitor = AITrafficMonitor(max_global_hour=2)
    mock_global_stats = {
        "generation_calls_past_hour": 3,
        "generation_calls_past_24h": 5,
    }

    with patch("src.agent.traffic_monitor.budget_manager.get_stats", return_value=mock_global_stats):
        allowed, reason, _ = monitor.check_and_log_traffic(
            user_id=999,
            full_name="Звичайний юзер",
            username=None,
            query="Чи є ліміт?",
        )
        assert allowed is False
        assert reason == "global_limit_hour"

    captured = capsys.readouterr().out
    assert "[AI_TRAFFIC] 🚨 ГЛОБАЛЬНИЙ ЛІМІТ GEMINI ПЕРЕВИЩЕНО!" in captured


def test_traffic_monitor_gemini_429_logging(capsys):
    monitor = AITrafficMonitor()
    monitor.log_gemini_429(
        user_id=888,
        full_name="Олена",
        username="elena",
        error_details="RESOURCE_EXHAUSTED: quota exceeded for model",
    )
    captured = capsys.readouterr().out
    assert "[AI_TRAFFIC] 🛑 429 RESOURCE EXHAUSTED від Google Gemini API!" in captured
    assert "Олена (@elena, ID: 888)" in captured


def test_traffic_monitor_bot_message_rate_limit_logging(capsys):
    monitor = AITrafficMonitor()
    monitor.log_bot_message_rate_limit(
        user_id=333,
        full_name="Спамер",
        username="spammer",
        limit=8,
        window=60,
    )
    captured = capsys.readouterr().out
    assert "[AI_TRAFFIC] ⚠️ ЛІМІТ ПОВІДОМЛЕНЬ БОТА: Користувач Спамер (@spammer, ID: 333)" in captured


def test_traffic_monitor_logs_limit_on_fresh_vm_low_monotonic_uptime(capsys):
    """Регресія CI: на щойно запущеній VM time.monotonic() < 60с — перше попередження все одно має логуватися."""
    monitor = AITrafficMonitor(rate_limit_minute=2)
    with patch("src.agent.traffic_monitor.time.monotonic", return_value=15.0):
        assert monitor.check_and_log_traffic(user_id=444, full_name="Юзер", query="1")[0] is True
        assert monitor.check_and_log_traffic(user_id=444, full_name="Юзер", query="2")[0] is True
        allowed, reason, _ = monitor.check_and_log_traffic(user_id=444, full_name="Юзер", query="3")
        assert allowed is False
        assert reason == "user_limit_minute"

    captured = capsys.readouterr().out
    assert "[AI_TRAFFIC] ⚠️ ЛІМІТ ПО ЗАПИТАХ ПІШОВ!" in captured
