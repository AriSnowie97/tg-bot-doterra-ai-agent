"""
doTERRA Bot — Мінімальний веб-сервер для перегляду MD-документів.

Маршрути:
    GET /           — список усіх документів
    GET /docs/{slug} — повний вміст MD-файлу (відрендерений у HTML)

Запуск:
    uvicorn src.web.app:app --host 0.0.0.0 --port 8000

Змінні оточення:
    DOCS_BASE_URL   — публічний URL цього сервера (для посилань у боті)
"""

# Standard
import functools
import hashlib
import html
import os
from pathlib import Path
import unicodedata
# Special
import re
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import markdown

from pydantic import BaseModel, Field
import nh3
from src.web.auth import require_service_token, require_telegram_user
from src.agent import generate_response
from src.content.parser import slugify
from src.content.sanitizer import strip_commercial_and_sku_info
from src.catalog_sync import get_catalog_overrides, get_override_doc
from src.safety import redact
from src.security_log import log_security_event
from src.agent.specialist import (
    has_cat_mention,
    has_red_flags,
    is_crisis,
    is_emergency,
    is_prompt_injection,
)

# ---------------------------------------------------------------------------
# Налаштування
# ---------------------------------------------------------------------------

DOCS_DIR = Path(__file__).parent.parent / "content" / "docs"

app = FastAPI(title="doTERRA Docs Viewer", docs_url=None, redoc_url=None)

# Додаємо CORS для того, щоб React (який запущено на іншому порту чи домені) міг робити запити
from fastapi.middleware.cors import CORSMiddleware

# Дозволені origin'и (через кому). Підтримуємо GitHub Pages та власний домен Railway.
CORS_ORIGINS = [
    o.strip()
    for o in os.getenv(
        "CORS_ORIGINS",
        "https://arisnowie97.github.io,https://tg-bot-doterra-ai-agent-production.up.railway.app",
    ).split(",")
    if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-Telegram-Init-Data"],
)

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    """Базові заголовки безпеки для всіх відповідей API та HTML-сторінок."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.url.path.startswith("/app"):
        # Telegram Web / Desktop відкривають Mini App в iframe — не блокуємо його через X-Frame-Options
        if request.url.path in ("/app", "/app/", "/app/index.html"):
            response.headers.setdefault("Cache-Control", "no-cache")
    else:
        response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "cross-origin")
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    elif request.url.path.startswith("/images/"):
        if "v" in request.query_params:
            response.headers.setdefault("Cache-Control", "public, max-age=604800")
        else:
            response.headers.setdefault("Cache-Control", "no-cache")
    return response


# Монтуємо папку з картинками
IMAGES_DIR = Path(__file__).parent.parent / "content" / "images"
IMAGES_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/images", StaticFiles(directory=str(IMAGES_DIR)), name="images")


@functools.lru_cache(maxsize=2048)
def _cached_file_hash(path_str: str, mtime_ns: int, size: int) -> str:
    """Короткий детермінований SHA-256 хеш вмісту файлу (оновлюється автоматично при зміні файлу)."""
    return hashlib.sha256(Path(path_str).read_bytes()).hexdigest()[:8]


def _versioned_local_image_url(rel_path: str, base_url: str = "") -> str:
    """Додає ?v=<hash> до локального /images/... URL, щоб Telegram WebView миттєво підтягував оновлені фото."""
    if not rel_path.startswith("/images/"):
        return rel_path
    clean_path = rel_path.split("?", 1)[0]
    sub_path = clean_path[len("/images/"):]
    suffix = ""
    try:
        images_root = IMAGES_DIR.resolve()
        local_file = (IMAGES_DIR / sub_path).resolve()
        if local_file.is_relative_to(images_root) and local_file.is_file():
            st = local_file.stat()
            suffix = f"?v={_cached_file_hash(str(local_file), st.st_mtime_ns, st.st_size)}"
    except (OSError, ValueError):
        suffix = ""
    prefix = base_url.rstrip("/") if base_url else ""
    return f"{prefix}{clean_path}{suffix}"

# Монтуємо зібраний Telegram Mini App (працює незалежно від GitHub Pages)
MINIAPP_DIR = Path(__file__).parent / "miniapp_dist"
if MINIAPP_DIR.exists():
    app.mount("/app", StaticFiles(directory=str(MINIAPP_DIR), html=True), name="miniapp")


# ---------------------------------------------------------------------------
# Моделі
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    query: str = Field(max_length=1000)

class ChatResponse(BaseModel):
    response: str


class LessonContextItem(BaseModel):
    lesson_id: str = ""
    title: str = ""
    source_ref: str = ""
    text: str = ""


class AromaAskRequest(BaseModel):
    user_id: str = ""
    tariff: str = ""
    lesson_id: str | None = None
    language: str = "uk"
    message: str = Field(max_length=2000)
    lesson_context: list[LessonContextItem] = Field(default_factory=list)


class AromaSafetyInfo(BaseModel):
    triggered: bool = False
    route_to: str | None = None
    reason: str | None = None


class AromaAskResponse(BaseModel):
    answer: str
    safety: AromaSafetyInfo = Field(default_factory=AromaSafetyInfo)


# ---------------------------------------------------------------------------
# Допоміжні функції
# ---------------------------------------------------------------------------

# Дозволені мови статей
ALLOWED_LANGS = {"ua", "en"}

# Allow-list для HTML, що генерує markdown. Усе інше (script, iframe, on*-атрибути,
# javascript:-посилання) вирізається.
_ALLOWED_TAGS = {
    "p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li", "blockquote", "pre", "code",
    "strong", "em", "b", "i", "del", "s", "a", "img",
    "table", "thead", "tbody", "tr", "th", "td", "details", "summary",
}
_ALLOWED_ATTRS = {
    "a": {"href", "title"},
    "img": {"src", "alt", "title"},
    "code": {"class"},
}
_ALLOWED_SCHEMES = {"http", "https", "mailto"}


def _validate_lang(lang: str) -> None:
    if lang not in ALLOWED_LANGS:
        raise HTTPException(status_code=400, detail="Невірна мова")


def _render_md(md_text: str) -> str:
    """Конвертує Markdown-текст у безпечний (очищений) HTML."""
    raw_html = markdown.markdown(
        md_text,
        extensions=["tables", "fenced_code", "nl2br"]
    )
    return nh3.clean(
        raw_html,
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRS,
        url_schemes=_ALLOWED_SCHEMES,
    )


# Актуальні новинки 2026 року зі статичного каталогу (доповнюються динамічними з catalog_overrides)
STATIC_NEW_2026_SLUGS = {
    "ikise-skin-care-collection",
    "ikise-skin-ritual-kit",
    "intune-stick-hiba-wood",
    "naio-wood",
    "frankincense-stick-naio-wood",
    "natures-rx-collection",
    "doterra-on-guard-stick-echinacea",
    "deep-blue-stick-copaiba",
    "pasttense-stick-sweet-gum",
    "volo-diffuser",
    "roam-diffuser",
    "pilot-diffuser",
    "bubble-diffuser",
    "myst-diffuser-and-malama",
    "doterra-breathe-pocket-diffuser",
    "doterra-on-guard-pocket-diffuser",
    "intune-pocket-diffuser",
}

# Новорічна та зимова колекція doTERRA Holiday 2026 («A Season of Wōnder», US & EU)
STATIC_HOLIDAY_2026_MARKETS: dict[str, list[str]] = {
    "doterra-advent-calendar-2026": ["US"],
    "gingerbread-cookie-spice-blend": ["US", "EU"],
    "honeysuckle-touch": ["CA", "US"],
    "mini-stick-trio": ["US"],
    "red-lumist-diffuser-holiday-joy-set": ["US", "EU"],
    "pink-sand-lip-oil": ["US", "EU"],
    "vanilla-dream-restorative-lip-balm": ["US"],
    "vanilla-dream-restorative-hand-cream": ["US", "EU"],
    "holiday-joy": ["US", "EU"],
    "holiday-peace": ["US", "EU"],
    "holiday-love": ["US", "EU", "CA"],
    "winterberry": ["US"],
    "yule-log": ["US"],
    "wassail": ["US"],
    "cinnamon-drops": ["US"],
    "lemon-lime-drops": ["US", "EU"],
    "lumist-silver-diffuser-holiday-joy-kit": ["US"],
    "doterra-hygge": ["US", "EU"],
    "northern-escape": ["US", "EU"],
    "black-spruce-pebble-diffuser-set": ["EU"],
    "penguin-diffuser-calmer": ["EU"],
}

_NEW_MARKERS_RE = re.compile(
    r"(?:#новинка\d*|#new20\d\d|\bновинка\s+20\d\d\b|\bnew\s+20\d\d\b)",
    re.IGNORECASE,
)
_HOLIDAY_MARKERS_RE = re.compile(
    r"(?:#новорічн\w*|#святков\w*|#holiday20\d\d|holiday\s+2026|новорічн\w+\s+колекці)",
    re.IGNORECASE,
)
_RETURNED_MARKERS_RE = re.compile(
    r"(?:#повернення|#returned|повернувся\s+на\s+ринок|returned\s+to\s+market)",
    re.IGNORECASE,
)


def _detect_static_update_info(slug: str, md_text: str) -> tuple[str, list[str]]:
    """Визначає статус новинки/святкової колекції/повернення для статичного .md продукту."""
    if _RETURNED_MARKERS_RE.search(md_text):
        return "returned", ["US"]
    if slug in STATIC_HOLIDAY_2026_MARKETS:
        return "holiday", list(STATIC_HOLIDAY_2026_MARKETS[slug])
    if _HOLIDAY_MARKERS_RE.search(md_text):
        return "holiday", ["US", "EU"]
    if slug in STATIC_NEW_2026_SLUGS or _NEW_MARKERS_RE.search(md_text):
        return "new", ["US"]
    return "", []


def _classify_kit_subtag(slug: str, title: str, lang: str) -> str:
    """Повертає підкатегорію для карток у розділі «Набори», щоб уникнути мішанини (Стартові / Косметика / Здоров'я)."""
    low = f"{slug} {title}".lower()
    if any(k in low for k in ("ikise", "skin-care", "skin care", "verage", "veráge", "yarrow-pom", "yarrow|pom", "baby", "hair-care", "hair care", "spa")):
        return "Косметика та догляд" if lang == "ua" else "Skincare & Care"
    if any(k in low for k in ("lifelong-vitality", "llv", "metapwr", "foundational-wellness", "womens-health", "women's health", "adaptiv-system", "adaptiv® system", "serenity-combo", "breathe-easy-combo", "targeted-solutions", "supplement", "wellness", "combo")):
        return "Здоров'я та БАДи" if lang == "ua" else "Wellness & Supplements"
    return "Стартові та олійні" if lang == "ua" else "Starter & Oil Kits"


@functools.lru_cache(maxsize=2048)
def _parse_article_metadata_cached(
    lang: str, path_str: str, mtime_ns: int, size: int, section_name: str
) -> tuple[str, str, str, str, str, str, str, tuple[str, ...]]:
    """Кешує компактні метадані .md файлу (без повного тексту) за (path, mtime_ns, size), щоб не перечитувати 630+ файлів на кожен запит."""
    md_path = Path(path_str)
    original_stem = md_path.stem
    slug = slugify(original_stem)
    text = md_path.read_text(encoding="utf-8")
    lines = text.splitlines()

    LANG = {
        "ua": {
            "other": "Інше",
            "guide": "_Гід",
            "guides": "Гайди",
            "category": "**Категорія:**",
            "type": "**Тип:**",
            "article": "**Артикул",
            "link": "**Посилання",
        },
        "en": {
            "other": "Other",
            "guide": "_Guide",
            "guides": "Guides",
            "category": "**Category:**",
            "type": "**Type:**",
            "article": "**Article",
            "link": "**Link",
        },
    }

    title = original_stem
    short = ""
    category = LANG[lang]["other"]
    raw_image = ""

    # Шукаємо image в перших рядках
    for line in lines[:5]:
        if line.startswith("![") and "](" in line:
            parts = line.split("](")[1].split(")")
            if parts:
                raw_image = parts[0]
                if (
                    raw_image == "Тут_буде_офіційне_фото_після_завантаження_через_бот"
                    or "New-Default-Image" in raw_image
                ):
                    raw_image = ""
            break

    # Шукаємо заголовок
    for line in lines:
        if line.startswith("# "):
            title = line[2:].strip()
            break
    title = re.sub(r"\s*\((?:чанк|chunk)\s*\d+\)", "", title, flags=re.IGNORECASE).strip()

    # Шукаємо категорію
    for line in lines:
        if LANG[lang]["category"] in line:
            category = line.split(LANG[lang]["category"])[1].strip()
            if "→" in category:
                category = category.split("→")[0].strip()
            elif ">" in category:
                category = category.split(">")[0].strip()
            break

    if category == "Essential Oil Blends":
        category = "Oil Blends"
    elif category == "Сезонна колекція":
        category = "Лімітована колекція"
    elif category == "Seasonal Collection":
        category = "Limited Collection"

    if category == LANG[lang]["other"]:
        if section_name == "books":
            category = "Книги та довідники" if lang == "ua" else "Books & Guides"
        elif LANG[lang]["guide"] in original_stem or original_stem.startswith("0"):
            category = LANG[lang]["guides"]

    # Шукаємо короткий опис
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if line.startswith("#") or line.startswith("!["):
            continue
        if (
            line.startswith(LANG[lang]["category"])
            or line.startswith(LANG[lang]["type"])
            or line.startswith(LANG[lang]["article"])
            or line.startswith(LANG[lang]["link"])
        ):
            continue
        if (
            line.startswith("**Джерело")
            or line.startswith("**Джерела")
            or line.startswith("**Source")
            or line.startswith("**Sources")
        ):
            continue
        if (
            line.startswith("**Статус")
            or line.startswith("**Status")
            or line.startswith("**Призначення")
            or line.startswith("**Purpose")
        ):
            continue
        if line.startswith("⚠️") or line.startswith("**⚠️") or line.startswith("---"):
            continue

        short = line
        if len(short) > 120:
            short = short[:117] + "..."
        break

    update_type, markets = (
        _detect_static_update_info(slug, text)
        if section_name in ("products", "kits")
        else ("", [])
    )
    subtag = _classify_kit_subtag(slug, title, lang) if category in ("Набори", "Kits & Collections") else ""

    return (slug, title, short, category, subtag, raw_image, update_type, tuple(markets))


def _get_article_metadata(lang: str, md_path: Path, base_url: str = "", section_name: str = "") -> dict:
    """Витягує метадані з .md файлу (з легковагим кешуванням за mtime/size)."""
    st = md_path.stat()
    slug, title, short, category, subtag, raw_image, update_type, markets = _parse_article_metadata_cached(
        lang, str(md_path), st.st_mtime_ns, st.st_size, section_name
    )

    image = raw_image
    if image.startswith("/images/"):
        image = _versioned_local_image_url(image, base_url)
    elif not image and section_name in ("products", "kits"):
        local_img = IMAGES_DIR / "products" / f"{slug}.jpg"
        if local_img.exists():
            image = _versioned_local_image_url(f"/images/products/{slug}.jpg", base_url)

    return {
        "slug": slug,
        "title": title,
        "short": short,
        "tag": category,
        "subtag": subtag,
        "image": image,
        "section": section_name,
        "update_type": update_type,
        "markets": list(markets),
        "updated_at": "",
    }

CONTENT_DIR = Path(__file__).parent.parent / "content"
DIRECTORIES_TO_SEARCH = [
    "docs",
    "products",
    "kits",
    "books"
]

# Службові довідники за книгами та логіка маршрутизації бота використовуються всередині ІІ-помічниці
# (RAG-пошук та пости), а вижимки з книг інтегровані безпосередньо у картки продуктів doTERRA
HIDDEN_ARTICLE_SLUGS = {
    "01-oils-safety-reference",
    "02-emotional-themes-map",
    "03-intake-flow-and-routing",
    "04-modern-essentials-supplement",
    "05-azbuka-supplement",
    "06-aromalogiya-supplement",
}

def _get_all_docs() -> list[dict]:
    """Повертає список усіх MD-файлів із вказаних директорій."""
    if not CONTENT_DIR.exists():
        return []
        
    docs = []
    for dir_name in DIRECTORIES_TO_SEARCH:
        d = CONTENT_DIR / dir_name
        if d.exists():
            for p in d.glob("*.md"):
                if slugify(p.stem) in HIDDEN_ARTICLE_SLUGS:
                    continue
                docs.append({"slug": slugify(p.stem), "filename": p.name})
                
    return sorted(docs, key=lambda d: d["slug"])


def _html_page(title: str, body: str) -> str:
    """Обгортає HTML-тіло в мінімальну сторінку."""
    return f"""<!DOCTYPE html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  body {{ font-family: sans-serif; max-width: 820px; margin: 40px auto; padding: 0 16px; line-height: 1.6; color: #222; }}
  h1 {{ border-bottom: 2px solid #ccc; padding-bottom: 8px; }}
  h2 {{ margin-top: 2em; }}
  hr {{ border: none; border-top: 1px solid #ddd; margin: 24px 0; }}
  a {{ color: #2a7a2a; }}
  pre {{ background: #f4f4f4; padding: 12px; border-radius: 4px; overflow-x: auto; }}
  code {{ background: #f4f4f4; padding: 2px 4px; border-radius: 3px; }}
  .back {{ display: inline-block; margin-bottom: 24px; font-size: 0.9em; }}
</style>
</head>
<body>
{body}
</body>
</html>"""


# ---------------------------------------------------------------------------
# API Маршрути (для React WebApp)
# ---------------------------------------------------------------------------

@app.get("/health")
async def health_check():
    """Ендпоінт перевірки працездатності сервісу (healthcheck для Railway/Docker)."""
    return {"status": "ok", "service": "doterra-ai-agent"}


@app.post("/api/chat", response_model=ChatResponse)
async def api_chat(request: ChatRequest, user: dict = Depends(require_telegram_user)):
    """Ендпоінт для чату з Mini App."""
    clean_query = request.query.strip()
    if not clean_query:
        raise HTTPException(status_code=400, detail="Query cannot be empty")
    
    if len(clean_query) > 1000:
        raise HTTPException(status_code=400, detail="Query is too long (max 1000 characters)")

    user_id = user.get("id", 0)
    first_name = user.get("first_name", "")
    last_name = user.get("last_name", "")
    full_name = f"{first_name} {last_name}".strip() or "Mini App User"
    username = user.get("username")

    if is_prompt_injection(clean_query):
        log_security_event("prompt_injection_attempt", user_id=user_id, channel="mini_app", text_len=len(clean_query))

    from src.agent.traffic_monitor import (
        traffic_monitor,
        USER_AI_RATE_LIMIT_MESSAGE_UA,
        USER_AI_RATE_LIMIT_MESSAGE_EN,
    )
    from src.agent import detect_is_english
    from src.LLMProvider.budget import BUDGET_EXCEEDED_MESSAGE

    allowed, reason, _ = traffic_monitor.check_and_log_traffic(
        user_id=user_id,
        full_name=full_name,
        username=username,
        query=clean_query,
        channel="Mini App Web",
    )
    if not allowed:
        if reason and "global" in reason:
            return ChatResponse(response=BUDGET_EXCEEDED_MESSAGE)
        is_en = detect_is_english(clean_query)
        return ChatResponse(response=USER_AI_RATE_LIMIT_MESSAGE_EN if is_en else USER_AI_RATE_LIMIT_MESSAGE_UA)
    
    try:
        response_text = await generate_response(clean_query)
        return ChatResponse(response=response_text)
    except Exception as e:
        print(f"[api_chat] Error: {redact(e)}")
        err_str = str(e)
        if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
            traffic_monitor.log_gemini_429(
                user_id=user_id,
                full_name=full_name,
                username=username,
                error_details=str(e),
            )
            return ChatResponse(
                response="🌿 Зараз тимчасово вичерпано ліміт запитів до Google API (429 Resource Exhausted). Зачекай, будь ласка, трішки або звернись до Наталії Котелянської напряму: https://www.instagram.com/nkotelianska/ 💛"
            )
        if "BudgetExceeded" in type(e).__name__:
            return ChatResponse(response=BUDGET_EXCEEDED_MESSAGE)
        raise HTTPException(status_code=500, detail="Помилка при генерації відповіді")


def _format_aroma_plain_text(text: str) -> str:
    """Перетворює внутрішні markdown-посилання [Назва](slug) на чистий текст для клієнтів без Markdown."""
    def _replace_link(match: re.Match[str]) -> str:
        label, target = match.group(1), match.group(2).strip()
        if target.startswith(("http://", "https://")):
            return f"{label} ({target})"
        return label

    cleaned = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _replace_link, text)
    return cleaned.replace("**", "").strip()


def _detect_aroma_safety_reason(text: str) -> str | None:
    if is_crisis(text):
        return "crisis"
    if is_emergency(text):
        return "emergency"
    if has_red_flags(text):
        return "red_flag"
    if has_cat_mention(text):
        return "cat_safety"
    return None


@app.post("/v1/aroma/ask", response_model=AromaAskResponse)
async def v1_aroma_ask(
    request: AromaAskRequest,
    _: None = Depends(require_service_token),
):
    """Міжсервісний контракт Ароми для Аромакадемії (POST /v1/aroma/ask)."""
    clean_message = request.message.strip()
    if not clean_message:
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    if is_prompt_injection(clean_message):
        log_security_event(
            "prompt_injection_attempt",
            user_id=request.user_id,
            channel="aroma_academy",
            text_len=len(clean_message),
        )

    extra_chunks = [
        {
            "is_course_material": True,
            "course_label": (
                f"Матеріал уроку Аромакадемії: {item.title or item.lesson_id or 'урок'}"
                + (f" ({item.source_ref})" if item.source_ref else "")
            ),
            "content": item.text.strip(),
        }
        for item in request.lesson_context[:5]
        if item.text and item.text.strip()
    ]

    from src.agent.traffic_monitor import traffic_monitor
    traffic_monitor.check_and_log_traffic(
        user_id=request.user_id or "aroma_academy_service",
        full_name="Aroma Academy Student",
        username=None,
        query=clean_message,
        channel="Aroma Academy API",
    )

    try:
        raw_answer = await generate_response(
            clean_message,
            extra_chunks=extra_chunks or None,
        )
    except Exception as e:
        print(f"[v1_aroma_ask] Error: {redact(e)}")
        raise HTTPException(status_code=503, detail="Aroma service temporarily unavailable")

    answer = _format_aroma_plain_text(raw_answer)
    safety_reason = _detect_aroma_safety_reason(clean_message)
    safety = (
        AromaSafetyInfo(triggered=True, route_to="natalia_or_doctor", reason=safety_reason)
        if safety_reason
        else AromaSafetyInfo()
    )
    return AromaAskResponse(answer=answer, safety=safety)


def _get_request_base_url(request: Request) -> str:
    base_url = str(request.base_url).rstrip("/")
    if request.headers.get("x-forwarded-proto") == "https":
        base_url = base_url.replace("http://", "https://")
    return base_url


def _collect_articles(lang: str, base_url: str) -> list[dict]:
    """Збирає всі активні статті та динамічні оновлення каталогу для заданої мови."""
    if not CONTENT_DIR.exists():
        return []

    from src.catalog_sync.markets import ALLOWED_DISPLAY_MARKETS
    from src.catalog_sync.service import (
        KNOWN_PRODUCT_IMAGES,
        _canonical_alias,
        _clean_product_title,
        _compact_alias,
        _CJK_RE,
        _extract_h1_title,
        _normalize_title_key,
        infer_category,
    )

    articles: list[dict] = []
    seen_slugs: set[str] = set()
    seen_aliases: set[str] = set()
    seen_compact: set[str] = set()
    seen_titles: set[str] = set()
    static_images_by_slug: dict[str, str] = {}
    active_overrides, archived_slugs = get_catalog_overrides()
    override_by_slug: dict[str, dict] = {}
    for ov in active_overrides:
        override_by_slug[ov["slug"]] = ov
        c_alias = _canonical_alias(ov["slug"])
        if c_alias not in override_by_slug:
            override_by_slug[c_alias] = ov
        c_comp = _compact_alias(ov["slug"])
        if c_comp not in override_by_slug:
            override_by_slug[c_comp] = ov

    for dir_name in DIRECTORIES_TO_SEARCH:
        if lang == "ua":
            d = CONTENT_DIR / dir_name
        else:  # lang == "en"
            d = CONTENT_DIR / dir_name / lang

        if d.exists():
            for md_path in sorted(d.glob("*.md")):
                # Пропускаємо технічні файли-гайди (01_Гід, 02_Гід тощо)
                if md_path.stem[0].isdigit() and "_Гід" in md_path.stem:
                    continue
                # Службова логіка роботи бота або архівовані з усіх ринків позиції
                item_slug = slugify(md_path.stem)
                if item_slug in HIDDEN_ARTICLE_SLUGS or item_slug in archived_slugs or item_slug in seen_slugs:
                    continue
                seen_slugs.add(item_slug)
                if dir_name == "products":
                    seen_aliases.add(_canonical_alias(item_slug))
                    seen_compact.add(_compact_alias(item_slug))

                meta = _get_article_metadata(lang, md_path, base_url, dir_name)
                if meta.get("image"):
                    static_images_by_slug[item_slug] = meta["image"]
                    static_images_by_slug[_canonical_alias(item_slug)] = meta["image"]
                    static_images_by_slug[_compact_alias(item_slug)] = meta["image"]

                if dir_name == "products":
                    tk = _normalize_title_key(meta.get("title", ""))
                    if tk and len(tk) >= 5:
                        seen_titles.add(tk)
                        if meta.get("image"):
                            static_images_by_slug[tk] = meta["image"]
                ov = (
                    override_by_slug.get(item_slug)
                    or override_by_slug.get(_canonical_alias(item_slug))
                    or override_by_slug.get(_compact_alias(item_slug))
                )
                if ov:
                    raw_ov_markets = [str(m).upper() for m in (ov.get("markets") or []) if m]
                    allowed_ov_markets = [m for m in raw_ov_markets if m in ALLOWED_DISPLAY_MARKETS]
                    if not (raw_ov_markets and not allowed_ov_markets):
                        ov_type = ov.get("change_type")
                        has_ov_card = bool(ov.get("md_ua") or ov.get("md_en"))
                        # Порожні рядки трекінгу missing_streak (change_type='track' або без md) НЕ є новинками!
                        if ov_type == "returned":
                            meta["update_type"] = "returned"
                            if allowed_ov_markets:
                                meta["markets"] = allowed_ov_markets
                            if ov.get("updated_at"):
                                meta["updated_at"] = ov["updated_at"]
                        elif ov_type in ("new", "holiday") and has_ov_card:
                            meta["update_type"] = ov_type
                            if allowed_ov_markets:
                                meta["markets"] = allowed_ov_markets
                            if ov.get("updated_at"):
                                meta["updated_at"] = ov["updated_at"]
                articles.append(meta)

    # Додаємо динамічні новинки та повернення з PostgreSQL (catalog_overrides)
    for ov in active_overrides:
        raw_ov_markets = [str(m).upper() for m in (ov.get("markets") or []) if m]
        allowed_ov_markets = [m for m in raw_ov_markets if m in ALLOWED_DISPLAY_MARKETS]
        # Показуємо лише релевантні ринки (Європа, США, Канада, Україна) — без MX/JP/KR/ZA/BR/SG/IL/AU/NZ
        if raw_ov_markets and not allowed_ov_markets:
            continue

        ov_slug = ov["slug"]
        raw_title = (ov.get("title_en") or ov.get("title_ua") or ov_slug) if lang == "en" else (ov.get("title_ua") or ov.get("title_en") or ov_slug)
        md_for_lang = (ov.get("md_en") or "") if lang == "en" else (ov.get("md_ua") or "")
        h1_title = _extract_h1_title(md_for_lang, raw_title)
        title = h1_title if (_CJK_RE.search(raw_title) or "|" in raw_title) and not _CJK_RE.search(h1_title) else _clean_product_title(raw_title)
        if lang == "ua":
            title = _fix_ua_typos(title)
        ov_tk = _normalize_title_key(title)
        ov_tk_en = _normalize_title_key(ov.get("title_en") or "")
        canon_slug = _canonical_alias(ov_slug)
        comp = _compact_alias(ov_slug)

        if (
            ov_slug in seen_slugs
            or canon_slug in seen_slugs
            or canon_slug in seen_aliases
            or comp in seen_compact
            or (ov_tk and ov_tk in seen_titles)
            or (ov_tk_en and ov_tk_en in seen_titles)
            or ov_slug in HIDDEN_ARTICLE_SLUGS
            or not (ov.get("md_ua") or ov.get("md_en"))
        ):
            continue
        seen_slugs.add(ov_slug)
        seen_aliases.add(canon_slug)
        seen_compact.add(comp)
        if ov_tk and len(ov_tk) >= 5:
            seen_titles.add(ov_tk)
        short = strip_commercial_and_sku_info(
            (ov.get("short_en") or ov.get("short_ua") or "") if lang == "en" else (ov.get("short_ua") or ov.get("short_en") or "")
        )
        if lang == "ua":
            short = _fix_ua_typos(short)
        tag = (ov.get("category_en") or "Essential Oils") if lang == "en" else (ov.get("category_ua") or "Ефірні олії")
        if tag == "Essential Oil Blends":
            tag = "Oil Blends"
        elif tag == "Сезонна колекція":
            tag = "Лімітована колекція"
        elif tag == "Seasonal Collection":
            tag = "Limited Collection"
        inferred_ua, inferred_en = infer_category(ov_slug, title)
        if tag in ("Ефірні олії", "Essential Oils", "Ролери (Touch)", "Roll-ons (Touch)", "Roll-Ons (Touch)", "Інше", "Other"):
            tag = inferred_en if lang == "en" else inferred_ua
        elif inferred_ua == "Дифузори":
            # Усі дифузори та інгалятори завжди належать до категорії «Дифузори»
            tag = inferred_en if lang == "en" else inferred_ua
        ov_type = ov.get("change_type") if ov.get("change_type") in ("new", "holiday", "returned") else "new"
        local_img = IMAGES_DIR / "products" / f"{ov_slug}.jpg"
        local_canon_img = IMAGES_DIR / "products" / f"{canon_slug}.jpg"
        if local_img.exists():
            ov_image = _versioned_local_image_url(f"/images/products/{ov_slug}.jpg", base_url)
        elif local_canon_img.exists():
            ov_image = _versioned_local_image_url(f"/images/products/{canon_slug}.jpg", base_url)
        else:
            ov_image = ov.get("image_url", "")
            if any(b in ov_image.lower() for b in ("-za-en-web.", "-sg-en-web.", "-il-en-web.", "-mx-es-web.", "-br-pt-web.", "pool=wave0", "fallback_image", "prod-unavailable")):
                # Старі регіональні CDN-фото та placeholder-банери віддають 404 — не передаємо битий URL на фронтенд
                ov_image = ""
            elif ov_image.startswith("/images/"):
                ov_image = _versioned_local_image_url(ov_image, base_url)

        # Тільки точний збіг за слагом/аліасом — ніколи не підставляємо фото іншого товару!
        if not ov_image:
            ov_image = (
                KNOWN_PRODUCT_IMAGES.get(ov_slug)
                or KNOWN_PRODUCT_IMAGES.get(canon_slug)
                or static_images_by_slug.get(ov_slug)
                or static_images_by_slug.get(canon_slug)
                or static_images_by_slug.get(comp)
                or (static_images_by_slug.get(ov_tk) if ov_tk else None)
                or (static_images_by_slug.get(ov_tk_en) if ov_tk_en else None)
                or ""
            )

        articles.append({
            "slug": ov_slug,
            "title": title,
            "short": short,
            "tag": tag,
            "subtag": _classify_kit_subtag(ov_slug, title, lang) if tag in ("Набори", "Kits & Collections") else "",
            "image": ov_image,
            "section": "products",
            "update_type": ov_type,
            "markets": allowed_ov_markets,
            "updated_at": ov.get("updated_at") or "",
        })

    return articles


_LEADING_BRAND_RE = re.compile(r"^doterra\s+", re.IGNORECASE)
_SORT_SUBTITLE_SPLIT_RE = re.compile(r"\s*(?:—|--|\s-\s|\(|/)")


def _article_sort_key(article: dict) -> tuple[int, str, str]:
    """Чистий алфавітний ключ A–Z: ігнорує префікс doTERRA/dōTERRA, діакритику, регістр і спецсимволи."""
    raw = (article.get("title") or article.get("slug") or "").replace("®", "").replace("™", "").replace("©", "")
    # Нормалізуємо діакритику (dōTERRA -> doTERRA, Veráge -> Verage, abōde -> abode, Mālama -> Malama)
    norm = "".join(
        ch for ch in unicodedata.normalize("NFKD", raw)
        if unicodedata.category(ch) != "Mn"
    )
    norm = norm.casefold().strip()
    norm = re.sub(r"^[^\w]+", "", norm)
    norm = _LEADING_BRAND_RE.sub("", norm).strip()
    primary = _SORT_SUBTITLE_SPLIT_RE.split(norm, maxsplit=1)[0].strip()
    primary = re.sub(r"[-|_]+", " ", primary)
    primary = re.sub(r"\s+", " ", primary).strip()
    full_norm = re.sub(r"\s+", " ", norm).strip()
    return (0 if article.get("tag") == "Гайди" else 1, primary, full_norm)


@app.get("/api/articles/{lang}")
async def api_get_articles(lang: str, request: Request):
    """Повертає список усіх статей з метаданими для Mini App (відсортовано строго за алфавітом A–Z)."""
    _validate_lang(lang)
    articles = _collect_articles(lang, _get_request_base_url(request))
    articles.sort(key=_article_sort_key)
    return articles


@app.get("/api/whats-new/{lang}")
async def api_get_whats_new(lang: str, request: Request):
    """Повертає новорічну колекцію, новинки та продукти, які повернулися на ринки doTERRA."""
    _validate_lang(lang)
    articles = _collect_articles(lang, _get_request_base_url(request))
    updates = [a for a in articles if a.get("update_type") in ("new", "holiday", "returned")]

    db_updates = sorted(
        [a for a in updates if a.get("updated_at")],
        key=lambda a: a["updated_at"],
        reverse=True,
    )
    order_rank = {"holiday": 0, "returned": 1, "new": 2}
    static_updates = sorted(
        [a for a in updates if not a.get("updated_at")],
        key=lambda a: (order_rank.get(a.get("update_type", ""), 3), _article_sort_key(a)[1]),
    )
    return static_updates + db_updates

_UA_TYPO_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bКоаля\b"), "Коала"),
    (re.compile(r"\bкоаля\b"), "коала"),
    (re.compile(r"\bКоалю\b"), "Коалу"),
    (re.compile(r"\bкоалю\b"), "коалу"),
    (re.compile(r"\bДифузер(а|у|ом|і|ів|ам|ами|ах|и)?\b"), r"Дифузор\1"),
    (re.compile(r"\bдифузер(а|у|ом|і|ів|ам|ами|ах|и)?\b"), r"дифузор\1"),
    (re.compile(r"\bКитті\b"), "Кітті"),
    (re.compile(r"\bкитті\b"), "кітті"),
    (re.compile(r"\bПротера\b"), "Протерра"),
    (re.compile(r"\bProtera\b"), "Proterra"),
    (re.compile(r"\bДотера\b"), "doTERRA"),
    (re.compile(r"\bMälama\b"), "Mālama"),
)


def _fix_ua_typos(text: str) -> str:
    """Виправляє типові помилки автоперекладу українською (Коаля -> Коала, Дифузер -> Дифузор, Китті -> Кітті тощо)."""
    if not text:
        return text
    for pattern, repl in _UA_TYPO_REPLACEMENTS:
        text = pattern.sub(repl, text)
    return text


_BROKEN_DOC_IMG_RE = re.compile(
    r"^!\[[^\]]*\]\((?:Тут_буде_офіційне_фото_після_завантаження_через_бот|"
    r"[^)]*(?:New-Default-Image|pool=wave0|-za-en-web\.|-sg-en-web\.|-il-en-web\.|-mx-es-web\.|-br-pt-web\.|fallback_image|prod-unavailable)[^)]*)\)\s*\n*",
    re.MULTILINE | re.IGNORECASE,
)


def _apply_verified_doc_image(slug: str, md_text: str) -> str:
    """Підставляє локальне студійне фото (якщо є) або точне перевірене фото, і прибирає биті регіональні URL."""
    from src.catalog_sync.service import KNOWN_PRODUCT_IMAGES, _canonical_alias

    img_slug = slugify(slug)
    canon_slug = _canonical_alias(img_slug)
    local_img = IMAGES_DIR / "products" / f"{img_slug}.jpg"
    local_canon_img = IMAGES_DIR / "products" / f"{canon_slug}.jpg"

    chosen_local = None
    if local_img.exists():
        chosen_local = _versioned_local_image_url(f"/images/products/{img_slug}.jpg")
    elif local_canon_img.exists():
        chosen_local = _versioned_local_image_url(f"/images/products/{canon_slug}.jpg")

    if chosen_local:
        local_md_img = f"![doTERRA Product]({chosen_local})"
        if re.match(r"^\s*!\[[^\]]*\]\([^)]*\)", md_text):
            return re.sub(r"^\s*!\[[^\]]*\]\([^)]*\)", local_md_img, md_text, count=1)
        return f"{local_md_img}\n\n{md_text}"

    # Прибираємо биті регіональні CDN-фото та заглушки
    md_text = _BROKEN_DOC_IMG_RE.sub("", md_text, count=1)

    # Якщо після очищення фото немає, підставляємо точне перевірене фото для цього продукту (якщо воно відоме)
    if not re.match(r"^\s*!\[[^\]]*\]\([^)]*\)", md_text):
        known_img = KNOWN_PRODUCT_IMAGES.get(img_slug) or KNOWN_PRODUCT_IMAGES.get(canon_slug)
        if known_img:
            md_text = f"![doTERRA Product]({known_img})\n\n{md_text}"
    return md_text


@app.get("/api/docs/{slug}/{lang}")
async def api_get_doc(slug: str, lang: str, request: Request):
    """Повертає відрендерений HTML статті у форматі JSON для React-додатку."""
    _validate_lang(lang)
    if not slug.replace("-", "").replace("_", "").isalnum():
        raise HTTPException(status_code=400, detail="Невірний slug")

    # 0. Перевіряємо динамічні зміни каталогу в PostgreSQL (новинки та архів)
    norm_slug = slugify(slug)
    ov_title, ov_md, ov_archived = get_override_doc(norm_slug, lang)
    if ov_archived:
        raise HTTPException(status_code=404, detail=f"Документ '{slug}' архівовано")

    md_text = None
    if ov_md:
        md_text = ov_md
    else:
        target_path = None
        if CONTENT_DIR.exists():
            for p in CONTENT_DIR.rglob("*.md"):
                if slugify(p.stem) == norm_slug:
                    if lang == "ua":
                        if p.parent.name != "en":
                            target_path = p
                            break

                    else: # lang == "en"
                        if p.parent.name == lang:
                            target_path = p
                            break

        if not target_path:
            raise HTTPException(status_code=404, detail=f"Документ '{slug}' не знайдено")

        md_text = target_path.read_text(encoding="utf-8")
    md_text = strip_commercial_and_sku_info(md_text)
    if lang == "ua":
        md_text = _fix_ua_typos(md_text)
    md_text = _apply_verified_doc_image(slug, md_text)
    html_content = _render_md(md_text)
    
    # Робимо відносні посилання на картинки абсолютними та додаємо ?v=<hash> (щоб оновлювалися в Telegram WebView)
    base_url = str(request.base_url).rstrip("/")
    if request.headers.get("x-forwarded-proto") == "https":
        base_url = base_url.replace("http://", "https://")
    html_content = re.sub(
        r'src="(/images/[^"]+)"',
        lambda m: f'src="{_versioned_local_image_url(m.group(1), base_url)}"',
        html_content,
    )
    
    # Витягнемо заголовок з першого H1 (після тегу картинки), або використаємо slug
    title = slug
    for line in md_text.splitlines()[:10]:
        if line.startswith("# "):
            title = line[2:].strip()
            break
    title = re.sub(r"\s*\((?:чанк|chunk)\s*\d+\)", "", title, flags=re.IGNORECASE).strip()

    return {"title": title, "content": html_content, "slug": slug}


# ---------------------------------------------------------------------------
# Маршрути (старі, для перегляду в браузері)
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    """Список усіх документів."""
    docs = _get_all_docs()
    if not docs:
        items = "<p>Документи не знайдено.</p>"
    else:
        items = "<ul>" + "".join(
            f'<li><a href="/docs/{html.escape(d["slug"], quote=True)}">{html.escape(d["filename"])}</a></li>'
            for d in docs
        ) + "</ul>"

    body = f"<h1>doTERRA — База знань</h1>{items}"
    return HTMLResponse(_html_page("doTERRA Docs", body))


@app.get("/docs/{slug}", response_class=HTMLResponse)
async def view_doc(slug: str) -> HTMLResponse:
    """Повний вміст MD-файлу, відрендерений у HTML."""
    if not slug.replace("-", "").replace("_", "").isalnum():
        raise HTTPException(status_code=400, detail="Невірний slug")

    target_path = None
    if CONTENT_DIR.exists():
        for p in CONTENT_DIR.rglob("*.md"):
            if slugify(p.stem) == slug:
                target_path = p
                break

    if not target_path:
        raise HTTPException(status_code=404, detail=f"Документ '{slug}' не знайдено")

    md_text = _fix_ua_typos(strip_commercial_and_sku_info(target_path.read_text(encoding="utf-8")))
    md_text = _apply_verified_doc_image(slug, md_text)
    html_content = _render_md(md_text)

    body = (
        '<a class="back" href="/">← До списку документів</a>'
        + html_content
    )
    return HTMLResponse(_html_page(f"doTERRA — {slug}", body))
