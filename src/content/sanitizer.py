"""
Санітизатор некомерційності контенту бази знань doTERRA.

Бот і Mini App мають виключно інформаційно-освітній характер — ми НЕ продаємо
продукцію бренду doTERRA. Тому цей модуль гарантує відсутність у статтях,
чанках RAG та скриптах завантаження будь-яких згадок про:
- артикули, SKU, коди товарів (напр. `Артикул doTERRA: 31100001`, `SKU 60232571`, `арт. 66000309`);
- ціни, бали PV, LRP, оптове членство, знижки, умови замовлення / наявності на складі;
- комерційні заклики до купівлі («де купити», «додати в кошик», «ліміт на замовлення»).

Важливо: URL зображень (`![...](...)`) та PubMed ID (`PMID: ...`) не чіпаються.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

# Рядки, що повністю складаються з комерційних / каталожних метаданих і мають бути видалені цілком
_FULL_LINE_DROP_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Окремий рядок із артикулом / SKU / кодом товару
    re.compile(
        r"^\s*(?:[-*•🔹👑▫️]\s*)?\*{0,2}"
        r"(?:артикул(?:\s+doterra)?|doterra\s+sku|sku|код\s+товар\w*|код\s+продукт\w*|"
        r"item\s*(?:number|#|no\.?)|part\s*(?:number|#|no\.?)|product\s*(?:code|number))"
        r"\s*:?\*{0,2}\s*:?\s*[`A-Za-z0-9#\-/_.\s]+$",
        re.IGNORECASE,
    ),
    # Ціни, PV, LRP, оптове членство, комерційні умови замовлення / купівлі
    re.compile(
        r"(?:"
        r"\b(?:retail|wholesale)\s*price\b|"
        r"\b(?:оптова|роздрібна)\s+цін\w*|"
        r"\bоптове\s+членство\b|\bwholesale\s+membership\b|"
        r"\bdoTERRA\s+Rewards\s*\(LRP\)|\bLRP\b|"
        r"\b\d+(?:[.,]\d+)?\s*PV\b|\bPV\s*[:\-]\s*\d|"
        r"де\s+купити|where\s+to\s+buy|"
        r"ліміт\s+\d+\s*шт\.?\s*на\s+замовлення|limit\s+of\s+\d+\s+per\s+order|"
        r"додати\s+в\s+кошик|add\s+to\s+cart|buy\s+now|order\s+now|"
        r"дешевш\w+\s+за\s+окрему\s+купівлю|вигідніш\w+\s+за\s+окрему\s+купівлю|"
        r"(?:less\s+expensive|more\s+cost-effective)\s+than\s+(?:purchasing|buying)\s+each\s+product|"
        r"best\s+value\s+when\s+purchased"
        r")",
        re.IGNORECASE,
    ),
    # Окремий рядок із ціною (Ціна: ..., Вартість: ..., Price: ..., Cost: ...)
    re.compile(
        r"^\s*(?:[-*•🔹👑▫️]\s*)?\*{0,2}(?:ціна|вартість|price|cost)\b\*{0,2}\s*:\s*.*$",
        re.IGNORECASE,
    ),
)

# Вбудовані фрагменти SKU / артикулів усередині змістовних рядків (вирізаємо лише сам фрагмент)
_INLINE_SKU_PATTERNS: tuple[re.Pattern[str], ...] = (
    # ", артикул 66000309" / ", арт. `66000309`" / ", SKU 60232571" / "(SKU: 60232571)"
    re.compile(
        r"(?:,\s*|\s*;\s*|\s*—\s*|\s*-\s*)?"
        r"\b(?:артикул(?:\s+doterra)?|арт\.?|doterra\s+sku|sku|item\s*(?:number|#|no\.?)|"
        r"part\s*(?:number|#|no\.?)|product\s*code|код\s+товар\w*)\s*[:#№]?\s*`?[A-Za-z0-9\-]{4,16}`?",
        re.IGNORECASE,
    ),
    # Згадки "чи замовлення" / "or order" у фразах про звернення до спеціаліста
    re.compile(r"\s+чи\s+замовлення\b", re.IGNORECASE),
    re.compile(r"\s+or\s+(?:to\s+)?order\b", re.IGNORECASE),
    # "— поки є на складі" / "available while supplies last"
    re.compile(r"\s*[—–-]\s*поки\s+є\s+на\s+складі", re.IGNORECASE),
    re.compile(r"\s*available\s+while\s+supplies\s+last", re.IGNORECASE),
)

# Патерни для перевірки на витік (використовуються у скрипті перевірки та pytest)
_LEAK_CHECK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("артикул/арт.", re.compile(r"(?:\bартикул\w*|\bарт\.?\s*[:#№]?\s*`?\d{4,})", re.IGNORECASE)),
    ("SKU", re.compile(r"\bsku\b", re.IGNORECASE)),
    (
        "код товару / item number",
        re.compile(
            r"\b(?:item\s*(?:number|#|no\.?)|part\s*(?:number|#|no\.?)|"
            r"product\s*(?:code|number)|код\s+товар\w*|код\s+продукт\w*)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "8-значний код товару doTERRA",
        re.compile(r"(?<!\d)(?:601\d{5}|602\d{5}|660\d{5}|30\d{6}|31\d{6}|34\d{6}|35\d{6}|49\d{6})(?!\d)"),
    ),
    (
        "комерційні умови (ціна/PV/LRP/опт/замовлення)",
        re.compile(
            r"(?:\$\s*\d|\d+\s*(?:USD|EUR|грн|₴|€|PV)\b|"
            r"\b(?:retail|wholesale)\s*(?:price|membership)\b|"
            r"\bоптове\s+членство\b|\bLRP\b|де\s+купити|where\s+to\s+buy|"
            r"ліміт\s+\d+\s*шт\.?\s*на\s+замовлення|limit\s+of\s+\d+\s+per\s+order|"
            r"поки\s+є\s+на\s+складі|while\s+supplies\s+last|чи\s+замовлення\b)",
            re.IGNORECASE,
        ),
    ),
)


def _tidy_punctuation(line: str) -> str:
    """Акуратно виправляє дужки, коми та пробіли після видалення інлайн-фрагменту SKU."""
    # Порожні дужки "()" або "( , )"
    line = re.sub(r"\(\s*[,;:\-–—]*\s*\)", "", line)
    # Зайва кома одразу після відкритої дужки "(, " або перед закритою ", )"
    line = re.sub(r"\(\s*[,;]\s*", "(", line)
    line = re.sub(r"\s*[,;]\s*\)", ")", line)
    # Подвійні коми
    line = re.sub(r",\s*,+", ",", line)
    # Зайві пробіли перед розділовими знаками
    line = re.sub(r"\s+([.,;:])", r"\1", line)
    # Подвійні пробіли (крім відступу на початку рядка)
    leading = len(line) - len(line.lstrip(" "))
    body = re.sub(r" {2,}", " ", line[leading:]).rstrip()
    return (" " * leading) + body


def strip_commercial_and_sku_info(text: str) -> str:
    """Видаляє з тексту статті всі артикули, SKU, ціни та комерційні умови продажу.

    Рядки з тегами зображень `![...](...)` не змінюються.
    Якщо у тексті немає комерційних/SKU згадок, повертає вихідний рядок без змін.
    """
    if not text:
        return text

    changed = False
    out_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()

        # Не чіпаємо теги зображень — у URL CDN doTERRA часто є номери продуктів
        if stripped.startswith("!["):
            out_lines.append(line)
            continue

        # Якщо весь рядок — комерційна/артикульна метаінформація, видаляємо його
        if stripped and any(rx.search(stripped) for rx in _FULL_LINE_DROP_PATTERNS):
            changed = True
            continue

        cleaned = line
        for rx in _INLINE_SKU_PATTERNS:
            if rx.search(cleaned):
                cleaned = rx.sub("", cleaned)
                cleaned = _tidy_punctuation(cleaned)
                changed = True

        out_lines.append(cleaned)

    if not changed:
        return text

    result = "\n".join(out_lines)
    # Прибираємо понад 2 порожні рядки поспіль, що могли утворитися після видалення рядка
    result = re.sub(r"\n{3,}", "\n\n", result)
    if text.endswith("\n") and not result.endswith("\n"):
        result += "\n"
    return result


def find_commercial_or_sku_leaks(text: str) -> list[tuple[int, str, str]]:
    """Повертає список знайдених витоків `[(line_no, reason, line_preview), ...]`."""
    leaks: list[tuple[int, str, str]] = []
    for lineno, line in enumerate((text or "").splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("!["):
            continue
        # Ігноруємо URL та PubMed ID (PMID)
        check_s = re.sub(r"https?://\S+", "", s)
        check_s = re.sub(r"PMID\s*[:#]?\s*\d+", "", check_s, flags=re.IGNORECASE)
        for reason, rx in _LEAK_CHECK_PATTERNS:
            if rx.search(check_s):
                leaks.append((lineno, reason, s[:140]))
                break
    return leaks


def sanitize_markdown_folders(
    folders: list[Path] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Очищує та перевіряє всі .md файли бази знань від артикулів, SKU та комерційних згадок."""
    project_root = Path(__file__).resolve().parent.parent.parent
    content_dir = project_root / "src" / "content"
    if folders is None:
        folders = [
            content_dir / "products",
            content_dir / "products" / "en",
            content_dir / "symphony_of_the_cells",
            content_dir / "symphony_of_the_cells" / "en",
            content_dir / "books",
            content_dir / "books" / "en",
            content_dir / "docs",
        ]

    checked = 0
    cleaned_files: list[str] = []
    remaining_leaks: list[dict[str, Any]] = []

    for fld in folders:
        if not fld.exists():
            continue
        for md_path in sorted(fld.glob("*.md")):
            checked += 1
            orig = md_path.read_text(encoding="utf-8")
            cleaned = strip_commercial_and_sku_info(orig)
            if cleaned != orig:
                cleaned_files.append(str(md_path.relative_to(project_root)))
                if not dry_run:
                    md_path.write_text(cleaned, encoding="utf-8")
            leaks = find_commercial_or_sku_leaks(cleaned if not dry_run else orig)
            if leaks:
                remaining_leaks.append({
                    "file": str(md_path.relative_to(project_root)),
                    "leaks": leaks,
                })

    return {
        "checked": checked,
        "cleaned_files": cleaned_files,
        "remaining_leaks": remaining_leaks,
    }
