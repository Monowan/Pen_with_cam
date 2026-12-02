# server_ai.py — Flask-сервер для ручки з камерою (XIAO ESP32-S3 Sense)
#
# Приймає JPEG по HTTP POST /upload, зберігає у uploads/ і просить Gemini
# прочитати завдання тесту й повернути відповідь у суворому форматі.
#
# Запуск:
#   python3 -m venv .venv && source .venv/bin/activate
#   pip install -r requirements.txt
#   python server.py
#
# API-ключ: змінна середовища GEMINI_API_KEY, або api_key.txt поруч зі скриптом,
# або прямий рядок нижче (запасний варіант для швидкого старту).
import logging
import os
import sys
import time
import random
import base64
import json
import socket
import threading
import urllib.request
import urllib.error

from flask import Flask, request, Response

# --- Залежності (Pillow — необов'язково) ---
try:
    from PIL import Image  # noqa: F401
    HAVE_PIL = True
except Exception:
    HAVE_PIL = False

# ---------------------------------------------------------------------------
# Налаштування
# ---------------------------------------------------------------------------
HERE = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(HERE, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Пріоритет джерел ключа (перший непорожній перемагає):
#   1) змінна середовища GEMINI_API_KEY
#   2) файл api_key.txt поруч зі скриптом (у .gitignore, git його не чіпає)
#   3) ~/.gemini_api_key (спільний для всіх клонів репозиторію)
# Ключа в коді НЕМАЄ навмисно: інакше git при кожному pull/merge
# повертав би старий закомічений рядок — саме те, чого треба уникнути.
KEY_FILES = [
    os.path.join(HERE, "api_key.txt"),
    os.path.expanduser("~/.gemini_api_key"),
]


def load_api_key() -> str:
    """Повертає (ключ, опис джерела)."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key, "env GEMINI_API_KEY"
    for p in KEY_FILES:
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                key = f.read().strip()
            if key:
                return key, p
    return "", "немає"


API_KEY, KEY_SOURCE = load_api_key()

# Порядок: перша модель, яка відповість 200, використовується далі.
# Перевірено реальними запитами 2026-11-27: працюють саме ці три.
# gemini-2.5-flash / 2.0-flash / 2.5-pro — 404 "no longer available to new users".
# gemini-3.8-flash / 3.7-flash — 503 high demand або таймаут, тримаємо в кінці.
MODEL_CANDIDATES = [
    "gemini-3.5-flash-lite",     # 200, стабільна — єдина робоча
]
# Скільки РАЗІВ питаємо одну й ту саму модель. «Більшість» тоді означає:
# при 3 запитах — 2 однакові відповіді з 3; при 2 — обидві мають збігтися.
# ВИМІРЯНО 2026-11-28: при 3 повтореннях похибка моделі СИСТЕМАТИЧНА (вона
# однаково помиляється всі 3 рази), тому більшість підсилює помилку (0/10
# правильних) і втричі витрачає квоту. Ставимо 1: та ж точність, менше витрат.
MODEL_REPEATS = 1
_current_model = {"n": 0}

# ДОВГИЙ system-промпт ПРИБРАНО СВІДОМО — виміряно на реальному фото.
# Було: "оціни, чи достатньо даних... якщо не впевнений — !FAIL".
# Результат: 20-30% правильних, решта — відмови. Модель буквально виконувала
# наказ "не впевнений -> відмова" і відмовляла на розмитому виділенні.
# Стало (без system-промпту, лише коротка інструкція PROMPT): 90% правильних.
# Вибір користувача: максимум правильних відповідей, а не максимум обережності.
SYSTEM_INSTRUCTION = ""

# Маркери НЕВДАЧІ. Починаються з '!' і містять літери, тому фізично не можуть
# збігтися з будь-якою допустимою відповіддю (цифри, пробіли, дефіси, крапка).
ANSWER_OK = "ANSWER:"
# Позначка «відповідь є, але підтвердження від іншої моделі немає».
# Ставиться ПЕРЕД відповіддю, щоб її не сплутати зі звичайною:
#   [ОДНА] 3      [ОДНА] 4 3 1 2
SINGLE_ANSWER_PREFIX = "[ОДНА] "

# ===========================================================================
# СИСТЕМА ІНДИКАЦІЇ СВІТЛОДІОДОМ — показує САМУ ВІДПОВІДЬ
# ---------------------------------------------------------------------------
# Задача: показати, ЯКІ номери правильні, а не скільки їх.
#
# БАЗОВЕ ПРАВИЛО (все інше з нього випливає):
#   число N показується N довгими зеленими спалахами.
#     1 = ●            2 = ●●          3 = ●●●
#     4 = ●●●●         5 = ●●●●●       6 = ●●●●●●  ...
#   Нуль не має довгого спалаху — він показується паузою певної довжини.
#
# РОЗДІЛЮВАЧІ (що йде між двома числами):
#   коротка пауза  ~450 мс   — межа між номерами          «1 4 5»
#   середня пауза  ~1000 мс  — десяткова крапка           «25.5»
#   довга пауза   ~1600 мс   — початок нової пари         «1-3 2-1»
#   подвійна пауза перед/після серії — «зараз нова відповідь»
#
# ЧОМУ ТАК:
#   • довгі спалахи (260 мс) видно боковим зором, їх не треба ловити
#     клацанням на повороті ручки, як 90-мілісекундні;
#   • пауза в 3-4 рази довша за спалах — при мед. зорі це яскрава межа;
#   • різні паузи масштабуються 1:2:3.6 — важко сплутати логічно;
#   • жодних Морзе чи таблиць: тільки «велика точка = цифра».
#
# КОЛІР = ВПЕВНЕНІСТЬ, а не зміст:
#   зелений — відповідь підтверджена двома моделями
#   блакитний — відповідала лише одна модель (показуємо, але зізнаємось)
#   червоний — відповіді немає (відмова)
#
# ПЕРЕД КОЖНОЮ ВІДПОВІДДЮ — «шапка»: 2 короткі сині спалахи = «слухай».
# ПОСЛЕ — 1 короткий синій = «кінець».   (ЗАРАЗ ВИМКНЕНО — див. _head/_tail)
# ===========================================================================
# ПОВІЛЬНІШЕ, НІЖ РАНІШЕ (2026-11-29).
# Користувач розбирає це в стресі, на реальному іспиті. Запас: людина
# тримає в робочій пам'яті 4–5 предметів, і кожен «зайвий» спалах треба
# ще встигнути відняти від 260 мс. 260/180 читались «швидко-швидко» —
# особливо в числовій відповіді, де 25.5 = 2 + 5 + крапка + 5, тобто
# дев'ять спалахів у двох серіях.
LED_DIGIT_MS      = 340    # довгий спалах = 1 цифра (було 260)
LED_DIGIT_GAP     = 250    # пауза між спалахами ОДНОГО числа (було 180)
# 1000, а не 600: тренування (index.html → analyzeBody, SPLIT_MS = 900)
# зупиняє сигнал на паузах ≥ 900 мс між числами. З 600 воно не бачило жодної
# межі в «3 1 5 2». 1 березня 2026 узгоджено саме 1000.
LED_GROUP_GAP_MS  = 1000   # між цифрами числа / номерами «1  4  5» (було 600)
LED_DECIMAL_GAP_MS = 1000  # ЙДЕ ПЕРЕД червоним, а не сама по собі
# Між ДВОМА ФОТО (варіант 1 і варіант 2): плата зупиняється й чекає кнопку.
# 1000 = та сама межа, що й між числами, тож тренування теж її бачить.
LED_PAIR_GAP_MS   = 1000   # між варіантами «1-3  2-1» (було 1600)
# Пауза між ДВОМА кадрами (варіант 1 і варіант 2). Плата зупиняє сигнал
# на паузі >= 1000 (SPLIT_MS = 900), тож 1000 — і є очікувана зупинка.
LED_OPTION_GAP_MS = 1000   # між варіантами двох кадрів
# Паузи ДЛЯ МНОЖИННОЇ відповіді («1 4 5» — кілька правильних варіантів).
# Той самий набір номерів, але помітно повільніше: у множинному виборі легко
# загубити, де закінчився один номер і почався наступний, тому роздільники
# тут у ~1.9 раза довші. Спалах лишається тим самим (260 мс) — змінюється
# тільки ритм пауз, щоб око встигало «відділити» числа.
LED_MULTI_BETWEEN_MS = 1000  # множинна відповідь: секундна пауза МІЖ номерами
LED_HEAD_BLINK_MS = 120    # шапка/кінець
LED_HEAD_GAP_MS   = 160
LED_SESSION_MS    = 450    # пауза після шапки
LED_LONG_MS       = 900    # довге світло для відмови

# РОЗДІЛЬНИК ДЕСЯТКОВОЇ КРАПКИ — один короткий ЧЕРВОНИЙ спалах.
# Раніше крапка була просто паузою 1000 мс, і на екрані вона нічим не
# відрізнялась від «закінчився один номер, почався наступний» (там теж
# пауза) або від звичайної паузи перед наступною серією. Око не мало
# жодної ознаки, що це ДРОБОВА межа. Колір — це і є ознака: зелений
# завжди цифра, червоний — «тут крапка».
LED_DOT_COLOR     = "R"
LED_DOT_ON_MS     = 300    # сам спалах червоного
LED_DOT_GAP_MS    = 500    # пауза після роздільника

# пам'ять: скільки разів поспіль сервер прислав той самий скрипт.
# ESP відтворює, але дрібні 3-кратні повтори тільки заплутують:
# ми показуємо кожен скрипт РІВНО ОДИН РАЗ за відповідь.
MAX_LED_STEPS = 12          # ліміт кроків у прошивці ESP (LED_MAX_STEPS)
MAX_COUNTED_ANSWERS = 5     # залишено для сумісності (не використовується основною логікою)


def _digit_flashes(n: int) -> str:
    """Одне число N = N довгих спалахів зеленим, у межах N=0..9.

    0 не має спалахів — тому воно не «порожнє», а «пауза певної довжини»:
    довша, ніж звичайна межа між цифрами. Див. led_script_for для випадку «0».
    """
    if n <= 0:
        return ""                       # 0 = пауза (порожній такт)
    return "LED:G:SP:%d:%d:%d" % (LED_DIGIT_MS, LED_DIGIT_GAP, n)


def _gap_ms(ms: int) -> str:
    """Мовчазна пауза заданої довжини (білий на мінімальній тривалості)."""
    return "LED:W:ON:%d" % max(ms, 1)


# Розділювач «тут закінчується один номер, почався наступний» — для завдань,
# де відповідь складається з КІЛЬКОХ номерів (множинний вибір, порядок,
# відповідність, кілька варіантів-кадрів). Прошивка ставить на ньому стоп і
# чекає натискання.
#
# Навіщо окремий маркер, а не звичайна пауза 1000 мс: у числовій відповіді
# пауза між цифрами теж 1000 мс (LED_GROUP_GAP_MS), тому за самим скриптом
# «12» і «1 4» виглядають ІДЕНТИЧНО — і плата раніше зупинялась навіть на
# числі. Маркер знімає цю неоднозначність: зупинка Є тільки там, де сервер
# справді поставив межу між номерами.
#
# MODE = SP з gap = сама тривалість паузи: око бачить одну суцільну темряву,
# крок лишається тим самим за часом, але тепер прошивка розуміє його як стоп.
def _stop_ms(ms: int) -> str:
    return "LED:W:SP:%d:%d:1" % (max(ms, 1), max(ms, 1))


def _finish(body: str) -> str:
    """Одягає тіло в рамку (шапка + пауза, тіло, пауза + хвіст) і стежить,
    щоб скрипт не перевищив LED_MAX_STEPS кроків прошивки.

    Тіло не має починатися з паузи: нульова такта вже є тишею, і «пауза
    після шапки» — теж тиша, тож вони зливаються в одну (див. _join).
    """
    body = (body or "").lstrip(";")
    out = _join(_head(), body, _tail())
    while len(out.split(";")) > MAX_LED_STEPS:
        trimmed = _trim_to_limit(out)
        if trimmed == out:
            break
        out = trimmed
    return out


def _trim_to_limit(script: str) -> str:
    """Остання страховка: скрипт НЕ може бути довшим за LED_MAX_STEPS кроків.

    Коли тіло вже на межі, пауза-роздільник навколо рамки — єдине, чим
    можна пожертвувати: довжина пауз смислу не несе, важлива їхня СУМА.
    Пріоритет: (1) злити паузу «після шапки» з паузою тіла, (2) злити паузу
    тіла з паузою «перед хвостом», (3) прибрати саму рамкову паузу.
    """
    is_pause = lambda x: x.startswith("LED:W:ON:")
    steps = script.split(";")
    while len(steps) > MAX_LED_STEPS:
        done = False
        # (1) пауза після шапки + перша пауза тіла
        if (len(steps) > 3 and steps[0].startswith("LED:B:")
                and is_pause(steps[1]) and is_pause(steps[2])):
            steps[1:3] = ["LED:W:ON:%d" % min(
                int(steps[1].split(":")[3]) + int(steps[2].split(":")[3]), 30000)]
            done = True
        # (2) остання пауза тіла + пауза перед хвостом
        elif (len(steps) > 3 and steps[-1].startswith("LED:B:")
              and is_pause(steps[-2]) and is_pause(steps[-3])):
            steps[-3:-1] = ["LED:W:ON:%d" % min(
                int(steps[-3].split(":")[3]) + int(steps[-2].split(":")[3]), 30000)]
            done = True
        # (3) пауза перед хвостом — вона лише відділяє рамку, тож її
        #     прибираємо РАНІШЕ, ніж паузу після шапки
        elif len(steps) > 2 and steps[-1].startswith("LED:B:") and is_pause(steps[-2]):
            del steps[-2]
            done = True
        elif len(steps) > 2 and steps[0].startswith("LED:B:") and is_pause(steps[1]):
            del steps[1]
            done = True
        if not done:
            break
    return ";".join(steps)


def _head() -> str:
    """«Шапка»: два короткі сині спалахи перед відповіддю.

    Раніше її було вимкнено, бо вона зливалася з першою цифрою. Тепер між
    нею й тілом стоїть пауза LED_HEAD_GAP_MS (див. _join), тож рамка
    читається як окремий блок, а не як «ще одна цифра».
    """
    return "LED:B:SP:%d:%d:2" % (LED_HEAD_BLINK_MS, LED_HEAD_GAP_MS)


def _tail() -> str:
    """«Хвіст»: один короткий синій спалах після відповіді.

    Відділений від тіла тією ж паузою LED_HEAD_GAP_MS (див. _join).
    """
    return "LED:B:ON:%d" % LED_HEAD_BLINK_MS


def _number_flashes(v: int) -> str:
    """Спалахи для числа будь-якої величини.

    7     -> 7 спалахів
    12    -> 1 пауза 12 спалахів? НІ. Кожна цифра окремо: 1, пауза, 2
    Так випливає з правила «N спалахів = цифра N»: для багатозначного
    числа показуємо цифри підряд із короткою паузою між ними.
    """
    digits = [int(c) for c in str(abs(int(v)))]
    parts = []
    for i, d in enumerate(digits):
        if i:
            parts.append(_gap_ms(LED_GROUP_GAP_MS))
        f = _digit_flashes(d)
        if f:
            parts.append(f)
    return ";".join(parts)


def _show_numbers(nums, color="G") -> str:
    """Ряд номерів: N1, пауза, N2, пауза, ...
    Кожен номер може бути багатозначним -> показуємо його цифри підряд.
    """
    if not nums:
        return ""
    parts = []
    for i, v in enumerate(nums):
        if i:
            parts.append(_gap_ms(LED_GROUP_GAP_MS))
        piece = _number_flashes(int(v))
        if piece:
            parts.append(piece.replace("LED:G:", "LED:%s:" % color, 1)
                         if piece.startswith("LED:G:") else piece)
    # перефарбувати всі однокрапкові "LED:G:" на потрібний колір
    out = ";".join(parts)
    if color != "G":
        out = out.replace("LED:G:", "LED:%s:" % color)
    return out


def _split_digits(text: str, color="G") -> str:
    """Послідовність цифр числа: кожна цифра = свої спалахи, між ними пауза.

    Розділювачі всередині одного числа:
      450            -> межа між сусідніми цифрами
      1000           -> десяткова крапка
      900 (2×450)    -> цифра 0 (0 не має власних спалахів, тому це мовчазна такта)
    Так 10.25 = 1 [пауза] 0 [крапка] 2 [пауза] 5
    """
    parts = []
    prev_gap = False                 # чи вже стоїть розділювач перед поточною цифрою
    started = False                  # чи вже був хоч один спалах
    for ch in text:
        if ch == ".":
            if started:
                parts.append(_gap_ms(LED_DECIMAL_GAP_MS))
            prev_gap = True
            continue
        if not ch.isdigit():
            continue
        d = int(ch)
        if d == 0:
            # нуль = мовчазна такта, довша за звичайну межу
            if started and not prev_gap:
                parts.append(_gap_ms(LED_GROUP_GAP_MS))
            if started:
                parts.append(_gap_ms(LED_GROUP_GAP_MS * 2))
            prev_gap = True
            continue
        if started and not prev_gap:
            parts.append(_gap_ms(LED_GROUP_GAP_MS))
        parts.append(_digit_flashes(d))
        started = True
        prev_gap = False
    out = ";".join(parts)
    if color != "G":
        out = out.replace("LED:G:", "LED:%s:" % color)
    return out


def _show_decimal(text: str, color="G") -> str:
    """Число з крапкою — див. _split_digits."""
    return _split_digits(text, color)


def _show_pairs(pairs, color="G") -> str:
    """Пари «a-b»: a, 450, b, ПОТІМ довга пауза 1.6 с, далі наступна пара.

    На відміну від рядa номерів, пауза між парами йде ВСЕРЕДИНІ кроку
    попередньої пари, щоб вкластися в LED_MAX_STEPS = 12 навіть для
    трьох пар (3 × 3 кроки = 9 + шапка + хвіст = 11).
    """
    parts = []
    for i, (a, b) in enumerate(pairs):
        if i:
            parts.append(_gap_ms(LED_PAIR_GAP_MS))
        parts.append(_show_numbers([a, b], color))
    return ";".join(x for x in parts if x)


def _digit_part(d: int, color="G") -> str:
    """Одна цифра: N спалахів; 0 — мовчазна такта."""
    if d <= 0:
        return _gap_ms(LED_GROUP_GAP_MS * 2)
    out = _digit_flashes(d)
    return out if color == "G" else out.replace("LED:G:", "LED:%s:" % color)


def _join(*parts) -> str:
    """Склеює частини, зливаючи сусідні паузи (W:ON) в одну — сумарною довжиною.

    Так «1, межа, 0, крапка, 2» = 400+450+900+1000 = 2750 мс однією дією
    замість чотирьох окремих кроків, і скрипт вкладається в LED_MAX_STEPS = 12.
    """
    out = []
    for p in parts:
        p = (p or "").strip(";")
        if not p:
            continue
        if not out:
            out.append(p)
            continue
        prev_is_pause = out[-1].startswith("LED:W:ON:")
        cur_is_pause = p.startswith("LED:W:ON:")
        if prev_is_pause and cur_is_pause:
            # Дві паузи поспіль (типово «пауза після шапки» + «нульова такта»)
            # зливаються в одну СУМАРНУ. Ставимо її ПІСЛЯ паузи-роздільника,
            # інакше рамкова пауза 160 залипає перед хвостом, а не біля шапки.
            total = int(out[-1].split(":")[3]) + int(p.split(":")[3])
            out[-1] = "LED:W:ON:%d" % min(total, 30000)
            continue
        # СТИК ДО ШАПКИ / ВІД ХВОСТА. Сині блоки — це службова «рамка», а тіло
        # відповіді — зміст. Без паузи останній синій спалах зливався з першою
        # цифрою (LED:B:ON:120;LED:G:… іде суцільним потоком), і око не бачило,
        # де рамка, а де відповідь. Пауза LED_HEAD_GAP_MS між ними розділяє.
        if out[-1].startswith("LED:B:") and not p.startswith("LED:B:"):
            out.append("LED:W:ON:%d" % LED_HEAD_GAP_MS)   # шапка → тіло
            if cur_is_pause:
                # тіло починається з пауз (нульова такта, потім ще щось):
                # рамка + перша пауза = один суцільний проміжок тиші
                toks = p.split(";")
                total = LED_HEAD_GAP_MS + int(toks[0].split(":")[3])
                out[-1] = "LED:W:ON:%d" % min(total, 30000)
                for t in toks[1:]:
                    if t:
                        out.append(t)
                continue
        elif p.startswith("LED:B:") and not prev_is_pause:
            out.append("LED:W:ON:%d" % LED_HEAD_GAP_MS)   # тіло → хвіст
        out.append(p)
    return ";".join(out)


def _seq_parts(nums, color="G", gap_ms=None):
    """Ряд номерів: кожна цифра окремо, між сусідніми цифрами — межа 450 мс.

    gap_ms — необов'язкова довша межа (використовується у множинній
    відповіді, де номери розділені 1000 мс, див. LED_MULTI_BETWEEN_MS).
    """
    parts = []
    flat = [int(c) for v in nums for c in str(abs(int(v)))]
    for i, d in enumerate(flat):
        if i:
            # gap_ms задано -> це межа МІЖ НОМЕРАМИ (множинна відповідь,
            # порядок, відповідність): маркуємо її як стоп для прошивки.
            # gap_ms = None -> це звичайні цифри одного числа, лише пауза.
            parts.append(_stop_ms(gap_ms) if gap_ms is not None
                         else _gap_ms(LED_GROUP_GAP_MS))
        parts.append(_digit_part(d, color))
    return parts


def _dot_marker() -> str:
    """Роздільник ДЕСЯТКОВОЇ КРАПКИ: один короткий ЧЕРВОНИЙ спалах.

    Свідомо НЕ пауза: паузою крапку не відрізнити ні від межі між цифрами,
    ні від межі між номерами — скрізь тиша. Колір розв'язує це однозначно:
    зелений = цифра, червоний = «ось тут дріб».
    """
    return "LED:%s:ON:%d" % (LED_DOT_COLOR, LED_DOT_ON_MS)


def _number_parts(text: str, color="G"):
    """Число: цифри спалахами, крапка — ЧЕРВОНИЙ спалах, нуль — тиша.

    Червоний роздільник не перефарбовується разом із рештою скрипта: він
    мусить лишитись червоним і тоді, коли вся відповідь блакитна
    (не підтверджена). Тому однаковий скріпт для G і C.
    """
    parts = []
    prev_gap = False
    started = False
    for ch in text:
        if ch == ".":
            if started:
                # пауза → червоний → пауза: колір не зливається з межею
                parts.append(_gap_ms(LED_DIGIT_GAP))
                parts.append(_dot_marker())
                parts.append(_gap_ms(LED_DOT_GAP_MS))
                prev_gap = True
            continue
        if not ch.isdigit():
            continue
        d = int(ch)
        if d == 0:
            # нуль = мовчазна такта; перед ним звичайна межа, щоб 0 не зливався
            # із сусідньою цифрою (суцільна пауза лишається цілісною для ока)
            if started and not prev_gap:
                parts.append(_gap_ms(LED_GROUP_GAP_MS))
            parts.append(_gap_ms(LED_GROUP_GAP_MS * 2))
            prev_gap = True
            started = True
            continue
        if started and not prev_gap:
            parts.append(_gap_ms(LED_GROUP_GAP_MS))
        parts.append(_digit_part(d, color))
        prev_gap = False
        started = True
    # прибрати крапку в кінці («25.» → «25»), бо червоний спалах без
    # дробу тільки заплутає
    while parts and parts[-1].startswith("LED:%s:ON" % LED_DOT_COLOR):
        parts.pop()
        if parts and parts[-1].startswith("LED:W:ON"):
            parts.pop()
    return parts


def _pair_parts(pairs, color="G"):
    parts = []
    for i, (a, b) in enumerate(pairs):
        if i:
            parts.append(_stop_ms(LED_PAIR_GAP_MS))
        parts.extend(_seq_parts([a, b], color))
    return parts


def _is_number(tok) -> bool:
    """Чи є токен числом (з десятковою крапкою або без неї)."""
    try:
        float(str(tok).replace(",", "."))
        return True
    except ValueError:
        return False


def _build_parts(kind, data, color):
    """Кроки (з можливістю злиття пауз) для конкретного типу відповіді."""
    if kind in ("seq", "set"):
        toks = [str(x) for x in data]
        # «2.5 3.5» — це кілька ЧИСЕЛ, а не номери варіантів; показуємо кожне
        # як число (крапка = 1000 мс) і ставимо між ними межу 450 мс
        if any(not str(t).isdigit() and _is_number(t) for t in toks):
            parts = []
            for i, t in enumerate(toks):
                if i:
                    parts.append(_stop_ms(LED_GROUP_GAP_MS))
                parts.extend(_number_parts(t, color))
            return parts
        # «set» = кілька правильних варіантів («1 4 5») — показуємо ПОВІЛЬНІШЕ,
        # щоб було видно, де закінчується один номер.
        # ВАЖЛИВО: answer_key з одним цифровим токеном на номер повертає
        # ('seq', ...) навіть для «1 4» — тому повільний ритм визначає НЕ
        # тип ключа, а сама множина: більше одного номера = множинна відповідь.
        multi = len(data) > 1
        gap = LED_MULTI_BETWEEN_MS if multi else None
        return _seq_parts([x for x in toks if x.isdigit()], color, gap_ms=gap)
    if kind == "pairs":
        return _pair_parts([(int(a), int(b)) for a, b in data], color)
    if kind == "num":
        return _number_parts(str(data), color)
    return []


def _near_dot(steps, i: int) -> bool:
    """Чи межує пауза steps[i] з ЧЕРВОНИМ роздільником крапки.

    Таку паузу зливати не можна: вона відділяє червоне світло від цифри,
    а без неї червоне гасне в тому ж кадрі, що й сусідня цифра.
    """
    for k in (i - 1, i + 1):
        if 0 <= k < len(steps) and steps[k].startswith("LED:%s:" % LED_DOT_COLOR):
            return True
    return False


def _body_limit() -> int:
    """Скільки кроків лишається на ТІЛО відповіді.

    Рамка (шапка + хвіст) теж складається з кроків: 2 короткі сині + хвіст =
    3 КРОКИ (SP:…:2 — це один крок прошивки, він сам повторює спалах двічі).
    Плюс дві паузи-роздільники навколо тіла.
    """
    return MAX_LED_STEPS - (2 + 1)


def _fit(*parts) -> str:
    """Складає кроки і, якщо їх більше LED_MAX_STEPS, об'єднує паузи між собою.

    Паузи (W:ON) самі по собі нічого не значать — важлива їх СУМА, тож
    сусідні паузи складаються в одну довшу дію без зміни смислу. Пріоритет:
    спершу паузи на краях, потім внутрішні. Спалахи не об'єднуються.
    """
    steps = []
    for part in parts:                 # НЕ `p`: ім'я p зіпсувало б цикл нижче
        for x in (part or "").strip(";").split(";"):
            if x:
                steps.append(x)
    limit = _body_limit()          # місце понад рамку (шапка/хвіст + їхні паузи)
    while len(steps) > limit:
        # зливаємо найкоротшу паузу з сусідньою паузою: сума пауз не змінює
        # смислу, а коротка межа 450 втрачається найменш болісно
        best = None                    # (key, i, j)
        for i in range(len(steps)):
            if not steps[i].startswith("LED:W:ON:"):
                continue
            if _near_dot(steps, i):
                continue
            cur = int(steps[i].split(":")[3])
            # сусідня пауза — ліворуч або праворуч; між двома паузами
            # стоїть спалах, пауза-пауза трапляється лише після склеювання
            # ЛІВОРОЧ ЗАВЖДИ: пауза перед спалахом — це МЕЖА МІЖ ЦИФРАМИ,
            # тож прибирати її зі спалахом безпечно; праворуч спалах може
            # закривати цифру (пауза, спалах, пауза = «число перед крапкою»)
            # ВИНЯТОК: перед червоним роздільником пауза необхідна — інакше
            # червоне світло прилипає до лівої цифри («2», «5» → «25»).
            cand = i - 1
            if not (0 <= cand < len(steps)):
                continue
            if not steps[cand].startswith("LED:W:ON:"):
                continue
            if _near_dot(steps, cand):
                continue
            # ЧЕРВОНИЙ роздільник не можна приклеїти до цифри: без паузи
            # між ними червоне гасне в тому ж миттєвому кадрі, що й цифра
            nxt = steps[i + 1] if i + 1 < len(steps) else ""
            if nxt.startswith("LED:%s:" % LED_DOT_COLOR):
                continue
            key = (cur, i)
            if best is None or key < best[0]:
                best = (key, i, cand)
        if best is None:
            # сусідніх пауз немає: короткий спалах, що стоїть між двома
            # паузами, МОЖНА прибрати — інакше три паузи поспіль не
            # склеюються і скрипт ніколи не влізе в ліміт
            for i in range(1, len(steps) - 1):
                if steps[i].startswith("LED:W:ON:"):
                    continue
                if not (steps[i - 1].startswith("LED:W:ON:")
                        and steps[i + 1].startswith("LED:W:ON:")):
                    continue
                if _near_dot(steps, i):
                    continue
                key = (int(steps[i - 1].split(":")[3]), i)
                if best is None or key < best[0]:
                    best = (key, i, -1)
        if best is None:
            # ПАУЗА ПОРУЧ ІЗ ПАУЗОЮ: два спільні W:ON поспіль (типово після
            # «межа числа» + «пауза перед крапкою») — просто одна пауза
            # сумарної довжини. Нічого не втрачається, лишається на крок менше.
            for i in range(len(steps) - 1):
                if steps[i].startswith("LED:W:ON:") and steps[i + 1].startswith("LED:W:ON:"):
                    steps[i:i + 2] = ["LED:W:ON:%d" % min(
                        int(steps[i].split(":")[3]) + int(steps[i + 1].split(":")[3]), 30000)]
                    best = ((), i, -1)
                    break
        if best is None:
            # ОСТАННІЙ РІВЕНЬ: дві паузи навколо червоного роздільника
            # зливаються в ОДНУ (пауза → червоний → пауза == пауза → червоний).
            # Смисл крапки лишається: колір, а не тривалість, каже «дріб».
            for i in range(1, len(steps) - 1):
                if not steps[i - 1].startswith("LED:W:ON:"):
                    continue
                if not steps[i + 1].startswith("LED:W:ON:"):
                    continue
                if not steps[i].startswith("LED:%s:" % LED_DOT_COLOR):
                    continue
                steps[i - 1:i + 2] = [steps[i]]
                best = ((), i, -1)
                break
            if best is None:
                break                  # лишились самі спалахи — далі не вийде
            continue
        _, i, j = best
        if j < 0:                      # варіант «викинути спалах між паузами»
            a = int(steps[i - 1].split(":")[3])
            b = int(steps[i + 1].split(":")[3])
            steps[i - 1:i + 2] = ["LED:W:ON:%d" % min(a + b, 30000)]
            continue
        a = int(steps[i].split(":")[3])
        b = int(steps[j].split(":")[3])
        lo = min(i, j)
        steps[lo:lo + 2] = ["LED:W:ON:%d" % min(a + b, 30000)]
    return ";".join(steps)


def _multi_answer_script(nums, color="G", between_ms=None) -> str:
    """Множинна відповідь (кілька правильних варіантів).

    Користувач так і сформулював: «блимати стільки разів, який номер
    правильної відповіді, між правильними відповідями секундна пауза».

    ЦЕЙ ЖЕ РИТМ ВИКОРИСТОВУЄТЬСЯ ДЛЯ ЗАВДАНЬ НА ВІДПОВІДНІСТЬ.
    Див. _matching_to_order(): там показується не пара «1-3», а просто
    номер варіанта, який треба перетягнути в рядок 1 — тобто для
    «1-3 2-1 3-5 4-2» на LED іде «3 1 5 2», і це звичайна множинна
    відповідь із чотирма номерами.

    Тобто для «1 4» — один блим, пауза 1 с, чотири блими.
    Кожен номер показується ЯК ЙОГО НОМЕР, а не як один спалах на варіант:
      «1 4 5» = ● ▁▁▁▁ ●●●● ▁▁▁▁ ●●●●●

    Спалах — звичайний цифровий (LED_DIGIT_MS = 260 мс), пауза між
    спалахами ОДНОГО номера — 180 мс. Між номерами — рівно 1000 мс.

    Ніяких повторів: раз показали — досить.
    """
    nums = [n for n in nums if str(n).isdigit()][:5]
    if not nums:
        return ""
    parts = []
    gap = LED_MULTI_BETWEEN_MS if between_ms is None else between_ms
    for i, n in enumerate(nums):
        if i:
            parts.append(_stop_ms(gap))
        # цифра N = N спалахів; n=0 — рідкісний випадок, покажемо паузою
        parts.extend(_seq_parts([n], color))
    return ";".join(parts)



def _matching_to_order(pairs):
    """Відповідність → порядок варіантів для лівої колонки.

    Суть завдання на ВІДПОВІДНІСТЬ (як у «зразок сайту.html»): у лівій
    колонці рядки 1–4, у правій — варіанти А–Д. Учень «перетягує» варіант
    у рядок. Отже відповідь — це НЕ пари «1-А 2-Б», а послідовність:
    який варіант стоїть у рядку 1, потім у рядку 2, і так далі.

        1-А 2-Г 3-А 4-В   →   1 4 1 3

    Порядок номерів тут ВАЖЛИВИЙ (це і є відповідь), тому показ передаємо
    у _multi_answer_script без сортування.

    Повертає список номерів або None, якщо пари не годяться.
    """
    pairs = [(str(a), str(b)) for a, b in pairs]
    if not pairs:
        return None
    # рядки мають іти 1, 2, 3, 4... без пропусків і повторів
    rows = [a for a, _ in pairs]
    for i, a in enumerate(rows):
        if not a.isdigit() or int(a) != i + 1:
            return None
    order = [b for _, b in pairs]
    if not all(b.isdigit() for b in order):
        return None
    return order


def led_script_for(answer: str, confirmed: bool = True) -> str:
    """Перетворює відповідь у LED-скрипт, що ПОКАЗУЄ САМУ ВІДПОВІДЬ.

    answer    — цифрова відповідь або '!FAIL: ...'
    confirmed — чи підтвердила відповідь друга модель

    Повертає рядок LED-скрипта; коли показувати нічого — порожній рядок.
    """
    if answer.startswith("!FAIL"):
        if "розходяться" in answer:
            return "LED:R:SP:%d:%d:3" % (LED_DIGIT_MS, LED_DIGIT_GAP)
        return "LED:R:ON:%d" % LED_LONG_MS     # інша відмова — довге червоне

    color = "G" if confirmed else "C"

    key = answer_key(answer)
    kind, data = key[0], key[1]

    # МНОЖИННА відповідь («1 4 5») — свій простій ритм: N довгих спалахів,
    # двічі. Визначається КІЛЬКІСТЮ номерів, а не типом ключа: answer_key
    # повертає ('seq', ...) навіть для «1 4», бо з однією цифрою на токен
    # не відрізнити порядок від набору.
    multi = (kind in ("set", "seq") and isinstance(data, tuple) and len(data) > 1
             and all(str(x).isdigit() for x in data))
    if multi:
        return _finish(_multi_answer_script(data, color))

    # ВІДПОВІДНІСТЬ: показуємо порядок варіантів у лівій колонці тим самим
    # ритмом, що й множинна відповідь («1-3 2-1 3-5 4-2» → «3 1 5 2»).
    if kind == "pairs":
        order = _matching_to_order(data)
        if order:
            return _finish(_multi_answer_script(order, color))

    body = _fit(*_build_parts(kind, data, color))
    if not body:
        return ""
    return _finish(body)


def led_script_for_frames(answers) -> str:
    """LED-скрипт для КІЛЬКОХ кадрів (по одному варіанту на кадр).

    Плата робить два знімки однією кнопкою: перший — варіант 1, другий —
    варіант 2. Тут вони йдуть послідовно, а між ними — пауза
    LED_OPTION_GAP_MS (1000 мс). Плата зупиняє сигнал на паузі >= SPLIT_MS
    (900), тож 1000 — це і є очікувана зупинка: сигнал ЗУПИНЯЄТЬСЯ і чекає
    натискання перед другим варіантом.
    Відмова на кадрі = цей варіант просто пропускаємо.
    """
    blocks = []                          # по одному блокові на кадр
    for i, a in enumerate(answers):
        if not a or a.startswith("!FAIL"):
            app.logger.warning("frame %d refused/skipped: %s", i + 1, (a or "")[:60])
            continue
        key = answer_key(a)
        kind, data = key[0], key[1]
        multi = (kind in ("set", "seq") and isinstance(data, tuple)
                 and len(data) > 1
                 and all(str(x).isdigit() for x in data))
        if multi:
            block = _multi_answer_script(data, "G")
        elif kind == "pairs":
            order = _matching_to_order(data)
            block = _multi_answer_script(order, "G") if order else ""
        else:
            block = _fit(*_build_parts(kind, data, "G"))
        if block:
            blocks.append(block)
    if not blocks:
        return ""
    return _finish((";" + _stop_ms(LED_OPTION_GAP_MS) + ";").join(blocks))


ANSWER_FAIL = "!"       # будь-яка відповідь, що починається з '!', = не розпізнано

# КОРОТКА інструкція — саме вона дала 90% правильних на реальному фото.
# Довший варіант (з явними правилами відмови) давав 0-20%: моделі заборонено
# вгадувати — вона й відмовляла. Тут лише формат і нумерація варіантів.
# ПРОМПТ для НМТ (онлайн-тестування ЗНО/НМТ на екрані).
# Головна особливість цих завдань: правильна відповідь НЕ виділена жирним —
# її показує КУРСОР або підсвічений (виділений іншим кольором) рядок варіанта.
# Саме на цьому вся логіка іспиту, тому інструкція про курсор стоїть першою.
#
# Раніше в промпті було «розв'язуй за виділеними жирним буквами» — це
# залишок від іншого формату й прямо шкодило: на фото НМТ жирного немає,
# і модель або відмовлялась, або вигадувала відповідь.
PROMPT = (
    "На фото — завдання онлайн-тесту (НМТ) на екрані. Відповідай ЛИШЕ цифрою "
    "варіанта, нумеруючи варіанти з 1 (А=1, Б=2, В=3, Г=4, Д=5). Якщо "
    "правильних кілька — номери через пробіл (1 4 5). Встановлення "
    "відповідності — пари номер-варіант через пробіл, варіант теж номером "
    "(1-3 2-1 3-5 4-2). Числова відповідь — саме число з крапкою (25.5). "
    "Без пояснень. "
    "ЯК ВИЗНАЧИТИ ПРАВИЛЬНИЙ ВАРІАНТ: у цих тестах правильний варіант "
    "позначений КУРСОРОМ або підсвічений — його рядок виділено іншим кольором, "
    "рамкою, заливкою або в ньому стоїть позначка/галочка. Дивись на таке "
    "виділення в першу чергу. Якщо виділення не видно або його немає — "
    "розв'яжи завдання сам, уважно прочитавши умову. Не вгадуй відповідь за "
    "типом/шаблоном завдання."
)

app = Flask(__name__)


def _udp_responder():
    """UDP-маячок: слухає :5001 і відповідає платі адресою сервера.
    Тут НЕ чіпаємо _all_ipv4() під час відповіді — на Android вона буває
    повільною, і плата встигає відвалитися по таймауту. Список адрес
    оновлює окремий фоново-кешований помічник."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # на macOS плата й тест на тій самій машині мають ділити порт
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except Exception:
            pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    except Exception:
        pass
    try:
        sock.bind(("0.0.0.0", UDP_PORT))
    except Exception as e:
        app.logger.warning("udp bind :%d failed: %s", UDP_PORT, e)
        return
    app.logger.info("UDP discover beacon on :%d", UDP_PORT)
    while True:
        try:
            data, peer = sock.recvfrom(64)
        except Exception:
            continue
        if data.strip() != b"PTB?":
            continue
        # спершу — найдешевший спосіб: яка НАША адреса на шляху до плати
        ip = own_ip_for_peer(peer[0])
        if not ip or ip.startswith("127."):
            pfx = ".".join(peer[0].split(".")[:3]) + "."
            for a in _ip_cache.get():
                if a.startswith(pfx) and not a.startswith("127."):
                    ip = a
                    break
        if not ip:
            ip = _ip_cache.get()[0] if _ip_cache.get() else None
        if not ip:
            continue
        try:
            sock.sendto(("%s %d" % (ip, LAN_PORT)).encode(), peer)
            app.logger.info("udp discover %s -> %s", peer[0], ip)
        except Exception:
            pass


class _IpCache(object):
    """Адреси інтерфейсів, оновлюються у фоні (getifaddrs на Android повільний)."""
    def __init__(self):
        self._ips = []
        self._lock = threading.Lock()

    def get(self):
        with self._lock:
            return list(self._ips)

    def _loop(self):
        while True:
            try:
                ips = _all_ipv4_log()
            except Exception:
                ips = []
            if ips:
                with self._lock:
                    self._ips = ips
            import time as _t
            _t.sleep(20)


_ip_cache = _IpCache()


def own_ip_for_peer(peer_ip):
    """Яка НАША адреса в тому ж боці, що й peer_ip (без запуску трафіку)."""
    try:
        import socket
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.connect((peer_ip, 9))
        ip = sk.getsockname()[0]
        sk.close()
        return ip
    except Exception:
        return _listen_ip()


def _all_ipv4_log():
    import time as _t
    t0 = _t.time()
    ips = _all_ipv4()
    dt = (_t.time() - t0) * 1000.0
    if dt > 50:
        app.logger.info("ip scan took %.0f ms -> %s", dt, ips)
    return ips


def start_udp_responder():
    threading.Thread(target=_udp_responder, name="udp-discover", daemon=True).start()
    threading.Thread(target=_ip_cache._loop, name="ip-cache", daemon=True).start()


# --- Автовиявлення адреси сервера платою -------------------------------------
# Точка доступу телефона щоразу дає нову підмережу (192.168.x.x), а IP
# плавати може після перезапуску. Тому плата НЕ зашиває адресу: вона
# визначає її сама (розсилає UDP-запит на broadcast і бере адресу сервера,
# звідки прийшла відповідь), а як запасний варіант — питає шлюз.
# Тут лише одна функція: повідомити платі власну адресу в локальній мережі.
LAN_PORT = 5000
UDP_PORT = 5001   # UDP-маячок для автопошуку сервера платою


def _listen_ip():
    """Найправдоподібніша адреса сервера в локальній мережі (без 127.x)."""
    for ip in _all_ipv4():
        if not ip.startswith("127.") and not ip.startswith("169.254."):
            return ip
    return None


def _all_ipv4():
    """Усі IPv4-адреси інтерфейсів. На Android/Termux socket.if_nameindex()
    недоступний, тому спершу пробуємо getifaddrs через ctypes, а якщо
    не вийшло — звичайний трюк із UDP-сокетом (знає лише шлях до інтернету)."""
    res = []
    try:
        import socket as _s
        res = [a for a in (_s.gethostbyname_ex(_s.gethostname())[2] or [])]
    except Exception:
        res = []
    try:
        import ctypes
        import ctypes.util
        import struct
        import socket as _s
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so")
        # struct ifaddrs: next, name, flags, addr, netmask, ...
        class _IfAddrs(ctypes.Structure):
            pass
        _IfAddrs._fields_ = [
            ("ifa_next", ctypes.POINTER(_IfAddrs)),
            ("ifa_name", ctypes.c_char_p),
            ("ifa_flags", ctypes.c_uint),
            ("ifa_addr", ctypes.c_void_p),
            ("ifa_netmask", ctypes.c_void_p),
            ("ifa_ifu", ctypes.c_void_p),
            ("ifa_data", ctypes.c_void_p),
        ]
        ptr = ctypes.POINTER(_IfAddrs)()
        if libc.getifaddrs(ctypes.byref(ptr)) == 0:
            cur = ptr
            while cur:
                ifa = cur.contents
                if ifa.ifa_addr:
                    sa = ctypes.cast(ifa.ifa_addr, ctypes.POINTER(ctypes.c_uint16))
                    family = sa.contents.value
                    if family == _s.AF_INET:  # 2
                        raw = ctypes.string_at(ifa.ifa_addr, 4)
                        res.append(_s.inet_ntoa(raw))
                cur = ifa.ifa_next
            libc.freeifaddrs(ptr)
    except Exception:
        pass
    if not any(not ip.startswith("127.") for ip in res):
        try:
            import socket as _s
            sk = _s.socket(_s.AF_INET, _s.SOCK_DGRAM)
            sk.settimeout(0.5)
            sk.connect(("8.8.8.8", 80))
            res.append(sk.getsockname()[0])
            sk.close()
        except Exception:
            pass
    # прибираємо дублікати, зберігаючи порядок
    out = []
    for ip in res:
        if ip and ip not in out:
            out.append(ip)
    return out


@app.route("/discover", methods=["GET"])
def discover():
    """Плата питає: «ти сервер? дай мені свою адресу в цій мережі».
    Відповідь — plain text: одне число (порт) або 'IP ПОРТ'."""
    ip = _listen_ip()
    body = f"{ip} {LAN_PORT}" if ip else str(LAN_PORT)
    app.logger.info("discover from %s -> %s", request.remote_addr, body)
    return Response(body + "\n", mimetype="text/plain")

# Без цього app.logger.info(...) тоне — видно лише WARNING і гірше.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
app.logger.setLevel(logging.INFO)

if not logging.getLogger().handlers or logging.getLogger().level > logging.INFO:
    app.logger.warning("logging INFO not enabled — model/answer lines will be hidden")


# ---------------------------------------------------------------------------
# Gemini REST
# ---------------------------------------------------------------------------
def call_gemini_once(model: str, image_bytes: bytes, mime: str = "image/jpeg"):
    """Повертає (status_code, parsed_or_raw)."""
    if not API_KEY:
        raise RuntimeError(
            "API-ключ не задано. Поклади його в api_key.txt поруч зі скриптом, "
            "~/.gemini_api_key або в змінну середовища GEMINI_API_KEY."
        )
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={API_KEY}"
    )
    payload = {
        **({"system_instruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]}}
           if SYSTEM_INSTRUCTION else {}),
        "contents": [{
            "role": "user",
            "parts": [
                {"inline_data": {"mime_type": mime,
                                 "data": base64.b64encode(image_bytes).decode("utf-8")}},
                {"text": PROMPT},
            ],
        }],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 320},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        return e.code, body
    except Exception as e:  # таймаут, DNS, відсутність інтернету
        return 0, f"{type(e).__name__}: {e}"


def normalize_answer(raw: str) -> str:
    """Зводить сиру відповідь моделі до одного з двох видів:
    цифрова відповідь (тільки цифри/пробіли/дефіси/крапка) або '!FAIL: ...'.
    Будь-що інше (порожньо, сміття, обірваний текст) теж стає '!FAIL'.
    Це головна страховка: навіть якщо модель проігнорує інструкцію і скаже
    'Недостатньо даних' / 'Ні' / 'The' / '0', ми не видаємо це за відповідь.
    """
    # Маркер '!' має бути ПЕРШИМ символом (можна з пробілами спереду),
    # інакше звичайна відповідь зі знаком оклику в кінці ставала б відмовою.
    t = (raw or "").strip()
    if t.startswith(ANSWER_FAIL):
        reason = t.lstrip("!").lstrip()
        for p in ("FAIL:", "FAIL", "НЕ РОЗПІЗНАНО:", "НЕ РОЗПІЗНАНО"):
            if reason.upper().startswith(p):
                reason = reason[len(p):].strip()
                break
        return "!FAIL: " + (reason or "не вдалося розпізнати завдання")
    up = t.upper()
    # Модель могла сказати 'НЕ РОЗПІЗНАНО: ...' замість '!FAIL: ...'
    if up.startswith("НЕ РОЗПІЗНАНО") or up.startswith("НЕ РОЗПІЗНАВ"):
        t = "!" + t
        up = t.upper()
    if up.startswith(ANSWER_FAIL):
        reason = t.lstrip("!").lstrip()
        for p in ("FAIL:", "FAIL", "НЕ РОЗПІЗНАНО:", "НЕ РОЗПІЗНАНО"):
            if reason.upper().startswith(p):
                reason = reason[len(p):].strip()
                break
        return "!FAIL: " + (reason or "не вдалося розпізнати завдання")
    # Слова-відмови → !!FAIL, навіть якщо всередині є цифри.
    low = t.lower().strip(".!? \n")
    # 'даних недостатньо' — той самий смисл, що 'недостатньо даних'
    if "недостатнь" in low or "недостають" in low:
        return "!FAIL: " + t
    if any(w in low for w in (
            "недостатньо", "не видно", "не вдалося", "немає", "не можу", "не можна",
            "розмито", "нечітко", "не чітко", "неможливо", "обрізан", "не стосується",
            "не тестове", "no data", "insufficient", "cannot", "blur",
            "неповний", "неповн", "скріншот", "скриншот", "уривок", "частково",
            "недостатня якість", "нечитабельн", "нечитабель")):
        return "!FAIL: " + t
    if low in ("ні", "no", "n/a", "null"):
        return "!FAIL: " + t
    # Однослівні заперечення ('Не', 'Немає даних') — це не цифра і не відповідь,
    # далі їх відсіє перевірка «лише цифри», але нехай причина буде людяною.
    if low in ("не", "nope"):
        return "!FAIL: модель не підтвердила прочитання"
    # Прибираємо можливі префікси типу 'ANSWER: 3' або 'Відповідь: 3'
    for p in (ANSWER_OK, "ВІДПОВІДЬ:", "ANSWER:"):
        if up.startswith(p):
            t = t[len(p):].strip()
            break
    # Сувора перевірка: лише цифри, пробіли, дефіси та крапка.
    # '2\n' допустиме, але 'The', "{'candidates'...", '2x' — ні.
    t = t.strip()
    if _looks_like_letter_pairs(t):
        return _letter_pairs_to_nums(t)
    if not t or not all(c in "0123456789 -." for c in t) or not any(c.isdigit() for c in t):
        return "!FAIL: модель не дала коректну відповідь"
    return t


def _looks_like_letter_pairs(t: str) -> bool:
    """Чи це '1-А 2-Б ...' (цифра-літера, без жодного іншого сміття)?"""
    toks = [x for x in t.replace(",", " ").replace(";", " ").split() if x]
    if not toks or len(toks) > 12:
        return False
    for tok in toks:
        left, sep, right = tok.partition("-")
        if not sep or not left.strip().isdigit():
            return False
        if _letter_to_num(right.strip()) is None:
            return False
    return True


def _letter_pairs_to_nums(t: str) -> str:
    """'1-А 2-Б' → '1-1 2-2' (літери зведено до номерів)."""
    out = []
    for tok in t.replace(",", " ").replace(";", " ").split():
        if not tok:
            continue
        left, _, right = tok.partition("-")
        out.append("%s-%s" % (left.strip(), _letter_to_num(right.strip())))
    return " ".join(out)


def _letter_to_num(tok: str):
    """Літера варіанта → номер ('А'→'1' ... 'Д'→'5'), або None.

    Потрібно для завдань на відповідність із 5 варіантами: модель пише
    '1-А 2-Б', а порівнювати й показувати на LED треба числа.
    """
    t = (tok or "").strip().upper()
    if not t:
        return None
    if t.isdigit():
        return t
    uk = "АБВГДЕЄЖИІЇЙКЛМНОПРСТУФХЦЧШЩЬЮЯ"
    lat = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if len(t) == 1 and t in uk:
        return str(uk.index(t) + 1)
    if len(t) == 1 and t in lat:
        return str(lat.index(t) + 1)
    return None


def answer_key(text: str):
    """Канонічний ключ для порівняння відповідей між моделями.

    Моделі пишуть ту саму відповідь по-різному:
        "4 3 1 2"   "4-3-1-2"   "4 1 3 2"   "4, 3, 1, 2"   "4312"
    Для множинного вибору ("1 4 5") порядок номерів не має значення,
    але для ЗАВДАНЬ НА ВПОРЯДКУВАННЯ порядок — це і є відповідь,
    тому форма ключа залежить від типу:

      • є дефіси і довжини частин збігаються → це пари: ключ = кортеж пар,
        пари сортуються за першим елементом (порядок пар не важливий,
        порядок усередині пари — важливий);
      • інакше → це набір номерів/числа: ключ = відсортований кортеж токенів.

    Повертає tuple, придатний для порівняння; для '!FAIL' — ('fail', текст).
    """
    t = (text or "").strip()
    if t.startswith("!FAIL"):
        return ("fail", t)
    # Префікс '[ОДНА] ' — це службова позначка сервера, а не частина відповіді.
    # Без цього він потрапляв у токени і ламав розбір («[ОДНА] 1-А 2-Б» не
    # визнавався парою, а ставав сміттєвим набором).
    if t.startswith(SINGLE_ANSWER_PREFIX):
        t = t[len(SINGLE_ANSWER_PREFIX):].strip()
    elif t.startswith("[ОДНА]"):
        t = t[len("[ОДНА]"):].strip()
    # токени: усе, що між розділювачами
    raw_parts = [x for x in t.replace(",", " ").replace(";", " ").split() if x]

    # чи це пари виду "1-3" / "1 - 3" / "1-A" (або "1-А")?
    # Завдання на відповідність часто мають 5 варіантів А–Д, і моделі
    # відповідають літерами (1-А 2-Б ...). Літеру зводимо до номера:
    # А=1, Б=2, В=3, Г=4, Д=5 (латиниця A–E — те саме).
    pairs = []
    all_pairs = True
    for part in raw_parts:
        if "-" not in part:
            all_pairs = False
            break
        left, _, right = part.partition("-")
        left, right = left.strip(), right.strip()
        right_num = _letter_to_num(right)
        if not (left.isdigit() and right_num) or not right:
            all_pairs = False
            break
        pairs.append((left, right_num))
    if all_pairs and pairs:
        return ("pairs", tuple(sorted(pairs, key=lambda p: (len(p[0]), p[0]))))

    # ЧИСЛОВА відповідь: один токен, який є числом (може мати крапку/косу риску).
    one = t.replace(",", ".").strip()
    if one and " " not in one and not one.startswith("-"):
        try:
            f = float(one)
        except ValueError:
            pass
        else:
            # "3.0" і "3" — те саме число; ключ не повинен відрізнятися
            return ("num", ("%d" % f) if f == int(f) else repr(f))

    raw_tokens = [x for x in t.replace("-", " ").replace(",", " ").split() if x]

    # Завдання на ВПОРЯДКУВАННЯ: кожен токен — окрема однозначна цифра,
    # і їх більше однієї ("4 1 3 2", "4-1-3-2"). Там порядок — це і є відповідь,
    # тому ключ зберігає послідовність, а роздільники (пробіл/дефіс/кому)
    # вважаються рівнозначними.
    if len(raw_tokens) > 1 and all(len(x) == 1 and x.isdigit() for x in raw_tokens):
        return ("seq", tuple(raw_tokens))

    # Злиплі номери однією групою: "4312" -> 4,3,1,2
    if (len(raw_tokens) == 1 and raw_tokens[0].isdigit()
            and len(raw_tokens[0]) > 1 and "." not in raw_tokens[0]):
        # Свідомо НЕ робимо цього для чисел з однаковими цифрами ("22", "100")
        # і для довших за 4 символи — там уже схоже на числову відповідь.
        digits = list(raw_tokens[0])
        if 2 <= len(digits) <= 4 and len(set(digits)) == len(digits):
            return ("seq", tuple(digits))

    tokens = raw_tokens
    if not tokens:
        return ("empty",)
    # Числа серед токенів нормалізуємо: "25,5" вже став "25.5", а "3.0" і "3"
    # — те саме число, тож моделі не повинні «розходитися» через запис.
    norm = []
    for x in tokens:
        try:
            f = float(x.replace(",", "."))
        except ValueError:
            norm.append(x)
            continue
        norm.append(("%d" % f) if f == int(f) else repr(f))
    return ("set", tuple(sorted(norm, key=lambda x: (len(x), x))))


def canonical_answer(text: str) -> str:
    """Людський вигляд канонічного ключа — для логів і повідомлень."""
    k = answer_key(text)
    if k[0] == "fail":
        return text
    if k[0] == "pairs":
        return " ".join(f"{a}-{b}" for a, b in k[1])
    if k[0] in ("set", "seq"):
        return " ".join(k[1])
    return text


def image_sharpness(image_bytes: bytes) -> float:
    """Оцінка різкості: дисперсія лапласіана (чим більше — тим різкіше).

    Потрібна, щоб із кількох кадрів ручки вибрати найменш змазаний.
    Без Pillow або на битому файлі повертає 0.0 — тоді вибір іде за розміром.
    """
    if not HAVE_PIL:
        return 0.0
    try:
        import io
        import statistics
        from PIL import Image, ImageFilter
        with Image.open(io.BytesIO(image_bytes)) as im:
            g = im.convert("L")
            # зменшуємо великі кадри: оцінка не залежить від роздільності
            if max(g.size) > 640:
                k = 640 / max(g.size)
                g = g.resize((max(1, int(g.width * k)), max(1, int(g.height * k))))
            lap = g.filter(ImageFilter.Kernel((3, 3), (0, 1, 0, 1, -4, 1, 0, 1, 0), scale=1, offset=128))
            hist = lap.histogram()
        total = sum(hist)
        if not total:
            return 0.0
        mean = sum(i * c for i, c in enumerate(hist)) / total
        var = sum((i - mean) ** 2 * c for i, c in enumerate(hist)) / total
        return var
    except Exception:
        return 0.0


def pick_best_frame(frames):
    """Повертає (найкращий кадр, список оцінок, індекс)."""
    scores = [image_sharpness(f) for f in frames]
    best = 0
    for i, sc in enumerate(scores):
        if sc > scores[best]:
            best = i
    return frames[best], scores, best


def preprocess_image(image_bytes: bytes) -> bytes:
    """Готує кадр для Gemini: ЛИШЕ зменшує завеликий кадр.

    ВИМІРЯНО 2026-12-02 на чотирьох реальних фото ручки (той самий PROMPT,
    та сама модель gemini-3.5-flash-lite, 8 запитів):
        оригінал                           -> 2, 2, 2, 2   (4/4 правильних)
        обрізка + autocontrast + x3 + unsharp -> 2, відмова, 3, 1  (1/4)
    Тобто старий «покращувач» не підвищував точність, а РУЙНУВАВ її:
      • межа «яскраве > 150» + getbbox() обрізала кадр по краю екрана, і
        варіанти В/Г/Д опинялись за межами зображення — модель бачила
        2 варіанти з 5 і відповідала навмання;
      • апскейл x3 + autocontrast + UnsharpMask не додають інформації, якої
        немає в кадрі, зате малюють ореоли навколо штрихів і витягують шум.
    Окремо перевірено: scale=1 (без обрізки) -> 1, сірий без обрізки -> 2.

    Тому тепер функція навмисно «тупа»: без обрізки, без autocontrast, без
    підсилення різкості. Єдина дія — зменшення до MAX_SIDE px по довшій
    стороні, щоб API не ресемплив кадр сам.

    За будь-якої помилки (немає Pillow, битий файл) повертає вхідні байти
    без змін — краще гірше фото, ніж зламаний запит.
    """
    if not HAVE_PIL:
        return image_bytes
    try:
        import io
        from PIL import Image
        MAX_SIDE = 1024
        with Image.open(io.BytesIO(image_bytes)) as im:
            if im.format == "JPEG" and max(im.width, im.height) <= MAX_SIDE:
                return image_bytes      # уже досить малий — не чіпаємо байти
            rgb = im.convert("RGB")
            w, h = rgb.width, rgb.height
            if max(w, h) > MAX_SIDE:
                k = MAX_SIDE / float(max(w, h))
                rgb = rgb.resize((max(1, int(w * k)), max(1, int(h * k))),
                                 Image.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, "JPEG", quality=92)
            app.logger.info("preprocess: %dx%d -> %dx%d, %d байт",
                            w, h, rgb.width, rgb.height, buf.tell())
            return buf.getvalue()
    except Exception as e:
        app.logger.warning("preprocess failed (%s) — надсилаю оригінал", e)
        return image_bytes

def with_led(answer: str, confirmed: bool = True) -> str:
    """Тіло відповіді = відповідь + новий рядок + LED-скрипт.

    ESP бере перший рядок як відповідь і розбирає LED-скрипт з решти тіла,
    тому обидві частини йдуть разом в одному TEXT-тілі.
    """
    script = led_script_for(answer, confirmed)
    if not script:
        return answer
    app.logger.info("led script: %s", script)
    return answer + "\n" + script


def call_gemini(image_bytes: bytes, mime: str = "image/jpeg"):
    """Пробує моделі по колу і повертає відповідь за БІЛЬШІСТЮ голосів.

    Кожна модель із MODEL_CANDIDATES питається MODEL_REPEATS разів (незалежні
    запити на те саме фото). Перемагає відповідь, за яку проголосувала
    більшість — згоди ВСІХ не потрібно: «3, 3, 2» -> «3».

    Нічия (1 проти 1) — '!FAIL: моделі розходяться', бо вибору без здогадки
    немає. Друга умова перемоги: лідер має щонайменше 2 голоси — одна єдина
    відповідь без жодної підтримки не може вважатися більшістю.
    """
    order = MODEL_CANDIDATES[_current_model["n"]:] + MODEL_CANDIDATES[:_current_model["n"]]
    # Голоси рахуються за ОДНОКОЮ відповіддю, а не за моделлю: ту саму модель
    # питаємо MODEL_REPEATS разів, тож у "models" лежить те саме ім'я кілька
    # разів, і `MODEL_CANDIDATES.index(...)` нижче працює як треба.
    votes = {}    # канонічний ключ -> {"text": людський вигляд, "models": [...]}
    fails = []    # '!FAIL: причина'
    errors = []   # 429 / 404 / таймаут
    asks = [(m, i + 1) for m in order for i in range(MODEL_REPEATS)]
    for model, attempt in asks:
        code, data = call_gemini_once(model, image_bytes, mime)
        if code != 200:
            msg = str(data)[:200]
            errors.append("429 (квота)" if "429" in msg else f"{model}: {code}")
            app.logger.warning("model=%s #%d failed: %s", model, attempt, msg)
            continue
        try:
            out = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception:
            out = ""
        out = normalize_answer(out)
        app.logger.warning("model=%s #%d 200 -> %s", model, attempt, out)
        if out.startswith("!FAIL"):
            fails.append(out)
        elif out == "0":
            # '0' — не номер варіанта (нумерація з 1), а ознака невпевненості
            fails.append("!FAIL: модель не впевнена у відповіді")
        else:
            key = answer_key(out)
            slot = votes.setdefault(key, {"text": canonical_answer(out), "variants": [], "models": []})
            slot["models"].append(model)
            if out not in slot["variants"]:
                slot["variants"].append(out)

    if not votes:
        for f in fails:
            return with_led(f, confirmed=False)
        return with_led("!FAIL: моделі недоступні (" + ", ".join(dict.fromkeys(errors[:3])) + ")",
                        confirmed=False)

    detail = "; ".join(f"{v['text']}: {len(v['models'])}x" for v in votes.values())

    # --- БІЛЬШІСТЬ голосів ---
    # Сортуємо за кількістю голосів: перше місце — лідер.
    ranked = sorted(votes.items(), key=lambda kv: len(kv[1]["models"]), reverse=True)
    top_key, top = ranked[0]
    runner = ranked[1][1] if len(ranked) > 1 else None
    answer, ms = top["text"], top["models"]
    if len(top["variants"]) > 1:
        app.logger.info("same answer written differently: %s", top["variants"])
    _current_model["n"] = MODEL_CANDIDATES.index(ms[0])

    # Нічия з другою відповіддю — вибору без здогадки немає.
    if runner is not None and len(runner["models"]) == len(ms):
        app.logger.warning("models disagree (tie): %s", detail)
        return with_led("!FAIL: моделі розходяться у відповіді (" + detail + ")", confirmed=False)

    # Більшість є: лідер отримав щонайменше 2 голоси.
    if len(ms) >= 2:
        dissent = "; ".join("%s: %dx" % (v["text"], len(v["models"])) for _, v in ranked[1:])
        app.logger.info("answer=%s agreed_by=%s dissent=%s (fails=%d errors=%d)",
                        answer, ms, dissent or "none", len(fails), len(errors))
        return with_led(answer, confirmed=True)

    # Лідер має лише 1 голос: більшості немає — блакитним, якщо відповідь одна.
    if len(votes) == 1:
        app.logger.warning("single answer (no confirmation): %s from %s (fails=%d errors=%d)",
                           answer, ms, len(fails), len(errors))
        return with_led(SINGLE_ANSWER_PREFIX + answer, confirmed=False)

    app.logger.warning("models disagree: %s", detail)
    return with_led("!FAIL: моделі розходяться у відповіді (" + detail + ")", confirmed=False)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def make_filename():
    return f"photo_{time.strftime('%Y%m%d_%H%M%S')}_{random.randint(1000, 9999)}.jpg"


@app.route("/", methods=["GET"])
def index():
    return "ok", 200


@app.route("/health", methods=["GET"])
def health():
    return {
        "status": "ok",
        "pillow": HAVE_PIL,
        "models_tried_first": MODEL_CANDIDATES[_current_model["n"]],
        "uploads": UPLOAD_DIR,
    }


@app.route("/upload", methods=["POST"])
def upload_and_analyze():
    """Приймає ОДИН JPEG (старий протокол) або КІЛЬКА кадрів у multipart.

    Ручка надсилає multipart/form-data з полями image0, image1, ... — сервер
    оцінює різкість кожного й бере найкращий, решту зберігає як *_alt.jpg.
    """
    frames = []

    # Тіло читаємо ПЕРШИМ і з кешем: після звернення до request.files
    # сирий потік уже спожитий, і get_data() повертає порожньо.
    raw_body = request.get_data(cache=True)

    if request.files:
        # multipart: поля image0..imageN
        for key in sorted(request.files.keys(), key=lambda k: (len(k), k)):
            f = request.files[key]
            data = f.read()
            if data:
                frames.append((f.filename or key, data))

    if not frames and raw_body:
        # старий протокол: сирий JPEG у тілі
        frames.append((None, raw_body))

    if not frames:
        app.logger.warning("upload: no frames (files=%s body=%d bytes)",
                           list(request.files.keys()), len(raw_body))
        return "Empty body", 400

    saved = []
    for name, data in frames:
        if not data:
            continue
        if not (len(data) >= 2 and data[0] == 0xFF and data[1] == 0xD8):
            app.logger.warning("frame does not start with JPEG SOI (0xFFD8)")
            return "Not a JPEG", 400
        path = os.path.join(UPLOAD_DIR, make_filename())
        try:
            with open(path, "wb") as fh:
                fh.write(data)
        except Exception as e:
            app.logger.error("write failed: %s", e)
            return "Write failed", 500
        if HAVE_PIL:
            try:
                from PIL import Image
                with Image.open(path) as im:
                    im.verify()
            except Exception as e:
                app.logger.error("invalid image %s: %s", path, e)
                return "Invalid image", 400
        saved.append((path, data))

    best_data = saved[0][1] if len(saved) == 1 else None
    if len(saved) > 1:
        best_data, scores, best_idx = pick_best_frame([d for _, d in saved])
        app.logger.info("frames sharpness: %s -> pick #%d",
                        ["%.1f" % sc for sc in scores], best_idx + 1)
        # перейменовуємо, щоб зрозуміти у дампах, який кадр обрано
        for i, (path, _) in enumerate(saved):
            if i == best_idx:
                continue
            base, ext = os.path.splitext(path)
            try:
                os.rename(path, base + "_alt" + ext)
            except Exception:
                pass

    t0 = time.time()
    # ОДИН кадр — як було. ДВА і більше кадрів = «варіант 1 / варіант 2»:
    # розпізнаємо кожен окремо, а в LED лишаємо між ними паузу-стоп, щоб
    # користувач бачив варіанти по черзі й сам керував кнопкою.
    if len(saved) <= 1:
        answer = call_gemini(preprocess_image(best_data))
    else:
        answers = []
        for i, (_, data) in enumerate(saved):
            a = call_gemini(preprocess_image(data))
            answers.append(a)
            app.logger.info("frame %d answer: %s", i + 1, a[:40])
        answer = answers[0]
        script = led_script_for_frames(answers)
        if script:
            answer = answer + "\n" + script
    app.logger.info("upload frames=%d in %.1fs -> %s",
                    len(saved), time.time() - t0, answer[:80])
    return answer, 200


@app.route("/test", methods=["POST"])
def test_with_local_file():
    """Для перевірки без ручки: POST з тілом JPEG або локальний файл з ?file=."""
    p = request.args.get("file")
    if p and os.path.exists(p):
        with open(p, "rb") as f:
            img = f.read()
    else:
        img = request.get_data()
    if not img:
        return "no image", 400
    return call_gemini(preprocess_image(img)), 200


if __name__ == "__main__":
    if not HAVE_PIL:
        print("[!] Pillow не встановлено — пропускаю перевірку цілісності зображень")
    print(f"[i] UPLOAD_DIR = {UPLOAD_DIR}")
    if API_KEY:
        print(f"[i] ключ: {KEY_SOURCE} ({API_KEY[:6]}...{API_KEY[-4:]})")
    else:
        print("[!] API-ключ не задано. Поклади його у api_key.txt поруч зі скриптом,")
        print("    у ~/.gemini_api_key або в змінну GEMINI_API_KEY.")
    print("[i] слухаю 0.0.0.0:5000")
    print(f"[i] адреси в цій мережі: {', '.join(_all_ipv4()) or 'не знайдено'}")
    print("[i] автопошук сервера: UDP :5001 (маячок) + GET /discover")
    start_udp_responder()
    print("[i] UDP-маячок слухає :5001")
    # Для локальної мережі з ручки: не включати reloader/debug
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
