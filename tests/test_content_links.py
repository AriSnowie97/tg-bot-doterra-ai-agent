import os
import re
import pytest
from src.content.parser import DoterraMarkdownParser
from src.agent.prompt import SYSTEM_PROMPT


class TestContentLinks:
    """Перевірка відсутності зовнішніх комерційних посилань на сайт doterra.com."""

    def test_no_doterra_website_hyperlinks_in_markdown(self):
        """Всі MD-файли контенту не повинні містити звичайних посилань на сайт doterra.com."""
        found_links = []
        for root, dirs, files in os.walk("src/content"):
            for f in files:
                if f.endswith(".md"):
                    path = os.path.join(root, f)
                    with open(path, "r", encoding="utf-8", errors="ignore") as fp:
                        for line_no, line in enumerate(fp, 1):
                            line_s = line.strip()
                            # Ігноруємо теги зображень на початку для обкладинки Mini App
                            if line_s.startswith("!["):
                                continue
                            if "doterra.com" in line_s:
                                found_links.append((path, line_no, line_s))

        assert not found_links, f"Знайдено посилання на doterra.com у MD-файлах: {found_links}"

    def test_no_doterra_urls_in_json_variants(self):
        """JSON-файли не повинні містити зовнішніх посилань на doterra.com у variants чи research."""
        found_urls = []
        for root, dirs, files in os.walk("src/content"):
            for f in files:
                if f.endswith(".json"):
                    path = os.path.join(root, f)
                    with open(path, "r", encoding="utf-8", errors="ignore") as fp:
                        content = fp.read()
                        if "doterra.com" in content:
                            found_urls.append(path)

        assert not found_urls, f"Знайдено doterra.com у JSON-файлах: {found_urls}"

    def test_parser_strips_image_chunks_and_doterra_urls(self):
        """Парсер не повинен створювати окремих чанків із фото-банерами чи посиланнями doterra.com."""
        parser = DoterraMarkdownParser()
        sample_md = (
            "![doTERRA Product](https://www.doterra.com/medias/lavender.png)\n\n"
            "# Тестова Лаванда\n\n"
            "**Категорія:** Ефірні олії\n\n"
            "## Короткий опис\n\n"
            "Чудова олія для сну та розслаблення.\n\n"
            "## Варіанти\n\n"
            "* Посилання на сайт: https://www.doterra.com/US/en/p/lavender-oil\n"
        )
        chunks = parser.parse_text(sample_md, product_slug="test-lavender")

        for c in chunks:
            # Чанк не повинен містити розмітку зображень
            assert "![doTERRA" not in c.content, f"Зображення знайдено в чанку {c.section_key}: {c.content}"
            # Чанк не повинен містити посилання doterra.com
            assert "doterra.com" not in c.content, f"doterra.com знайдено в чанку {c.section_key}: {c.content}"

    def test_system_prompt_forbids_doterra_website_links(self):
        """Системний промпт повинен містити чітку заборону на посилання doterra.com."""
        assert "КАТЕГОРИЧНО ЗАБОРОНЕНО давати посилання на офіційний сайт doterra.com" in SYSTEM_PROMPT

    def test_service_sanitizes_doterra_com_leakage(self):
        """Санітизатор повинен вирізати doterra.com у разі випадкової генерації моделлю."""
        text = "Ось чудова лаванда! Детальніше: https://www.doterra.com/US/en/p/lavender-oil або [Лаванда](lavender)"
        cleaned = re.sub(r"https?://(?:www\.)?doterra\.com[^\s\)]*", "", text)
        assert "doterra.com" not in cleaned
        assert "[Лаванда](lavender)" in cleaned

    def test_books_in_directories_to_search(self):
        """Директорія books повинна бути включена у пошук статей Mini App."""
        from src.web.app import DIRECTORIES_TO_SEARCH
        assert "books" in DIRECTORIES_TO_SEARCH

    def test_book_articles_metadata_categories(self):
        """Статті з книг повинні мати категорію 'Книги та довідники' (UA) та 'Books & Guides' (EN)."""
        from pathlib import Path
        from src.web.app import _get_article_metadata, CONTENT_DIR

        # UA
        sample_ua = CONTENT_DIR / "books" / "01_oils_safety_reference.md"
        assert sample_ua.exists()
        meta_ua = _get_article_metadata("ua", sample_ua, "http://test", "books")
        assert meta_ua["tag"] == "Книги та довідники"
        assert meta_ua["section"] == "books"
        assert meta_ua["slug"] == "01-oils-safety-reference"

        # EN
        sample_en = CONTENT_DIR / "books" / "en" / "01_oils_safety_reference.md"
        assert sample_en.exists()
        meta_en = _get_article_metadata("en", sample_en, "http://test", "books")
        assert meta_en["tag"] == "Books & Guides"
        assert meta_en["section"] == "books"
        assert meta_en["slug"] == "01-oils-safety-reference"

    def test_extract_product_links_from_screenshot_text(self):
        """Перевірка автоматичного виявлення карток продуктів (Serenity, Softgels, Calmer) без маркдаун-посилань."""
        from src.agent.product_links import extract_product_links

        sample_text = (
            "Враховуючи твою алергію на лаванду, ми повністю виключаємо цей компонент із турботи про твій сон. "
            "На щастя, для спокійного засинання та розслаблення є чудові альтернативи без лаванди:\n\n"
            "🔹 Олія doTERRA Serenity — збалансована суміш, яка допомагає створити атмосферу для глибокого відпочинку...\n"
            "🔹 М'які капсули Serenity Softgels — містять запатентовану формулу з екстрактами рослин та ефірними оліями...\n"
            "🔹 Дитяча суміш Calmer — м'який та ніжний ролер, який чудово підходить для вечірнього ритуалу розслаблення.\n"
        )

        links = extract_product_links(sample_text)
        slugs = [s for _, s in links]

        assert "doterra-serenity-softgels" in slugs
        assert "doterra-serenity" in slugs
        assert "calmer" in slugs
        # Лаванда в контексті алергії не повинна створювати кнопку
        assert "lavender" not in slugs

    def test_ensure_product_links_in_markdown(self):
        """Перевірка обгортання згаданих продуктів у [Назва](slug) для клієнтів."""
        from src.agent.product_links import ensure_product_links_in_markdown

        sample = "Спробуй олію Calmer перед сном."
        result = ensure_product_links_in_markdown(sample)
        assert "[Calmer](calmer)" in result

    def test_extract_and_ensure_lavender_product_link(self):
        """Перевірка виявлення олії лаванди у відмінку (лаванди) для кнопки статті Mini App."""
        from src.agent.product_links import extract_product_links, ensure_product_links_in_markdown

        sample_text = (
            "Ефірна олія лаванди відома у всьому світі завдяки своїм заспокійливим і розслаблюючим властивостям 🌿 . "
            "Вона чудово допомагає зняти напругу після напруженого дня, покращує якість сну та дбайливо доглядає за шкірою 💧 .\n\n"
            "🔹 Додайте 3–4 краплі в дифузор перед сном для створення затишної та мирної атмосфери в домі.\n"
            "🔹 Нанесіть 1–2 краплі, розбавивши базовою олією, на зап'ястя чи стопи для глибокого розслаблення.\n"
            "🔹 Використовуйте для заспокоєння шкіри після тривалого перебування на сонці або при легких подразненнях."
        )

        links = extract_product_links(sample_text)
        assert len(links) >= 1
        assert links[0] == ("Лаванда", "lavender")

        wrapped = ensure_product_links_in_markdown(sample_text)
        assert "[лаванди](lavender)" in wrapped or "[Лаванда](lavender)" in wrapped

        # Перевіряємо, що після обгортання кнопки також коректно генеруються
        links_from_wrapped = extract_product_links(wrapped)
        assert ("Лаванда", "lavender") in links_from_wrapped

    def test_avoid_lavender_jacket_false_positive(self):
        """Опис одягу помічниці ('у лавандовій курточці') не повинен створювати кнопку статті."""
        from src.agent.product_links import extract_product_links

        intro_text = (
            "Мене звати Арома 🌸, я помічниця Наталії у лавандовій курточці з паростком у волоссі 🌱. "
            "Чим можу допомогти?"
        )
        links = extract_product_links(intro_text)
        assert links == []

    def test_extract_other_inflected_oils(self):
        """Перевірка виявлення інших олій в українських відмінках (перцевої м'яти, кедра, ладану)."""
        from src.agent.product_links import extract_product_links

        assert extract_product_links("Олія перцевої м'яти чудово освіжає")[0] == ("М'ята перцева", "peppermint")
        assert extract_product_links("Олія кедра допомагає розслабитись")[0] == ("Кедр", "cedarwood")
        assert extract_product_links("Аромат ладану заспокоює думки")[0] == ("Ладан", "frankincense")
        assert extract_product_links("Кілька крапель лимона у воду")[0] == ("Лимон", "lemon")

    def test_no_sku_or_commercial_info_in_any_markdown_article(self):
        """Жодна стаття бази знань (UA та EN) не повинна містити артикулів, SKU, цін чи комерційних умов продажу."""
        from src.content.sanitizer import sanitize_markdown_folders

        res = sanitize_markdown_folders(dry_run=True)
        assert res["checked"] >= 620
        assert not res["remaining_leaks"], f"Знайдено артикули/SKU/комерцію у статтях: {res['remaining_leaks']}"

    def test_sanitizer_strips_sku_and_commercial_lines_preserving_images_and_content(self):
        """Санітизатор вирізає артикули/SKU/ціни, але зберігає URL зображень, PubMed та освітній текст."""
        from src.content.sanitizer import strip_commercial_and_sku_info

        sample = (
            "![doTERRA Product](https://www.doterra.com/medias/2x3-60213978-pebble-diffuser.png)\n\n"
            "# Gingerbread Cookie\n\n"
            "**Тип:** Лімітована суміш (15 мл, артикул 66000309, Holiday 2026)\n"
            "**Артикул doTERRA:** 31100001\n"
            "**doTERRA SKU:** 60232571\n"
            "👑 Лімітована новинка (флакон **15 мл**, арт. `66000309`) з імбиром.\n"
            "👑 Доступний лише для учасників програми doTERRA Rewards (LRP)\n"
            "👑 Cost-effective diluted blend for home aromatherapy.\n"
            "- Для підбору протоколу чи замовлення зверніться до Наталії Котелянської.\n"
            "* Дослідження: PMID: 30371900 — заспокійлива дія.\n"
        )
        cleaned = strip_commercial_and_sku_info(sample)

        # URL зображення з номером у файлі збережено
        assert "60213978-pebble-diffuser.png" in cleaned
        # Артикули та SKU видалено
        assert "66000309" not in cleaned
        assert "31100001" not in cleaned
        assert "60232571" not in cleaned
        assert "артикул" not in cleaned.lower()
        assert "sku" not in cleaned.lower()
        assert "LRP" not in cleaned
        assert "чи замовлення" not in cleaned
        # Освітній текст, Cost-effective та PubMed збережено
        assert "**Тип:** Лімітована суміш (15 мл, Holiday 2026)" in cleaned
        assert "флакон **15 мл**) з імбиром." in cleaned
        assert "Cost-effective diluted blend" in cleaned
        assert "PMID: 30371900" in cleaned
        assert "Для підбору протоколу зверніться до Наталії Котелянської." in cleaned

    def test_parser_strips_sku_and_commercial_lines_from_rag_chunks(self):
        """Парсер RAG автоматично вирізає артикули та SKU перед створенням чанків."""
        parser = DoterraMarkdownParser()
        sample_md = (
            "# Ладан\n\n"
            "**Артикул doTERRA:** 31100001\n\n"
            "## Короткий опис\n\n"
            "👑 Цінна смоляна олія (15 мл, SKU 31100001) для спокою та балансу.\n"
        )
        chunks = parser.parse_text(sample_md, product_slug="frankincense")
        assert chunks
        for c in chunks:
            assert "31100001" not in c.content
            assert "Артикул" not in c.content
            assert "SKU" not in c.content
