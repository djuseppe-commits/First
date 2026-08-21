"""Точка входа: python -m mirror <команда>."""

from __future__ import annotations

import argparse
import logging
import sys

from .config import ConfigError, Settings, load_dotenv
from .engine import MirrorEngine


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mirror",
        description="Отслеживает позиции на MEXC по API-ключу и открывает такие же на Binance",
    )
    parser.add_argument(
        "command",
        choices=["run", "once", "status", "check"],
        help=(
            "run — бесконечная синхронизация; once — один цикл сверки; "
            "status — снимок позиций; check — проверка ключей и настроек"
        ),
    )
    parser.add_argument("--env-file", default=".env", help="файл с переменными окружения")
    parser.add_argument("--interval", type=float, help="интервал опроса, секунд")
    parser.add_argument("--ratio", type=float, help="коэффициент объёма (1.0 = 1:1)")
    parser.add_argument("--symbols", help="белый список символов MEXC через запятую")
    parser.add_argument(
        "--live",
        action="store_true",
        help="отправлять реальные ордера (иначе только dry-run)",
    )
    parser.add_argument("--dry-run", action="store_true", help="принудительный dry-run")
    parser.add_argument("--log-level", help="DEBUG/INFO/WARNING/ERROR")
    return parser


def apply_overrides(settings: Settings, args: argparse.Namespace) -> Settings:
    if args.interval is not None:
        settings.poll_interval = args.interval
    if args.ratio is not None:
        settings.size_ratio = args.ratio
    if args.symbols:
        settings.symbols = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
    if args.live:
        settings.dry_run = False
    if args.dry_run:
        settings.dry_run = True
    if args.log_level:
        settings.log_level = args.log_level
    return settings


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    load_dotenv(args.env_file)

    try:
        settings = apply_overrides(Settings.from_env(), args)
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        settings.validate()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    engine = MirrorEngine(settings)
    try:
        if args.command == "check":
            engine.preflight()
            print("Проверка пройдена: ключи рабочие, режим счёта подходит.")
        elif args.command == "status":
            print(engine.status())
        elif args.command == "once":
            engine.preflight()
            plans = engine.tick()
            print(f"Ордеров: {len(plans)}")
            for plan in plans:
                print("  " + plan.describe())
        else:
            engine.run()
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 - верхний уровень CLI
        logging.getLogger("mirror").error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
