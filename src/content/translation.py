# Standard
import asyncio
import re
from pathlib import Path
# Special
# Local
from src.LLMProvider import GeminiFlashProvider as LLM
from src.content.image_verifier import (
    extract_image_from_markdown,
    print_verification_report,
    verify_all_content_images,
    verify_image_url,
)
from src.content.sanitizer import strip_commercial_and_sku_info


prompt = """
МЕТА
- Твоє завдання перекласти наданий текст із FILE на англійську мову.
- Формат тексту має бути збережений.
- Не пиши зайвого, а лише переклад.
- Видалення змістовного тексту заборонено, але НЕ включай жодних артикулів, SKU, кодів товарів, цін, балів PV/LRP чи комерційних умов купівлі/продажу (бот не продає продукцію).

FILE
{text}"""


async def translate_file(target_file: Path, is_retranslate: bool = False) -> bool:
    """Створює, якщо не існує, файл із таким же іменем як target_file та записує в нього переклад.
    - Якщо is_retranslate = True, то переписує існуючий файл теж.
    - Гарантує збереження та валідність фотографії (перевірка на 404 / 403)."""
    f = target_file
    is_translated = False

    if f.exists():
        f_trans = f.parent / "en" / f.name

        if not f_trans.exists() or is_retranslate:
            text = strip_commercial_and_sku_info(f.read_text(encoding="utf-8"))
            orig_tag, orig_url = extract_image_from_markdown(text)

            # Перевіряємо доступність оригінального фото
            if orig_url:
                ok, code, msg = verify_image_url(orig_url)
                if not ok:
                    print(f"⚠️ [translate] Увага: фото в {f.name} повернуло {code} ({msg}): {orig_url}")

            response = await LLM().generate_content(
                prompt.format(text=text),
                MAX_RETRIES=5,
                models=["gemini-3.6-flash"],
            )
            text_trans = (response.text or "").strip()

            if text_trans:
                text_trans = strip_commercial_and_sku_info(text_trans)
                # Гарантуємо збереження оригінального валідного тегу зображення
                # (запобігає пошкодженню URL / токенів моделями LLM)
                if orig_tag:
                    text_trans = re.sub(r"^!\[[^\]]*\]\([^)]+\)\s*", "", text_trans.strip())
                    text_trans = f"{orig_tag}\n\n{text_trans}\n"

                    # Перевіряємо, чи провантажується фінальне фото
                    ok_fin, code_fin, msg_fin = verify_image_url(orig_url)
                    if not ok_fin:
                        print(f"🔴 [translate] Фото в {f.name} не завантажилося ({code_fin}): {msg_fin}")
                    else:
                        print(f"🟢 [translate] Фото в {f.name} успішно провантажилося (200 OK)")

                f_trans.parent.mkdir(parents=True, exist_ok=True)
                f_trans.write_text(text_trans, encoding="utf-8")
                is_translated = True

    return is_translated


async def translate_folder(folder: Path, is_retranslate: bool = False) -> None:
    """Перекладає усі .md файли у target_folder.
    - Якщо is_retranslate = True, то переписує існуючі файли теж."""
    if folder.exists() and folder.is_dir():
        files = list(folder.glob("*.md"))
        total = len(files)

        counter = 0


        async def translate_file_with_counter(f):
            nonlocal counter
            msg = ""

            is_translated = await translate_file(f, is_retranslate)

            if is_translated:
                counter += 1
                msg = f"🟢 Перекладено:"
            else:
                msg = f"🔴 Не перекладено:"

            print(f"{msg} {f.name}. Total success {counter}/{total}")


        await asyncio.gather(
            *(translate_file_with_counter(f) for f in files)
        )


async def translate_folders(path: Path, folder_names: list[str], is_retranslate: bool = False) -> None:
    """Перекладає усі .md файли у target_folders.
    - path - шлях до батьківської папки де розміщені всі folder_names.
    - folder_names - список назв папок.
    - Якщо is_retranslate = True, то переписує існуючі файли теж."""
    for folder in (path / folder_name for folder_name in folder_names):
        if folder.exists() and folder.is_dir():
            await translate_folder(folder, is_retranslate)

    # Автоматична перевірка прогрузки фотографій після завершення перекладу
    print("\n📸 Запуск перевірки прогрузки фотографій...")
    target_dirs = [path / fn / "en" for fn in folder_names if (path / fn / "en").exists()]
    if target_dirs:
        stats = verify_all_content_images(folders=target_dirs)
        print_verification_report(stats)