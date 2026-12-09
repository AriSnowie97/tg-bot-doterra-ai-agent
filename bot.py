# Standard
import os
import asyncio
import re
import time
import html
from typing import Any
# Special
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import BaseFilter, Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery, WebAppInfo, MenuButtonWebApp, BotCommand
from aiogram.enums import ChatAction, ChatType, MessageEntityType
# Local
from src.agent import generate_response, detect_is_english, extract_product_links
from src.agent.specialist import (
    has_chronic_condition,
    is_emergency,
    is_crisis,
    GROUP_CHRONIC_REPLY,
    EN_GROUP_CHRONIC_REPLY,
    PRIVATE_CHRONIC_INTRO,
)
from src.publisher import publish_channel_post, generate_post_content, publish_post_text
from src.agent.post_prompt import TOPIC_CATEGORIES, TOPIC_SEEDS
from src.scheduler import setup_scheduler
from src.storage.feedback import ensure_feedback_table, save_vote, get_vote_counts
from src.storage.user_memory import ensure_user_memory_table
from src.storage.content_plan import (
    ensure_content_plan_table,
    add_plan_item,
    list_plan_items,
    delete_plan_item,
    clear_plan,
    get_autopost_mode,
    set_autopost_mode,
)
from src.memory_handlers import register_memory_handlers, load_profile, remember_from_message, wipe_user_memory
from src.security_log import log_security_event, message_fields
from handlers.states import AskStates, ScreeningStates, PostAdminStates
from src.content.sync_content import run_sync
from src.middleware import RateLimitMiddleware, CallbackRateLimitMiddleware, UserSerialMiddleware
from src.agent.traffic_monitor import (
    traffic_monitor,
    USER_AI_RATE_LIMIT_MESSAGE_UA,
    USER_AI_RATE_LIMIT_MESSAGE_EN,
)
from src.LLMProvider.budget import BUDGET_EXCEEDED_MESSAGE, BudgetExceededError
from src.safety import (
    redact,
    safe_error,
    append_and_format_dialogue,
    sanitize_ai_response_text,
    get_kyiv_time_of_day,
    strip_redundant_greetings,
    UNSUPPORTED_CONTENT_REPLY,
)
from src.stickers import (
    load_stickers,
    get_or_load_sticker,
    get_welcome_sticker,
    get_farewell_sticker,
    should_accompany_with_sticker,
    classify_casual_interaction,
    is_greeting,
    is_farewell,
    is_conversation_closer,
    get_closer_reply,
    should_reply_to_user_sticker,
    detect_sticker_emojis_for_text,
    PROB_CASUAL,
    STICKER_SET_NAME,
)
import random


# Loading variables from a dotenv file
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")

def _get_channel_id() -> str:
    """Отримує актуальний CHANNEL_ID із змінних середовища."""
    return (os.getenv("CHANNEL_ID") or "").strip()


# ID адміністраторів бота, які можуть викликати /post вручну.
# Заповни своїм Telegram user_id (отримати через @userinfobot).
ADMIN_IDS: set[int] = {
    int(uid) for uid in os.getenv("ADMIN_IDS", "").split(",") if uid.strip().isdigit()
}
traffic_monitor.set_exempt_ids(ADMIN_IDS)


class AdminFilter(BaseFilter):
    """Пропускає лише адмінів. Порожній ADMIN_IDS = доступу немає ні в кого."""

    async def __call__(self, message: Message) -> bool:
        return bool(message.from_user) and message.from_user.id in ADMIN_IDS

class OtherBotCommandFilterMiddleware(BaseMiddleware):
    """Ігнорує будь-які команди, адресовані іншим ботам (/command@other_bot)."""

    async def __call__(
        self,
        handler: Any,
        event: Message,
        data: dict[str, Any],
    ) -> Any:
        text = (event.text or event.caption or "").strip()
        if text.startswith("/"):
            first_token = text.split()[0]
            if "@" in first_token:
                target_bot = first_token.split("@", 1)[1].strip().lower()
                my_username = (_BOT_USERNAME or "").lower()
                if not my_username:
                    bot_obj = data.get("bot") or event.bot
                    if bot_obj:
                        try:
                            me = await bot_obj.get_me()
                            my_username = (me.username or "").lower()
                        except Exception:
                            pass
                if my_username and target_bot != my_username:
                    # Команда адресована іншому боту в чаті — повністю ігноруємо
                    return None

        return await handler(event, data)


# Creating a dispatcher
dp = Dispatcher(storage=MemoryStorage())
# Відсіюємо команди для інших ботів (/start@other_bot) у групах та чатах
dp.message.outer_middleware(OtherBotCommandFilterMiddleware())
# Ліміт частоти/довжини — лише для повідомлень, які бот реально обробить (адміни без ліміту).
# Звичайні розмови в групі не зараховуються. _is_addressed визначена нижче — викликається пізно.
dp.message.outer_middleware(
    RateLimitMiddleware(
        exempt_ids=ADMIN_IDS,
        should_limit=lambda m: _is_addressed(m) or (m.text or "").startswith("/"),
    )
)
dp.callback_query.outer_middleware(CallbackRateLimitMiddleware(exempt_ids=ADMIN_IDS))
# Повідомлення одного користувача в одному чаті обробляються по черзі (FSM без гонок).
# Довгі адмін-команди не блокують решту його повідомлень.
dp.message.outer_middleware(UserSerialMiddleware(exempt_commands=("post", "plan", "sync_db", "sync_catalog")))

# Пам'ять про користувача: /memory, /forget, кнопки згоди (має реєструватися до fallback-хендлерів команд)
register_memory_handlers(dp)

# Кеш username бота — заповнюється при старті
_BOT_USERNAME: str = os.getenv("BOT_USERNAME", "doterra_ua_assistant_bot")


async def _keep_typing(
    bot: Bot,
    chat_id: int,
    stop_event: asyncio.Event,
    message_thread_id: int | None = None,
) -> None:
    """Підтримує індикатор 'пише...' у шапці чату або теми форуму поки не встановлено stop_event.

    Telegram автоматично гасить typing через ~5 сек — тому оновлюємо його кожні 2.5–3 сек.
    Підтримує message_thread_id для тем/топіків у супергрупах (forum topics).
    """
    while not stop_event.is_set():
        try:
            if message_thread_id:
                try:
                    await bot.send_chat_action(
                        chat_id=chat_id,
                        action=ChatAction.TYPING,
                        message_thread_id=message_thread_id,
                    )
                except Exception:
                    # Якщо топік не підтримує або повернув помилку — пробуємо без message_thread_id
                    await bot.send_chat_action(
                        chat_id=chat_id,
                        action=ChatAction.TYPING,
                    )
            else:
                await bot.send_chat_action(
                    chat_id=chat_id,
                    action=ChatAction.TYPING,
                )
        except Exception:
            # Захист від зупинки фонового таску при короткочасних помилках мережі Telegram
            pass

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=2.5)
            break
        except asyncio.TimeoutError:
            pass


def _feedback_keyboard(message_id: int, chat_id: int, likes: int = 0, dislikes: int = 0) -> InlineKeyboardMarkup:
    """Повертає inline-клавіатуру з кнопками 👍/👎 і лічильниками."""
    like_label    = f"👍 {likes}"    if likes    else "👍"
    dislike_label = f"👎 {dislikes}" if dislikes else "👎"
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=like_label,
            callback_data=f"fb:like:{message_id}:{chat_id}"
        ),
        InlineKeyboardButton(
            text=dislike_label,
            callback_data=f"fb:dislike:{message_id}:{chat_id}"
        ),
    ]])


TELEGRAM_MESSAGE_LIMIT = 4096

# Після червоного прапора режим тримається, поки людина просить підібрати олію (до 24 годин або /start).
RED_FLAG_TTL_SECONDS = 24 * 60 * 60
_OIL_REQUEST_REGEX = re.compile(
    r"\bолі\w*|\bмасл\w*|\bпідбер\w*|\bпідібр\w*|\bпорад\w*|\bдопоможе\w*|\bщо\s+взяти\b|\bяк\w*\s+олі",
    re.IGNORECASE,
)


def _split_message(text: str, limit: int = TELEGRAM_MESSAGE_LIMIT - 96) -> list[str]:
    """Ділить довгий текст на частини ≤ limit символів, по можливості по абзацах, рядках або пробілах."""
    text = text.strip()
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    while len(text) > limit:
        cut = max(text.rfind("\n\n", 0, limit), text.rfind("\n", 0, limit), text.rfind(" ", 0, limit))
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        chunks.append(text)
    return chunks


async def _send_emotion_sticker(message: Message, getter, *args) -> None:
    """Надсилає стікер, що відповідає емоції реплiки (привітання, подяка, прощання), з імовірністю PROB_CASUAL.

    Ніколи не викликається для скарг на здоров'я, червоних прапорів та інформаційних відповідей.
    """
    if random.random() >= PROB_CASUAL:
        return
    try:
        sticker_id = await getter(message.bot, *args)
        if sticker_id:
            await message.reply_sticker(sticker_id)
    except Exception as e:
        print(f"[bot] Sticker error: {redact(e)}")


def _make_app_direct_link(url: str) -> str:
    """Генерує пряме посилання Telegram Mini App (t.me/.../app?startapp=...) для відкриття всередині Telegram у групах."""
    if url.startswith("https://t.me/"):
        return url

    bot_user = (_BOT_USERNAME or os.getenv("BOT_USERNAME", "doterra_ua_assistant_bot")).strip().lstrip("@")
    app_name = os.getenv("MINI_APP_NAME", "app").strip()
    if not bot_user:
        return url

    if "#/article/" in url:
        slug = url.split("#/article/")[-1].strip("/")
        # startapp підтримує латиницю, цифри, дефіс, підкреслення (до 64 символів)
        safe_param = re.sub(r"[^a-zA-Z0-9_-]", "_", f"article_{slug}")[:64]
        return f"https://t.me/{bot_user}/{app_name}?startapp={safe_param}"

    if "#/chat" in url:
        return f"https://t.me/{bot_user}/{app_name}?startapp=chat"
    if "#/articles" in url:
        return f"https://t.me/{bot_user}/{app_name}?startapp=articles"
    if "#/contacts" in url:
        return f"https://t.me/{bot_user}/{app_name}?startapp=contacts"

    return f"https://t.me/{bot_user}/{app_name}"


def _open_app_button(text: str, url: str, chat_type: str | None) -> InlineKeyboardButton:
    """Кнопка відкриття Mini App: web_app у приваті, direct-посилання t.me у групах для відкриття всередині Telegram."""
    if chat_type == ChatType.PRIVATE:
        return InlineKeyboardButton(text=text, web_app=WebAppInfo(url=url))
    return InlineKeyboardButton(text=text, url=_make_app_direct_link(url))


GROUP_CHAT_TYPES = (ChatType.GROUP, ChatType.SUPERGROUP)

# Пряме звернення до Наталії Котелянської та посилання на Telegram-канал (екосистема)
SPECIALIST_DM_URL = "https://t.me/nkotelianska"
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/nkotelianskablog").strip()

# Параметр deep link для переходу з групи в особисті повідомлення з ботом: t.me/<bot>?start=chronic
CHRONIC_START_PAYLOAD = "chronic"
CHANNEL_START_PAYLOAD = "from_channel"


async def _redirect_chronic_in_group(message: Message, text: str) -> bool:
    """У групових чатах хронічні захворювання не обговорюються публічно.

    Людину скеровують в особисті повідомлення (щоб вона описала проблему, а за червоних прапорів
    її перенаправили до Наталії) або одразу на консультацію до Наталії Котелянської.
    Невідкладні та кризові повідомлення сюди не потрапляють — їх обробляє generate_response.

    Повертає True, якщо повідомлення оброблено (відповідь надіслано).
    """
    if message.chat.type not in GROUP_CHAT_TYPES:
        return False
    if is_emergency(text) or is_crisis(text) or not has_chronic_condition(text):
        return False

    is_en = detect_is_english(text)
    rows: list[list[InlineKeyboardButton]] = []
    if _BOT_USERNAME:
        rows.append([InlineKeyboardButton(
            text="💬 Continue in private chat" if is_en else "💬 Продовжити в особистих повідомленнях",
            url=f"https://t.me/{_BOT_USERNAME}?start={CHRONIC_START_PAYLOAD}",
        )])
    rows.append([InlineKeyboardButton(
        text="👩‍⚕️ Consultation with Natalia" if is_en else "👩‍⚕️ Консультація Наталії",
        url=SPECIALIST_DM_URL,
    )])

    await message.reply(
        EN_GROUP_CHRONIC_REPLY if is_en else GROUP_CHRONIC_REPLY,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    return True


async def _reply_with_feedback(message: Message, text: str, sticker_id: str | None = None) -> None:
    """Надсилає reply з текстом відповіді і кнопками 👍/👎 та посиланнями на гайди."""
    webapp_url = os.getenv("WEBAPP_URL", "https://tg-bot-doterra-ai-agent-production.up.railway.app/app/")
    
    # Витягуємо посилання на продукти (з маркдауну або автоматично з каталогу)
    links = extract_product_links(text)
    
    # Замінюємо [Текст](slug) просто на Текст
    pattern = r'\[([^\]]+)\]\(([^)]+)\)'
    clean_text = re.sub(pattern, r'\1', text)
    clean_text = re.sub(r'https?://(?:www\.)?doterra\.com[^\s\)]*', '', clean_text).strip()
    clean_text = clean_text.replace("🪨", "🌿").replace("🫂", "🌿").replace("🗿", "")
    clean_text = re.sub(r'\b(я\s+—\s+віртуальний\s+гід|я\s+віртуальний\s+гід|віртуальний\s+гід-помічник|гід-помічник|віртуальний\s+гід|твій\s+гід|ваш\s+гід)\b', 'помічниця', clean_text, flags=re.IGNORECASE)
    clean_text = sanitize_ai_response_text(clean_text)
    
    parts = _split_message(clean_text)
    sent = await message.reply(parts[0])
    for part in parts[1:]:
        sent = await message.answer(part)
    keyboard = _feedback_keyboard(sent.message_id, sent.chat.id)
    
    if links:
        seen_slugs = set()
        for link_text, slug in links:
            slug = slug.strip()
            # Повністю блокуємо зовнішні посилання на сайт doterra.com
            if "doterra.com" in slug.lower():
                continue
            clean_slug = slug.lstrip("#/").replace("article/", "")
            if clean_slug not in seen_slugs:
                seen_slugs.add(clean_slug)
                btn_label = link_text if link_text.startswith("📖") else f"📖 {link_text}"
                if slug.startswith("http://") or slug.startswith("https://"):
                    # Авторитетні наукові дослідження (PubMed тощо) відкриваємо як URL
                    keyboard.inline_keyboard.insert(0, [
                        InlineKeyboardButton(text=btn_label, url=slug)
                    ])
                else:
                    # Внутрішні статті довідника відкриваємо в Telegram Mini App
                    keyboard.inline_keyboard.insert(0, [
                        _open_app_button(btn_label, f"{webapp_url}#/article/{clean_slug}", message.chat.type)
                    ])
                
    # Якщо у відповіді є посилання на Наталію — додаємо зручні клікабельні кнопки під повідомленням
    low_clean = clean_text.lower()
    if "t.me/nkotelianskablog" in low_clean:
        keyboard.inline_keyboard.insert(0, [
            InlineKeyboardButton(text="📢 Telegram-канал Наталії", url="https://t.me/nkotelianskablog")
        ])
    if re.search(r"https?://t\.me/nkotelianska(?:/|\b)(?!blog)", low_clean):
        keyboard.inline_keyboard.insert(0, [
            InlineKeyboardButton(text="👩‍⚕️ Написати Наталії в Telegram", url="https://t.me/nkotelianska")
        ])

    try:
        await sent.edit_reply_markup(reply_markup=keyboard)
    except Exception as e:
        print(f"[_reply_with_feedback] Markup error: {redact(e)}")


@dp.message(Command("start"))
async def command_start_handler(
    message: Message,
    state: FSMContext,
    command: CommandObject | None = None,
) -> None:
    # /start починає знайомство спочатку: пам'ять про особливості користувача стирається
    # (крім переходів за deep-link, наприклад /start chronic з групи)
    if message.from_user and not (command and command.args):
        await wipe_user_memory(message.from_user.id, "start_command")
    # Скидаємо лише режим очікування для /ask, не обнуляючи контекст скринінгу,
    # щоб користувач міг відповісти на запитання бота (наприклад, «ні») навіть після /start.
    current_state = await state.get_state()
    if current_state == AskStates.waiting_for_question:
        await state.set_state(None)
    webapp_url = os.getenv("WEBAPP_URL", "https://tg-bot-doterra-ai-agent-production.up.railway.app/app/")
    
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [
            _open_app_button("📱 Відкрити Mini App", webapp_url, message.chat.type),
        ],
        [
            InlineKeyboardButton(text="📢 Наш Telegram-канал", url=CHANNEL_URL),
            InlineKeyboardButton(text="👩‍⚕️ Наталія", url=SPECIALIST_DM_URL),
        ],
    ])

    start_payload = (command.args or "").strip().lower() if command else ""
    channel_welcome = (
        "Рада бачити тебе з нашого Telegram-каналу! 💛\n\n"
        if start_payload == CHANNEL_START_PAYLOAD
        else ""
    )

    await message.answer(
        f"👋 Привіт, {message.from_user.first_name}!\n\n"
        f"{channel_welcome}"
        "🌿 Мене звати Арома, я помічниця Наталії Котелянської у нашому боті Aroma Assistant.\n\n"
        "Я з радістю допоможу тобі познайомитися з ефірними оліями doTERRA "
        "та іншими чудовими продуктами, які є у Наталії 🌸\n\n"
        "Просто напиши своє запитання — і я з радістю підкажу 🔍",
        reply_markup=markup
    )
    await _send_emotion_sticker(message, get_welcome_sticker)
    # Перехід із групи за посиланням t.me/<бот>?start=chronic: просимо описати ситуацію в особистих повідомленнях
    if start_payload == CHRONIC_START_PAYLOAD and message.chat.type == ChatType.PRIVATE:
        await message.answer(PRIVATE_CHRONIC_INTRO)
    time_id, _ = get_kyiv_time_of_day()
    await state.update_data(
        has_introduced=True,
        conversation_active=False,
        dialogue_turns=[],
        screening_mode=None,
        screening_turns=[],
        original_complaint=None,
        last_interaction_ts=time.time(),
        last_time_of_day=time_id,
    )


@dp.message(Command("help"))
async def command_help_handler(message: Message, state: FSMContext) -> None:
    """/help — довідка з використання бота та доступні команди українською мовою."""
    current_state = await state.get_state()
    if current_state == AskStates.waiting_for_question:
        await state.set_state(None)

    webapp_url = os.getenv("WEBAPP_URL", "https://tg-bot-doterra-ai-agent-production.up.railway.app/app/")
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [
            _open_app_button("📱 Відкрити Mini App", webapp_url, message.chat.type)
        ],
        [
            InlineKeyboardButton(
                text="📢 Наш Telegram-канал",
                url=CHANNEL_URL
            )
        ],
        [
            InlineKeyboardButton(
                text="👩‍⚕️ Написати Наталії Котелянській",
                url="https://t.me/nkotelianska"
            )
        ]
    ])

    help_text = (
        "🌸 <b>Чим я можу тобі допомогти:</b>\n\n"
        "🌿 <b>Запитання про олії та продукцію:</b>\n"
        "Просто напиши назву олії, свій симптом чи запитання у чат "
        "(наприклад, <i>«що допомагає від стресу?»</i> або <i>«як використовувати лаванду?»</i>).\n\n"
        "👥 <b>У групах та чатах:</b>\n"
        "Використовуй команду <code>/ask &lt;твоє питання&gt;</code> або тегни мене <code>@AromaAssistantBot</code>, "
        "щоб я відповіла у гілці чи топіку.\n\n"
        "📱 <b>Каталог та довідник:</b>\n"
        "Натискай кнопку <b>«Відкрити Mini App»</b> нижче для перегляду сертифікованої продукції doTERRA та корисних статей.\n\n"
        "📢 <b>Наш Telegram-канал:</b>\n"
        "Переходь за кнопкою нижче або командою /channel — там поради, ритуали, новинки й атмосфера від Наталії.\n\n"
        "💛 <b>Індивідуальна консультація:</b>\n"
        "Для персонального підбору олій ти завжди можеш звернутися до нашої ароматерапевтки Наталії Котелянської.\n\n"
        "📋 <b>Доступні команди:</b>\n"
        "• /start — почати спілкування та головне меню\n"
        "• /channel — наш Telegram-канал\n"
        "• /ask [питання] — поставити запитання боту\n"
        "• /help — ця довідка з порадами\n"
        "• /cancel — скасувати поточний режим введення\n"
        "• /memory — що я пам'ятаю про тебе (лише за твоєю згодою)\n"
        "• /forget — стерти пам'ять про тебе"
    )

    await message.reply(help_text, parse_mode="HTML", reply_markup=markup)


@dp.message(Command("channel"))
async def command_channel_handler(message: Message) -> None:
    """/channel — швидкий перехід із бота в авторський Telegram-канал Наталії Котелянської."""
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Перейти в Telegram-канал", url=CHANNEL_URL)],
        [InlineKeyboardButton(text="👩‍⚕️ Написати Наталії", url=SPECIALIST_DM_URL)],
    ])
    await message.reply(
        "📢 <b>Наш авторський Telegram-канал</b>\n\n"
        "Щоденні поради, ароматичні ритуали, новинки doTERRA та натхнення від Наталії Котелянської 🌿✨\n\n"
        "Натискай кнопку нижче, щоб приєднатися 👇",
        parse_mode="HTML",
        reply_markup=markup,
    )


@dp.message(Command("cancel"))
async def command_cancel_handler(message: Message, state: FSMContext) -> None:
    """/cancel — скасування поточного запиту або очікування."""
    await state.clear()
    await message.reply("👌 Дію скасовано. Якщо матимеш запитання про олії — звертайся у будь-який час! 🌿")


@dp.message(Command("ask"))
async def command_ask_handler(message: Message, command: CommandObject, state: FSMContext) -> None:
    """/ask [питання] — запит до бота в групі чи приватному чаті.

    Два режими:
    - /ask               → бот просить написати питання наступним повідомленням (FSM).
    - /ask <текст>       → бот відповідає одразу (як раніше).

    Корисна альтернатива @mention у групах, де Privacy Mode обмежує видимість.
    """
    # Режим 1: /ask без аргументів — переходимо в стан очікування питання
    if not command.args:
        await state.set_state(AskStates.waiting_for_question)
        await message.reply(
            "🌿 Напиши своє питання наступним повідомленням 👇"
        )
        return

    ask_text = command.args.strip()
    has_alphanumeric = bool(re.search(r"[a-zA-Zа-яА-ЯіїєґІЇЄҐ0-9]", ask_text))
    if not has_alphanumeric:
        await message.reply(
            "Будь ласка, напиши своє запитання словами — я з радістю допоможу з оліями doTERRA! 🌸"
        )
        return

    # У групах хронічні захворювання не обговорюємо: скеровуємо в особисті або до Наталії
    if await _redirect_chronic_in_group(message, ask_text):
        return

    from src.agent.specialist import is_health_complaint_query, has_red_flags
    ask_complaint = is_health_complaint_query(ask_text)
    ask_red_flag = has_red_flags(ask_text)

    thread_id = getattr(message, "message_thread_id", None)
    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(
        _keep_typing(message.bot, message.chat.id, stop_typing, message_thread_id=thread_id)
    )

    fsm_data = await state.get_data()
    conversation_active = bool(fsm_data.get("conversation_active", False))
    last_interaction_ts = fsm_data.get("last_interaction_ts")
    last_time_of_day = fsm_data.get("last_time_of_day")
    now_ts = time.time()
    time_id, time_greeting = get_kyiv_time_of_day()
    time_gap = (now_ts - last_interaction_ts) if last_interaction_ts else 999999
    is_ongoing = conversation_active and (time_gap < 7200) and (last_time_of_day == time_id)
    time_of_day_greeting = None if is_ongoing else time_greeting

    user = getattr(message, "from_user", None)
    user_id = getattr(user, "id", 0) if user else 0
    full_name = getattr(user, "full_name", "") if user else ""
    username = getattr(user, "username", None) if user else None
    chat_type = getattr(getattr(message, "chat", None), "type", "private")
    allowed, reason, _ = traffic_monitor.check_and_log_traffic(
        user_id=user_id,
        full_name=full_name,
        username=username,
        query=ask_text,
        channel=f"Telegram ({chat_type})",
    )
    if not allowed:
        stop_typing.set()
        typing_task.cancel()
        if reason and "global" in reason:
            await message.reply(BUDGET_EXCEEDED_MESSAGE)
        else:
            is_en = detect_is_english(ask_text)
            await message.reply(USER_AI_RATE_LIMIT_MESSAGE_EN if is_en else USER_AI_RATE_LIMIT_MESSAGE_UA)
        return

    try:
        profile = await load_profile(message)
        response = await asyncio.wait_for(
            generate_response(
                ask_text,
                user_profile=profile,
                is_group_chat=message.chat.type != ChatType.PRIVATE,
                is_ongoing_dialogue=is_ongoing,
                time_of_day_greeting=time_of_day_greeting,
            ),
            timeout=55.0,
        )
        stop_typing.set()
        typing_task.cancel()

        if not response or not response.strip():
            print(f"[command_ask] Empty response for query: {ask_text!r}")
            await message.reply("😔 Не вдалося сформувати відповідь. Спробуй перефразувати запит.")
            return

        await state.update_data(
            has_introduced=True,
            conversation_active=True,
            last_interaction_ts=now_ts,
            last_time_of_day=time_id,
        )
        await _reply_with_feedback(message, response)
        await remember_from_message(message, ask_text)
    except asyncio.TimeoutError:
        await message.reply(
            "🌿 Зараз сервіс відповідає трохи повільніше, ніж зазвичай. "
            "Спробуй, будь ласка, надіслати питання ще раз через хвилинку або напиши Наталії напряму:\n"
            "👩‍⚕️ Telegram: https://t.me/nkotelianska\n"
            "📢 Канал: https://t.me/nkotelianskablog 💛"
        )
        print(f"[command_ask] Timeout (>55s) for query len={len(ask_text)}")
    except Exception as e:
        if isinstance(e, BudgetExceededError) or "BudgetExceeded" in type(e).__name__:
            await message.reply(BUDGET_EXCEEDED_MESSAGE)
            return
        await message.reply("😔 Виникла помилка при обробці запиту. Спробуй ще раз.")
        print(f"[command_ask] Error ({type(e).__name__}): {redact(e)}")
    finally:
        stop_typing.set()
        typing_task.cancel()


@dp.message(AskStates.waiting_for_question, F.text, ~F.text.startswith("/"))
async def ask_question_handler(message: Message, state: FSMContext) -> None:
    """Обробляє питання після того, як користувач ввів /ask без аргументів.

    Скидає FSM-стан і обробляє текст як звичайне питання до RAG-агента.
    """
    await state.set_state(None)

    user_text = message.text.strip()
    if not user_text:
        await message.reply("🌿 Запитай мене що-небудь про ефірні олії doTERRA!")
        return

    has_alphanumeric = bool(re.search(r"[a-zA-Zа-яА-ЯіїєґІЇЄҐ0-9]", user_text))
    if not has_alphanumeric:
        stripped_punct = user_text.strip("?!.,;:—–- \t\n")
        if "?" in user_text and not stripped_punct:
            await message.reply(
                "Чим я можу тобі допомогти? 🌸 Розкажи, що саме тебе цікавить про ефірні олії doTERRA, і я залюбки підкажу! 🌿"
            )
            return
        if not stripped_punct:
            await message.reply(
                "Будь ласка, напиши своє запитання словами — я з радістю допоможу з оліями doTERRA! 🌸"
            )
            return
        await message.reply(
            "🌿 Запитай мене що-небудь про ефірні олії doTERRA — я з радістю допоможу! 🌸"
        )
        return

    # У групах хронічні захворювання не обговорюємо: скеровуємо в особисті або до Наталії
    if await _redirect_chronic_in_group(message, user_text):
        return

    fsm_data = await state.get_data()
    conversation_active = bool(fsm_data.get("conversation_active", False))
    last_interaction_ts = fsm_data.get("last_interaction_ts")
    last_time_of_day = fsm_data.get("last_time_of_day")
    now_ts = time.time()
    time_id, time_greeting = get_kyiv_time_of_day()
    time_gap = (now_ts - last_interaction_ts) if last_interaction_ts else 999999
    is_ongoing = conversation_active and (time_gap < 7200) and (last_time_of_day == time_id)
    time_of_day_greeting = None if is_ongoing else time_greeting

    from src.agent.specialist import is_health_complaint_query, has_red_flags
    user_complaint = is_health_complaint_query(user_text)
    user_red_flag = has_red_flags(user_text)

    thread_id = getattr(message, "message_thread_id", None)
    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(
        _keep_typing(message.bot, message.chat.id, stop_typing, message_thread_id=thread_id)
    )

    try:
        profile = await load_profile(message)
        response = await asyncio.wait_for(
            generate_response(
                user_text,
                user_profile=profile,
                is_group_chat=message.chat.type != ChatType.PRIVATE,
                is_ongoing_dialogue=is_ongoing,
                time_of_day_greeting=time_of_day_greeting,
            ),
            timeout=55.0,
        )
        stop_typing.set()
        typing_task.cancel()

        if not response or not response.strip():
            await message.reply("😔 Не вдалося сформувати відповідь. Спробуй перефразувати запит.")
            return

        await state.update_data(
            has_introduced=True,
            conversation_active=True,
            last_interaction_ts=now_ts,
            last_time_of_day=time_id,
        )
        await _reply_with_feedback(message, response)
        await remember_from_message(message, user_text)
    except asyncio.TimeoutError:
        await message.reply(
            "🌿 Зараз сервіс відповідає трохи повільніше, ніж зазвичай. "
            "Спробуй, будь ласка, надіслати питання ще раз через хвилинку або напиши Наталії напряму:\n"
            "👩‍⚕️ Telegram: https://t.me/nkotelianska\n"
            "📢 Канал: https://t.me/nkotelianskablog 💛"
        )
        print(f"[ask_question] Timeout (>55s) for query len={len(user_text)}")
    except Exception as e:
        await message.reply("😔 Виникла помилка при обробці запиту. Спробуй ще раз.")
        print(f"[ask_question] Error ({type(e).__name__}): {redact(e)}")
    finally:
        stop_typing.set()
        typing_task.cancel()


# Адмін-задачі, що зараз виконуються (захист від подвійного /post і паралельного /sync_db)
_RUNNING_ADMIN_JOBS: set[str] = set()


# Словник категорій з короткими ідентифікаторами для callback_data
_CAT_KEYS: list[str] = list(TOPIC_CATEGORIES.keys())


def _build_post_categories_keyboard() -> InlineKeyboardMarkup:
    """Клавіатура вибору категорії для генерації посту."""
    buttons: list[list[InlineKeyboardButton]] = []
    for idx, cat_name in enumerate(_CAT_KEYS):
        buttons.append([InlineKeyboardButton(text=cat_name, callback_data=f"adm_cat:{idx}")])
    buttons.append([
        InlineKeyboardButton(text="🎲 Випадкова тема", callback_data="adm_top:random"),
        InlineKeyboardButton(text="✍️ Своя тема", callback_data="adm_top:custom"),
    ])
    buttons.append([InlineKeyboardButton(text="❌ Скасувати", callback_data="adm_post:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _build_post_topics_keyboard(cat_idx: int) -> InlineKeyboardMarkup:
    """Клавіатура тем всередині вибраної категорії."""
    buttons: list[list[InlineKeyboardButton]] = []
    if 0 <= cat_idx < len(_CAT_KEYS):
        cat_name = _CAT_KEYS[cat_idx]
        topics = TOPIC_CATEGORIES[cat_name]
        for t_idx, topic in enumerate(topics):
            # Скорочуємо текст на кнопці, якщо занадто довгий
            label = topic if len(topic) <= 38 else (topic[:35] + "...")
            buttons.append([InlineKeyboardButton(text=f"• {label}", callback_data=f"adm_top:{cat_idx}:{t_idx}")])
    buttons.append([
        InlineKeyboardButton(text="🎲 Випадкова з цієї категорії", callback_data=f"adm_top:{cat_idx}:rnd"),
        InlineKeyboardButton(text="⬅️ Назад до категорій", callback_data="adm_top:back"),
    ])
    buttons.append([InlineKeyboardButton(text="❌ Скасувати", callback_data="adm_post:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _build_post_preview_keyboard(has_media: bool = False) -> InlineKeyboardMarkup:
    """Клавіатура дій над згенерованим постом у передперегляді (публікація, контент-план, відео/фото)."""
    media_row = (
        [
            InlineKeyboardButton(text="🎬 Замінити відео/фото", callback_data="adm_post:attach_media"),
            InlineKeyboardButton(text="🗑 Прибрати медіа", callback_data="adm_post:clear_media"),
        ]
        if has_media
        else [InlineKeyboardButton(text="🎬 Прикріпити відео / фото", callback_data="adm_post:attach_media")]
    )
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Опублікувати зараз", callback_data="adm_post:publish"),
            InlineKeyboardButton(text="📅 У контент-план", callback_data="adm_post:queue"),
        ],
        media_row,
        [
            InlineKeyboardButton(text="🔄 Згенерувати заново", callback_data="adm_post:regenerate"),
            InlineKeyboardButton(text="📋 Змінити тему", callback_data="adm_post:change_topic"),
        ],
        [InlineKeyboardButton(text="❌ Скасувати", callback_data="adm_post:cancel")],
    ])


async def _run_post_generation_flow(event_target: Message, state: FSMContext, topic: str | None = None) -> None:
    """Генерує пост і надсилає передперегляд адміну."""
    wait_msg = await event_target.answer("⏳ <b>Генерую пост...</b> Це може зайняти 15–30 секунд.", parse_mode="HTML")
    try:
        chosen_topic, post_text = await generate_post_content(topic)
        prev_data = await state.get_data() or {}
        media_type = prev_data.get("current_media_type")
        media_file_id = prev_data.get("current_media_file_id")
        await state.set_state(PostAdminStates.preview_post)
        await state.update_data(
            current_post_text=post_text,
            current_post_topic=chosen_topic,
            current_media_type=media_type,
            current_media_file_id=media_file_id,
        )

        try:
            await wait_msg.delete()
        except Exception:
            pass

        # Надсилаємо пост частинами якщо довший за ліміт Telegram
        parts = _split_message(post_text)
        media_line = f"\n🎬 <b>Медіа:</b> прикріплено ({media_type})" if (media_type and media_file_id) else ""
        intro_text = (
            f"📝 <b>Передперегляд посту</b>\n"
            f"🎯 <b>Тема:</b> <i>{html.escape(chosen_topic)}</i>{media_line}\n\n"
            "──────────────"
        )
        try:
            await event_target.answer(intro_text, parse_mode="HTML")
        except Exception:
            await event_target.answer(
                f"📝 Передперегляд посту\n🎯 Тема: {chosen_topic}\n\n──────────────"
            )
        for part in parts:
            await event_target.answer(part)

        preview_kb = _build_post_preview_keyboard(has_media=bool(media_type and media_file_id))
        await event_target.answer(
            "👆 Переглянь пост вище. Опублікувати його у Telegram-канал, додати відео/фото або поставити в контент-план?",
            reply_markup=preview_kb,
        )
    except Exception as e:
        try:
            await wait_msg.delete()
        except Exception:
            pass
        await event_target.answer(f"❌ Помилка під час генерації ({safe_error(e)}). Спробуй іншу тему або пізніше.")
        print(f"[admin_post] Generation error: {redact(e)}")


@dp.message(Command("post"), AdminFilter(), F.chat.type == ChatType.PRIVATE)
async def command_post_handler(message: Message, command: CommandObject, state: FSMContext) -> None:
    """Ручне створення та публікація посту в канал — для адміністраторів.

    Варіанти використання:
    1. /post <тема> — одразу згенерувати пост за вказаною темою та показати передперегляд.
    2. /post — відкрити інтерактивне меню з вибором категорій, випадкової або власної теми.
    """
    channel_id = _get_channel_id()
    if not channel_id:
        await message.answer(
            "⚠️ CHANNEL_ID не задано у .env — публікацію неможливо виконати."
        )
        return

    # Якщо адмін одразу вказав тему аргументом
    if command.args and command.args.strip():
        custom_topic = command.args.strip()
        await _run_post_generation_flow(message, state, topic=custom_topic)
        return

    # Інакше показуємо красиве інтерактивне меню
    kb = _build_post_categories_keyboard()
    await state.set_state(None)
    await message.answer(
        "📢 <b>Створення публікації у Telegram-канал</b>\n\n"
        "Обери категорію теми, згенеруй випадковий пост або вкажи власну тему.\n"
        "Перед відправкою ти зможеш <b>переглянути текст</b> і схвалити або згенерувати заново 🌿",
        parse_mode="HTML",
        reply_markup=kb,
    )


@dp.callback_query(AdminFilter(), F.data.startswith("adm_cat:"))
async def post_select_category_callback(callback: CallbackQuery) -> None:
    """Показує список тем усередині вибраної категорії."""
    parts = callback.data.split(":")
    if len(parts) != 2 or not parts[1].isdigit():
        await callback.answer()
        return
    cat_idx = int(parts[1])
    if cat_idx < 0 or cat_idx >= len(_CAT_KEYS):
        await callback.answer("Категорію не знайдено", show_alert=True)
        return

    cat_name = _CAT_KEYS[cat_idx]
    kb = _build_post_topics_keyboard(cat_idx)
    await callback.message.edit_text(
        f"📂 <b>Категорія: {cat_name}</b>\n\n"
        "Обери конкретну тему для публікації або вибери випадкову з цієї категорії:",
        parse_mode="HTML",
        reply_markup=kb,
    )
    await callback.answer()


@dp.callback_query(AdminFilter(), F.data.startswith("adm_top:"))
async def post_select_topic_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """Обробляє вибір конкретної теми, випадкової, назад або перехід до власної."""
    parts = callback.data.split(":")
    sub = parts[1]

    if sub == "back":
        kb = _build_post_categories_keyboard()
        await callback.message.edit_text(
            "📢 <b>Створення публікації у Telegram-канал</b>\n\n"
            "Обери категорію теми, згенеруй випадковий пост або вкажи власну тему:",
            parse_mode="HTML",
            reply_markup=kb,
        )
        await callback.answer()
        return

    if sub == "random":
        await callback.answer("Обрано випадкову тему 🎲")
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await _run_post_generation_flow(callback.message, state, topic=None)
        return

    if sub == "custom":
        await state.set_state(PostAdminStates.waiting_for_custom_topic)
        await callback.message.edit_text(
            "✍️ <b>Введи свою тему або ключові слова для посту:</b>\n\n"
            "Наприклад: <i>«Олія Лаванди для вечірнього спокою»</i> або <i>«Здоров'я печінки та енергія»</i>.\n\n"
            "Надішли текст наступним повідомленням (або /cancel для скасування) 👇",
            parse_mode="HTML",
        )
        await callback.answer()
        return

    # adm_top:<cat_idx>:<t_idx|rnd>
    if len(parts) == 3 and parts[1].isdigit():
        cat_idx = int(parts[1])
        if 0 <= cat_idx < len(_CAT_KEYS):
            cat_name = _CAT_KEYS[cat_idx]
            topics = TOPIC_CATEGORIES[cat_name]
            chosen_topic = None
            if parts[2] == "rnd":
                chosen_topic = random.choice(topics)
            elif parts[2].isdigit():
                t_idx = int(parts[2])
                if 0 <= t_idx < len(topics):
                    chosen_topic = topics[t_idx]

            if chosen_topic:
                await callback.answer("Генерую пост 🌿")
                try:
                    await callback.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
                await _run_post_generation_flow(callback.message, state, topic=chosen_topic)
                return

    await callback.answer()


@dp.message(PostAdminStates.waiting_for_custom_topic, AdminFilter(), F.text, ~F.text.startswith("/"))
async def post_custom_topic_handler(message: Message, state: FSMContext) -> None:
    """Обробляє введену адміном власну тему для посту."""
    custom_topic = message.text.strip()
    if not custom_topic:
        await message.reply("Будь ласка, напиши тему текстом або надішли /cancel.")
        return
    await _run_post_generation_flow(message, state, topic=custom_topic)


@dp.callback_query(AdminFilter(), F.data.startswith("adm_post:"))
async def post_action_callback(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    """Дії над постом: публікація, перегенерація, зміна теми або скасування."""
    action = callback.data.split(":")[1]

    if action == "cancel":
        await state.clear()
        try:
            await callback.message.edit_text("❌ Публікацію посту скасовано.")
        except Exception:
            await callback.message.answer("❌ Публікацію посту скасовано.")
        await callback.answer("Скасовано")
        return

    if action == "change_topic":
        await state.clear()
        kb = _build_post_categories_keyboard()
        await callback.message.answer(
            "📢 <b>Обери нову тему або категорію:</b>",
            parse_mode="HTML",
            reply_markup=kb,
        )
        await callback.answer()
        return

    fsm_data = await state.get_data()
    post_text = fsm_data.get("current_post_text")
    post_topic = fsm_data.get("current_post_topic")
    media_type = fsm_data.get("current_media_type")
    media_file_id = fsm_data.get("current_media_file_id")

    if action == "attach_media":
        await state.set_state(PostAdminStates.waiting_for_media)
        await callback.message.answer(
            "🎬 <b>Надішли відео, рілс, GIF або фото</b> наступним повідомленням — я прикріплю його до цього посту.\n"
            "(Або /cancel для скасування)",
            parse_mode="HTML",
        )
        await callback.answer()
        return

    if action == "clear_media":
        await state.update_data(current_media_type=None, current_media_file_id=None)
        await callback.message.answer(
            "🗑 Медіа відкріплено. Обери дію для посту:",
            reply_markup=_build_post_preview_keyboard(has_media=False),
        )
        await callback.answer("Медіа прибрано")
        return

    if action == "queue":
        if not post_text:
            await callback.answer("Пост не знайдено. Спробуй /post ще раз.", show_alert=True)
            return
        try:
            item_id = add_plan_item(
                topic=post_topic or "Пост із передперегляду",
                created_by=callback.from_user.id if callback.from_user else None,
                post_text=post_text,
                media_type=media_type,
                media_file_id=media_file_id,
            )
            await state.clear()
            media_note = f" (з прикріпленим {media_type})" if media_type else ""
            await callback.message.answer(
                f"📅 <b>Пост #{item_id} додано в контент-план!</b>{media_note}\n"
                "Він автоматично вийде в каналі у найближчий запланований слот.\n\n"
                "Переглянути всю чергу: /plan",
                parse_mode="HTML",
            )
            await callback.answer("Додано в контент-план 📅")
        except Exception as e:
            await callback.message.answer(f"❌ Не вдалося додати в контент-план ({safe_error(e)}).")
            await callback.answer("Помилка", show_alert=True)
        return

    if action == "regenerate":
        await callback.answer("Перегенеровую 🔄")
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await _run_post_generation_flow(callback.message, state, topic=post_topic)
        return

    if action == "publish":
        if not post_text:
            await callback.answer("Пост не знайдено. Спробуй /post ще раз.", show_alert=True)
            return

        if "post" in _RUNNING_ADMIN_JOBS:
            await callback.answer("Публікація вже виконується...", show_alert=True)
            return
        _RUNNING_ADMIN_JOBS.add("post")

        await callback.answer("Публікую у канал... 🚀")
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

        try:
            post_url = await publish_post_text(
                bot,
                post_text,
                notify_admins=False,
                media_type=media_type,
                media_file_id=media_file_id,
            )
            await state.clear()
            if post_url:
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="📖 Читати в каналі", url=post_url)]]
                )
                await callback.message.answer(
                    f"✅ <b>Пост успішно опубліковано у канал!</b>\n\n👉 <a href=\"{post_url}\">Переглянути публікацію</a>",
                    parse_mode="HTML",
                    reply_markup=kb,
                )
            else:
                await callback.message.answer("✅ <b>Пост успішно опубліковано у канал!</b>", parse_mode="HTML")
        except Exception as e:
            await callback.message.answer(f"❌ Помилка при публікації ({safe_error(e)}). Деталі у логах.")
            print(f"[admin_post] Publish error: {redact(e)}")
        finally:
            _RUNNING_ADMIN_JOBS.discard("post")
        return


@dp.message(PostAdminStates.waiting_for_media, AdminFilter(), F.chat.type == ChatType.PRIVATE)
async def post_attach_media_handler(message: Message, state: FSMContext) -> None:
    """Приймає відео, GIF або фото для прикріплення до поточного посту в передперегляді."""
    media_type = None
    media_file_id = None
    if message.video:
        media_type = "video"
        media_file_id = message.video.file_id
    elif message.animation:
        media_type = "animation"
        media_file_id = message.animation.file_id
    elif message.photo:
        media_type = "photo"
        media_file_id = message.photo[-1].file_id

    if not media_type or not media_file_id:
        await message.reply("Надішли, будь ласка, саме відео, GIF або фото (або /cancel для скасування).")
        return

    await state.update_data(current_media_type=media_type, current_media_file_id=media_file_id)
    await state.set_state(PostAdminStates.preview_post)
    label = {"video": "відео 🎬", "animation": "GIF 🎞", "photo": "фото 🖼"}[media_type]
    await message.answer(
        f"✅ Прикріплено {label} до посту!\n"
        "Тепер ти можеш опублікувати його одразу або зберегти в контент-план:",
        reply_markup=_build_post_preview_keyboard(has_media=True),
    )


def _render_plan_view() -> tuple[str, InlineKeyboardMarkup]:
    """Формує текст і клавіатуру керування контент-планом (/plan)."""
    mode = get_autopost_mode()
    items = list_plan_items(limit=15)
    mode_label = (
        "🎯 <b>Тільки за контент-планом</b> (без випадкових постів)"
        if mode == "plan_only"
        else "📋 <b>Контент-план + автопідбір</b> (спочатку план, якщо порожній — база знань)"
    )
    lines = [
        "📅 <b>Контент-план Telegram-каналу</b>",
        f"Режим: {mode_label}\n",
    ]
    if items:
        lines.append(f"<b>Заплановані теми ({len(items)}):</b>")
        for idx, item in enumerate(items, 1):
            badges = []
            if item.get("media_type"):
                badges.append("🎬" if item["media_type"] in ("video", "animation") else "🖼")
            if item.get("post_text"):
                badges.append("📝")
            prefix = f"{''.join(badges)} " if badges else ""
            lines.append(f"{idx}. {prefix}{html.escape(item['topic'][:90])}")
    else:
        lines.append("<i>Черга поки порожня. Натисни «➕ Додати теми» нижче або задай тему командою /plan &lt;тема&gt;.</i>")

    toggle_label = "🔀 Увімкнути: План + авто" if mode == "plan_only" else "🎯 Увімкнути: Тільки план"
    rows = [
        [InlineKeyboardButton(text="➕ Додати теми в план", callback_data="adm_plan:add")],
        [InlineKeyboardButton(text=toggle_label, callback_data="adm_plan:toggle_mode")],
    ]
    if items:
        rows.append([
            InlineKeyboardButton(text="🗑 Прибрати 1-шу тему", callback_data=f"adm_plan:del:{items[0]['id']}"),
            InlineKeyboardButton(text="🧹 Очистити план", callback_data="adm_plan:clear"),
        ])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command("plan"), AdminFilter(), F.chat.type == ChatType.PRIVATE)
async def command_plan_handler(message: Message, command: CommandObject, state: FSMContext) -> None:
    """/plan — перегляд і наповнення контент-плану Telegram-каналу (лише для адмінів)."""
    await state.set_state(None)
    if command.args and command.args.strip():
        topics = [line.strip() for line in command.args.strip().splitlines() if line.strip()]
        added = 0
        for t in topics:
            add_plan_item(topic=t, created_by=message.from_user.id if message.from_user else None)
            added += 1
        await message.answer(f"✅ Додано тем у контент-план: <b>{added}</b>", parse_mode="HTML")

    text, kb = _render_plan_view()
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@dp.callback_query(AdminFilter(), F.data.startswith("adm_plan:"))
async def plan_action_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """Обробляє кнопки керування контент-планом (/plan)."""
    parts = callback.data.split(":")
    action = parts[1]

    if action == "add":
        await state.set_state(PostAdminStates.waiting_for_plan_topics)
        await callback.message.answer(
            "✍️ <b>Надішли теми для контент-плану</b> одним повідомленням (кожна тема з нового рядка):\n\n"
            "<i>Наприклад:\n"
            "Вечірній ритуал спокою з Лавандою і Serenity\n"
            "Топ-3 олії для енергії зранку без кави\n"
            "Чому клітковина Fiber і Greens важливі щодня</i>\n\n"
            "(Або /cancel для скасування)",
            parse_mode="HTML",
        )
        await callback.answer()
        return

    if action == "toggle_mode":
        cur = get_autopost_mode()
        new_mode = "plan_then_auto" if cur == "plan_only" else "plan_only"
        set_autopost_mode(new_mode)
        text, kb = _render_plan_view()
        try:
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        except Exception:
            await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
        await callback.answer("Режим оновлено ✅")
        return

    if action == "del" and len(parts) == 3 and parts[2].isdigit():
        delete_plan_item(int(parts[2]))
        text, kb = _render_plan_view()
        try:
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        except Exception:
            await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
        await callback.answer("Тему видалено 🗑")
        return

    if action == "clear":
        clear_plan()
        text, kb = _render_plan_view()
        try:
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        except Exception:
            await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
        await callback.answer("План очищено 🧹")
        return

    await callback.answer()


@dp.message(PostAdminStates.waiting_for_plan_topics, AdminFilter(), F.text, ~F.text.startswith("/"))
async def plan_add_topics_handler(message: Message, state: FSMContext) -> None:
    """Зберігає список тем (1 рядок = 1 тема) у чергу контент-плану."""
    topics = [line.strip(" -•1234567890.)") for line in (message.text or "").splitlines() if line.strip()]
    topics = [t.strip() for t in topics if t.strip()]
    if not topics:
        await message.reply("Надішли хоча б одну тему текстом (або /cancel для скасування).")
        return
    for t in topics:
        add_plan_item(topic=t, created_by=message.from_user.id if message.from_user else None)
    await state.clear()
    text, kb = _render_plan_view()
    await message.answer(f"✅ Додано тем у контент-план: <b>{len(topics)}</b>\n\n{text}", parse_mode="HTML", reply_markup=kb)


@dp.message(Command("sync_db"), AdminFilter(), F.chat.type == ChatType.PRIVATE)
async def command_sync_db_handler(message: Message, bot: Bot) -> None:
    """Ручне оновлення бази знань (синхронізація файлів) — тільки для адміністраторів."""

    if "sync_db" in _RUNNING_ADMIN_JOBS:
        await message.answer("⏳ Синхронізація вже виконується — дочекайся завершення.")
        return
    _RUNNING_ADMIN_JOBS.add("sync_db")

    await message.answer(
        "⏳ <b>Запускаю синхронізацію бази знань...</b>\n\n"
        "⚙️ Увімкнено ліміт безкоштовного тарифу Gemini API: "
        "обробка партіями по <b>45–50 чанків</b> із паузою <b>15 хвилин</b> між ними.\n"
        "Я надсилатиму статус по кожній партії.",
        parse_mode="HTML"
    )

    loop = asyncio.get_running_loop()

    def tg_progress(msg: str) -> None:
        """Надсилає оновлення прогресу в Telegram."""
        try:
            asyncio.run_coroutine_threadsafe(
                message.answer(msg, parse_mode="HTML"), loop
            )
        except Exception as pe:
            print(f"[bot] sync_db tg_progress error: {redact(pe)}")

    try:
        # Запускаємо синхронізацію у фоновому потоці, щоб не блокувати бота
        stats = await asyncio.to_thread(run_sync, tg_progress)
        
        if stats["errors"]:
            error_msg = "\n".join([f"• {err}" for err in stats["errors"][:10]])
            if len(stats["errors"]) > 10:
                error_msg += f"\n...та ще {len(stats['errors']) - 10} помилок."
            await message.answer(
                f"⚠️ Синхронізацію завершено з окремими помилками:\n{error_msg}\n\n"
                f"📊 Оброблено карток: {stats['products']}\n"
                f"📊 Знайдено чанків: {stats['chunks_found']}",
                parse_mode="HTML"
            )
        else:
            await message.answer(
                f"✅ <b>Базу знань повністю оновлено!</b>\n\n"
                f"📦 Картки: <b>{stats['products']}</b>\n"
                f"📄 Чанки: <b>{stats['chunks_found']}</b>",
                parse_mode="HTML"
            )
    except Exception as e:
        await message.answer(f"❌ Критична помилка під час синхронізації ({safe_error(e)}). Деталі — у логах сервера.")
        print(f"[bot] /sync_db error: {redact(e)}")
    finally:
        _RUNNING_ADMIN_JOBS.discard("sync_db")


@dp.message(Command("sync_catalog"), AdminFilter(), F.chat.type == ChatType.PRIVATE)
async def command_sync_catalog_handler(message: Message) -> None:
    """Ручна автосинхронізація каталогу doTERRA по всіх світових ринках (збереження в Postgres)."""
    if "sync_catalog" in _RUNNING_ADMIN_JOBS:
        await message.answer("⏳ Перевірка світових ринків уже виконується — зачекай завершення.")
        return
    _RUNNING_ADMIN_JOBS.add("sync_catalog")

    await message.answer(
        "🌍 <b>Запускаю перевірку світових ринків doTERRA...</b>\n\n"
        "Перевірю 18 регіональних сайтів (US, EU, UK, CA, AU та інші), автоматично додам новинки "
        "у постійне сховище PostgreSQL (вони збережуться після перезбірки контейнера) і перевірю зняті позиції.",
        parse_mode="HTML",
    )
    try:
        from src.catalog_sync import run_catalog_sync, format_sync_report_html

        report = await run_catalog_sync(write_files=False, save_db=True)
        await message.answer(format_sync_report_html(report), parse_mode="HTML")
    except Exception as e:
        await message.answer(f"❌ Помилка під час перевірки ринків ({safe_error(e)}). Деталі — у логах.")
        print(f"[bot] /sync_catalog error: {redact(e)}")
    finally:
        _RUNNING_ADMIN_JOBS.discard("sync_catalog")


@dp.message(Command("catalog_status"), AdminFilter(), F.chat.type == ChatType.PRIVATE)
async def command_catalog_status_handler(message: Message) -> None:
    """Показує статус динамічного сховища каталогу в PostgreSQL (переживає передеплої)."""
    from src.catalog_sync import get_catalog_stats

    stats = await asyncio.to_thread(get_catalog_stats)
    if not stats["db_connected"]:
        await message.answer("⚠️ PostgreSQL недоступний — динамічний каталог зараз не підключений.")
        return

    lines = [
        "📊 <b>Статус глобального каталогу (PostgreSQL)</b>",
        "",
        f"🆕 Динамічних новинок у БД: <b>{stats['dynamic_active']}</b>",
        f"🗄 Архівованих позицій (приховано): <b>{stats['archived']}</b>",
    ]
    last = stats.get("last_run")
    if last:
        lines.extend([
            "",
            f"🕒 <b>Останній прогон:</b> {html.escape(last['started_at'][:19])}",
            f"📡 Ринків здорових: {last['markets_healthy']}/{last['markets_checked']}",
            f"➕ Додано: {last['added']} | ♻️ Відновлено: {last['restored']} | 🗄 Архівовано: {last['archived']}",
        ])
        if last.get("notes"):
            lines.append(f"🛡 <i>{html.escape(last['notes'])}</i>")
    else:
        lines.append("\nℹ️ Автосинхронізація ще не запускалась. Запусти /sync_catalog вручну або дочекайся розкладу.")

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("post", "plan", "sync_db", "sync_catalog", "catalog_status"))
async def admin_command_denied(message: Message) -> None:
    """Fallback: не віддаємо адмін-команди загальному обробнику F.text."""
    is_admin_user = bool(message.from_user) and message.from_user.id in ADMIN_IDS
    log_security_event(
        "admin_command_denied" if not is_admin_user else "admin_command_outside_private",
        command=(message.text or "").split()[0][:30], **message_fields(message),
    )
    if message.from_user and message.from_user.id in ADMIN_IDS:
        await message.answer("ℹ️ Ця команда працює лише в приватному чаті з ботом — напиши її мені в особисті.")
        return
    await message.answer("⛔ У тебе немає прав для цієї команди.")


def _is_addressed(message: Message) -> bool:
    """Перевіряє, чи звернення адресоване боту.

    Повертає True якщо:
    - Приватний чат (private) — завжди True (якщо не адресовано іншому боту).
    - Група/супергрупа: повідомлення є Reply на повідомлення бота.
    - Група/супергрупа: у тексті є @mention бота.
    """
    text_source = (message.text or message.caption or "").strip()
    if text_source.startswith("/"):
        first_token = text_source.split()[0]
        if "@" in first_token:
            target_bot = first_token.split("@", 1)[1].strip().lower()
            if _BOT_USERNAME and target_bot != _BOT_USERNAME.lower():
                return False

    chat_type = message.chat.type

    # Приватний чат — відповідаємо завжди
    if chat_type == ChatType.PRIVATE:
        return True

    # Reply на повідомлення бота
    if (
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.username == _BOT_USERNAME
    ):
        return True

    # @mention бота у тексті або підписі
    all_entities = (message.entities or []) + (message.caption_entities or [])
    if all_entities and _BOT_USERNAME:
        text_source = message.text or message.caption or ""
        for entity in all_entities:
            if entity.type == MessageEntityType.MENTION and text_source:
                mention_text = text_source[
                    entity.offset : entity.offset + entity.length
                ]
                if mention_text.lstrip("@").lower() == _BOT_USERNAME.lower():
                    return True

    return False


def _strip_mention(text: str, bot_username: str) -> str:
    """Видаляє @mention бота з початку або кінця тексту повідомлення."""
    mention = f"@{bot_username}"
    text = text.strip()
    if text.lower().startswith(mention.lower()):
        text = text[len(mention):].strip()
    if text.lower().endswith(mention.lower()):
        text = text[: -len(mention)].strip()
    return text or text


@dp.message(F.text.startswith("/"))
async def unknown_command_handler(message: Message, state: FSMContext) -> None:
    """Обробник невідомих команд (/foo тощо). Не передає їх до LLM."""
    text = (message.text or "").strip()
    if text.startswith("/"):
        first_token = text.split()[0]
        if "@" in first_token:
            target_bot = first_token.split("@", 1)[1].strip().lower()
            if _BOT_USERNAME and target_bot != _BOT_USERNAME.lower():
                return

    if message.chat.type != ChatType.PRIVATE and not _is_addressed(message):
        return

    current_state = await state.get_state()
    if current_state == AskStates.waiting_for_question:
        await state.set_state(None)

    await message.reply(
        "🌿 Невідома команда. Доступні команди бота:\n\n"
        "• /start — головне меню та привітання\n"
        "• /ask [питання] — поставити запитання боту\n"
        "• /help — довідка та інструкція з використання\n"
        "• /cancel — скасувати поточну дію\n\n"
        "Або просто напиши своє запитання звичайним текстом — я з радістю допоможу 🌸"
    )


@dp.message(F.text, ~F.text.startswith("/"))
async def on_message(message: Message, bot: Bot, state: FSMContext) -> None:
    """Обробник текстових повідомлень.

    Приватний чат: відповідає на будь-яке повідомлення.
    Група / супергрупа: відповідає тільки на @mention або Reply на бота.

    Скринінг (Блоки 1–3):
    - При скарзі/симптомі вмикається screening_mode='active'/'red_flag'
    - Стан зберігається в FSMContext між повідомленнями
    - conversation_context накопичує весь діалог для RAG і LLM
    - Red_flag залишається до /start або нового запиту без скарги
    """
    # Ігноруємо повідомлення у групах, якщо бота не згадано
    if not _is_addressed(message):
        return

    # Очищуємо текст від @mention бота
    user_text = _strip_mention(message.text, _BOT_USERNAME) if _BOT_USERNAME else message.text
    if not user_text:
        await message.reply("🌿 Запитай мене що-небудь про ефірні олії doTERRA!")
        return

    # У групах хронічні захворювання не обговорюємо: скеровуємо в особисті або до Наталії
    if await _redirect_chronic_in_group(message, user_text):
        return

    # ── Завантажуємо стан з FSMContext ───────────────────────────────────────
    fsm_data = await state.get_data()
    has_introduced: bool = bool(fsm_data.get("has_introduced", False))
    conversation_active: bool = bool(fsm_data.get("conversation_active", False))
    last_interaction_ts: float | None = fsm_data.get("last_interaction_ts")
    last_time_of_day: str | None = fsm_data.get("last_time_of_day")

    stored_mode: str | None = fsm_data.get("screening_mode")        # 'active'|'red_flag'|None
    stored_turns: list[dict[str, str]] = fsm_data.get("screening_turns") or fsm_data.get("dialogue_turns") or []
    stored_complaint: str | None = fsm_data.get("original_complaint")
    # Зворотна сумісність: якщо в стані був старий строковий screening_history
    if not stored_turns and fsm_data.get("screening_history"):
        stored_turns = [{"role": "user", "text": str(fsm_data["screening_history"])[:500]}]

    # Поточний час та час доби за Києвом
    now_ts = time.time()
    time_id, time_greeting = get_kyiv_time_of_day()

    # Визначаємо чи це відповідь на скринінг чи новий незалежний запит
    from src.agent.specialist import (
        is_health_complaint_query,
        has_red_flags,
        is_persona_query,
        is_consultation_query,
        is_prompt_injection,
    )
    is_new_complaint = is_health_complaint_query(user_text)
    is_new_red_flag  = has_red_flags(user_text)
    is_injection     = is_prompt_injection(user_text)

    # ── 1. Перевіряємо, чи це завершення розмови (спасибі, окай, добре, бувай тощо) ──
    # Завершує діалог, якщо немає додаткових запитань
    is_closer, closer_type = is_conversation_closer(user_text)
    if is_closer and not is_new_complaint and not is_new_red_flag:
        is_en = detect_is_english(user_text)
        # Якщо діалог вже був завершений і користувач надіслав ще одну реакцію (напр. 👍 після ок),
        # відповідаємо дуже коротко без дублювання всієї фрази
        repeated_closer = not conversation_active and (now_ts - (last_interaction_ts or 0) < 300)
        pref_emojis: list[str] = []
        if repeated_closer:
            if is_en:
                if closer_type == "farewell":
                    reply_text = "See you soon! 🌸"
                elif closer_type == "gratitude":
                    reply_text = "Always glad to help! 🌸"
                else:
                    reply_text = "Always here for you! 🌿🌸"
            else:
                if closer_type == "farewell":
                    reply_text = "До зустрічі! 🌸"
                elif closer_type == "gratitude":
                    reply_text = "Завжди рада допомогти! 🌸"
                else:
                    reply_text = "Завжди на зв'язку! 🌿🌸"
        else:
            reply_text, pref_emojis = get_closer_reply(closer_type, time_of_day=time_id, is_english=is_en)

        await message.reply(reply_text)
        if not repeated_closer:
            if closer_type == "farewell":
                await _send_emotion_sticker(message, get_farewell_sticker)
            else:
                await _send_emotion_sticker(message, get_or_load_sticker, pref_emojis)
        await state.set_state(None)
        await state.update_data(
            has_introduced=True,
            conversation_active=False,
            dialogue_turns=[],
            screening_mode=None,
            screening_turns=[],
            original_complaint=None,
            last_interaction_ts=now_ts,
            last_time_of_day=time_id,
        )
        return

    # ── 2. Перевіряємо, чи це коротке привітання (привіт, добрий день, hello, hi) ───
    if is_greeting(user_text) and not is_new_complaint and not is_new_red_flag:
        is_en = detect_is_english(user_text)
        if is_en:
            if not has_introduced:
                reply_text = (
                    "Hello! 🌸 I am Aroma, Natalia Kotelianska's assistant in Aroma Assistant. "
                    "How can I help you today with doTERRA oils?"
                )
                has_introduced = True
            else:
                reply_text = "Hello! 🌸 Glad to see you! How can I help you today with doTERRA oils?"
        else:
            if not has_introduced:
                reply_text = (
                    f"{time_greeting} Мене звати Арома 🌸, я помічниця Наталії Котелянської у боті Aroma Assistant. "
                    "Чим можу допомогти тобі сьогодні з оліями doTERRA?"
                )
                has_introduced = True
            else:
                reply_text = f"{time_greeting} Рада тебе бачити! 🌸 Чим можу допомогти тобі сьогодні з оліями doTERRA?"

        await message.reply(reply_text)
        await _send_emotion_sticker(message, get_welcome_sticker)
        await state.set_state(None)
        await state.update_data(
            has_introduced=has_introduced,
            conversation_active=True,
            last_interaction_ts=now_ts,
            last_time_of_day=time_id,
            dialogue_turns=[],
            screening_mode=None,
            screening_turns=[],
            original_complaint=None,
        )
        return

    # ── 3. Перевіряємо на відсутність змістовного тексту (лише крапки, знаки питання, емодзі) ──
    has_alphanumeric = bool(re.search(r"[a-zA-Zа-яА-ЯіїєґІЇЄҐ0-9]", user_text))
    if not has_alphanumeric:
        stripped_punct = user_text.strip("?!.,;:—–- \t\n")
        # Лише знаки питання: '?', '???', '? !'
        if "?" in user_text and not stripped_punct:
            await message.reply(
                "Чим я можу тобі допомогти? 🌸 Розкажи, що саме тебе цікавить про ефірні олії doTERRA, і я залюбки підкажу! 🌿"
            )
            return

        # Лише крапки або інші розділові знаки: '.', '...', '!', '—'
        if not stripped_punct:
            await message.reply(
                "Будь ласка, напиши своє запитання словами — я з радістю допоможу з оліями doTERRA! 🌸"
            )
            return

        # Лише емодзі (наприклад: '🌿🌿🌿', '🌸🌸🌸', '🌱')
        await message.reply(
            "🌿 Запитай мене що-небудь про ефірні олії doTERRA — я з радістю допоможу! 🌸"
        )
        return

    # ── 3. Розрахунок стану сесії: чи триває розмова або починається нова ─────
    time_gap = (now_ts - last_interaction_ts) if last_interaction_ts else 999999
    is_long_hiatus = time_gap >= 7200  # 2 години
    is_new_time_of_day = (last_time_of_day is not None and time_id != last_time_of_day)

    # Розмова триває, якщо вона була активна, не минуло багато часу і час доби не змінився
    is_ongoing = conversation_active and (not is_long_hiatus) and (not is_new_time_of_day)
    time_of_day_greeting = None if is_ongoing else time_greeting

    # ── 4. Скидання скринінгу якщо користувач перейшов до іншої теми ──────────
    if stored_mode == "red_flag":
        red_flag_age = now_ts - float(fsm_data.get("red_flag_ts") or 0)
        keeps_context = is_new_red_flag or is_new_complaint or bool(_OIL_REQUEST_REGEX.search(user_text))
        if red_flag_age > RED_FLAG_TTL_SECONDS or not keeps_context:
            stored_mode = None
            stored_turns = []
            stored_complaint = None
    elif stored_mode == "active":
        is_topic_switch = is_persona_query(user_text) or is_consultation_query(user_text) or is_injection
        if is_topic_switch or len(stored_turns) >= 6:
            stored_mode = None
            stored_turns = []
            stored_complaint = None

    # Визначаємо, чи супроводжувати коротке питання стікером із паку aromaaitgbot
    should_accompany = False
    if stored_mode != "red_flag" and not is_new_red_flag and not is_injection:
        should_accompany = should_accompany_with_sticker(user_text, is_complaint=is_new_complaint)

    # Якщо є активний скринінг або триваючий діалог — накопичуємо репліки
    if stored_mode in ("active", "red_flag"):
        active_turns, conversation_context = append_and_format_dialogue(
            stored_turns,
            new_user_text=user_text,
        )
        user_texts = [t["text"] for t in stored_turns if t.get("role") == "user"] + [user_text]
        user_combined = " ".join(user_texts)
        if stored_mode == "active" and (is_new_red_flag or has_red_flags(user_combined)):
            pass_mode = "red_flag"
        else:
            pass_mode = stored_mode
        orig_query = stored_complaint or (stored_turns[0]["text"] if stored_turns else None)
    elif is_ongoing and stored_turns:
        active_turns, conversation_context = append_and_format_dialogue(
            stored_turns,
            new_user_text=user_text,
        )
        pass_mode = "red_flag" if is_new_red_flag else None
        orig_query = user_text if is_new_complaint else None
    else:
        # Новий запит
        active_turns = []
        conversation_context = None
        pass_mode = "red_flag" if is_new_red_flag else None
        orig_query = user_text if is_new_complaint else None

    if is_injection:
        log_security_event("prompt_injection_attempt", **message_fields(message))
        pass_mode = None
        conversation_context = None
        orig_query = None

    thread_id = getattr(message, "message_thread_id", None)
    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(
        _keep_typing(bot, message.chat.id, stop_typing, message_thread_id=thread_id)
    )

    user = getattr(message, "from_user", None)
    user_id = getattr(user, "id", 0) if user else 0
    full_name = getattr(user, "full_name", "") if user else ""
    username = getattr(user, "username", None) if user else None
    chat_type = getattr(getattr(message, "chat", None), "type", "private")
    allowed, reason, _ = traffic_monitor.check_and_log_traffic(
        user_id=user_id,
        full_name=full_name,
        username=username,
        query=user_text,
        channel=f"Telegram ({chat_type})",
    )
    if not allowed:
        stop_typing.set()
        typing_task.cancel()
        if reason and "global" in reason:
            await message.reply(BUDGET_EXCEEDED_MESSAGE)
        else:
            is_en = detect_is_english(user_text)
            await message.reply(USER_AI_RATE_LIMIT_MESSAGE_EN if is_en else USER_AI_RATE_LIMIT_MESSAGE_UA)
        return

    try:
        profile = await load_profile(message)
        response = await asyncio.wait_for(
            generate_response(
                user_text,
                user_profile=profile,
                is_group_chat=message.chat.type != ChatType.PRIVATE,
                screening_mode=pass_mode,
                conversation_context=conversation_context,
                original_query=orig_query,
                is_ongoing_dialogue=is_ongoing,
                time_of_day_greeting=time_of_day_greeting,
            ),
            timeout=55.0,
        )

        stop_typing.set()
        typing_task.cancel()

        if not response or not response.strip():
            print(f"[on_message] Empty response for query of {len(user_text)} chars")
            await message.reply("😔 Не вдалося сформувати відповідь. Спробуй перефразувати запит.")
            return

        # ── Оновлюємо стан після відповіді ───────────────────────────────────
        if pass_mode is None:
            if is_new_red_flag:
                new_mode = "red_flag"
            elif is_new_complaint:
                new_mode = "active"
            else:
                new_mode = None
        else:
            new_mode = pass_mode

        final_turns, final_context = append_and_format_dialogue(
            active_turns if (pass_mode is not None or (is_ongoing and stored_turns)) else [],
            new_user_text=user_text if not active_turns else None,
            bot_response=response,
        )

        if new_mode == "active":
            saved_complaint = stored_complaint or (user_text if is_new_complaint else None)
            await state.set_state(ScreeningStates.in_progress)
            await state.update_data(
                screening_mode="active",
                screening_turns=final_turns,
                screening_history=final_context,
                dialogue_turns=final_turns,
                original_complaint=saved_complaint,
                has_introduced=True,
                conversation_active=True,
                last_interaction_ts=now_ts,
                last_time_of_day=time_id,
            )
        else:
            # Загальне питання або червоний прапор — зберігаємо історію діалогу та стан сесії
            await state.set_state(None)
            await state.update_data(
                screening_mode=new_mode,
                red_flag_ts=(
                    (now_ts if is_new_red_flag else fsm_data.get("red_flag_ts") or now_ts)
                    if new_mode == "red_flag" else None
                ),
                screening_turns=[],
                screening_history=None,
                dialogue_turns=final_turns,
                original_complaint=None,
                has_introduced=True,
                conversation_active=True,
                last_interaction_ts=now_ts,
                last_time_of_day=time_id,
            )

        await _reply_with_feedback(message, response)
        await remember_from_message(message, user_text)

        # Якщо це питання про персону/улюблену олію (наприклад, Лайм) або коротке питання із супроводом стікером
        if (is_persona_query(user_text) or should_accompany) and not is_new_complaint and not is_new_red_flag and stored_mode != "red_flag" and not is_injection:
            try:
                pref_emojis = detect_sticker_emojis_for_text(user_text, response)
                prob = 1.0 if is_persona_query(user_text) else PROB_CASUAL
                if random.random() < prob:
                    sticker_id = await get_or_load_sticker(message.bot, preferred_emojis=pref_emojis)
                    if sticker_id:
                        await message.reply_sticker(sticker_id)
            except Exception as e:
                print(f"[bot] Accompanying sticker error: {redact(e)}")

    except asyncio.TimeoutError:
        await message.reply(
            "🌿 Зараз сервіс відповідає трохи повільніше, ніж зазвичай. "
            "Спробуй, будь ласка, надіслати питання ще раз через хвилинку або напиши Наталії напряму:\n"
            "👩‍⚕️ Telegram: https://t.me/nkotelianska\n"
            "📢 Канал: https://t.me/nkotelianskablog 💛"
        )
        print(f"[on_message] Timeout (>55s) for query len={len(user_text)}")
    except Exception as e:
        if isinstance(e, BudgetExceededError) or "BudgetExceeded" in type(e).__name__:
            await message.reply(BUDGET_EXCEEDED_MESSAGE)
            return
        await message.reply(
            "😔 Виникла помилка при обробці запиту. Спробуй ще раз."
        )
        print(f"[on_message] Error: {type(e).__name__}: {redact(e)}")
    finally:
        stop_typing.set()
        typing_task.cancel()


@dp.message(F.sticker)
async def on_sticker(message: Message) -> None:
    """Обробник стікерів від користувача.

    Відповідає взаємним стікером із фірмового набору aromaaitgbot.
    """
    if not _is_addressed(message):
        return

    try:
        preferred = message.sticker.emoji if message.sticker else None
        sticker_file_id = await get_or_load_sticker(message.bot, preferred_emojis=preferred)
        if sticker_file_id:
            await message.reply_sticker(sticker_file_id)
            return
    except Exception as e:
        print(f"[bot] on_sticker error: {redact(e)}")

    await message.reply(UNSUPPORTED_CONTENT_REPLY)


@dp.message(
    F.photo
    | F.video
    | F.video_note
    | F.audio
    | F.voice
    | F.document
    | F.animation
    | F.location
    | F.venue
    | F.contact
    | F.poll
    | F.dice
    | F.story
    | F.game
)
async def unsupported_content_handler(message: Message) -> None:
    """Обробник непідтримуваних типів повідомлень (медіа, файли, гео, контакти тощо).

    Відповідає коротким повідомленням: 'Я розумію лише текст…'
    """
    if not _is_addressed(message):
        return

    await message.reply(UNSUPPORTED_CONTENT_REPLY)


# ---------------------------------------------------------------------------
# Обробник кнопок 👍 / 👎
# ---------------------------------------------------------------------------

@dp.callback_query(F.data.startswith("fb:"))
async def feedback_callback(callback: CallbackQuery) -> None:
    """Обробляє натискання кнопок 👍/👎 під відповіддю бота.

    Формат callback_data: fb:<vote>:<message_id>:<chat_id>
    """
    # Telegram приймає лише одну відповідь на callback, тому answer() викликається рівно один раз на кожному шляху.
    parts = (callback.data or "").split(":")
    if len(parts) != 4:
        log_security_event("malformed_callback_data", user_id=callback.from_user.id, data_len=len(callback.data or ""))
        await callback.answer()
        return

    _, vote, msg_id_str, chat_id_str = parts
    try:
        msg_id  = int(msg_id_str)
        chat_id = int(chat_id_str)
    except ValueError:
        await callback.answer()
        return

    user_id = callback.from_user.id

    # Зберігаємо питання для аналітики (повідомлення може бути недоступним: старе або видалене)
    reply_to = getattr(callback.message, "reply_to_message", None)
    query_text = (getattr(reply_to, "text", None) or "") if reply_to else ""
    bot_text = getattr(callback.message, "text", "") or ""

    # Захист конфіденційності здоров'я (Privacy-by-Design):
    # Якщо питання містило медичні скарги або червоні прапори, не зберігаємо чутливий текст у БД (FB-04)
    from src.agent.specialist import is_health_complaint_query, has_red_flags
    if (
        is_health_complaint_query(query_text)
        or has_red_flags(query_text)
        or has_red_flags(bot_text)
        or "ознаки ситуації підвищеного ризику" in bot_text
        or "signs of a higher-risk situation" in bot_text
    ):
        query_text = "[Захищено: медичне звернення / червоний прапор]"
    else:
        query_text = query_text[:500]

    # Записуємо голос у БД у фоновому потоці (не блокуємо event loop)
    try:
        result = await asyncio.to_thread(
            save_vote,
            message_id=msg_id,
            chat_id=chat_id,
            user_id=user_id,
            vote=vote,
            query_text=query_text,
        )
    except Exception as e:
        print(f"[feedback] DB error: {redact(e)}")
        await callback.answer("⚠️ Не вдалося зберегти оцінку.", show_alert=True)
        return

    # Показуємо підтвердження
    if result == "unchanged":
        emoji = "👍" if vote == "like" else "👎"
        await callback.answer(f"{emoji} Ти вже поставив цю оцінку!", show_alert=False)
        return

    # Оновлюємо лічильники на кнопках у фоновому потоці, зберігаючи всі інші кнопки (наприклад, статті «📖 ...»)
    try:
        counts = await asyncio.to_thread(get_vote_counts, msg_id, chat_id)
        like_label = f"👍 {counts['likes']}" if counts['likes'] else "👍"
        dislike_label = f"👎 {counts['dislikes']}" if counts['dislikes'] else "👎"

        existing_rows: list[list[InlineKeyboardButton]] = []
        if callback.message is not None and callback.message.reply_markup:
            for row in callback.message.reply_markup.inline_keyboard:
                # Зберігаємо всі рядки, які НЕ є кнопками голосування (наприклад, кнопки статей «📖 ...»)
                if not any(btn.callback_data and btn.callback_data.startswith("fb:") for btn in row):
                    existing_rows.append(row)

        fb_row = [
            InlineKeyboardButton(text=like_label, callback_data=f"fb:like:{msg_id}:{chat_id}"),
            InlineKeyboardButton(text=dislike_label, callback_data=f"fb:dislike:{msg_id}:{chat_id}"),
        ]
        new_keyboard = InlineKeyboardMarkup(inline_keyboard=existing_rows + [fb_row])
        if callback.message is not None and hasattr(callback.message, "edit_reply_markup"):
            await callback.message.edit_reply_markup(reply_markup=new_keyboard)
    except Exception as e:
        print(f"[feedback] keyboard update error: {redact(e)}")

    # Підтвердження користувачу
    if vote == "like":
        await callback.answer("👍 Дякую за позитивний відгук!", show_alert=False)
    else:
        await callback.answer("👎 Зрозуміло, постараємось покращити відповіді!", show_alert=False)


# Run the bot
async def main(*, handle_signals: bool = True) -> None:
    global _BOT_USERNAME

    if not ADMIN_IDS:
        print("[bot] ⚠️ ADMIN_IDS порожній або невалідний — адмін-команди (/post, /sync_db) вимкнені.")

    bot = Bot(token=BOT_TOKEN)

    # Отримуємо username бота — потрібен для фільтрації @mention у групах
    me = await bot.get_me()
    _BOT_USERNAME = me.username or ""
    print(f"[bot] 🤖 Bot username: @{_BOT_USERNAME}")

    # Ініціалізуємо таблиці у фоновому потоці, щоб не блокувати спільний event loop (FastAPI /health)
    for tbl_name, tbl_fn in (
        ("Feedback", ensure_feedback_table),
        ("User memory", ensure_user_memory_table),
        ("Content plan", ensure_content_plan_table),
    ):
        try:
            await asyncio.to_thread(tbl_fn)
            print(f"[bot] ✅ {tbl_name} table ready.")
        except Exception as e:
            print(f"[bot] ⚠️ Could not init {tbl_name.lower()} table: {redact(e)}")

    # Налаштовуємо кнопку "Меню" (Web App)
    webapp_url = os.getenv("WEBAPP_URL", "https://tg-bot-doterra-ai-agent-production.up.railway.app/app/")
    try:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Mini App", web_app=WebAppInfo(url=webapp_url))
        )
        print("[bot] ✅ Menu button configured.")
    except Exception as e:
        print(f"[bot] ⚠️ Could not configure menu button: {redact(e)}")

    # Реєструємо список команд у меню Telegram
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Головне меню та привітання"),
            BotCommand(command="channel", description="Наш Telegram-канал"),
            BotCommand(command="ask", description="Поставити запитання боту"),
            BotCommand(command="help", description="Довідка з використання бота"),
            BotCommand(command="cancel", description="Скасувати поточну дію"),
            BotCommand(command="memory", description="Що я пам'ятаю про тебе"),
            BotCommand(command="forget", description="Стерти пам'ять про тебе"),
        ])
        print("[bot] ✅ Bot commands registered.")
    except Exception as e:
        print(f"[bot] ⚠️ Could not register bot commands: {redact(e)}")

    # Налаштовуємо та запускаємо планувальник публікацій
    scheduler = setup_scheduler(bot)
    scheduler.start()
    print("[bot] 🚀 Bot started with channel post scheduler.")

    # Завантажуємо стікери зі стікерпаку aromaaitgbot
    try:
        await load_stickers(bot)
    except Exception as e:
        print(f"[bot] [WARN] Could not load stickers on startup: {redact(e)}")

    try:
        await dp.start_polling(bot, handle_signals=handle_signals, close_bot_session=True)
    finally:
        # Зупиняємо планувальник при завершенні бота
        scheduler.shutdown(wait=False)
        try:
            await bot.session.close()
        except Exception:
            pass
        print("[bot] 🛑 Scheduler stopped.")

if __name__ == "__main__":
    asyncio.run(main())