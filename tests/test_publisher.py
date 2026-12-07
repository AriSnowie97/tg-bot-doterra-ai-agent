"""
Тести для модуля автопублікації постів у Telegram-канал (src/publisher).
"""

from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from src.agent.specialist import MEDICAL_DISCLAIMER, EN_MEDICAL_DISCLAIMER
from src.publisher.service import (
    _strip_disclaimer,
    _build_post_url,
    _ensure_clean_post,
    publish_channel_post,
)


class TestStripDisclaimer:
    """Перевірка повного очищення медичного дисклеймера з постів."""

    def test_strip_exact_ukrainian_disclaimer(self):
        text = f"Чудовий пост про користь лаванди 🌿\n\n{MEDICAL_DISCLAIMER}"
        cleaned = _strip_disclaimer(text)
        assert "не є медичною консультацією" not in cleaned
        assert "проконсультуйтеся з лікарем" not in cleaned
        assert cleaned == "Чудовий пост про користь лаванди 🌿"

    def test_strip_exact_english_disclaimer(self):
        text = f"Wonderful post about lavender 🌿\n\n{EN_MEDICAL_DISCLAIMER}"
        cleaned = _strip_disclaimer(text)
        assert "medical advice" not in cleaned
        assert cleaned == "Wonderful post about lavender 🌿"

    def test_strip_custom_disclaimer_lines(self):
        # Випадок зі скріншоту 1 користувача
        text = (
            "Чи використовуєте ви такі практики у своїй рутині?\n"
            "Поділіться у коментарях та ставте ❤️ або 🔥, якщо пост був для вас корисним!\n\n"
            "ℹ️ Ця інформація має ознайомлювальний характер і не є медичною консультацією. "
            "Перед застосуванням проконсультуйтеся з лікарем."
        )
        cleaned = _strip_disclaimer(text)
        assert "не є медичною консультацією" not in cleaned
        assert "проконсультуйтеся з лікарем" not in cleaned
        assert "ℹ️" not in cleaned
        assert cleaned.endswith("якщо пост був для вас корисним!")

    def test_keep_normal_text_intact(self):
        text = "Лаванда та м'ята — чудовий дует для вечірнього спокою і релаксу ✨"
        assert _strip_disclaimer(text) == text


class TestBuildPostUrl:
    """Перевірка генерації посилань на опублікований пост у каналі."""

    def test_url_from_chat_username(self):
        mock_msg = MagicMock()
        mock_msg.message_id = 155
        mock_msg.chat.username = "nkotelianskablog"

        url = _build_post_url("@test_channel", mock_msg)
        assert url == "https://t.me/nkotelianskablog/155"

    def test_url_from_at_channel_id(self):
        mock_msg = MagicMock()
        mock_msg.message_id = 99
        mock_msg.chat = None

        url = _build_post_url("@my_doterra_club", mock_msg)
        assert url == "https://t.me/my_doterra_club/99"

    def test_url_from_numeric_channel_id(self):
        mock_msg = MagicMock()
        mock_msg.message_id = 42
        mock_msg.chat = None

        url = _build_post_url("-1002345678901", mock_msg)
        assert url == "https://t.me/c/2345678901/42"

    def test_url_from_link_channel_id(self):
        mock_msg = MagicMock()
        mock_msg.message_id = 12
        mock_msg.chat = None

        url = _build_post_url("https://t.me/nkotelianskablog", mock_msg)
        assert url == "https://t.me/nkotelianskablog/12"


@pytest.mark.anyio
class TestPublishChannelPost:
    """Тестування publish_channel_post: відсутність дисклеймера і посилання для адміна."""

    async def test_publish_omits_disclaimer_and_notifies_admins(self, monkeypatch):
        monkeypatch.setenv("CHANNEL_ID", "@testchannel")
        monkeypatch.setenv("ADMIN_IDS", "12345678")

        mock_bot = AsyncMock()
        sent_channel_msg = MagicMock()
        sent_channel_msg.message_id = 777
        sent_channel_msg.chat.username = "testchannel"
        mock_bot.send_message.return_value = sent_channel_msg

        fake_generated_post = (
            "ТВІЙ ПРИРОДНИЙ ЩИТ У ЗИМОВИЙ СЕЗОН 🌿 🔥\n\n"
            "Зима приносить не лише затишок, а й виклики для імунітету.\n\n"
            "Ставте ❤️ якщо корисно!\n\n"
            + MEDICAL_DISCLAIMER
        )

        with patch("src.publisher.service.search_chunks", return_value=[]), \
             patch("src.publisher.service.LLM.generate_content", new=AsyncMock(return_value=MagicMock(text=fake_generated_post))):
            post_url = await publish_channel_post(mock_bot)

        assert post_url == "https://t.me/testchannel/777"

        # 1. Перевірка відправки посту у канал
        assert mock_bot.send_message.call_count == 2
        channel_call = mock_bot.send_message.call_args_list[0]
        channel_text = channel_call.kwargs["text"]

        assert "не є медичною консультацією" not in channel_text
        assert "проконсультуйтеся з лікарем" not in channel_text
        assert "ТВІЙ ПРИРОДНИЙ ЩИТ" in channel_text
        # Під постом у каналі є кнопки переходу в бот та каталог (екосистема)
        channel_kb = channel_call.kwargs.get("reply_markup")
        assert channel_kb is not None
        cta_urls = [btn.url for row in channel_kb.inline_keyboard for btn in row]
        assert any("start=from_channel" in u for u in cta_urls)
        assert any("/app" in u for u in cta_urls)

        # 2. Перевірка сповіщення адміну (скріншот 2: посилання "Читати далі" і перехід у ТГК)
        admin_call = mock_bot.send_message.call_args_list[1]
        admin_text = admin_call.kwargs["text"]
        admin_markup = admin_call.kwargs["reply_markup"]

        assert admin_call.kwargs["chat_id"] == 12345678
        assert "📢 <b>Опубліковано новий пост у канал!</b>" in admin_text
        assert "👉 <a href=\"https://t.me/testchannel/777\">Читати далі</a>" in admin_text
        assert admin_markup is not None
        button = admin_markup.inline_keyboard[0][0]
        assert button.text == "📖 Читати далі в каналі"
        assert button.url == "https://t.me/testchannel/777"


    async def test_generate_post_content_and_publish_post_text(self, monkeypatch):
        monkeypatch.setenv("CHANNEL_ID", "@testchannel")
        monkeypatch.setenv("ADMIN_IDS", "12345678")

        mock_bot = AsyncMock()
        sent_channel_msg = MagicMock()
        sent_channel_msg.message_id = 888
        sent_channel_msg.chat.username = "testchannel"
        mock_bot.send_message.return_value = sent_channel_msg

        fake_post = (
            "ТЕМА ЗДОРОВ'Я ТА БАЛАНСУ 🌿\n\n"
            "Корисна інформація без дисклеймера.\n\n"
            "Ставте ❤️ якщо пост був корисним!"
        )

        with patch("src.publisher.service._generate_post_text", new=AsyncMock(return_value=fake_post)):
            from src.publisher.service import generate_post_content, publish_post_text
            topic, generated_text = await generate_post_content("Лаванда")
            assert topic == "Лаванда"
            assert "ТЕМА ЗДОРОВ'Я" in generated_text

            post_url = await publish_post_text(mock_bot, generated_text, notify_admins=False)
            assert post_url == "https://t.me/testchannel/888"
            # Перевіряємо, що у канал надіслано, а адмінам окреме повідомлення не дублювалося (notify_admins=False)
            assert mock_bot.send_message.call_count == 1

    async def test_run_post_generation_flow_renders_preview_without_name_error(self):
        """Перевірка, що _run_post_generation_flow форматує передперегляд без NameError (html.escape)."""
        import bot as bot_mod

        mock_event_target = AsyncMock()
        mock_wait_msg = AsyncMock()
        mock_event_target.answer.return_value = mock_wait_msg

        mock_state = AsyncMock()

        fake_topic = "Лаванда <ефірна олія> & м'ята"
        fake_post = "Чудовий пост про користь лаванди та м'яти 🌿\n\nСтавте ❤️ якщо корисно!"

        with patch("bot.generate_post_content", new=AsyncMock(return_value=(fake_topic, fake_post))):
            await bot_mod._run_post_generation_flow(mock_event_target, mock_state, topic=fake_topic)

        # Перевірка: початкове повідомлення видалено
        mock_wait_msg.delete.assert_called_once()
        # Перевірка: передперегляд надіслано з parse_mode="HTML", html екрановано без сирих тегів
        intro_call = next(
            call for call in mock_event_target.answer.call_args_list
            if call.args and "Передперегляд посту" in call.args[0]
        )
        assert intro_call.kwargs.get("parse_mode") == "HTML"
        assert "Лаванда &lt;ефірна олія&gt; &amp; м&#x27;ята" in intro_call.args[0]

        # Текст посту надіслано окремим чистим повідомленням
        post_call = next(
            call for call in mock_event_target.answer.call_args_list
            if call.args and fake_post in call.args[0]
        )
        assert post_call.kwargs.get("parse_mode") is None
        assert any("Опублікувати його у Telegram-канал" in call.args[0] for call in mock_event_target.answer.call_args_list if call.args)

    async def test_publish_post_with_video_attaches_caption_and_cta_buttons(self, monkeypatch):
        monkeypatch.setenv("CHANNEL_ID", "@testchannel")
        mock_bot = AsyncMock()
        sent_msg = MagicMock(message_id=901)
        sent_msg.chat.username = "testchannel"
        mock_bot.send_video.return_value = sent_msg

        from src.publisher.service import publish_post_text

        short_post = (
            "ВЕЧІРНІЙ РИТУАЛ СПОКОЮ З ЛАВАНДОЮ 🌿\n\n"
            "• 3 краплі Лаванди у дифузор за 30 хв до сну.\n"
            "• Теплий душ і глибокий вдих із долонь.\n\n"
            "А який ваш улюблений вечірній аромат? Діліться в коментарях ❤️"
        )
        url = await publish_post_text(
            mock_bot,
            short_post,
            notify_admins=False,
            media_type="video",
            media_file_id="video_file_123",
        )
        assert url == "https://t.me/testchannel/901"
        mock_bot.send_video.assert_called_once()
        kw = mock_bot.send_video.call_args.kwargs
        assert kw["video"] == "video_file_123"
        assert "ВЕЧІРНІЙ РИТУАЛ" in kw["caption"]
        assert kw["reply_markup"] is not None

    async def test_publish_channel_post_uses_content_plan_and_respects_plan_only_mode(self, monkeypatch):
        monkeypatch.setenv("CHANNEL_ID", "@testchannel")
        monkeypatch.setenv("ADMIN_IDS", "12345")
        mock_bot = AsyncMock()
        sent_msg = MagicMock(message_id=902)
        sent_msg.chat.username = "testchannel"
        mock_bot.send_photo.return_value = sent_msg

        planned_item = {
            "id": 7,
            "topic": "Чому Greens і Fiber потрібні щодня",
            "post_text": "ЩОДЕННА ЕНЕРГІЯ З GREENS І FIBER 🌿\n\nКороткий ритуал харчування.\n\nСтавте ❤️ якщо корисно!",
            "media_type": "photo",
            "media_file_id": "photo_abc",
        }
        with patch("src.publisher.service.pop_next_plan_item", return_value=planned_item):
            url = await publish_channel_post(mock_bot)

        assert url == "https://t.me/testchannel/902"
        mock_bot.send_photo.assert_called_once()
        assert mock_bot.send_photo.call_args.kwargs["photo"] == "photo_abc"

        # Коли контент-план порожній і увімкнено plan_only — випадковий пост НЕ публікується
        mock_bot2 = AsyncMock()
        with patch("src.publisher.service.pop_next_plan_item", return_value=None), \
             patch("src.publisher.service.get_autopost_mode", return_value="plan_only"):
            res = await publish_channel_post(mock_bot2)
        assert res is None
        # Надіслано лише нагадування адміну (12345), у канал нічого не пішло
        assert mock_bot2.send_message.call_count == 1
        assert mock_bot2.send_message.call_args.kwargs["chat_id"] == 12345

