# Standard
import argparse
import asyncio
import sys
from pathlib import Path

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Local
from src.content.image_verifier import print_verification_report, verify_all_content_images
from src.content.translation import translate_folders


async def main():
    parser = argparse.ArgumentParser(description="Скрипт перевірки бази знань та перекладу карток.")
    parser.add_argument(
        "--check-images",
        action="store_true",
        help="Запустити лише перевірку завантаження фотографій (перевірка на 404/403).",
    )
    parser.add_argument(
        "--translate",
        action="store_true",
        help="Запустити переклад карток на англійську мову.",
    )
    parser.add_argument(
        "--retranslate",
        action="store_true",
        help="Перекласти заново навіть існуючі файли.",
    )
    args = parser.parse_args()

    if args.translate:
        print("🌐 Запуск перекладу папок...")
        await translate_folders(
            PROJECT_ROOT / "src" / "content",
            ["advice", "products", "symphony_of_the_cells"],
            is_retranslate=args.retranslate,
        )

    print("\n📸 Запуск перевірки прогрузки фотографій та відсутності 404...")
    stats = verify_all_content_images()
    success = print_verification_report(stats)
    if not success:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
