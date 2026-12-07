"""Тести перевірки завантаження зображень та відсутності 404 / 403."""

import hashlib
import os
import re
from pathlib import Path
from unittest.mock import MagicMock, patch
import urllib.error
import warnings

import pytest

from src.content.image_verifier import (
    _BAD_SUBSTRINGS,
    extract_image_from_markdown,
    verify_all_content_images,
    verify_image_url,
    verify_markdown_file_image,
)


def test_extract_image_from_markdown():
    text = (
        "![doTERRA Product](https://example.com/test.png)\n\n"
        "# Test Title\n"
        "Some description"
    )
    tag, url = extract_image_from_markdown(text)
    assert tag == "![doTERRA Product](https://example.com/test.png)"
    assert url == "https://example.com/test.png"

    no_img = "# Just Title\nNo image here"
    tag2, url2 = extract_image_from_markdown(no_img)
    assert tag2 == ""
    assert url2 == ""


def test_verify_image_url_bad_patterns():
    for bad in (
        "https://www.doterra.com/medias/test.jpg?pool=wave0",
        "https://www.doterra.com/medias/625x325-clementine-za-en-web.jpg",
        "https://www.doterra.com/_ui/fallback_image.png",
        "Тут_буде_офіційне_фото",
    ):
        ok, code, msg = verify_image_url(bad)
        assert not ok
        assert code == 404


def test_verify_image_url_local(tmp_path: Path):
    # Тест існуючого локального файлу
    img_dir = tmp_path / "images" / "products"
    img_dir.mkdir(parents=True)
    img_file = img_dir / "test.jpg"
    img_file.write_bytes(b"GIF89a" + b"\x00" * 200)

    ok, code, _ = verify_image_url("/images/products/test.jpg", base_dir=tmp_path)
    assert ok
    assert code == 200

    # Тест неіснуючого локального файлу (404)
    ok2, code2, _ = verify_image_url("/images/products/missing.jpg", base_dir=tmp_path)
    assert not ok2
    assert code2 == 404


def test_verify_image_url_http_success():
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.headers = {"Content-Type": "image/png"}
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.__exit__.return_value = False

    with patch("urllib.request.urlopen", return_value=mock_resp):
        ok, code, _ = verify_image_url("https://www.doterra.com/medias/sample.png")
        assert ok
        assert code == 200


def test_verify_image_url_http_404():
    err = urllib.error.HTTPError(
        url="https://www.doterra.com/medias/missing.png",
        code=404,
        msg="Not Found",
        hdrs={},
        fp=None,
    )
    with patch("urllib.request.urlopen", side_effect=err):
        ok, code, msg = verify_image_url("https://www.doterra.com/medias/missing.png")
        assert not ok
        assert code == 404
        assert "404" in msg


def test_verify_image_url_http_403():
    err = urllib.error.HTTPError(
        url="https://www.doterra.com/medias/forbidden.png",
        code=403,
        msg="Forbidden",
        hdrs={},
        fp=None,
    )
    with patch("urllib.request.urlopen", side_effect=err):
        ok, code, msg = verify_image_url("https://www.doterra.com/medias/forbidden.png")
        assert not ok
        assert code == 403
        assert "403" in msg


def test_verify_markdown_file_image(tmp_path: Path):
    f_ok = tmp_path / "valid.md"
    f_ok.write_text("![doTERRA](https://example.com/ok.png)\n\n# Ok")

    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.headers = {"Content-Type": "image/png"}
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.__exit__.return_value = False

    with patch("urllib.request.urlopen", return_value=mock_resp):
        res = verify_markdown_file_image(f_ok)
        assert res["has_image"] is True
        assert res["is_ok"] is True
        assert res["status_code"] == 200


def test_canonical_alias_regional_products():
    from src.catalog_sync.service import _canonical_alias

    assert _canonical_alias("orange") == "wild-orange"
    assert _canonical_alias("doterra-orange") == "wild-orange"
    assert _canonical_alias("melaleuca") == "tea-tree"
    assert _canonical_alias("melaleuca-tea-tree") == "tea-tree"
    assert _canonical_alias("doterra-melaleuca") == "tea-tree"
    assert _canonical_alias("tea-tree-oil") == "tea-tree"
    assert _canonical_alias("doterra-touch-tea-tree") == "tea-tree-touch"
    assert _canonical_alias("melaleuca-touch") == "tea-tree-touch"
    assert _canonical_alias("past-tense") == "pasttense"
    assert _canonical_alias("pastentus") == "pasttense"
    assert _canonical_alias("pb-assist-stick") == "pb-assist-plus"
    assert _canonical_alias("petal-diffuser-2-0") == "petal-diffuser"
    assert _canonical_alias("petal-diffuser-v2") == "petal-diffuser"
    assert _canonical_alias("pebble-diffuser-with-sunny-citrus-oil") == "pebble-diffuser"
    assert _canonical_alias("myst-diffuser-and-malama-oil") == "myst-diffuser-and-malama"
    assert _canonical_alias("phossil-mineral-capsule") == "phossil-mineral-capsule"
    assert _canonical_alias("easy-air") == _canonical_alias("doterra-breathe") == "breathe"
    assert _canonical_alias("easy-air-blend") == _canonical_alias("doterra-breathe") == "breathe"
    assert _canonical_alias("easy-air-touch") == _canonical_alias("doterra-breathe-touch") == "breathe-touch"
    assert _canonical_alias("lavender-peace") == _canonical_alias("doterra-serenity") == "serenity"
    assert _canonical_alias("doterra-abode") == _canonical_alias("abode-refreshing-blend")
    assert _canonical_alias("doterra-shinrin-yoku") == _canonical_alias("shinrin") == "shinrin"
    assert _canonical_alias("forest-bathing") == _canonical_alias("shinrin") == "shinrin"
    assert _canonical_alias("cheer-uplifting-blend-oil-jp") == _canonical_alias("doterra-cheer") == "cheer"
    assert _canonical_alias("doterra-touch-cheer-blend") == _canonical_alias("doterra-cheer-touch") == "cheer-touch"
    assert _canonical_alias("doterra-daily-conditioner") == _canonical_alias("salon-essentials-daily-conditioner")
    assert _canonical_alias("doterra-leave-in-conditioner") == _canonical_alias("salon-essentials-leave-in-conditioner")


def test_collect_articles_exact_local_images_and_no_wrong_category_fallbacks():
    from src.web.app import _collect_articles

    mock_overrides = [
        {"slug": "orange", "title_ua": "Оранже", "image_url": "https://www.doterra.com/medias/pool=wave0.jpg", "md_ua": "# Оранже\n\n**Категорія:** Ефірні олії", "change_type": "new"},
        {"slug": "myst-diffuser-and-malama", "title_ua": "Дифузер Myst", "image_url": "https://www.doterra.com/medias/60228432-za-en-web.jpg", "md_ua": "# Дифузер Myst\n\n**Категорія:** Дифузори", "change_type": "new"},
        {"slug": "petal-diffuser-v2", "title_ua": "Дифузор Петал 2.0", "image_url": "https://www.doterra.com/medias/60209214-mx-es-web.jpg", "md_ua": "# Дифузор Петал 2.0\n\n**Категорія:** Дифузори", "change_type": "new"},
        {"slug": "doterra-mugs-purple", "title_ua": "Фіолетові чашки dōTERRA", "image_url": "https://www.doterra.com/medias/60201090-mx-es-web.jpg", "md_ua": "# Фіолетові чашки", "change_type": "new"},
        {"slug": "phossil-mineral-capsule", "title_ua": "PHOSSIL Капсули", "image_url": "https://www.doterra.com/medias/pool=wave0.jpg", "md_ua": "# PHOSSIL Капсули\n\n**Категорія:** БАДи", "change_type": "new"},
        {"slug": "brand-new-unknown-product-xyz", "title_ua": "Невідомий товар XYZ", "image_url": "https://www.doterra.com/medias/pool=wave0.jpg", "md_ua": "# Невідомий товар", "category_ua": "Ефірні олії", "change_type": "new"},
    ]

    with patch("src.web.app.get_catalog_overrides", return_value=(mock_overrides, set())):
        articles = _collect_articles("ua", "http://localhost")
        by_slug = {a["slug"]: a for a in articles}

        assert re.fullmatch(
            r"http://localhost/images/products/myst-diffuser-and-malama\.jpg\?v=[0-9a-f]{8}",
            by_slug["myst-diffuser-and-malama"]["image"],
        )
        assert re.fullmatch(
            r"http://localhost/images/products/petal-diffuser\.jpg\?v=[0-9a-f]{8}",
            by_slug["petal-diffuser-v2"]["image"],
        )
        assert re.fullmatch(
            r"http://localhost/images/products/doterra-mugs-purple\.jpg\?v=[0-9a-f]{8}",
            by_slug["doterra-mugs-purple"]["image"],
        )
        assert re.fullmatch(
            r"http://localhost/images/products/phossil-mineral-capsule\.jpg\?v=[0-9a-f]{8}",
            by_slug["phossil-mineral-capsule"]["image"],
        )
        # Невідомий товар НЕ має отримувати фейкове фото іншого товару (напр. Wild Orange)
        assert by_slug["brand-new-unknown-product-xyz"]["image"] == ""


def test_local_image_urls_include_content_hash_cache_buster(tmp_path: Path, monkeypatch):
    import importlib

    web_app = importlib.import_module("src.web.app")

    # 1. Реальні оновлені фото в каталозі отримують ?v=<sha256[:8]>
    red_lumist_file = web_app.IMAGES_DIR / "products" / "red-lumist-diffuser-holiday-joy-set.jpg"
    expected_hash = hashlib.sha256(red_lumist_file.read_bytes()).hexdigest()[:8]

    with patch("src.web.app.get_catalog_overrides", return_value=([], set())):
        articles = web_app._collect_articles("ua", "https://example.test")
        by_slug = {a["slug"]: a for a in articles}
        assert (
            by_slug["red-lumist-diffuser-holiday-joy-set"]["image"]
            == f"https://example.test/images/products/red-lumist-diffuser-holiday-joy-set.jpg?v={expected_hash}"
        )

    md_with_img = web_app._apply_verified_doc_image(
        "red-lumist-diffuser-holiday-joy-set",
        "![old](/images/products/red-lumist-diffuser-holiday-joy-set.jpg)\n\n# Red Lumist",
    )
    assert f"(/images/products/red-lumist-diffuser-holiday-joy-set.jpg?v={expected_hash})" in md_with_img
    # Повторний виклик _versioned_local_image_url не дублює ?v=
    assert (
        web_app._versioned_local_image_url(
            f"/images/products/red-lumist-diffuser-holiday-joy-set.jpg?v={expected_hash}",
            "https://example.test",
        )
        == f"https://example.test/images/products/red-lumist-diffuser-holiday-joy-set.jpg?v={expected_hash}"
    )

    # 2. Заміна байтів локального фото миттєво змінює ?v=<hash> (скидає кеш Telegram WebView)
    fake_images = tmp_path / "images"
    (fake_images / "products").mkdir(parents=True)
    sample = fake_images / "products" / "sample.jpg"
    sample.write_bytes(b"\xff\xd8\xffOLD_IMAGE_BYTES")
    monkeypatch.setattr(web_app, "IMAGES_DIR", fake_images)
    web_app._cached_file_hash.cache_clear()

    url_v1 = web_app._versioned_local_image_url("/images/products/sample.jpg", "https://example.test")
    sample.write_bytes(b"\xff\xd8\xffNEW_DIFFUSER_IMAGE_BYTES_LONGER")
    url_v2 = web_app._versioned_local_image_url("/images/products/sample.jpg", "https://example.test")

    assert url_v1 != url_v2
    assert url_v1.startswith("https://example.test/images/products/sample.jpg?v=")
    assert url_v2.startswith("https://example.test/images/products/sample.jpg?v=")


def test_collect_articles_filters_out_non_target_markets_and_normalizes_categories():
    from src.web.app import _collect_articles

    mock_overrides = [
        {
            "slug": "koala-diffuser-mx-only",
            "title_ua": "Дифузор Коала (MX)",
            "md_ua": "# Дифузор Коала\n\n**Категорія:** Дифузори",
            "category_ua": "Дифузори",
            "markets": ["MX"],
            "change_type": "new",
        },
        {
            "slug": "phossil-mineral-jp-only",
            "title_ua": "PHOSSIL Мінерали (JP)",
            "md_ua": "# PHOSSIL Мінерали\n\n**Категорія:** БАДи",
            "category_ua": "БАДи",
            "markets": ["JP", "KR"],
            "change_type": "new",
        },
        {
            "slug": "myst-diffuser-za-only",
            "title_ua": "Дифузор Myst (ZA)",
            "md_ua": "# Дифузор Myst\n\n**Категорія:** Дифузори",
            "category_ua": "Дифузори",
            "markets": ["ZA"],
            "change_type": "new",
        },
        {
            "slug": "europe-winter-diffuser-bundle",
            "title_ua": "Зимовий набір із дифузором EU",
            "md_ua": "# Зимовий набір із дифузором EU\n\n**Категорія:** Сезонна колекція",
            "category_ua": "Сезонна колекція",
            "markets": ["EU", "PL", "MX", "JP"],
            "change_type": "new",
        },
        {
            "slug": "legacy-rollon-blend-eu",
            "title_ua": "Test Cheer Touch EU",
            "md_ua": "# Test Cheer Touch EU\n\n**Категорія:** Ролери (Touch)",
            "category_ua": "Ролери (Touch)",
            "markets": ["EU"],
            "change_type": "new",
        },
    ]

    with patch("src.web.app.get_catalog_overrides", return_value=(mock_overrides, set())):
        articles = _collect_articles("ua", "http://localhost")
        by_slug = {a["slug"]: a for a in articles}

        assert "koala-diffuser-mx-only" not in by_slug
        assert "phossil-mineral-jp-only" not in by_slug
        assert "myst-diffuser-za-only" not in by_slug
        assert "europe-winter-diffuser-bundle" in by_slug
        # Бейджі екзотичних ринків вирізано, залишено лише цільові EU/PL
        assert by_slug["europe-winter-diffuser-bundle"]["markets"] == ["EU", "PL"]
        # Дифузори зі старої «Сезонної колекції» автоматично переносяться в «Дифузори»
        assert by_slug["europe-winter-diffuser-bundle"]["tag"] == "Дифузори"
        # Стара категорія «Ролери (Touch)» автоматично розноситься у «Суміші олій» / «Ефірні олії»
        assert by_slug["legacy-rollon-blend-eu"]["tag"] == "Суміші олій"


def test_fix_ua_typos_in_product_titles():
    from src.web.app import _fix_ua_typos

    assert _fix_ua_typos("Дифузор Коаля з олією Лаванди") == "Дифузор Коала з олією Лаванди"
    assert _fix_ua_typos("Дифузер Myst та олія Mälama") == "Дифузор Myst та олія Mālama"
    assert _fix_ua_typos("Настінний дифузер та набір дифузера") == "Настінний дифузор та набір дифузора"
    assert _fix_ua_typos("Дифузор Китті (Kitty Diffuser)") == "Дифузор Кітті (Kitty Diffuser)"
    assert _fix_ua_typos("Дотера Протера Шейк (Protera Shake Vanilla)") == "doTERRA Протерра Шейк (Proterra Shake Vanilla)"


def test_local_regional_product_images_are_valid_jpegs():
    project_root = Path(__file__).resolve().parent.parent
    img_dir = project_root / "src" / "content" / "images" / "products"
    required = [
        "camellia-seed", "citrus-bloom-touch", "clip-diffuser-ravintsara",
        "daily-duo", "davana-touch", "ddr-prime-pack", "doterra-malama",
        "doterra-mugs-purple", "doterra-oregano-touch", "doterra-pur-homme-edp",
        "doterra-pure-femme-edp", "doterra-sunrise", "easy-air-drops",
        "essential-oil-stacking-box", "harvest-spice", "kitty-diffuser",
        "koala-diffuser", "koala-diffuser-lavender", "myst-diffuser-and-malama",
        "petal-diffuser", "phossil-honey-ginger", "phossil-honey-ginger-2pack",
        "phossil-mineral-capsule", "phossil-mineral-cassis",
        "phossil-mineral-cassis-2-pack", "phossil-mineral-original-2pk",
        "phossil-mineral-original-cassis", "phossil-mineral-prune-2-pack",
        "plant-enzymes-plus", "proterra-shake-vanilla",
        "red-lumist-diffuser-holiday-joy-set", "penguin-diffuser-calmer",
        "doterra-breathe-pocket-diffuser", "doterra-on-guard-pocket-diffuser",
        "intune-pocket-diffuser", "deep-blue-touch",
        "doterra-supermint-touch", "doterra-balance-touch",
        "ikise-skin-ritual-kit", "ikise-skin-care-collection",
        "doterra-supermint", "doterra-supermint-toothpaste",
        "doterra-serenity-combo-pack", "targeted-solutions-sleep-bundle",
    ]
    for slug in required:
        p = img_dir / f"{slug}.jpg"
        assert p.exists(), f"Missing local product photo: {p}"
        data = p.read_bytes()
        assert len(data) > 5000, f"Image too small: {p} ({len(data)} bytes)"
        assert data[:3] == b"\xff\xd8\xff", f"Invalid JPEG header in {p}"


def test_verify_image_url_retries_transient_error():
    err_503 = urllib.error.HTTPError(
        url="https://www.doterra.com/medias/sample.png",
        code=503,
        msg="Service Unavailable",
        hdrs={},
        fp=None,
    )
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.headers = {"Content-Type": "image/png"}
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.__exit__.return_value = False

    with patch("urllib.request.urlopen", side_effect=[err_503, mock_resp]) as mocked, \
         patch("src.content.image_verifier.time.sleep"):
        ok, code, _ = verify_image_url("https://www.doterra.com/medias/sample.png", retries=2)
        assert ok
        assert code == 200
        assert mocked.call_count == 2


def test_all_catalog_products_have_valid_image_tags_and_local_files():
    """Офлайн-перевірка (100% детермінована в CI): кожен товар UA/EN має тег фото, без заборонених патернів, локальні фото існують (з точним регістром)."""
    project_root = Path(__file__).resolve().parent.parent
    content_dir = project_root / "src" / "content"
    folders = [
        content_dir / "products",
        content_dir / "products" / "en",
    ]
    checked = 0
    missing_tags = []
    bad_patterns = []
    bad_locals = []

    for fld in folders:
        for p in sorted(fld.glob("*.md")):
            if p.stem[0].isdigit() and "_Гід" in p.stem:
                continue
            checked += 1
            _, url = extract_image_from_markdown(p.read_text(encoding="utf-8"))
            if not url:
                missing_tags.append(str(p.relative_to(project_root)))
                continue
            low = url.lower()
            for bad in _BAD_SUBSTRINGS:
                if bad in low:
                    bad_patterns.append((str(p.relative_to(project_root)), url, bad))
            if url.startswith("/images/"):
                rel = url.lstrip("/")
                local_file = content_dir / rel
                # Перевіряємо точний регістр імені файлу для сумісності з Linux CI
                if not local_file.exists() or local_file.name not in {x.name for x in local_file.parent.iterdir()}:
                    bad_locals.append((str(p.relative_to(project_root)), url, "missing_or_case_mismatch"))
                elif local_file.stat().st_size <= 500:
                    bad_locals.append((str(p.relative_to(project_root)), url, "too_small"))

    assert checked >= 620, f"Очікувалося >= 620 карток товарів, знайдено {checked}"
    assert not missing_tags, f"Товари без тегу фото: {missing_tags}"
    assert not bad_patterns, f"Знайдено заборонені/биті патерни URL: {bad_patterns}"
    assert not bad_locals, f"Проблемні локальні фото: {bad_locals}"


def test_all_catalog_products_have_valid_images():
    """Перевіряє, що в реальному каталозі товарів UA та EN немає жодного битого фото (404/403)."""
    project_root = Path(__file__).resolve().parent.parent
    folders = [
        project_root / "src" / "content" / "products",
        project_root / "src" / "content" / "products" / "en",
    ]
    stats = verify_all_content_images(folders=folders, max_workers=8, timeout=12.0, retries=2)
    is_ci = os.getenv("CI", "").lower() == "true" or os.getenv("GITHUB_ACTIONS", "").lower() == "true"

    if is_ci and stats["bad_images"]:
        # В CI (Azure/GitHub Actions IP) зовнішні CDN/WAF (Cloudflare, Akamai) інколи видають 403/429/HTML-челендж/таймаут.
        # Реальні 404/410, биті патерни та відсутні локальні файли ЗАВЖДИ валять CI!
        hard_failures = [
            item for item in stats["bad_images"]
            if item["status_code"] in (404, 410)
            or item["url"].startswith("/images/")
            or "Заборонений" in item["message"]
        ]
        transient_waf = [item for item in stats["bad_images"] if item not in hard_failures]
        assert not hard_failures, f"Знайдено реально биті фото (404/локальні/заборонені): {hard_failures}"
        if transient_waf:
            warnings.warn(
                f"CI зовнішній CDN/WAF обмежив {len(transient_waf)} запитів (ігнорується в CI, перевіряється локально): "
                f"{transient_waf[:5]}"
            )
        assert stats["passed"] + len(transient_waf) >= 620
    else:
        assert stats["failed"] == 0, f"Знайдено биті фото: {stats['bad_images']}"
        assert stats["passed"] >= 620, f"Очікувалося >= 620 перевірених фото, отримано {stats['passed']}"
