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
from src.content.sanitizer import sanitize_markdown_folders
from src.content.translation import translate_folders


async def main():
    parser = argparse.ArgumentParser(description="Скрипт перевірки бази знань, очищення артикулів та перекладу карток.")
    parser.add_argument(
        "--check-images",
        action="store_true",
        help="Запустити лише перевірку завантаження фотографій (перевірка на 404/403).",
    )
    parser.add_argument(
        "--clean-commercial",
        action="store_true",
        help="Автоматично очистити всі статті від артикулів, SKU, цін та комерційних згадок.",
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

    print("🧹 Перевірка статей на відсутність артикулів, SKU та комерційних згадок...")
    san_stats = sanitize_markdown_folders(dry_run=not args.clean_commercial)
    if san_stats["cleaned_files"]:
        action = "Очищено" if args.clean_commercial else "Потребують очищення (--clean-commercial)"
        print(f"  ℹ️ {action}: {len(san_stats['cleaned_files'])} файл(ів)")
        for fname in san_stats["cleaned_files"]:
            print(f"    • {fname}")
    if san_stats["remaining_leaks"]:
        print(f"  🔴 Знайдено комерційні/SKU згадки у {len(san_stats['remaining_leaks'])} файлах:")
        for item in san_stats["remaining_leaks"]:
            for ln, reason, preview in item["leaks"]:
                print(f"    • {item['file']}:{ln} [{reason}]: {preview}")
        if not args.clean_commercial:
            sys.exit(1)
    else:
        print(f"  🟢 Усі {san_stats['checked']} статей чисті — артикулів, SKU та комерційних умов не знайдено!")

    if args.translate:
        print("\n🌐 Запуск перекладу папок...")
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
