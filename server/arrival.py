"""
Подтверждённый приход: защита от «случайного» одиночного пакета.

Если уборщица или кто-то ещё задел мышь/клавиатуру, с компьютера прилетает один (иногда два) пакета и больше
ничего. Брать такой пакет за «время прихода» нельзя: человек, пришедший позже, окажется «не опоздавшим».

Правило: приходом считается ПЕРВЫЙ пакет, после которого (включая его самого) в течение `window_minutes`
набирается не менее `min_packets` пакетов. Пакеты не обязаны идти подряд: человек, сразу ушедший читать бумаги
(без ввода агент не шлёт пакеты), всё равно подтвердит приход следующими пакетами в этом окне.
`min_packets = 1` отключает проверку (приход = первый пакет).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

DEFAULT_MIN_PACKETS = 3
DEFAULT_WINDOW_MINUTES = 60


def confirmed_start(times: list[datetime], min_packets: int = DEFAULT_MIN_PACKETS,
                    window_minutes: int = DEFAULT_WINDOW_MINUTES) -> Optional[datetime]:
    """times — отсортированные по возрастанию метки пакетов. Возвращает метку подтверждённого прихода или None."""
    if not times:
        return None
    need = max(1, int(min_packets))
    if need == 1:
        return times[0]
    window = timedelta(minutes=window_minutes)
    j = 0
    n = len(times)
    for i in range(n):
        if j < i:
            j = i
        while j + 1 < n and times[j + 1] - times[i] <= window:
            j += 1
        if j - i + 1 >= need:
            return times[i]
    return None
