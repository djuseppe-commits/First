"""Отслеживание открытых позиций MEXC и детект событий.

Задача модуля — только наблюдение: опросить счёт, сравнить со снимком
предыдущего опроса и сказать, что изменилось. Торговля живёт отдельно
(mirror/engine.py) и может подписаться на эти же события.

Как отличается «новая позиция» от «долива»: MEXC сохраняет positionId,
пока позиция жива, и выдаёт новый id после полного закрытия. Поэтому ключ
позиции — (symbol, positionType, positionId), а изменение holdVol внутри
одного ключа — это долив или частичное закрытие.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from .mexc import MexcError, MexcPosition

LOG = logging.getLogger("mirror.watcher")

OPENED = "OPENED"
INCREASED = "INCREASED"
REDUCED = "REDUCED"
CLOSED = "CLOSED"

# Объёмы MEXC целочисленные (контракты), но сравниваем с запасом на float.
VOL_EPS = 1e-9

# Порядок выдачи событий: сначала освобождаем маржу, потом набираем.
EVENT_ORDER = {CLOSED: 0, REDUCED: 1, INCREASED: 2, OPENED: 3}


@dataclass(frozen=True)
class PositionEvent:
    """Одно изменение состояния позиции между двумя опросами."""

    type: str
    symbol: str
    side: str                       # LONG / SHORT
    position_id: Optional[int]
    vol: float                      # объём после изменения, в контрактах
    prev_vol: float                 # объём до изменения
    delta_vol: float                # vol - prev_vol
    base_qty: float                 # знаковый объём в базовом активе (после)
    delta_base_qty: float           # знаковое изменение в базовом активе
    leverage: float
    entry_price: float
    initial: bool = False           # событие с холодного старта, не новое действие
    timestamp: float = 0.0

    def describe(self) -> str:
        titles = {
            OPENED: "открыта" if not self.initial else "уже открыта",
            INCREASED: "долив",
            REDUCED: "частичное закрытие",
            CLOSED: "закрыта",
        }
        title = titles.get(self.type, self.type)
        body = (
            f"{self.symbol} {self.side} {title}: "
            f"{self.prev_vol:g} -> {self.vol:g} контрактов "
            f"({self.delta_base_qty:+g} базового)"
        )
        if self.type in (OPENED, INCREASED):
            body += f", плечо {self.leverage:g}x, цена входа {self.entry_price:g}"
        return body

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


def _vol_of(position: Optional[MexcPosition]) -> float:
    return position.hold_vol if position else 0.0


def snapshot_by_key(positions: Iterable[MexcPosition]) -> Dict[str, MexcPosition]:
    """Позиции, сложенные по строковому ключу (пригодному для JSON)."""
    return {"|".join(str(part) for part in p.key): p for p in positions}


def diff_snapshots(
    previous: Dict[str, MexcPosition],
    current: Dict[str, MexcPosition],
    contract_sizes: Optional[Dict[str, float]] = None,
    initial: bool = False,
    timestamp: float = 0.0,
) -> List[PositionEvent]:
    """Список изменений между двумя снимками позиций."""
    contract_sizes = contract_sizes or {}
    events: List[PositionEvent] = []

    for key in sorted(set(previous) | set(current)):
        before = previous.get(key)
        after = current.get(key)
        reference = after or before
        if reference is None:  # pragma: no cover - недостижимо
            continue

        size = contract_sizes.get(reference.symbol, 0.0)
        prev_vol = _vol_of(before)
        vol = _vol_of(after)
        delta = vol - prev_vol
        if abs(delta) <= VOL_EPS:
            continue

        if before is None:
            event_type = OPENED
        elif after is None:
            event_type = CLOSED
        elif delta > 0:
            event_type = INCREASED
        else:
            event_type = REDUCED

        events.append(
            PositionEvent(
                type=event_type,
                symbol=reference.symbol,
                side=reference.side,
                position_id=reference.position_id,
                vol=vol,
                prev_vol=prev_vol,
                delta_vol=delta,
                base_qty=vol * size * reference.sign,
                delta_base_qty=delta * size * reference.sign,
                leverage=reference.leverage,
                entry_price=reference.open_avg_price,
                initial=initial and event_type == OPENED,
                timestamp=timestamp,
            )
        )
    events.sort(key=lambda event: (EVENT_ORDER.get(event.type, 9), event.symbol))
    return events


@dataclass
class PositionWatcher:
    """Опрашивает MEXC и отдаёт события изменения позиций.

    state_path: файл со снимком — переживает рестарт, чтобы уже известные
    позиции не считались новыми. Пустая строка отключает сохранение.
    emit_initial: отдавать ли OPENED по позициям, найденным при первом опросе
    без сохранённого состояния.
    """

    client: Any
    state_path: str = ""
    emit_initial: bool = True
    _previous: Optional[Dict[str, MexcPosition]] = field(default=None, init=False)
    _loaded_from_state: bool = field(default=False, init=False)

    # -------------------------------------------------------------- состояние
    def load_state(self) -> None:
        """Читает снимок с диска. Битый/отсутствующий файл — не ошибка."""
        if not self.state_path or not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
            positions = [MexcPosition.from_api(item) for item in raw.get("positions", [])]
        except (OSError, ValueError, TypeError) as exc:
            LOG.warning("Не удалось прочитать %s (%s), стартуем с чистого снимка", self.state_path, exc)
            return
        self._previous = snapshot_by_key(positions)
        self._loaded_from_state = True
        LOG.info("Загружено состояние: %d позиц. из %s", len(self._previous), self.state_path)

    def save_state(self, positions: Sequence[MexcPosition], timestamp: float) -> None:
        """Атомарная запись снимка (временный файл + rename)."""
        if not self.state_path:
            return
        payload = {
            "updated_at": timestamp,
            "positions": [
                {
                    "symbol": p.symbol,
                    "positionType": p.position_type,
                    "holdVol": p.hold_vol,
                    "leverage": p.leverage,
                    "holdAvgPrice": p.open_avg_price,
                    "positionId": p.position_id,
                    "openType": p.open_type,
                    "createTime": p.create_time,
                    "updateTime": p.update_time,
                }
                for p in positions
            ],
        }
        directory = os.path.dirname(os.path.abspath(self.state_path)) or "."
        try:
            os.makedirs(directory, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=directory, delete=False
            ) as handle:
                json.dump(payload, handle, ensure_ascii=False)
                temp_name = handle.name
            os.replace(temp_name, self.state_path)
        except OSError as exc:
            LOG.warning("Не удалось сохранить состояние в %s: %s", self.state_path, exc)

    # ------------------------------------------------------------------ опрос
    def poll(self, timestamp: Optional[float] = None) -> List[PositionEvent]:
        """Один опрос: вернуть события с прошлого раза и запомнить снимок."""
        timestamp = time.time() if timestamp is None else timestamp
        positions = self.client.get_open_positions()
        contract_sizes = self.client.get_contract_sizes()
        current = snapshot_by_key(positions)

        cold_start = self._previous is None and not self._loaded_from_state
        previous = self._previous or {}

        if cold_start and not self.emit_initial:
            events: List[PositionEvent] = []
            LOG.info("Стартовый снимок: %d открытых позиций", len(current))
        else:
            events = diff_snapshots(
                previous, current, contract_sizes, initial=cold_start, timestamp=timestamp
            )

        self._previous = current
        self._loaded_from_state = True
        self.save_state(positions, timestamp)
        return events

    def run(
        self,
        interval: float = 3.0,
        handler: Optional[Callable[[PositionEvent], None]] = None,
    ) -> None:
        """Бесконечный опрос с экспоненциальной паузой при сетевых ошибках."""
        self.load_state()
        handler = handler or (lambda event: LOG.info("%s", event.describe()))
        backoff = interval
        LOG.info("Слежу за позициями MEXC, интервал %.1f с", interval)
        while True:
            try:
                for event in self.poll():
                    handler(event)
                backoff = interval
            except MexcError as exc:
                LOG.error("Ошибка опроса MEXC: %s", exc)
                backoff = min(backoff * 2, 60.0)
            except KeyboardInterrupt:
                LOG.info("Остановлено пользователем")
                return
            time.sleep(backoff)
