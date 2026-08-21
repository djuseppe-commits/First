"""Точка входа: python -m mirror <команда>."""

from __future__ import annotations

import argparse
import logging
import sys

from .config import ConfigError, Settings, load_dotenv
from .engine import MirrorEngine
from .mexc import MexcFuturesClient
from .watcher import PositionWatcher

# Команды, которым нужны ключи Binance (остальные только читают MEXC).
BINANCE_COMMANDS = {"run", "once", "status", "check"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mirror",
        description="Отслеживает позиции на MEXC по API-ключу и открывает такие же на Binance",
    )
    parser.add_argument(
        "command",
        choices=["positions", "watch", "run", "once", "status", "check"],
        help=(
            "positions — открытые позиции MEXC; watch — следить за MEXC и "
            "печатать события (открытие/долив/сокращение/закрытие); "
            "run — бесконечная синхронизация с Binance; once — один цикл сверки; "
            "status — позиции обеих бирж; check — проверка ключей и настроек"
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
    parser.add_argument("--state-file", help="файл снимка позиций MEXC для команды watch")
    parser.add_argument(
        "--no-state",
        action="store_true",
        help="не сохранять снимок на диск (после рестарта всё будет новым)",
    )
    parser.add_argument(
        "--no-initial",
        action="store_true",
        help="не считать событиями позиции, уже открытые на момент старта",
    )
    parser.add_argument("--json", action="store_true", help="печатать события в JSON Lines")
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
    if args.state_file:
        settings.state_file = args.state_file
    if args.no_state:
        settings.state_file = ""
    return settings


def make_mexc_client(settings: Settings) -> MexcFuturesClient:
    return MexcFuturesClient(
        settings.mexc_api_key,
        settings.mexc_api_secret,
        base_url=settings.mexc_base_url,
        recv_window=settings.recv_window,
        timeout=settings.http_timeout,
    )


def print_positions(settings: Settings) -> None:
    client = make_mexc_client(settings)
    positions = client.get_open_positions()
    sizes = client.get_contract_sizes()
    if not positions:
        print("Открытых позиций на MEXC нет")
        return
    header = f"{'СИМВОЛ':<16}{'СТОРОНА':<8}{'КОНТРАКТЫ':>12}{'БАЗОВЫЙ':>14}{'ПЛЕЧО':>7}{'ВХОД':>14}"
    print(header)
    print("-" * len(header))
    for position in positions:
        size = sizes.get(position.symbol, 0.0)
        print(
            f"{position.symbol:<16}{position.side:<8}{position.hold_vol:>12g}"
            f"{position.base_qty(size):>14g}{position.leverage:>7g}"
            f"{position.open_avg_price:>14g}"
        )


def watch_positions(settings: Settings, as_json: bool, emit_initial: bool) -> None:
    watcher = PositionWatcher(
        make_mexc_client(settings),
        state_path=settings.state_file,
        emit_initial=emit_initial,
    )
    if as_json:
        handler = lambda event: print(event.to_json(), flush=True)  # noqa: E731
    else:
        handler = lambda event: print(event.describe(), flush=True)  # noqa: E731
    watcher.run(interval=settings.poll_interval, handler=handler)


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
        settings.validate(require_binance=args.command in BINANCE_COMMANDS)
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    try:
        if args.command == "positions":
            print_positions(settings)
            return 0
        if args.command == "watch":
            watch_positions(settings, args.json, not args.no_initial)
            return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 - верхний уровень CLI
        logging.getLogger("mirror").error("%s", exc)
        return 1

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
