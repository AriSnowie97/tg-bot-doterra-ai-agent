"""
Реєстр світових ринків doTERRA та безпечний HTTP/2 парсер офіційних сторінок doterra.com.
"""

from __future__ import annotations

import html as html_lib
import platform
import re
import shutil
import subprocess
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse


@dataclass(frozen=True)
class MarketConfig:
    code: str
    name: str
    prefix: str  # напр. "/US/en"


# 18 офіційних регіональних сайтів doTERRA по всьому світу (US — перший за пріоритетом)
GLOBAL_MARKETS: tuple[MarketConfig, ...] = (
    MarketConfig("US", "United States", "/US/en"),
    MarketConfig("CA", "Canada", "/CA/en"),
    MarketConfig("EU", "Europe", "/EU/en"),
    MarketConfig("UK", "United Kingdom", "/GB/en_GB"),
    MarketConfig("DE", "Germany", "/DE/de_DE"),
    MarketConfig("FR", "France", "/FR/fr_FR"),
    MarketConfig("IT", "Italy", "/IT/it_IT"),
    MarketConfig("ES", "Spain", "/ES/es_ES"),
    MarketConfig("PL", "Poland", "/PL/pl_PL"),
    MarketConfig("AU", "Australia", "/AU/en_AU"),
    MarketConfig("NZ", "New Zealand", "/NZ/en_NZ"),
    MarketConfig("ZA", "South Africa", "/ZA/en_ZA"),
    MarketConfig("IL", "Israel", "/IL/en_IL"),
    MarketConfig("SG", "Singapore", "/SG/en_SG"),
    MarketConfig("JP", "Japan", "/JP/ja_JP"),
    MarketConfig("KR", "South Korea", "/KR/ko_KR"),
    MarketConfig("BR", "Brazil", "/BR/pt_BR"),
    MarketConfig("MX", "Mexico", "/MX/es_MX"),
)

# Цільові ринки для клієнтів України, Європи та Північної Америки.
# Екзотичні регіональні ринки (MX, JP, KR, ZA, BR, SG, IL, AU, NZ) виключені,
# щоб не засмічувати бібліотеку Mini App сторонніми регіональними позиціями.
TARGET_MARKET_CODES: frozenset[str] = frozenset({
    "US", "EU", "UK", "PL", "DE", "FR", "IT", "ES", "CA",
})
ALLOWED_DISPLAY_MARKETS: frozenset[str] = TARGET_MARKET_CODES | {"UA"}
TARGET_MARKETS: tuple[MarketConfig, ...] = tuple(
    m for m in GLOBAL_MARKETS if m.code in TARGET_MARKET_CODES
)

# Стандартні розділи каталогу doTERRA для виявлення новинок, святкових і лімітованих пропозицій
LISTING_PATHS: tuple[str, ...] = (
    "/pl/new-products",
    "/pl/holiday",
    "/pl/holiday-products",
    "/pl/holiday-gifts",
    "/pl/seasonal-offers",
    "/pl/single-oils",
    "/pl/proprietary-blends",
    "/pl/diffusers",
    "/pl/essential-oil-diffusers",
    "/pl/supplements",
    "/pl/skin-care",
    "/pl/personal-care-products",
    "/pl/essential-oil-kits",
    "/pl/home-care",
    "/pl/limited-time-offers",
)

_OFFICIAL_HOST_RE = re.compile(r"^(?:[a-zA-Z0-9-]+\.)*doterra\.com$")
_OFFICIAL_IMAGE_HOST_RE = re.compile(r"^(?:[a-zA-Z0-9-]+\.)*(?:doterra\.com|doterra-info\.jp)$")
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
_BAD_IMAGE_SUBSTRINGS = (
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
)
_NON_PRODUCT_IMAGE_HINTS = (
    "logo",
    "icon",
    "banner",
    "flag",
    "sprite",
    "app-store",
    "google-play",
    "badge",
    "mega-menu",
    "poster",
    "cptg-reg",
    "nutrition-facts",
    "ceo-partners",
    "cnba",
    "thumnail",
    "thumbnail",
    "business-hub",
    "wordmark",
    "favicon",
    "avatar",
    "arrow",
)


def is_official_doterra_url(url: str) -> bool:
    """Сувора перевірка: дозволяємо запити ТІЛЬКИ до https://*.doterra.com."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme != "https":
            return False
        host = (parsed.hostname or "").lower()
        if not host or not _OFFICIAL_HOST_RE.match(host):
            return False
        return parsed.username is None and parsed.password is None and parsed.port in (None, 443)
    except Exception:
        return False


def is_official_doterra_image_url(url: str) -> bool:
    """Дозволяє офіційні фото з https://*.doterra.com та https://*.doterra-info.jp."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme != "https":
            return False
        host = (parsed.hostname or "").lower()
        if not host or not _OFFICIAL_IMAGE_HOST_RE.match(host):
            return False
        return parsed.username is None and parsed.password is None and parsed.port in (None, 443)
    except Exception:
        return False


def _curl_bin() -> str | None:
    if platform.system().lower() == "windows":
        return shutil.which("curl.exe") or shutil.which("curl")
    return shutil.which("curl")


def fetch_html(url: str, timeout: int = 12) -> str:
    """Завантажує HTML офіційної сторінки doterra.com через HTTP/2 curl (або fallback requests)."""
    if not is_official_doterra_url(url):
        return ""

    curl = _curl_bin()
    if curl:
        try:
            proc = subprocess.run(
                [curl, "-sL", "--max-time", str(timeout), "-A", _UA, url],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
            )
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout
        except Exception:
            pass

    try:
        import requests

        resp = requests.get(url, headers={"User-Agent": _UA}, timeout=timeout)
        if resp.status_code == 200:
            return resp.text
    except Exception:
        pass
    return ""


def normalize_product_slug(raw_slug: str) -> str:
    """Приводить URL-слаг doterra.com до уніфікованого slug бази знань."""
    s = raw_slug.strip().lower()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_]+", "-", s).strip("-")
    # Прибираємо типові URL-суфікси, щоб 'lavender-oil' збігався з 'lavender'
    for suffix in ("-essential-oil", "-oil"):
        if s.endswith(suffix) and len(s) > len(suffix) + 2:
            # Зберігаємо для деяких складених назв (castor-oil)
            if s != "castor-oil":
                s = s[: -len(suffix)]
    return s


def scan_market(market: MarketConfig, timeout: int = 10) -> dict[str, str]:
    """Сканує один ринок doTERRA і повертає мапу {normalized_slug: full_product_url}."""
    base = f"https://www.doterra.com{market.prefix}"
    found: dict[str, str] = {}

    # 1. Пробуємо sitemap ринку (часто містить усі активні /p/ URL одним запитом!)
    sitemap_html = fetch_html(f"{base}/sitemap.xml", timeout=timeout)
    if sitemap_html and "/p/" in sitemap_html:
        pat_sm = re.compile(rf"https://www\.doterra\.com{re.escape(market.prefix)}/p/([a-zA-Z0-9_-]+)")
        for m in pat_sm.finditer(sitemap_html):
            raw = m.group(1)
            slug = normalize_product_slug(raw)
            if slug and slug not in found:
                found[slug] = m.group(0)

    # 2. Обходимо ключові розділи каталогу (/pl/...) — особливо важливо для новинок
    link_re = re.compile(rf'href="({re.escape(market.prefix)}/p/([a-zA-Z0-9_-]+))[^"]*"')
    for path in LISTING_PATHS:
        page = fetch_html(f"{base}{path}", timeout=timeout)
        if not page:
            continue
        for m in link_re.finditer(page):
            rel_url, raw = m.group(1), m.group(2)
            slug = normalize_product_slug(raw)
            if slug and slug not in found:
                found[slug] = f"https://www.doterra.com{rel_url}"

    return found


def _is_product_image_candidate(cand_url: str) -> bool:
    """Фільтрує лише валідні офіційні URL зображень товарів без банерів, логотипів та битих патернів."""
    low = cand_url.lower()
    if not is_official_doterra_image_url(cand_url):
        return False
    if any(b in low for b in _BAD_IMAGE_SUBSTRINGS):
        return False
    if any(h in low for h in _NON_PRODUCT_IMAGE_HINTS):
        return False
    return True


def _derive_regional_cdn_probes(url: str, page: str, slug: str = "") -> list[str]:
    """Будує точні офіційні CDN-посилання (doterra-info.jp, media.doterra.com) зі слага та імен файлів на сторінці."""
    probes: list[str] = []
    seen: set[str] = set()

    def _add(cand: str) -> None:
        if cand and cand not in seen and _is_product_image_candidate(cand):
            seen.add(cand)
            probes.append(cand)

    path_upper = urlparse(url).path.upper()
    norm_slug = slug or normalize_product_slug(urlparse(url).path.rstrip("/").split("/")[-1])

    # Витягуємо чисті імена товару з битих /medias/<sku>-<name>-800x600.jpg (часто 1-в-1 збігаються з doterra-info.jp)
    media_stems: list[str] = []
    for m in re.finditer(r'/medias/([a-zA-Z0-9_-]+)\.(?:jpg|jpeg|png|webp)', page, re.I):
        raw_stem = m.group(1).lower()
        if any(h in raw_stem for h in _NON_PRODUCT_IMAGE_HINTS) or raw_stem.isdigit():
            continue
        if re.match(r"^(?:dec|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov)-20\d\d", raw_stem):
            continue
        cleaned = re.sub(r"^(?:\d+x\d+-|\d+-\d+x\d+-|\d+-)+", "", raw_stem)
        cleaned = re.sub(r"-(?:\d+x\d+|jp-japanese-web|kr-korean-web|us-en-web|web)$", "", cleaned)
        cleaned = cleaned.strip("-")
        if cleaned and len(cleaned) >= 4 and cleaned not in media_stems:
            media_stems.append(cleaned)

    slug_variants: list[str] = []
    for base in [norm_slug, *media_stems]:
        if not base:
            continue
        for v in (
            base,
            base.replace("-2-pack", "-2pk"),
            base.replace("-2-pack", "-2pack"),
            base.replace("-2pk", "-2pack"),
            base.replace("-original-cassis", "-original-and-cassis"),
        ):
            if v and v not in slug_variants:
                slug_variants.append(v)

    if "/JP/" in path_upper or "phossil" in norm_slug:
        for v in slug_variants:
            _add(f"https://www.doterra-info.jp/products_image/{v}.jpg")
        for v in slug_variants[:4]:
            _add(f"https://media.doterra.com/jp-otg/images/product/{v}.jpg")
            _add(f"https://media.doterra.com/jp-otg/images/product/{v}.png")

    if "/KR/" in path_upper:
        for v in slug_variants[:3]:
            _add(f"https://media.doterra.com/kr/ko/images/product/{v}.jpg")
            _add(f"https://media.doterra.com/kr/ko/images/product/{v}.png")
    elif "/MX/" in path_upper:
        for v in slug_variants[:3]:
            _add(f"https://media.doterra.com/mx/images/product/{v}.jpg")
    elif "/ZA/" in path_upper:
        for v in slug_variants[:3]:
            _add(f"https://media.doterra.com/za/images/product/{v}.jpg")
    elif "/BR/" in path_upper:
        for v in slug_variants[:3]:
            _add(f"https://media.doterra.com/br-otg/images/product/{v}.jpg")
    elif "/SG/" in path_upper:
        for v in slug_variants[:3]:
            _add(f"https://media.doterra.com/sg-otg/images/products/{v}.jpg")

    return probes


def _extract_page_image_candidates(page: str, base_url: str) -> list[str]:
    """Збирає всі офіційні фото продукту зі сторінки doterra.com у порядку пріоритету якості."""
    tier1_studio: list[str] = []     # media.doterra.com/.../product(s)/... та prd-evo-content
    tier2_og: list[str] = []         # og:image / twitter:image
    tier3_other: list[str] = []      # інші офіційні /medias/ або media.doterra.com
    seen: set[str] = set()

    def _add(bucket: list[str], raw_u: str) -> None:
        cand = urljoin(base_url, raw_u.strip()).replace("&amp;", "&")
        if cand in seen or not _is_product_image_candidate(cand):
            return
        seen.add(cand)
        bucket.append(cand)

    # 1. Прямі студійні фото на media.doterra.com (KR, JP, MX, BR, ZA, SG) та prd-evo-content.doterra.com
    for m in re.finditer(
        r'https://(?:media\.doterra\.com/[^\s"\'<>\\)]+/images/products?/[^\s"\'<>\\)]+|prd-evo-content\.doterra\.com/[^\s"\'<>\\)]+)\.(?:jpg|jpeg|png|webp)(?:\?[^\s"\'<>\\)]*)?',
        page,
        re.I,
    ):
        _add(tier1_studio, m.group(0))

    # 2. og:image та twitter:image
    for pat in (
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
        r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
    ):
        for im in re.finditer(pat, page, re.I):
            _add(tier2_og, im.group(1))

    # 3. Інші src / data-src на офіційних CDN doTERRA
    for im in re.finditer(
        r'(?:src|data-src)=["\']([^"\']+(?:/medias/|media\.doterra\.com|prd-evo-content\.doterra\.com)[^"\']+\.(?:jpg|jpeg|png|webp)[^"\']*)["\']',
        page,
        re.I,
    ):
        _add(tier3_other, im.group(1))

    return tier1_studio + tier2_og + tier3_other


def parse_product_page(url: str, timeout: int = 12, verify_live_images: bool = False) -> dict | None:
    """Витягує метадані продукту з офіційної сторінки doterra.com."""
    page = fetch_html(url, timeout=timeout)
    if not page or len(page) < 400:
        return None

    # Перевірка на сторінку 404
    title_m = re.search(r"<title>([^<]+)</title>", page, re.I)
    raw_title = html_lib.unescape(title_m.group(1).strip()) if title_m else ""
    if not raw_title or "404" in raw_title or "page not found" in raw_title.lower():
        return None

    # Чистимо суфікс " | dōTERRA Essential Oils"
    clean_title = re.sub(r"\s*\|\s*d[oō]TERRA.*$", "", raw_title, flags=re.I).strip()
    if not clean_title:
        return None

    # Опис з og:description / meta description
    desc = ""
    for pat in (
        r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)["\']',
    ):
        dm = re.search(pat, page, re.I)
        if dm:
            desc = html_lib.unescape(dm.group(1).strip())
            break

    # Збираємо кандидатів на офіційне фото продукту (пріоритет: студійні media.doterra.com / prd-evo-content -> og:image -> інші)
    page_candidates = _extract_page_image_candidates(page, url)
    image_url = ""

    if not verify_live_images:
        image_url = page_candidates[0] if page_candidates else ""
    else:
        from src.content.image_verifier import verify_image_url

        # Додаємо офіційні регіональні CDN-проби (doterra-info.jp / media.doterra.com) після знайдених на сторінці
        all_candidates = list(page_candidates)
        for probe in _derive_regional_cdn_probes(url, page):
            if probe not in all_candidates:
                all_candidates.append(probe)

        for cand in all_candidates[:12]:
            try:
                ok, _, _ = verify_image_url(cand, timeout=4.5, retries=1)
                if ok:
                    image_url = cand
                    break
            except Exception:
                continue

    # Витягуємо очищений фрагмент основного тексту сторінки (для збагачення картки)
    body_text = re.sub(r"<(script|style|noscript|svg)[^>]*>[\s\S]*?</\1>", " ", page, flags=re.I)
    body_text = re.sub(r"<[^>]+>", " ", body_text)
    body_text = html_lib.unescape(re.sub(r"\s+", " ", body_text)).strip()

    return {
        "title": clean_title,
        "description": desc,
        "image_url": image_url,
        "source_url": url,
        "excerpt": body_text[:3000],
    }


def resolve_live_product_image(
    slug: str,
    urls_by_market: dict[str, str],
    primary_meta: dict | None = None,
) -> str:
    """Знаходить і підтверджує (HTTP 200 OK, image/*) точне офіційне фото продукту з будь-якого його ринку."""
    from src.content.image_verifier import verify_image_url

    # 1. Якщо основна сторінка вже знайшла фото — перевіряємо його завантаження
    if primary_meta and primary_meta.get("image_url"):
        cand = primary_meta["image_url"]
        if _is_product_image_candidate(cand):
            ok, _, _ = verify_image_url(cand, timeout=4.5, retries=1)
            if ok:
                return cand

    # 2. Перевіряємо інші ринки, де знайдено цей товар (пріоритет ринкам із найстабільнішим CDN)
    preferred_order = ("US", "EU", "UK", "AU", "CA", "NZ", "KR", "JP", "ZA", "MX", "BR", "SG", "IL")
    primary_url = (primary_meta or {}).get("source_url", "")
    ordered_codes = [c for c in preferred_order if c in urls_by_market] + [
        c for c in urls_by_market if c not in preferred_order
    ]

    for code in ordered_codes[:4]:
        m_url = urls_by_market.get(code, "")
        if not m_url or m_url == primary_url:
            continue
        m_meta = parse_product_page(m_url, timeout=10, verify_live_images=True)
        if m_meta and m_meta.get("image_url"):
            return m_meta["image_url"]

    # 3. Останній офіційний резерв: прямі CDN-конвенції doterra-info.jp / media.doterra.com для слага
    for code in ordered_codes[:3]:
        m_url = urls_by_market.get(code, "")
        if not m_url:
            continue
        for probe in _derive_regional_cdn_probes(m_url, "", slug=slug)[:6]:
            ok, _, _ = verify_image_url(probe, timeout=4.0, retries=1)
            if ok:
                return probe

    return ""
