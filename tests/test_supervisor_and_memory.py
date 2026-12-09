"""Тести єдиного асинхронного supervisor.py та оптимізації RAM (кеш метаданих і subtag наборів)."""

import asyncio
import importlib
import inspect
from pathlib import Path

import pytest

import supervisor


def test_get_enabled_bot_specs_respects_env_and_helper_toggle(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123:main")
    monkeypatch.setenv("KB_BOT_TOKEN", "123:kb")
    monkeypatch.setenv("KB_ADMIN_IDS", "42")
    monkeypatch.setenv("CONTENT_BOT_TOKEN", "123:uploader")
    monkeypatch.setenv("CONTENT_BOT_ADMINS", "42")
    monkeypatch.setenv("ENABLE_HELPER_BOTS", "1")

    specs = {s["name"]: s for s in supervisor.get_enabled_bot_specs()}
    assert specs["main_bot"]["enabled"] is True
    assert specs["main_bot"]["critical"] is True
    assert specs["kb_bot"]["enabled"] is True
    assert specs["kb_bot"]["critical"] is False
    assert specs["uploader_bot"]["enabled"] is True
    assert specs["uploader_bot"]["critical"] is False

    # Вимкнення допоміжних ботів залишає активним лише основний бот
    monkeypatch.setenv("ENABLE_HELPER_BOTS", "0")
    specs_off = {s["name"]: s for s in supervisor.get_enabled_bot_specs()}
    assert specs_off["main_bot"]["enabled"] is True
    assert specs_off["kb_bot"]["enabled"] is False
    assert specs_off["uploader_bot"]["enabled"] is False


def test_supervise_non_critical_crash_does_not_trigger_fatal(monkeypatch):
    monkeypatch.setattr(supervisor, "MAX_CRASHES", 2)
    monkeypatch.setattr(supervisor, "CRASH_WINDOW", 60)

    attempts = 0
    fatal_called: list[str] = []

    async def flaky_helper():
        nonlocal attempts
        attempts += 1
        raise RuntimeError("boom")

    async def _run():
        stop_event = asyncio.Event()
        await supervisor._supervise_async_service(
            "uploader_bot",
            flaky_helper,
            critical=False,
            stop_event=stop_event,
            on_fatal=fatal_called.append,
            restart_delay=0.01,
        )

    asyncio.run(_run())
    assert attempts == 2
    assert fatal_called == []


def test_supervise_critical_crash_triggers_fatal(monkeypatch):
    monkeypatch.setattr(supervisor, "MAX_CRASHES", 2)
    monkeypatch.setattr(supervisor, "CRASH_WINDOW", 60)

    attempts = 0
    fatal_called: list[str] = []

    async def broken_main_bot():
        nonlocal attempts
        attempts += 1
        raise RuntimeError("critical failure")

    async def _run():
        stop_event = asyncio.Event()
        await supervisor._supervise_async_service(
            "main_bot",
            broken_main_bot,
            critical=True,
            stop_event=stop_event,
            on_fatal=fatal_called.append,
            restart_delay=0.01,
        )

    asyncio.run(_run())
    assert attempts == 2
    assert fatal_called == ["main_bot"]


def test_bot_and_kb_bot_accept_handle_signals_param():
    import bot
    import kb_bot

    assert "handle_signals" in inspect.signature(bot.main).parameters
    assert "handle_signals" in inspect.signature(kb_bot.main).parameters


def test_article_metadata_cache_returns_isolated_copies_and_classifies_targeted_solutions(tmp_path: Path):
    web_app = importlib.import_module("src.web.app")

    md = tmp_path / "sample-oil.md"
    md.write_text("# Sample Oil\n\n**Категорія:** Ефірні олії\n\nКороткий опис олії.\n", encoding="utf-8")

    m1 = web_app._get_article_metadata("ua", md, "https://example.test", "products")
    m1["markets"].append("MUTATED")
    m1["update_type"] = "mutated"

    m2 = web_app._get_article_metadata("ua", md, "https://example.test", "products")
    assert "MUTATED" not in m2["markets"]
    assert m2["update_type"] == ""
    assert m2["title"] == "Sample Oil"

    # Targeted Solutions bundles належать до підкатегорії «Здоров'я та БАДи»
    assert (
        web_app._classify_kit_subtag(
            "targeted-solutions-sleep-bundle",
            "Набір для сну doTERRA (Sleep Bundle)",
            "ua",
        )
        == "Здоров'я та БАДи"
    )
    assert (
        web_app._classify_kit_subtag(
            "targeted-solutions-immune-bundle",
            "Immune Bundle",
            "en",
        )
        == "Wellness & Supplements"
    )
