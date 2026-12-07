# Special
from aiogram.fsm.state import State, StatesGroup


class AskStates(StatesGroup):
    """FSM-стани для команди /ask."""
    waiting_for_question = State()


class UploadKBStates(StatesGroup):
    """FSM-стани для завантаження MD-файлів у базу знань (kb_bot)."""
    waiting_for_file = State()
    waiting_for_slug = State()


class PostAdminStates(StatesGroup):
    """FSM-стани для адмінського вибору теми, прикріплення відео/фото та контент-плану."""
    waiting_for_custom_topic = State()  # Очікуємо введення власної теми від адміна
    preview_post = State()              # Очікуємо підтвердження/перегенерації перед публікацією
    waiting_for_media = State()         # Очікуємо відео, GIF або фото для прикріплення до посту
    waiting_for_plan_topics = State()   # Очікуємо список тем (1 рядок = 1 тема) для контент-плану


class ScreeningStates(StatesGroup):
    """FSM-стани для скринінгу протипоказань перед рекомендацією олій.

    Блоки 1–3 зберігаються між повідомленнями через FSMContext.data:
        screening_mode    — 'inactive' | 'active' | 'red_flag'
        screening_history — накопичений текст розмови (скарга + відповіді)
        original_complaint — перше повідомлення-скарга (для RAG-пошуку)
    """
    in_progress = State()   # Скринінг активний, очікуємо відповіді на питання
