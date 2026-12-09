"""doTERRA Bot — Єдиний легковагий асинхронний ранер для Railway / Docker.

Замість запуску 4–5 окремих Python-процесів (що дублювали aiogram, pydantic,
google-genai, psycopg2 та споживали ~500 МБ RAM), запускає FastAPI (uvicorn)
та активних Telegram-ботів в ОДНОМУ процесі зі спільним asyncio event loop:

1. Запускає FastAPI-сервер (`src.web.app:app`) для /health та Mini App.
2. У тому ж event loop запускає основного бота (`bot.py`) та, за наявності
   токенів, допоміжних адмін-ботів (`kb_bot.py`, `content_uploader_bot.py`).
3. Із невеликою затримкою запускає одноразовий підпроцес `sync_content.py`
   (щоб не створювати пік RAM під час старту і повернути 100% його пам'яті ОС
   одразу після завершення синхронізації).
4. Моніторить кожен сервіс (автоперезапуск із cooldown при збої) та коректно
   обробляє SIGTERM / SIGINT для graceful shutdown.
"""

# Standard
import asyncio
import gc
import importlib
import os
import signal
import sys
import time
from typing import Awaitable, Callable

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from src.safety import redact

MAX_CRASHES = int(os.getenv("SUPERVISOR_MAX_CRASHES", "5"))
CRASH_WINDOW = int(os.getenv("SUPERVISOR_CRASH_WINDOW", "60"))
INITIAL_SYNC_DELAY_SECONDS = float(os.getenv("INITIAL_SYNC_DELAY_SECONDS", "15"))
GC_INTERVAL_SECONDS = float(os.getenv("SUPERVISOR_GC_INTERVAL_SECONDS", "600"))


def _helper_bots_enabled() -> bool:
    """Дозволяє вимкнути допоміжних ботів через ENABLE_HELPER_BOTS=0."""
    return os.getenv("ENABLE_HELPER_BOTS", "1").strip().lower() not in ("0", "false", "no")


def _skip_startup_sync() -> bool:
    """Дозволяє пропустити авто-синхронізацію при старті через SKIP_STARTUP_SYNC=1."""
    return os.getenv("SKIP_STARTUP_SYNC", "0").strip().lower() in ("1", "true", "yes")


def get_enabled_bot_specs() -> list[dict]:
    """Повертає перелік активних Telegram-ботів для запуску в спільному event loop."""
    helpers = _helper_bots_enabled()
    specs: list[dict] = [
        {
            "name": "main_bot",
            "module": "bot",
            "enabled": bool(os.getenv("BOT_TOKEN")),
            "critical": True,
        },
        {
            "name": "kb_bot",
            "module": "kb_bot",
            "enabled": helpers and bool(os.getenv("KB_BOT_TOKEN") and os.getenv("KB_ADMIN_IDS")),
            "critical": False,
        },
        {
            "name": "uploader_bot",
            "module": "content_uploader_bot",
            "enabled": helpers and bool(os.getenv("CONTENT_BOT_TOKEN") and os.getenv("CONTENT_BOT_ADMINS")),
            "critical": False,
        },
    ]
    return specs


async def _run_bot_module(module_name: str) -> None:
    """Ліниво імпортує модуль бота та запускає його main(handle_signals=False)."""
    mod = importlib.import_module(module_name)
    await mod.main(handle_signals=False)


async def _supervise_async_service(
    name: str,
    runner: Callable[[], Awaitable[None]],
    *,
    critical: bool,
    stop_event: asyncio.Event,
    on_fatal: Callable[[str], None],
    restart_delay: float = 3.0,
) -> None:
    """Наглядає за асинхронним сервісом: перезапускає при збої в межах квоти."""
    restart_history: list[float] = []

    while not stop_event.is_set():
        print(f"[supervisor] 🟢 Starting service '{name}' (in-process)...", flush=True)
        try:
            await runner()
            if stop_event.is_set():
                return
            if not critical:
                print(
                    f"[supervisor] ℹ️ Service '{name}' exited cleanly. Will not restart.",
                    flush=True,
                )
                return
            print(
                f"[supervisor] ⚠️ Critical service '{name}' exited unexpectedly.",
                flush=True,
            )
        except asyncio.CancelledError:
            return
        except Exception as e:
            if stop_event.is_set():
                return
            print(f"[supervisor] ⚠️ Service '{name}' crashed: {redact(e)}", flush=True)

        now = time.monotonic()
        restart_history = [t for t in restart_history if now - t < CRASH_WINDOW]
        restart_history.append(now)

        if len(restart_history) >= MAX_CRASHES:
            if not critical:
                print(
                    f"[supervisor] 🛑 Non-critical service '{name}' crashed {len(restart_history)} times "
                    f"in {CRASH_WINDOW}s. Disabling to keep core system running.",
                    flush=True,
                )
                return
            print(
                f"[supervisor] ❌ Critical service '{name}' crashed {len(restart_history)} times "
                f"in {CRASH_WINDOW}s. Triggering container restart.",
                flush=True,
            )
            on_fatal(name)
            return

        print(f"[supervisor] 🔄 Restarting service '{name}' in {restart_delay:.0f}s...", flush=True)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=restart_delay)
            return
        except asyncio.TimeoutError:
            pass


async def _run_delayed_initial_sync(stop_event: asyncio.Event) -> None:
    """Запускає sync_content.py як одноразовий підпроцес після старту web+bot, щоб уникнути піку RAM."""
    if _skip_startup_sync():
        print("[supervisor] ⚪ Initial content sync skipped (SKIP_STARTUP_SYNC=1).", flush=True)
        return

    if INITIAL_SYNC_DELAY_SECONDS > 0:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=INITIAL_SYNC_DELAY_SECONDS)
            return
        except asyncio.TimeoutError:
            pass

    if stop_event.is_set():
        return

    print("[supervisor] 🔄 Launching initial content sync subprocess (sync_content.py)...", flush=True)
    env = os.environ.copy()
    env.setdefault("MALLOC_ARENA_MAX", "2")
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "src/content/sync_content.py",
            env=env,
        )
        wait_task = asyncio.create_task(proc.wait())
        stop_task = asyncio.create_task(stop_event.wait())
        done, pending = await asyncio.wait(
            {wait_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for p in pending:
            p.cancel()
        if wait_task in done:
            ret = wait_task.result()
            print(f"[supervisor] ℹ️ Background initial sync finished with exit code {ret}", flush=True)
        else:
            # Отримано сигнал зупинки — коректно завершуємо підпроцес
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
    except asyncio.CancelledError:
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except Exception:
                proc.kill()
        raise
    except Exception as e:
        print(f"[supervisor] ⚠️ Failed to run initial sync: {redact(e)}", flush=True)
    finally:
        gc.collect()


async def _periodic_gc(stop_event: asyncio.Event) -> None:
    """Періодично прибирає циклічне сміття Python для стабільного низького RSS."""
    # Перша зачистка через 60с після старту, потім раз на GC_INTERVAL_SECONDS
    delay = min(60.0, GC_INTERVAL_SECONDS)
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
            return
        except asyncio.TimeoutError:
            gc.collect()
            delay = GC_INTERVAL_SECONDS


async def run_all() -> int:
    """Головна асинхронна точка входу: запускає web_api, ботів та фоновий sync в одному процесі."""
    import uvicorn

    print("[supervisor] 🚀 Starting single-process async supervisor...", flush=True)
    stop_event = asyncio.Event()
    fatal_exit = False

    port = int(os.getenv("PORT", "8000"))
    config = uvicorn.Config(
        "src.web.app:app",
        host="0.0.0.0",
        port=port,
        log_level="info",
        loop="asyncio",
        limit_concurrency=64,
    )
    server = uvicorn.Server(config)
    # Сигнали обробляємо централізовано в supervisor, щоб коректно зупинити і web, і ботів
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    def _request_shutdown(reason: str, *, fatal: bool = False) -> None:
        nonlocal fatal_exit
        if fatal:
            fatal_exit = True
        if not stop_event.is_set():
            print(f"[supervisor] 🛑 Shutdown requested ({reason})...", flush=True)
            stop_event.set()
            server.should_exit = True

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, lambda s=sig: _request_shutdown(f"signal {s.name}"))
        except (NotImplementedError, RuntimeError):
            try:
                signal.signal(sig, lambda signum, _frame: loop.call_soon_threadsafe(_request_shutdown, f"signal {signum}"))
            except Exception:
                pass

    tasks: list[asyncio.Task] = []

    async def _run_web() -> None:
        print(f"[supervisor] 🟢 Starting service 'web_api' on 0.0.0.0:{port} (in-process)...", flush=True)
        try:
            await server.serve()
            if not stop_event.is_set():
                print("[supervisor] ❌ Critical service 'web_api' exited unexpectedly.", flush=True)
                _request_shutdown("web_api exited", fatal=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[supervisor] ❌ Critical service 'web_api' crashed: {redact(e)}", flush=True)
            _request_shutdown("web_api crashed", fatal=True)

    tasks.append(asyncio.create_task(_run_web(), name="web_api"))

    for spec in get_enabled_bot_specs():
        if spec["enabled"]:
            module_name = spec["module"]
            tasks.append(
                asyncio.create_task(
                    _supervise_async_service(
                        spec["name"],
                        lambda m=module_name: _run_bot_module(m),
                        critical=spec["critical"],
                        stop_event=stop_event,
                        on_fatal=lambda svc: _request_shutdown(f"critical service {svc} failed", fatal=True),
                    ),
                    name=spec["name"],
                )
            )
        else:
            print(f"[supervisor] ⚪ Service '{spec['name']}' disabled (missing env vars or disabled)", flush=True)

    tasks.append(asyncio.create_task(_run_delayed_initial_sync(stop_event), name="initial_sync"))
    tasks.append(asyncio.create_task(_periodic_gc(stop_event), name="periodic_gc"))

    print("[supervisor] 👀 All active services started in single process.", flush=True)

    await stop_event.wait()
    server.should_exit = True

    # Скасовуємо фонові таски (web_api завершується штатно через server.should_exit = True)
    for t in tasks:
        if t.get_name() != "web_api" and not t.done():
            t.cancel()

    try:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10.0)
    except asyncio.TimeoutError:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    gc.collect()
    exit_code = 1 if fatal_exit else 0
    print(f"[supervisor] ✅ Shutdown complete (exit_code={exit_code}).", flush=True)
    return exit_code


def main() -> None:
    exit_code = asyncio.run(run_all())
    if exit_code:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
