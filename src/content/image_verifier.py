"""
Модуль перевірки доступності та валідності фотографій товарів doTERRA.

Забезпечує:
1. Перевірку завантаження фото (HTTP 200 OK, не 404, не 403, валідний Content-Type).
2. Перевірку локальних студійних фото (/images/products/...).
3. Вилучення та збереження тегів зображень із Markdown без спотворень.
4. Масову багатопотокову перевірку всієї бази знань.
"""

from __future__ import annotations

import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
CONTENT_DIR = PROJECT_ROOT / "src" / "content"

# SSL-контекст для стабільної роботи на Windows із будь-якими сертифікатами CDN doTERRA
_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

_BAD_SUBSTRINGS = (
    "fallback_image",
    "default-image",
    "new-default-image",
    "-za-en-web.",
    "-sg-en-web.",
    "-il-en-web.",
    "-mx-es-web.",
    "-br-pt-web.",
    "prod-unavailable",
    "pool=wave0",
    "social_media",
    "placeholder",
    "тут_буде",
)


def extract_image_from_markdown(md_text: str) -> tuple[str, str]:
    """Витягує повний тег ![...](url) та чистий URL із перших рядків Markdown.

    Повертає (full_tag, url) або ("", "").
    """
    for line in (md_text or "").splitlines()[:8]:
        line = line.strip()
        if line.startswith("![") and "](" in line:
            m = re.search(r"(!\[[^\]]*\]\(([^)]+)\))", line)
            if m:
                full_tag = m.group(1).strip()
                url = m.group(2).strip()
                return full_tag, url
    return "", ""


_TRANSIENT_HTTP_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
_RANGE_RETRY_HTTP_CODES = frozenset({403, 405, 416})


def verify_image_url(
    url: str,
    base_dir: Path | None = None,
    timeout: float = 6.0,
    retries: int = 0,
) -> tuple[bool, int, str]:
    """Перевіряє, чи фото реально завантажується і чи не повертає 404 / 403.

    Повертає:
        (is_ok: bool, status_code: int, message: str)
    """
    if not url or not isinstance(url, str):
        return False, 0, "Порожній URL"

    url = url.strip()
    low = url.lower()

    for bad in _BAD_SUBSTRINGS:
        if bad in low:
            return False, 404, f"Заборонений або неробочий URL-патерн ({bad})"

    # 1. Локальне зображення (/images/...)
    if url.startswith("/images/"):
        root = base_dir or CONTENT_DIR
        rel = url.lstrip("/")
        if rel.startswith("content/"):
            rel = rel[len("content/"):]
        local_file = root / rel
        if local_file.exists() and local_file.is_file() and local_file.stat().st_size > 100:
            return True, 200, f"Локальне фото знайдено ({local_file.stat().st_size} байт)"
        return False, 404, f"Локальний файл не знайдено: {local_file}"

    # 2. Відносні шляхи без схеми
    if not url.startswith(("http://", "https://")):
        return False, 0, f"Невідомий формат URL: {url}"

    # 3. Мережевий запит (GET з Range: bytes=0-2048 для економії трафіку та високої швидкості;
    # при retries > 0 робить повторні спроби без Range або після паузи для стабільності на CDN/WAF)
    attempts = max(1, int(retries) + 1)
    last_result: tuple[bool, int, str] = (False, 0, "Невідома помилка")

    for attempt in range(attempts):
        headers = {
            "User-Agent": _UA,
            "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
        }
        if attempt == 0:
            headers["Range"] = "bytes=0-2048"

        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
                status = resp.status
                ct = resp.headers.get("Content-Type", "").lower()
                if status in (200, 206):
                    # Перевіряємо, чи повернувся контент або зображення
                    if "html" in ct and "image" not in ct:
                        return False, status, f"Повернуто HTML замість зображення ({ct})"
                    return True, status, f"HTTP {status} OK ({ct})"
                last_result = (False, status, f"HTTP {status}")
        except urllib.error.HTTPError as e:
            last_result = (False, e.code, f"HTTP Error {e.code}")
            if e.code not in _TRANSIENT_HTTP_CODES and e.code not in _RANGE_RETRY_HTTP_CODES:
                return last_result
        except urllib.error.URLError as e:
            last_result = (False, 0, f"Помилка мережі: {e.reason}")
        except Exception as e:
            last_result = (False, 0, f"Помилка: {e}")

        if attempt + 1 < attempts:
            time.sleep(0.4 * (attempt + 1))

    return last_result


def verify_markdown_file_image(
    file_path: Path,
    base_dir: Path | None = None,
    timeout: float = 6.0,
) -> dict[str, Any]:
    """Витягує та перевіряє фото з одного .md файлу."""
    if not file_path.exists():
        return {
            "file": str(file_path),
            "name": file_path.name,
            "has_image": False,
            "url": "",
            "is_ok": False,
            "status_code": 404,
            "message": "Файл не існує",
        }

    try:
        text = file_path.read_text(encoding="utf-8")
    except Exception as e:
        return {
            "file": str(file_path),
            "name": file_path.name,
            "has_image": False,
            "url": "",
            "is_ok": False,
            "status_code": 0,
            "message": f"Помилка читання файлу: {e}",
        }

    full_tag, url = extract_image_from_markdown(text)
    if not url:
        return {
            "file": str(file_path),
            "name": file_path.name,
            "has_image": False,
            "url": "",
            "is_ok": False,
            "status_code": 0,
            "message": "Тег зображення відсутній у заголовку",
        }

    is_ok, status_code, message = verify_image_url(url, base_dir=base_dir, timeout=timeout)
    return {
        "file": str(file_path),
        "name": file_path.name,
        "has_image": True,
        "url": url,
        "is_ok": is_ok,
        "status_code": status_code,
        "message": message,
    }


def verify_all_content_images(
    folders: list[Path] | None = None,
    max_workers: int = 12,
    timeout: float = 8.0,
    retries: int = 2,
) -> dict[str, Any]:
    """Масово перевіряє завантаження всіх фотографій у статтях бази знань."""
    if folders is None:
        folders = [
            CONTENT_DIR / "products",
            CONTENT_DIR / "products" / "en",
            CONTENT_DIR / "symphony_of_the_cells",
            CONTENT_DIR / "symphony_of_the_cells" / "en",
            CONTENT_DIR / "books",
            CONTENT_DIR / "books" / "en",
        ]

    files: list[Path] = []
    for fld in folders:
        if fld.exists():
            for p in fld.glob("*.md"):
                # Пропускаємо технічні гайди
                if p.stem[0].isdigit() and "_Гід" in p.stem:
                    continue
                files.append(p)

    # Збираємо унікальні URL для зменшення кількості мережевих запитів
    url_to_files: dict[str, list[Path]] = {}
    files_without_images: list[Path] = []

    for f in files:
        try:
            txt = f.read_text(encoding="utf-8")
            _, url = extract_image_from_markdown(txt)
            if url:
                url_to_files.setdefault(url, []).append(f)
            else:
                files_without_images.append(f)
        except Exception:
            files_without_images.append(f)

    # Багатопотокова перевірка унікальних URL
    url_results: dict[str, tuple[bool, int, str]] = {}

    def _check_one(u: str) -> tuple[str, bool, int, str]:
        ok, code, msg = verify_image_url(u, base_dir=CONTENT_DIR, timeout=timeout, retries=retries)
        return u, ok, code, msg

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        for u, ok, code, msg in executor.map(_check_one, url_to_files.keys()):
            url_results[u] = (ok, code, msg)

    bad_images: list[dict[str, Any]] = []
    passed_count = 0

    for u, (ok, code, msg) in url_results.items():
        if ok:
            passed_count += len(url_to_files[u])
        else:
            for f in url_to_files[u]:
                bad_images.append({
                    "file": str(f),
                    "name": f.name,
                    "url": u,
                    "status_code": code,
                    "message": msg,
                })

    return {
        "total_files": len(files),
        "files_with_images": len(files) - len(files_without_images),
        "files_without_images": [str(f) for f in files_without_images],
        "unique_urls": len(url_to_files),
        "passed": passed_count,
        "failed": len(bad_images),
        "bad_images": bad_images,
    }


def print_verification_report(stats: dict[str, Any]) -> bool:
    """Виводить структурований звіт у консоль та повертає True, якщо всі фото провантажилися."""
    print("=" * 70)
    print(" 📸 ПЕРЕВІРКА ПРОГРУЗКИ ЗОБРАЖЕНЬ ТА ВІДСУТНОСТІ 404 / 403")
    print("=" * 70)
    print(f" Всього перевірено файлів:  {stats['total_files']}")
    print(f" Файлів із фотографіями:   {stats['files_with_images']}")
    print(f" Унікальних посилань:      {stats['unique_urls']}")
    print(f" 🟢 Успішно завантажено:    {stats['passed']}")
    print(f" 🔴 Помилок (404/403/збій): {stats['failed']}")

    if stats["bad_images"]:
        print("\n❌ СПИСОК БИТИХ ЗОБРАЖЕНЬ:")
        for item in stats["bad_images"]:
            print(f"  • [{item['status_code']}] {item['name']}: {item['message']}")
            print(f"    URL: {item['url']}")
        print("=" * 70)
        return False
    else:
        print("\n✨ ВСІ ЗОБРАЖЕННЯ УСПІШНО ПРОГРУЖАЮТЬСЯ (НЕМАЄ 404 АБО 403)!")
        print("=" * 70)
        return True
