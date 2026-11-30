"""Тести перевірки завантаження зображень та відсутності 404 / 403."""

from pathlib import Path
from unittest.mock import MagicMock, patch
import urllib.error

import pytest

from src.content.image_verifier import (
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


def test_all_catalog_products_have_valid_images():
    """Перевіряє, що в реальному каталозі товарів UA та EN немає жодного битого фото (404/403)."""
    project_root = Path(__file__).resolve().parent.parent
    folders = [
        project_root / "src" / "content" / "products",
        project_root / "src" / "content" / "products" / "en",
    ]
    stats = verify_all_content_images(folders=folders, max_workers=20, timeout=8.0)
    assert stats["failed"] == 0, f"Знайдено биті фото: {stats['bad_images']}"
    assert stats["passed"] >= 620, f"Очікувалося >= 620 перевірених фото, отримано {stats['passed']}"
