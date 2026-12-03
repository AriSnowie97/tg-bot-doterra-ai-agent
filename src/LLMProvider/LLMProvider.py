# Standard
import os
import re
import asyncio
import time
import sys
from abc import ABC, abstractmethod

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
# Special
from google.genai import types
# Local
from src.safety import redact, key_fingerprint
from .budget import budget_manager

# Жорстка стеля звернень до Gemini на один generate_content (ключі × моделі × повтори)
MAX_TOTAL_CALLS = 12
# Таймаути: один завислий 503-вузол Gemini не повинен тримати користувача 9 хвилин
PER_CALL_TIMEOUT_SECONDS = float(os.getenv("LLM_CALL_TIMEOUT", "18"))
TOTAL_GENERATION_TIMEOUT_SECONDS = float(os.getenv("LLM_TOTAL_TIMEOUT", "45"))

class LLMProvider(ABC):
    """LLMProvider - інтерфейс для LLMs, абстрактний клас, що
    описує необхідні змінні та методи для класів-нащадків."""

    def embed_content(self, content, MAX_RETRIES: int = 1):
        """Генерація embedding для введеного content з захистом від блокування потоків."""
        last_error = None

        # Перевірка глобального бюджету перед зверненням до API
        budget_manager.check_and_consume("embed")

        for attempt in range(1, MAX_RETRIES + 2):
            for api_key in self.LLM_API_KEYS:
                try:
                    response = self._embed_content(api_key, content)
                    return response
                except Exception as e:
                    error_str = str(e)
                    last_error = e

                    if "429" in error_str or "RESOURCE_EXHAUSTED" in error_str:
                        print(f"[agent] 429 on embed_content with key #{key_fingerprint(api_key)}")
                        continue
                    
                    print(f"[agent] Error on embed_content with key #{key_fingerprint(api_key)}: {redact(e)}")
                    continue
            
            # Якщо всі ключі перебрані і спроба ще є — короткий бекофф (макс 1.5 секунди)
            if attempt <= MAX_RETRIES:
                parsed_delay = self._parse_retry_delay(str(last_error))
                delay = min(parsed_delay or 1.0, 1.5)
                print(f"[agent] All keys failed. Quick sleep {delay}s before attempt {attempt+1}")
                time.sleep(delay)
            else:
                break

        raise RuntimeError(f"Для {self.NAME} усі API-ключі недоступні. {redact(last_error)}")


    def _parse_retry_delay(self, error_str: str) -> float | None:
        """Витягує retryDelay із тексту помилки Gemini (формат: 'N.NNs' або 'Ns')."""
        match = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+\.?\d*)\s*s", error_str)
        if match:
            return float(match.group(1)) + 1.0  # +1с буфер
        return None


    async def generate_content(self,
                               content: str,
                               config: types.GenerateContentConfigOrDict | None = None,
                               MAX_RETRIES: int = 2,
                               models: list[str] | None = None) -> str:
        """Генерація відповіді на основі prompt."""
        models = models if models is not None else self.GENERATION_MODELS
        api_keys = [k for k in self.LLM_API_KEYS if k and k.strip()]
        if not api_keys:
            raise RuntimeError(f"Для {self.NAME} не налаштовано жодного API-ключа.")
        last_error: Exception | None = None
        calls = 0
        deadline = time.monotonic() + TOTAL_GENERATION_TIMEOUT_SECONDS

        # Перевірка глобального бюджету перед зверненням до генеративної моделі
        budget_manager.check_and_consume("generate")

        for attempt in range(1, MAX_RETRIES + 2):
            for api_key in api_keys:
                for model in models:
                    remaining = deadline - time.monotonic()
                    if calls >= MAX_TOTAL_CALLS or remaining <= 1.0:
                        break
                    calls += 1
                    call_timeout = min(PER_CALL_TIMEOUT_SECONDS, remaining)
                    try:
                        response = await asyncio.wait_for(
                            asyncio.to_thread(
                                self._generate_content,
                                api_key=api_key,
                                model=model,
                                content=content,
                                config=config
                            ),
                            timeout=call_timeout,
                        )

                        if response.text is None:
                            candidates = response.candidates or []
                            finish_reason = candidates[0].finish_reason if candidates else "unknown"
                            raise ValueError(f"response.text=None, finish_reason={finish_reason}, model={model}")
                        else:
                            print(f"[agent] ✅ Success: key=#{key_fingerprint(api_key)}, model={model}")
                            return response

                    except asyncio.TimeoutError as e:
                        last_error = TimeoutError(f"timeout {call_timeout:.0f}s on model={model}")
                        print(f"[agent] ⏱️ Timeout ({call_timeout:.0f}s) on model={model}, key=#{key_fingerprint(api_key)} -> next")
                        continue

                    except Exception as e:
                        error_str = str(e)
                        last_error = e

                        is_404 = "404" in error_str or "NOT_FOUND" in error_str
                        if is_404:
                            print(f"[agent] 404 model not found, skip: {model}")
                            continue

                        is_429 = "429" in error_str or "RESOURCE_EXHAUSTED" in error_str
                        if is_429:
                            print(f"[AI_TRAFFIC] 🛑 429 RESOURCE EXHAUSTED від Google Gemini API (model={model}, key=#{key_fingerprint(api_key)}) -> перемикання на наступний ключ/модель", flush=True)
                            continue

                        is_503 = "503" in error_str or "UNAVAILABLE" in error_str
                        if is_503:
                            print(f"[agent] 503 on model={model}, key=#{key_fingerprint(api_key)} -> next")
                            continue

                        print(f"[agent] Unknown error on model={model}: {redact(e)}")
                        continue
                if calls >= MAX_TOTAL_CALLS or time.monotonic() >= deadline:
                    break

            if calls >= MAX_TOTAL_CALLS or time.monotonic() >= deadline:
                print(f"[agent] Call/time budget exhausted (calls={calls}), giving up.")
                break

            if attempt <= MAX_RETRIES:
                delay = min(attempt * 1.5, 3.0)
                print(f"[agent] All keys/models failed. Sleeping {delay}s before attempt {attempt+1}")
                await asyncio.sleep(delay)
            else:
                break

        raise RuntimeError(
            f"Усі Gemini API-ключі та моделі недоступні. "
            f"Остання помилка: {redact(last_error)}"
        )


    # Mandatory variables
    @property
    @abstractmethod
    def NAME(self):
        """Ім'я класу Provider."""
        pass

    @property
    @abstractmethod
    def LLM_API_KEYS(self):
        """Список Api ключів."""
        pass

    @property
    @abstractmethod
    def EMBED_MODELS(self):
        """Список моделей для embedding."""
        pass

    @property
    @abstractmethod
    def GENERATION_MODELS(self):
        """Список моделей для генерації контенту."""
        pass


    # Mandatory methods
    @abstractmethod
    def _get_client(self, api_key: str):
        """Отримання клієнта LLM."""
        pass


    @abstractmethod
    def _embed_content(self, api_key: str, content: str) -> list[float]:
        """Приватний допоміжний метод для публічного embed_content. 
        Генерація embedding для введеного content."""
        pass


    @abstractmethod
    def _generate_content(self, api_key: str, model: str, content: str,
                          config: types.GenerateContentConfigOrDict | None = None,) -> str:
        """Приватний допоміжний метод для публічного generate_content."""
        pass