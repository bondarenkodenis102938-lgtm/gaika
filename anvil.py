"""Калькулятор ковки TerraFirmaCraft: формула «от цели к нулю».

Игрок называет число-цель S с наковальни и обязательные шаги S1, S2, S3 — числа так,
как они показаны на наковальне, в ОБРАТНОМ порядке: S1 — последний шаг, S2 — предпоследний,
S3 — третий с конца. Калькулятор идёт от S к нулю, знаки в формуле обратные (минус на
наковальне = плюс в формуле и наоборот). На наковальне формулу повторяют с конца.

Пример: цель 108, шаги -3 13 7  ->  108 +3 -13 -7 -13×7 = 0

Запуск из консоли:   python anvil.py 108 -3 13 7
"""
import re
import sys
from collections import deque

STEPS = (-3, -6, -9, -15, 2, 7, 13, 16)  # значения шагов на наковальне; +13 и шкалу 0..150 в вики не нашёл
MAX_WORK = 150

FORGE_RE = re.compile(r"^(?:(ковка|ковать|кую|forge)\b[\s:,]*)?(\d{1,3})((?:[\s,]+[+\-−–]?\d{1,2}){0,3})\s*$", re.I)


def parse_request(text):
    """«ковка 108 -3 13 7» -> (108, [-3, 13, 7]); None, если это не запрос на ковку."""
    m = FORGE_RE.match(text.strip())
    if not m:
        return None
    word, target, rest = m.groups()
    tokens = re.findall(r"([+\-−–]?)(\d+)", rest)
    if not word and not tokens:  # одно голое число — не запрос
        return None
    return int(target), [-int(n) if sign in ("-", "−", "–") else int(n) for sign, n in tokens]


def _shortest_path(goal):
    """Кратчайший набор шагов от 0 до goal в пределах шкалы (или None)."""
    parent = {0: None}
    queue = deque([0])
    while queue:
        pos = queue.popleft()
        if pos == goal:
            break
        for step in STEPS:
            nxt = pos + step
            if 0 <= nxt <= MAX_WORK and nxt not in parent:
                parent[nxt] = (pos, step)
                queue.append(nxt)
    if goal not in parent:
        return None
    path, pos = [], goal
    while parent[pos]:
        pos, step = parent[pos]
        path.append(step)
    return path[::-1]


def solve(target, required):
    """Шаги по порядку ковки (значения как на наковальне) или None, если решения нет."""
    if not 0 <= target <= MAX_WORK:
        raise ValueError("число на наковальне должно быть от 0 до %d" % MAX_WORK)
    if len(required) > 3:
        raise ValueError("обязательных шагов не больше трёх")
    for step in required:
        if step not in STEPS:
            raise ValueError("шага %+d не бывает, бывают: %s" % (step, " ".join("%+d" % s for s in STEPS)))
    tail = required[::-1]  # required даны с конца, ковать их надо в прямом порядке
    start = target - sum(tail)
    pos = start
    if not 0 <= start <= MAX_WORK:
        return None
    for step in tail:
        pos += step
        if not 0 <= pos <= MAX_WORK:
            return None
    prefix = _shortest_path(start)
    return None if prefix is None else prefix + tail


def _format(values):
    parts, i = [], 0
    while i < len(values):
        n = 1
        while i + n < len(values) and values[i + n] == values[i]:
            n += 1
        parts.append("%+d×%d" % (values[i], n) if n > 1 else "%+d" % values[i])
        i += n
    return " ".join(parts)


def describe(target, required):
    """Текст-ответ для чата."""
    try:
        target = int(target)
        steps = solve(target, [int(s) for s in required])
    except (ValueError, TypeError) as exc:
        return "Ошибка в данных: %s" % exc
    if steps is None:
        return "Решения нет: проверь число на наковальне и шаги."
    formula = _format([-s for s in steps[::-1]])  # от цели к нулю, знаки обратные
    return "Формула: %d %s = 0. Куй по порядку: %s (шагов: %d)." % (
        target,
        formula,
        _format(steps).replace(" ", ", "),
        len(steps),
    )


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    print(describe(sys.argv[1], sys.argv[2:]))
