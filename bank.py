import hashlib
import html
import itertools
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

# На некоторых машинах (особенно Windows Server без автообновления корневых
# сертификатов) в системном хранилище может не быть актуального корневого
# сертификата, которым подписан api.telegram.org (GoDaddy). Из-за этого
# urllib падает с "self-signed certificate in certificate chain", хотя
# соединение легитимно. certifi несёт свежий набор корневых сертификатов
# независимо от состояния ОС - дополняем им системное хранилище.
try:
    import certifi

    TELEGRAM_SSL_CONTEXT = ssl.create_default_context()
    TELEGRAM_SSL_CONTEXT.load_verify_locations(cafile=certifi.where())
except ImportError:
    TELEGRAM_SSL_CONTEXT = ssl.create_default_context()

# Консоль Windows часто использует cp1251/cp866, где нет эмодзи (например 💵) -
# без этого print() на таких символах падает с UnicodeEncodeError. errors="replace"
# просто подставит "?" вместо краша. line_buffering - чтобы под службой Windows
# (stdout перенаправлен в файл) строки лога появлялись сразу, а не пачками.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(errors="replace", line_buffering=True)
        except Exception:
            pass

WORKDIR = Path(__file__).resolve().parent
CREDENTIALS_PATH = WORKDIR / "credentials.json"

NAVIGATION_TIMEOUT_MS = 90_000
# Было 3_000 - на удалённом сервере (другая сеть, больше задержка до банка)
# этого не хватало и клики по кнопке входа падали по таймауту, хотя сама
# кнопка на странице была - просто не успевала стать кликабельной вовремя.
ELEMENT_TIMEOUT_MS = 12_000
FAST_RETRY_DELAY_MS = 200
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
# Кому бот отвечает и куда шлёт уведомления: chat_id через запятую,
# например TELEGRAM_ALLOWED_CHAT_IDS=<chat_id_1>,<chat_id_2>.
TELEGRAM_ALLOWED_CHAT_IDS = [
    int(chat_id)
    for chat_id in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").replace(" ", "").split(",")
    if chat_id.lstrip("-").isdigit()
]

TRUSTBANK_URL = "https://ibank.trustbank.uz:224/cib/index_09030.jsp"
# В форме логина TrustBank есть выбор системы: 1 = Обычный, 2 = Корпоративный.
# Нужен "Обычный".
TRUSTBANK_SYSTEM_TYPE = "1"
# TrustBank требует локальный компонент iABS7-Client (MAC-адрес устройства) -
# это Windows-привязанное ПО (нативные .dll, жёсткий путь c:\Arcus2\... в его
# конфиге), поставить его на headless Linux-сервер нельзя. На машине, где
# iABS7-Client реально установлен и запущен - оставляем TRUSTBANK_ENABLED=1
# (по умолчанию). На сервере без него выставьте TRUSTBANK_ENABLED=0, чтобы
# TrustBank не тратил время на заведомо обречённую попытку входа.
TRUSTBANK_ENABLED = os.getenv("TRUSTBANK_ENABLED", "1").strip().lower() not in {"0", "false", "no"}

# Уведомления о поступлениях: в режиме "bot" фоновый поток раз в
# INCOMING_CHECK_MINUTES заходит во все банки и пишет в Telegram о новых
# приходах. INCOMING_MONITOR=0 - выключить. Каждая проверка - это вход в
# банк, поэтому слишком частый интервал может выбивать сессию бухгалтера,
# если он в это же время работает в том же банк-клиенте под тем же логином.
INCOMING_MONITOR_ENABLED = os.getenv("INCOMING_MONITOR", "1").strip().lower() not in {"0", "false", "no"}
# Уведомления о расходах (списаниях) - рядом с приходами. EXPENSE_NOTIFICATIONS=0 - только приход.
EXPENSE_NOTIFICATIONS_ENABLED = os.getenv("EXPENSE_NOTIFICATIONS", "1").strip().lower() not in {"0", "false", "no"}


def _env_minutes(name, default):
    try:
        value = float(os.getenv(name, default))
    except ValueError:
        value = float(default)
    return max(1.0, value)


INCOMING_CHECK_MINUTES = _env_minutes("INCOMING_CHECK_MINUTES", "10")
# После стольких неудачных проверок подряд - одно предупреждение в Telegram
# и постепенное увеличение паузы для этого банка (до 2 часов): если вход не
# проходит из-за неверного пароля, частые повторы могут заблокировать логин.
INCOMING_FAILURE_ALERT_AFTER = 3
INCOMING_MAX_BACKOFF_MINUTES = 120
# За сколько дней назад (кроме сегодня) запрашивать операции - чтобы не
# потерять приходы, проведённые около полуночи или пока бот был выключен.
INCOMING_LOOKBACK_DAYS = 1
# Аналитика: журнал всех операций (приход/расход) в operations_ledger.jsonl.
# Для Aloqa при первом запуске подгружается история за столько дней.
LEDGER_BACKFILL_DAYS = 62
# Что уже отправлено (id операций) и последние остатки счетов - между
# перезапусками бота, чтобы не слать одно и то же повторно.
INCOMING_STATE_PATH = WORKDIR / "incoming_state.json"

# ---------------------------------------------------------------------------
# Профили: 5 вариантов на выбор в терминале и в Telegram
# ---------------------------------------------------------------------------
PROFILES = {
    "1": {"bank": "hayot", "key": "hayot_retail", "title": "Hayot Bank Retail"},
    "2": {"bank": "hayot", "key": "hayot_mobile", "title": "Hayot Bank Mobile"},
    "3": {"bank": "aloqa", "key": "aloqa_retail", "title": "Aloqa Bank Retail"},
    "4": {"bank": "aloqa", "key": "aloqa_mobile", "title": "Aloqa Bank Mobile"},
    "5": {"bank": "trustbank", "key": "trustbank", "title": "TrustBank"},
}

# Команды бота (регистрируются через Telegram setMyCommands - это то, что
# рисует нативное меню Telegram: кнопка "Menu" рядом с полем ввода и
# автоподсказки при наборе "/"). Ключ - имя команды без "/", значение -
# номер профиля в PROFILES ("all" - особый случай, все банки сразу).
TELEGRAM_COMMAND_TO_PROFILE_NUM = {
    "all": "all",
    "hayot_retail": "1",
    "hayot_mobile": "2",
    "aloqa_retail": "3",
    "aloqa_mobile": "4",
    "trustbank": "5",
}

TELEGRAM_COMMANDS = [
    {"command": "start", "description": "Открыть меню банков"},
    {"command": "all", "description": "💵 Все банки сразу"},
    {"command": "hayot_retail", "description": "🏦 Hayot Bank Retail"},
    {"command": "hayot_mobile", "description": "📱 Hayot Bank Mobile"},
    {"command": "aloqa_retail", "description": "🏦 Aloqa Bank Retail"},
    {"command": "aloqa_mobile", "description": "📱 Aloqa Bank Mobile"},
    {"command": "trustbank", "description": "🏦 TrustBank"},
    {"command": "incoming", "description": "🔔 Проверить приход/расход сейчас"},
    {"command": "status", "description": "📊 Статус мониторинга операций"},
    {"command": "test", "description": "🧪 Пример уведомлений (приход/расход)"},
    {"command": "report", "description": "📈 Анализ: приход, расход, кто сколько"},
    {"command": "help", "description": "Помощь"},
]


def load_all_credentials():
    if not CREDENTIALS_PATH.exists():
        return {}
    try:
        return json.loads(CREDENTIALS_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        print_status(f"Не удалось прочитать {CREDENTIALS_PATH.name}: {exc}", ok=False)
        return {}


def choose_profile(default_choice=None):
    if default_choice:
        if default_choice in PROFILES:
            return PROFILES[default_choice]
        for info in PROFILES.values():
            if default_choice in (info["key"], info["title"].lower(), info["key"].replace("_", " ")):
                return info

    print("\nВыберите профиль:")
    for num, info in PROFILES.items():
        print(f"  {num}) {info['title']}")

    while True:
        choice = input(f"Ваш выбор (1-{len(PROFILES)}): ").strip().lower()
        if choice in PROFILES:
            return PROFILES[choice]
        for info in PROFILES.values():
            if choice in (info["key"], info["title"].lower(), info["key"].replace("_", " ")):
                return info
        print(f"Не понял выбор, попробуйте ещё раз (1-{len(PROFILES)}).")


_LOG_LOCK = threading.Lock()


def _log(text):
    # Одной записью под общей блокировкой: при параллельной проверке пяти
    # банков print() из разных потоков склеивал строки друг с другом.
    with _LOG_LOCK:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()


def print_header(profile_title):
    now = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    _log("\n" + "=" * 60 + f"\nБанк-автомат | {profile_title} | {now}\n" + "=" * 60)


# Профиль, который сейчас обрабатывается в этом потоке - чтобы в общем логе
# параллельных проверок было видно, к какому банку относится строка.
_log_context = threading.local()


def print_status(message, ok=True):
    icon = "OK" if ok else "!"
    profile_key = getattr(_log_context, "profile", None)
    where = f" [{profile_key}]" if profile_key else ""
    _log(f"[{datetime.now():%H:%M:%S}] [{icon}]{where} {message}")


def _is_transient_error(exc):
    """Сбой, который имеет смысл повторить: таймаут, обрыв сети, упавший браузер."""
    if isinstance(exc, PlaywrightTimeoutError):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in ("net::err_", "timeout", "has been closed", "connection closed"))


def _short_error(exc):
    """Понятная одна строка для Telegram вместо многострочного лога Playwright."""
    text = str(exc).strip()
    network = re.search(r"net::ERR_[A-Z_]+", text)
    if network:
        return f"нет связи с сайтом банка ({network.group(0)})"
    if isinstance(exc, PlaywrightTimeoutError) or ("timeout" in text.lower() and "exceeded" in text.lower()):
        return "сайт банка не ответил вовремя (таймаут)"
    if "has been closed" in text.lower():
        return "браузер неожиданно закрылся"
    first_line = text.splitlines()[0].strip() if text else exc.__class__.__name__
    return first_line[:300]


# ---------------------------------------------------------------------------
# HAYOT BANK
# ---------------------------------------------------------------------------
def _hayot_wait_balance_ready(page, timeout_ms=6000, step_ms=200):
    """
    Hayot Bank рендерит таблицу счетов через ZK Framework (серверный AJAX,
    /zkau) - отдельного JSON API для остатка нет, только сама HTML-таблица.
    Вместо фиксированной паузы опрашиваем страницу короткими интервалами и
    возвращаемся сразу, как только таблица готова - в среднем ощутимо
    быстрее, чем ждать целиком одну и ту же паузу каждый раз.
    """
    waited = 0
    while waited <= timeout_ms:
        if hayot_extract_balance(page) is not None:
            return True
        page.wait_for_timeout(step_ms)
        waited += step_ms
    return False


def hayot_login(page, login, password):
    page.goto("https://ob.hayotbank.uz", wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)

    login_input = page.locator("input[id$='-real'][type='text']").first
    password_input = page.locator("input[id$='-real'][type='password']").first
    login_button = page.locator("button:has-text('Войти')").first

    login_input.wait_for(state="visible", timeout=ELEMENT_TIMEOUT_MS)
    password_input.wait_for(state="visible", timeout=ELEMENT_TIMEOUT_MS)
    login_button.wait_for(state="visible", timeout=ELEMENT_TIMEOUT_MS)

    login_input.fill(login)
    password_input.fill(password)
    login_button.click()

    page.wait_for_load_state("domcontentloaded", timeout=60000)
    if _hayot_wait_balance_ready(page):
        return

    # Таблица счетов так и не появилась. Если форма входа всё ещё на экране -
    # банк вход не принял: это не сбой сети, и повторять вход нельзя (лишние
    # неудачные попытки могут заблокировать логин). Иначе - страница просто
    # медленно грузится, остаток дождётся extract_with_retry.
    try:
        still_on_login = password_input.is_visible()
    except Exception:
        still_on_login = False
    if still_on_login:
        raise RuntimeError(
            "Банк не принял вход - форма входа осталась на экране "
            "(неверный логин/пароль или вход заблокирован)."
        )


def hayot_extract_balance(page):
    try:
        return page.evaluate(r'''
            () => {
              function norm(t) { return (t || '').replace(/\s+/g, ' ').trim(); }
              const moneyRe = /^-?\d{1,3}(?:[ ,]\d{3})*\.\d{2}$/;

              const rows = Array.from(document.querySelectorAll('tr'));
              for (const row of rows) {
                const cells = Array.from(row.querySelectorAll('td'));
                const numericCells = cells.filter(td => moneyRe.test(norm(td.textContent)));

                if (numericCells.length >= 4) {
                  return norm(numericCells[3].textContent);
                }
              }
              return null;
            }
            ''')
    except Exception as exc:
        print_status(f"Не удалось извлечь остаток (Hayot): {exc}", ok=False)
        return None


def hayot_extract_accounts(page):
    """
    Все строки таблицы счетов Hayot: номер счёта + остаток (4-я денежная
    колонка, как в hayot_extract_balance). Нужно для уведомлений о
    поступлениях: приход определяется по росту остатка конкретного счёта
    между проверками, а отправитель - по списку операций (см.
    hayot_extract_operations).
    Сначала смотрим только прямые <td> строки (иначе внешняя строка вёрстки,
    в которую вложена вся таблица, дала бы лишний "счёт"); если так ничего не
    нашлось - берём первую подходящую строку по-старому, без номера счёта.
    """
    try:
        return page.evaluate(r'''
            () => {
              function norm(t) { return (t || '').replace(/ /g, ' ').replace(/\s+/g, ' ').trim(); }
              const moneyRe = /^-?\d{1,3}(?:[ ,]\d{3})*\.\d{2}$/;

              // Номер счёта (20 цифр) - в т.ч. записанный группами через
              // пробел/дефис: "20208 000 0 00000000 001".
              const accountOf = (td) => {
                const t = norm(td.textContent);
                if (moneyRe.test(t)) return null;
                const m = t.replace(/[\s-]/g, '').match(/\d{20}/);
                return m ? m[0] : null;
              };

              const collect = (cellSelector) => {
                const out = [];
                for (const row of document.querySelectorAll('tr')) {
                  const cells = Array.from(row.querySelectorAll(cellSelector));
                  const money = cells.filter(td => moneyRe.test(norm(td.textContent)));
                  if (money.length < 4) continue;
                  let account = null;
                  for (const td of cells) {
                    account = accountOf(td);
                    if (account) break;
                  }
                  out.push({ account, balance: norm(money[3].textContent) });
                }
                return out;
              };

              const direct = collect(':scope > td');
              return direct.length ? direct : collect('td').slice(0, 1);
            }
            ''')
    except Exception as exc:
        print_status(f"Не удалось извлечь счета (Hayot): {exc}", ok=False)
        return None


# Список операций внизу главной страницы Hayot (ZK Listbox, строки
# tr.z-listitem, текст ячейки в div.z-listcell-cnt). Колонки одинаковые у
# Retail и Mobile: 2-я - сумма, 9-я - наименование контрагента
# (td:nth-child(9): для прихода - отправитель, для расхода - получатель),
# 11-я - назначение платежа.
HAYOT_OP_AMOUNT_COL = 1
HAYOT_OP_COUNTERPART_COL = 8
HAYOT_OP_PURPOSE_COL = 10

_MONEY_CELL_RE = re.compile(r"^-?\d{1,3}(?:[ ,]\d{3})*\.\d{2}$")
_DATE_RE = re.compile(r"\b\d{2}\.\d{2}\.\d{4}\b")


def _money_cell(text):
    text = (text or "").strip()
    return _to_float(text) if _MONEY_CELL_RE.match(text) else None


def _hayot_operation(cells):
    """Строка списка операций -> {key, amount, amounts, counterpart, purpose, date} или None."""
    amounts = [value for value in (_money_cell(cell) for cell in cells) if value]
    if not amounts:
        return None
    date = next((m.group(0) for m in (_DATE_RE.search(cell) for cell in cells) if m), "")
    return {
        "key": hashlib.sha1("|".join(cells).encode("utf-8")).hexdigest(),
        "amount": _money_cell(cells[HAYOT_OP_AMOUNT_COL]) if len(cells) > HAYOT_OP_AMOUNT_COL else None,
        "amounts": amounts,
        "counterpart": cells[HAYOT_OP_COUNTERPART_COL] if len(cells) > HAYOT_OP_COUNTERPART_COL else "",
        "purpose": cells[HAYOT_OP_PURPOSE_COL] if len(cells) > HAYOT_OP_PURPOSE_COL else "",
        "date": date,
    }


def hayot_extract_operations(page, wait_ms=3000, step_ms=250):
    """
    Операции из списка внизу страницы Hayot - чтобы к уведомлению о росте
    остатка добавить, от кого пришли деньги. Список подгружается чуть позже
    таблицы счетов, поэтому до wait_ms ждём, пока появятся строки.
    Если строк так и нет - сохраняем страницу в debug_operations_<профиль>.html,
    чтобы было видно, что показал банк. Возвращает список или None при ошибке.
    """
    script = r'''
        () => {
          const norm = t => (t || '').replace(/\s+/g, ' ').trim();
          const rows = [];
          for (const row of document.querySelectorAll('tr.z-listitem')) {
            const cells = Array.from(row.querySelectorAll(':scope > td')).map(td => norm(td.textContent));
            if (cells.length > 8) rows.push(cells);
          }
          return rows;
        }
    '''
    rows = []
    waited = 0
    try:
        while True:
            rows = page.evaluate(script) or []
            if rows or waited >= wait_ms:
                break
            page.wait_for_timeout(step_ms)
            waited += step_ms
    except Exception as exc:
        print_status(f"Не удалось прочитать список операций (Hayot): {exc}", ok=False)
        return None

    if not rows:
        debug_path = WORKDIR / f"debug_operations_{getattr(_log_context, 'profile', None) or 'hayot'}.html"
        try:
            debug_path.write_text(page.content(), encoding="utf-8")
        except Exception:
            pass
        print_status(f"Список операций на странице не найден, страница сохранена в {debug_path.name}", ok=False)
        return []

    operations = [op for op in (_hayot_operation(cells) for cells in rows) if op]
    print_status(f"Операций в списке на странице: {len(operations)}")
    return operations


# ---------------------------------------------------------------------------
# ALOQA BANK
# ---------------------------------------------------------------------------
def _aloqa_find_submit_button(page):
    """
    Кнопка входа у Aloqa Bank не всегда доступна сразу по первому же
    селектору (SPA ещё не отрисовалась / вёрстка чуть отличается по
    профилю retail/mobile). Пробуем несколько вариантов по очереди и берём
    первый, который реально нашёлся на странице, вместо жёсткой ставки на
    один селектор с быстрым таймаутом.
    """
    candidates = [
        lambda: page.locator("[data-test='button.login']"),
        lambda: page.get_by_role("button", name=re.compile("войти", re.IGNORECASE)),
        lambda: page.locator("button", has_text=re.compile("войти", re.IGNORECASE)),
        lambda: page.locator("button[type='submit']"),
        lambda: page.locator("input[type='submit']"),
        lambda: page.locator("form button"),
        lambda: page.locator("button"),
    ]
    for make_locator in candidates:
        try:
            locator = make_locator().first
            if locator.count() > 0:
                return locator
        except Exception:
            continue
    return None


def aloqa_login(page, login, password):
    page.goto("https://ibank.aloqabank.uz/login", wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)

    # Раньше тут был page.get_by_label("Логин"/"Пароль") - на этой странице
    # текст подписи лежит в атрибуте title у обёртки поля, а не в настоящем
    # <label>, поэтому get_by_label никогда ничего не находил и просто
    # выжидал полный ELEMENT_TIMEOUT_MS впустую (дважды - на логин и пароль,
    # это и была основная причина "долго работает"). У полей есть свои
    # стабильные data-test атрибуты - используем их напрямую.
    login_input = page.locator("[data-test='username'] input").first
    try:
        login_input.wait_for(state="visible", timeout=ELEMENT_TIMEOUT_MS)
    except Exception:
        login_input = page.locator("input").nth(0)

    password_input = page.locator("[data-test='password'] input").first
    try:
        password_input.wait_for(state="visible", timeout=ELEMENT_TIMEOUT_MS)
    except Exception:
        password_input = page.locator("input[type='password']").first

    login_input.fill(login)
    password_input.fill(password)

    submit_button = _aloqa_find_submit_button(page)
    if submit_button is None:
        raise RuntimeError("Не найдена кнопка входа на странице Aloqa Bank")
    submit_button.wait_for(state="visible", timeout=ELEMENT_TIMEOUT_MS)
    submit_button.click()

    try:
        page.wait_for_url(lambda url: "/login" not in url, timeout=NAVIGATION_TIMEOUT_MS)
    except Exception:
        pass

    if "/start" not in page.url:
        page.goto("https://ibank.aloqabank.uz/start", wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)

    # Раньше здесь ничего не проверялось: если сама отправка формы не
    # приводила к входу (неверные данные, каптча, временная блокировка
    # входа после нескольких попыток) - goto("/start") просто получал
    # редирект обратно на /login, и функция тихо "успешно" завершалась.
    # Дальше 10 попыток извлечь баланс с неавторизованной страницы просто
    # молча проваливались, и пользователь видел неинформативное "не удалось
    # найти остаток" вместо настоящей причины - что вход не прошёл.
    if "/login" in page.url:
        raise RuntimeError(
            "Вход не подтверждён - страница осталась на /login "
            "(неверный логин/пароль, каптча или временная блокировка входа)."
        )

    # Сессионные cookie уже выставлены к этому моменту (пришли вместе с
    # редиректом после логина) - остаток забирается через внутренний API
    # (aloqa_extract_balance_via_api), которому не нужен полный рендер
    # /start. Небольшая пауза - просто запас на всякий случай, не 2.5 сек.
    page.wait_for_timeout(300)


def aloqa_extract_balance(page):
    try:
        return page.evaluate(r'''
            () => {
              function norm(t) {
                return (t || '').replace(/\u00A0/g, ' ').replace(/\s+/g, ' ').trim();
              }

              const tryText = (text) => {
                const t = norm(text);
                if (!t) return null;
                const m = t.match(/(-?\d{1,3}(?:[ ,]\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?)/);
                if (m) {
                  const value = m[0].replace(/,/g, '').replace(/ /g, '');
                  if (/UZS|USD|EUR|RUB/i.test(t)) {
                    return `${value} ${t.match(/(UZS|USD|EUR|RUB)/i)?.[1] || ''}`.trim();
                  }
                }
                return null;
              };

              const candidates = [];
              const selectors = [
                '.fs-title inline-amount span',
                '.nav-item.fs-title inline-amount span',
                '.fs-title span[title]',
                'inline-amount span',
                'inline-amount',
                'span',
                'div',
                'p',
              ];

              for (const selector of selectors) {
                for (const el of document.querySelectorAll(selector)) {
                  if (!el) continue;
                  const t = tryText(el.textContent || el.getAttribute('title') || '');
                  if (t) return t;
                }
              }

              const text = norm(document.body.innerText || '');
              const m = text.match(/(-?\d{1,3}(?:[ ,]\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?)[^\n]{0,20}(UZS|USD|EUR|RUB)/i);
              if (m) {
                const value = m[1].replace(/,/g, '').replace(/ /g, '');
                return `${value} ${m[2].toUpperCase()}`;
              }

              return null;
            }
            ''')
    except Exception as exc:
        print_status(f"Не удалось извлечь остаток (Aloqa): {exc}", ok=False)
        return None


ALOQA_TRANSACTIONS_API_URL = "https://ibank.aloqabank.uz/api/ws/account/transactions"
ALOQA_ACCOUNT_LIST_API_URL = "https://ibank.aloqabank.uz/api/ws/account/list"


def _aloqa_post_json(page, url, body):
    """
    POST во внутренний API Aloqa Bank из контекста уже залогиненной
    страницы - cookie сессии браузер подставляет сам. Возвращает
    разобранный JSON-объект или None, если запрос/разбор не удался.
    """
    try:
        raw = page.evaluate(
            r'''
            async ({url, body}) => {
              try {
                const res = await fetch(url, {
                  method: 'POST',
                  credentials: 'include',
                  headers: {
                    'Content-Type': 'application/json',
                    'Accept': 'application/json, text/plain, */*'
                  },
                  body: JSON.stringify(body)
                });
                return await res.text();
              } catch (e) {
                return null;
              }
            }
            ''',
            {"url": url, "body": body},
        )
    except Exception as exc:
        print_status(f"Не удалось запросить API Aloqa ({url}): {exc}", ok=False)
        return None

    if not raw:
        return None

    try:
        payload = json.loads(raw)
    except Exception as exc:
        print_status(f"Не удалось разобрать ответ API Aloqa ({url}): {exc}", ok=False)
        return None

    return payload if isinstance(payload, dict) else None


def aloqa_extract_balance_via_api(page, account_id):
    """
    Получает остаток конкретного счёта Aloqa Bank через внутренний API
    (тот же запрос, которым сама страница подгружает список операций).
    Список транзакций нам не нужен - берём только summary.closingBalance
    из ответа. Диапазон дат - "сегодня", maxRows=1, чтобы запрос был
    максимально лёгким.
    """
    today = datetime.now().strftime("%Y-%m-%d")

    payload = _aloqa_post_json(page, ALOQA_TRANSACTIONS_API_URL, {
        "_locale": "ru-ru",
        "account": {"id": account_id},
        "filter": {
            "dateValue": {"from": today, "to": today},
            "startRow": 0,
            "maxRows": 1,
        },
    })
    if not payload:
        return None

    summary = payload.get("summary") or {}
    closing = summary.get("closingBalance") or summary.get("closingBalanceNatVal")
    if not closing:
        return None

    value = closing.get("value")
    currency = closing.get("currency", "")
    if value is None:
        return None

    return f"{value} {currency}".strip()


def _aloqa_transaction_item(tx, account_number):
    """
    Одна операция из api/ws/account/transactions -> приход/расход или None.
    Поля взяты из фронтенда банк-клиента Aloqa (модуль account-transaction):
      amount {value, currency} - value > 0 это приход (колонка "Кредит"),
                                 value < 0 - расход (колонка "Дебет");
      datePost / dateValue     - дата проводки / валютирования;
      counterpart {name, account, bankName} - контрагент: для прихода
                                 отправитель, для расхода получатель;
      desc                     - назначение платежа;
      ordNum                   - номер документа;
      api                      - идентификатор документа в банке.
    "amount" в результате всегда положительный, направление - в "direction".
    """
    if not isinstance(tx, dict):
        return None

    amount = tx.get("amount") or {}
    value = _to_float(amount.get("value"))
    if not value:
        return None

    currency = amount.get("currency") or ""
    if isinstance(currency, dict):
        currency = currency.get("code") or currency.get("id") or ""

    counterpart = tx.get("counterpart") or {}
    doc_id = tx.get("api") or [
        tx.get("ordNum"), tx.get("datePost"), tx.get("dateValue"), value, counterpart.get("account"),
    ]

    return {
        "key": json.dumps([account_number, doc_id], sort_keys=True, ensure_ascii=False),
        "direction": "in" if value > 0 else "out",
        "amount": abs(value),
        "currency": str(currency),
        "date": _format_date(tx.get("datePost") or tx.get("dateValue")),
        "counterpart": counterpart.get("name"),
        "counterpart_account": counterpart.get("account"),
        "purpose": tx.get("desc"),
        "account": account_number,
    }


def aloqa_fetch_transactions(page, creds):
    """
    Приходы и расходы по всем счетам профиля за сегодня и
    INCOMING_LOOKBACK_DAYS дней назад - тем же API, которым банк-клиент
    показывает "Операции по счёту". Счета берём из api/ws/account/list
    (data[]: api, number); если список не пришёл - из account_id в
    credentials.json.
    Возвращает список операций (может быть пустым) или None, если API не
    ответил ни по одному счёту - тогда эта проверка просто пропускается.

    Один раз на профиль (пока в журнале операций нет отметки о загрузке
    истории) берём LEDGER_BACKFILL_DAYS дней - чтобы аналитика сразу
    считалась по нормальному периоду, а не с момента включения учёта.
    Уведомления по этим старым операциям не шлются (см. _detect_incoming).
    """
    profile_key = getattr(_log_context, "profile", None)
    backfill = bool(profile_key) and not ledger_has_key(f"backfill:{profile_key}")
    lookback_days = LEDGER_BACKFILL_DAYS if backfill else INCOMING_LOOKBACK_DAYS
    max_pages = 30 if backfill else 10

    accounts = []
    accounts_payload = _aloqa_post_json(page, ALOQA_ACCOUNT_LIST_API_URL, {"_locale": "ru-ru"})
    for acc in (accounts_payload or {}).get("data") or []:
        if isinstance(acc, dict) and acc.get("api"):
            accounts.append({"api": acc["api"], "number": acc.get("number")})

    if not accounts:
        account_id = str(creds.get("account_id", "")).strip()
        if account_id:
            accounts.append({"api": {"id": account_id}, "number": None})
    if not accounts:
        print_status("Aloqa: не удалось получить список счетов для проверки поступлений", ok=False)
        return None

    date_to = datetime.now()
    date_from = date_to - timedelta(days=lookback_days)
    page_size = 100
    incoming = []
    any_ok = False

    for acc in accounts:
        # Постранично, как сам банк-клиент (startRow/maxRows) - на счёте с
        # большим потоком платежей за два дня операций может быть больше сотни.
        for start_row in range(0, page_size * max_pages, page_size):
            payload = _aloqa_post_json(page, ALOQA_TRANSACTIONS_API_URL, {
                "_locale": "ru-ru",
                "account": acc["api"],
                "filter": {
                    "dateValue": {"from": date_from.strftime("%Y-%m-%d"), "to": date_to.strftime("%Y-%m-%d")},
                    "startRow": start_row,
                    "maxRows": page_size,
                },
            })
            rows = (payload or {}).get("data")
            if not isinstance(rows, list):
                break
            any_ok = True
            for tx in rows:
                item = _aloqa_transaction_item(tx, acc["number"])
                if item:
                    incoming.append(item)
            if len(rows) < page_size:
                break

    if not any_ok:
        return None
    if backfill:
        print_status(f"Aloqa: загружена история операций за {lookback_days} дн. для аналитики: {len(incoming)} шт.")
        ledger_add([{"key": f"backfill:{profile_key}", "type": "marker", "ts": time.time()}])
    return incoming


# ---------------------------------------------------------------------------
# TRUSTBANK
# ---------------------------------------------------------------------------
def _trustbank_logged_in(page):
    """
    Проверяет, активна ли уже сессия - пробуя реально получить баланс
    через API (list_saldo.jsp). Если пришли валидные данные - точно
    залогинены. Разбор HTML-таблицы не используется вообще - он оказался
    ненадёжным, только API даёт стабильный результат.
    """
    return trustbank_extract_balance(page) is not None


def _trustbank_wait_logged_in(page, timeout_ms, step_ms=400):
    """Опрашивает страницу короткими интервалами, не тратя время сверх нужного."""
    waited = 0
    while waited <= timeout_ms:
        if _trustbank_logged_in(page):
            return True
        page.wait_for_timeout(step_ms)
        waited += step_ms
    return False


def _trustbank_install_dialog_handler(page, last_dialog):
    """
    Страница логина TrustBank на каждый вход дёргает initMacClient() (см.
    <script> в HTML) и, если локальный компонент iABS7-Client не отвечает
    на ws://localhost:8181, кидает обычный JS alert() с текстом про
    "MAC-адрес не получен". Браузер рисует такой alert как нативное modal-
    окно - именно его вы и закрывали руками кнопкой "OK"/"Разрешить".
    Playwright по умолчанию сам его закрывает, но без обработчика это не
    гарантировано и не логируется - регистрируем свой, чтобы диалог
    закрывался мгновенно и автоматически, без участия человека, а текст
    сохраняем в last_dialog - пригодится, если после этого вход не удастся.
    """
    def _on_dialog(dialog):
        last_dialog["message"] = dialog.message
        try:
            print_status(f"TrustBank показал диалог: {dialog.message}", ok=False)
        except Exception:
            pass
        dialog.accept()

    page.on("dialog", _on_dialog)


def trustbank_login(page, login, password):
    last_dialog = {"message": None}
    _trustbank_install_dialog_handler(page, last_dialog)

    page.goto(TRUSTBANK_URL, wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)

    # Временно: сохраняем HTML страницы для анализа JS (initMacClient)
    try:
        _debug_html = page.content()
        _debug_path = WORKDIR / "debug_trustbank_page.html"
        _debug_path.write_text(_debug_html, encoding="utf-8")
        print_status(f"HTML страницы сохранён: {_debug_path}")
    except Exception:
        pass

    # Если сессия уже была сохранена раньше и всё ещё активна (переиспользуем
    # cookie X-SESSION-ID через storage_state) - страница сразу покажет счета,
    # без формы логина, и заходить заново не нужно.
    if _trustbank_wait_logged_in(page, timeout_ms=2000, step_ms=250):
        return

    login_input = page.locator("input[name='login']").first
    password_input = page.locator("input[name='password']").first
    submit_button = page.locator("#sButton").first

    login_input.wait_for(state="visible", timeout=NAVIGATION_TIMEOUT_MS)
    password_input.wait_for(state="visible", timeout=ELEMENT_TIMEOUT_MS)

    # Выбор системы (Обычный/Корпоративный) - см. TRUSTBANK_SYSTEM_TYPE выше
    try:
        page.select_option("select[name='ch_sys']", TRUSTBANK_SYSTEM_TYPE)
    except Exception:
        pass  # не критично, если select не найден - продолжаем со значением по умолчанию

    login_input.fill(login)
    password_input.fill(password)

    # Клик по #sButton вызывает onsubmit="checkSubmit(); return false" - это
    # AJAX-вход с хешированием пароля через встроенный JS (sha1.js/tripledes.js).
    # Мы просто кликаем как обычный пользователь - настоящий браузер (Playwright)
    # сам выполнит весь этот JS, повторять хеширование вручную не нужно.
    submit_button.click()

    if _trustbank_wait_logged_in(page, timeout_ms=8000, step_ms=400):
        return

    # Раньше тут был input(), ждущий, пока вы вручную нажмёте Enter в
    # терминале после решения капчи/СМС в открытом окне браузера. Это
    # зависало навсегда там, где нет живого терминала (бот/фон), и не
    # спасало от реальной причины отказа - TrustBank требует локальный
    # компонент iABS7-Client (MAC-адрес устройства), а не капчу. Поэтому
    # никакого ожидания ввода больше нет - сразу сообщаем точную причину.
    if last_dialog["message"]:
        raise RuntimeError(
            f"TrustBank отклонил вход: {last_dialog['message']}"
        )
    raise RuntimeError(
        "Не удалось подтвердить вход в TrustBank (таблица счетов так и не появилась)."
    )


TRUSTBANK_SALDO_API_URL = "https://ibank.trustbank.uz:224/cib/dop/list_saldo.jsp"


def _parse_trustbank_saldo_response(raw_text):
    """
    Разбирает ответ /cib/dop/list_saldo.jsp вида:
      d: [['20208000000000000001', '"EXAMPLE COMPANY" MChJ', '1,234,567.89', ...], [...]]

    Это не валидный JSON (одинарные кавычки, ключ "d" без кавычек - обычный
    JS-литерал, а не JSON), поэтому не используем json.loads/JSON.parse,
    а достаём нужные поля регуляркой:
      1) находим каждую строку-массив [...]
      2) внутри неё вытаскиваем все значения в одинарных кавычках
      3) 3-е поле (индекс 2) по образцу от пользователя - это остаток счёта
    Берём первую строку, где это поле похоже на денежную сумму.
    """
    if not raw_text:
        return None

    row_matches = re.findall(r"\[((?:[^\[\]]|\[[^\[\]]*\])*)\]", raw_text)
    for row in row_matches:
        fields = re.findall(r"'((?:[^'\\]|\\.)*)'", row)
        if len(fields) >= 3:
            candidate = fields[2].strip()
            if re.match(r'^-?\d{1,3}(?:,\d{3})*(?:\.\d+)?$', candidate):
                return candidate
    return None


def _parse_trustbank_saldo_rows(raw_text):
    """
    Тот же ответ list_saldo.jsp, что и в _parse_trustbank_saldo_response, но
    все счета сразу: [{"account": 1-е поле (номер счёта), "balance": 3-е поле}].
    Берём только самые внутренние [...] - регулярка из
    _parse_trustbank_saldo_response захватывает внешний массив d: [[...], [...]]
    целиком как одну "строку" (для первого остатка это не мешает, а для
    списка счетов слило бы все счета в один).
    """
    rows = []
    if not raw_text:
        return rows

    for row in re.findall(r"\[([^\[\]]*)\]", raw_text):
        fields = re.findall(r"'((?:[^'\\]|\\.)*)'", row)
        if len(fields) >= 3:
            candidate = fields[2].strip()
            if re.match(r'^-?\d{1,3}(?:,\d{3})*(?:\.\d+)?$', candidate):
                rows.append({"account": fields[0].strip() or None, "balance": candidate})
    return rows


def trustbank_extract_accounts(page):
    """Все счета TrustBank с остатками - для уведомлений о поступлениях."""
    return _parse_trustbank_saldo_rows(_trustbank_fetch_saldo_raw(page)) or None


def trustbank_extract_balance(page):
    """
    Получает остаток через внутренний API-эндпоинт TrustBank
    (list_saldo.jsp) - тот же запрос, которым сама страница заполняет
    таблицу счетов.
    """
    raw = _trustbank_fetch_saldo_raw(page)
    if not raw:
        return None

    return _parse_trustbank_saldo_response(raw)


def _trustbank_fetch_saldo_raw(page):
    try:
        raw = page.evaluate(
            r'''
            async (url) => {
              try {
                const res = await fetch(url, { credentials: 'include' });
                return await res.text();
              } catch (e) {
                return null;
              }
            }
            ''',
            TRUSTBANK_SALDO_API_URL,
        )
    except Exception as exc:
        print_status(f"Не удалось запросить API остатков TrustBank: {exc}", ok=False)
        return None

    return raw


# ---------------------------------------------------------------------------
# ОБЩАЯ ЛОГИКА
# ---------------------------------------------------------------------------
# Для уведомлений о поступлениях у банка есть либо incoming_fn (настоящие
# операции с отправителем - Aloqa), либо accounts_fn (только остатки по
# счетам - приход виден как рост остатка между проверками).
BANKS = {
    "hayot": {
        "login_fn": hayot_login,
        "extract_fn": hayot_extract_balance,
        "accounts_fn": hayot_extract_accounts,
        "operations_fn": hayot_extract_operations,
    },
    "aloqa": {
        "login_fn": aloqa_login,
        "extract_fn": aloqa_extract_balance,
        "incoming_fn": aloqa_fetch_transactions,
    },
    "trustbank": {
        "login_fn": trustbank_login,
        "extract_fn": trustbank_extract_balance,
        "accounts_fn": trustbank_extract_accounts,
    },
}

# Один профиль - одна сессия в банке за раз: фоновая проверка поступлений и
# запрос пользователя из Telegram могут прийти одновременно, а два
# параллельных входа под одним логином банк может посчитать подозрительными
# или выбить одну из сессий.
_PROFILE_LOCKS = {info["key"]: threading.Lock() for info in PROFILES.values()}

# Последний результат по каждому профилю. Если пока запрос ждал своей
# очереди, этот же профиль уже проверили (фоновая проверка или другая
# кнопка) - отдаём готовый результат вместо второго входа в банк. Удачный
# результат не старше RESULT_REUSE_SECONDS тоже отдаётся сразу.
RESULT_REUSE_SECONDS = 60
_LAST_RESULTS = {}

# Сколько раз пробовать вход при сбое сети/таймауте. Отказ банка в самом
# входе (неверный пароль, блокировка) не повторяется никогда.
LOGIN_ATTEMPTS = 2


def _resolve_headless(is_trustbank):
    """
    TrustBank раньше всегда открывался видимым окном (headless=False) - расчёт
    был на то, что человек рядом решит капчу/СМС руками. На сервере без
    монитора (нет $DISPLAY и это не Windows) видимый Chromium вообще не
    запускается - падает с "Missing X server or $DISPLAY" и роняет весь
    процесс бота. Поэтому: если реального экрана нет - всегда headless,
    независимо от банка; TrustBank в этом случае сам сообщит текстом
    ошибки, если ему всё-таки нужна капча (см. RuntimeError в trustbank_login).
    Явный override через BANK_HEADLESS=0/1 - на случай запуска под Xvfb.
    """
    override = os.getenv("BANK_HEADLESS")
    if override is not None:
        return override.strip().lower() not in {"0", "false", "no"}

    if not is_trustbank:
        return True

    has_real_display = sys.platform == "win32" or bool(os.environ.get("DISPLAY"))
    return not has_real_display


_virtual_display_attempted = False


def _ensure_virtual_display():
    """
    TrustBank в headless-режиме рвёт соединение (ERR_CONNECTION_CLOSED) -
    похоже, их защита от ботов отдельно детектит headless Chromium и просто
    не пускает его на сайт вовсе. На сервере без монитора единственный
    выход - поднять виртуальный экран (Xvfb) и открывать браузер в обычном
    (не headless) режиме поверх него - тогда для сайта это неотличимо от
    настоящего экрана. Поднимаем Xvfb сами один раз за процесс, чтобы не
    заставлять оборачивать запуск в `xvfb-run` вручную; если Xvfb на
    сервере не установлен - тихо остаёмся без него (см. _resolve_headless -
    в этом случае просто останется headless, как и было).

    Требует: sudo apt install -y xvfb (один раз на сервере).
    """
    global _virtual_display_attempted
    if _virtual_display_attempted:
        return
    _virtual_display_attempted = True

    if sys.platform == "win32" or os.environ.get("DISPLAY"):
        return

    try:
        import subprocess

        # Убиваем старый Xvfb на :99, если он остался от предыдущего запуска
        # (мог быть запущен без -ac - тогда Chrome не может к нему подключиться).
        subprocess.run(
            ["pkill", "-f", "Xvfb.*:99"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.3)

        # Удаляем старые lock-файлы, иначе новый Xvfb откажется стартовать
        for lock in ("/tmp/.X99-lock", "/tmp/.X11-unix/X99"):
            try:
                os.remove(lock)
            except OSError:
                pass

        # Убираем XAUTHORITY - без этого клиент (Chrome) может пытаться
        # авторизоваться по cookie из ~/.Xauthority, а -ac на серверной
        # стороне просто отключает проверку; но Chrome всё равно шлёт
        # невалидный cookie и получает отказ.
        os.environ.pop("XAUTHORITY", None)

        # -ac отключает X11 access control (авторизацию по cookie) - без
        # этого Chromium не может подключиться к дисплею и падает с
        # "Authorization required, but no authorization protocol specified".
        subprocess.Popen(
            ["Xvfb", ":99", "-ac", "-screen", "0", "1280x1024x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Ждём, пока Xvfb реально поднимет сокет /tmp/.X11-unix/X99 -
        # иначе Chromium может запуститься раньше, чем дисплей готов.
        _xvfb_ready = False
        for _i in range(30):  # до 3 сек
            time.sleep(0.1)
            if os.path.exists("/tmp/.X11-unix/X99"):
                _xvfb_ready = True
                break
        if not _xvfb_ready:
            time.sleep(1)  # fallback: просто подождать
        os.environ["DISPLAY"] = ":99"
        print_status("Виртуальный дисплей Xvfb (:99) запущен для TrustBank")
    except Exception as exc:
        print_status(f"Не удалось поднять виртуальный дисплей Xvfb: {exc}", ok=False)


def extract_with_retry(extract_fn, page, retries=10, delay_ms=800):
    for attempt in range(retries):
        balance = extract_fn(page)
        if balance:
            return balance
        if attempt < retries - 1:
            page.wait_for_timeout(delay_ms)
    return None


def parse_balance_value(balance):
    """
    Достаёт (число, валюта) из строки остатка: '1 234.56 UZS', '1234.56',
    '1,234,567.89', '1 000 000.00'. Раньше строка делилась по пробелам и
    последняя часть считалась валютой - остаток Hayot с пробелами-разделителями
    тысяч ('1 000 000.00') превращался в 0 с валютой '000.00'.
    """
    if not balance:
        return None

    text = str(balance).replace(" ", " ").strip()
    match = re.match(r"^(-?[\d\s,]*\d(?:\.\d+)?)\s*([A-Za-z]{3})?$", text)
    if not match:
        return None

    try:
        numeric = float(match.group(1).replace(" ", "").replace(",", ""))
    except ValueError:
        return None

    return numeric, (match.group(2) or "").upper()


def _to_float(value):
    """Число из API/страницы банка: 1234.5, "1234.50", "1,234,567.89", "1 234.56"."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace(" ", "").replace(" ", "").replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None


def _format_date(value):
    """Дата из API банка ("2026-10-02", "2026-10-02T00:00:00", epoch в мс) -> "02.10.2026"."""
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000).strftime("%d.%m.%Y")
        except (OverflowError, OSError, ValueError):
            return str(value)
    text = str(value).strip()
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        return f"{match.group(3)}.{match.group(2)}.{match.group(1)}"
    return text


# Узбекский 20-значный номер счёта: 5 цифр балансового счёта, затем 3 цифры
# кода валюты (000 - сум).
ACCOUNT_CURRENCY_CODES = {"000": "UZS", "840": "USD", "978": "EUR", "643": "RUB"}


def _currency_from_account(account):
    if account and len(account) == 20 and account.isdigit():
        return ACCOUNT_CURRENCY_CODES.get(account[5:8], "")
    return "UZS"


def _accounts_snapshot(rows):
    """[{account, balance: "1 234.56"}] со страницы/API банка -> остатки числами."""
    snapshot = []
    for index, row in enumerate(rows or []):
        balance = _to_float(row.get("balance"))
        if balance is None:
            continue
        account = row.get("account")
        snapshot.append({
            "id": account or f"row{index}",
            "account": account,
            "balance": balance,
            "currency": _currency_from_account(account),
        })
    return snapshot


def _collect_incoming_data(bank, page, creds):
    """Данные для уведомлений о поступлениях, пока сессия в банке ещё открыта."""
    try:
        if "incoming_fn" in bank:
            return {"incoming": bank["incoming_fn"](page, creds)}
        data = {"accounts": _accounts_snapshot(bank["accounts_fn"](page))}
    except Exception as exc:
        print_status(f"Не удалось собрать данные о поступлениях: {exc}", ok=False)
        return {}

    # Список операций - только чтобы подписать отправителя; если он не
    # прочитался, уведомление по росту остатка всё равно уйдёт.
    if "operations_fn" in bank:
        try:
            data["operations"] = bank["operations_fn"](page)
        except Exception as exc:
            print_status(f"Не удалось прочитать список операций: {exc}", ok=False)
    return data


def format_balance(balance):
    if not balance:
        return "—"

    parsed = parse_balance_value(balance)
    if parsed is None:
        return str(balance).strip()

    numeric, currency = parsed
    formatted = f"{numeric:,.2f}".replace(",", " ")
    if currency:
        return f"{formatted} {currency}"
    return formatted


def compute_total(results):
    """Суммирует остатки всех успешных результатов, сгруппировав по валюте
    (банки без явной валюты в ответе - Hayot, TrustBank - считаются в UZS)."""
    totals = {}
    for r in results:
        parsed = parse_balance_value(r.get("balance"))
        if parsed is None:
            continue
        numeric, currency = parsed
        currency = currency or "UZS"
        totals[currency] = totals.get(currency, 0.0) + numeric
    return totals


def format_total_line(totals):
    if not totals:
        return None
    parts = [f"{amount:,.2f}".replace(",", " ") + f" {currency}" for currency, amount in totals.items()]
    return "💵 Итого: " + " + ".join(parts)


def build_all_profiles_message():
    results = run_profiles_parallel([PROFILES[key] for key in PROFILES])
    parts = [get_profile_summary(r["profile"], r["balance"], r["error"], r.get("fetched_at")) for r in results]
    total_line = format_total_line(compute_total(results))
    if total_line:
        parts.append(f"<b>{html.escape(total_line)}</b>")
    return "\n\n---\n\n".join(parts)


def get_profile_summary(profile, balance, error=None, fetched_at=None):
    """Текст для Telegram (parse_mode=HTML) - всё, что пришло от банка, экранируется."""
    title = html.escape(profile["title"])
    # Время, когда данные реально получены из банка (результат мог быть взят
    # из только что завершённой проверки), а не время отправки сообщения.
    timestamp = datetime.fromtimestamp(fetched_at) if fetched_at else datetime.now()
    if balance:
        return (
            f"🏦 {title}\n"
            f"💰 Баланс: <b>{html.escape(format_balance(balance))}</b>\n"
            f"🕒 {timestamp:%d.%m.%Y %H:%M:%S}"
        )
    if error:
        return f"❌ {title}: не удалось получить баланс\n{html.escape(str(error))}"
    return f"❌ {title}: не удалось получить баланс"


def run_profile(profile, collect_incoming=False):
    """
    collect_incoming=True - заодно (в той же сессии, без повторного входа)
    собрать данные для уведомлений о поступлениях: в результат добавляется
    "incoming" (операции) или "accounts" (остатки по счетам), см. BANKS.
    Возвращаемый словарь общий для всех, кто его получил - не изменять.
    """
    key = profile["key"]
    requested_at = time.time()
    with _PROFILE_LOCKS[key]:
        cached = _LAST_RESULTS.get(key)
        if cached and (not collect_incoming or "incoming" in cached or "accounts" in cached):
            finished_while_waiting = cached["fetched_at"] >= requested_at
            fresh_success = cached["ok"] and time.time() - cached["fetched_at"] <= RESULT_REUSE_SECONDS
            if finished_while_waiting or fresh_success:
                return cached

        _log_context.profile = key
        try:
            result = _run_profile(profile, collect_incoming)
        finally:
            _log_context.profile = None
        result["fetched_at"] = time.time()
        _LAST_RESULTS[key] = result
        return result


def _run_profile(profile, collect_incoming):
    print_header(profile["title"])

    all_creds = load_all_credentials()
    creds = all_creds.get(profile["key"], {})
    login = str(creds.get("login", "")).strip()
    password = str(creds.get("password", "")).strip()

    if not login or not password:
        error = f"В credentials.json нет логина/пароля для профиля '{profile['key']}'."
        print_status(error, ok=False)
        return {"ok": False, "profile": profile, "balance": None, "error": error}

    print_status(f"Данные загружены, профиль: {profile['title']}")

    bank = BANKS[profile["bank"]]

    # Для Aloqa: если в credentials.json для этого профиля указан "account_id" -
    # используем быстрый и надёжный способ через API транзакций (summary.closingBalance).
    # Если account_id не задан - используем старый способ (сумма в шапке /start).
    extract_fn = bank["extract_fn"]
    using_api = False
    if profile["bank"] == "aloqa":
        account_id = str(creds.get("account_id", "")).strip()
        if account_id:
            extract_fn = lambda p, aid=account_id: aloqa_extract_balance_via_api(p, aid)
            using_api = True

    if using_api:
        print_status("Aloqa: используется API-метод для получения баланса")
    elif profile["bank"] == "aloqa":
        print_status("Aloqa: account_id не указан, используется обычный парсинг страницы")

    is_trustbank = profile["bank"] == "trustbank"

    if is_trustbank and not TRUSTBANK_ENABLED:
        error = (
            "TrustBank отключён на этой машине (TRUSTBANK_ENABLED=0) - "
            "нет локального iABS7-Client, вход всё равно не пройдёт."
        )
        print_status(error, ok=False)
        return {"ok": False, "profile": profile, "balance": None, "error": error}

    if is_trustbank:
        _ensure_virtual_display()

    for attempt in range(1, LOGIN_ATTEMPTS + 1):
        result = _bank_session(profile, bank, creds, login, password, extract_fn, collect_incoming)
        retryable = result.pop("retryable", False)
        if result["ok"] or not retryable or attempt == LOGIN_ATTEMPTS:
            return result
        print_status(f"Попытка {attempt} не удалась ({result['error']}), повторяю вход...", ok=False)
        time.sleep(3)


def _bank_session(profile, bank, creds, login, password, extract_fn, collect_incoming):
    """
    Одна сессия в банке: браузер -> вход -> остаток -> (при collect_incoming)
    данные о поступлениях. Никогда не бросает исключений: любая ошибка
    превращается в {"ok": False, "error": понятный текст, "retryable": ...}.
    """
    is_trustbank = profile["bank"] == "trustbank"
    state_path = WORKDIR / f"state_{profile['key']}.json"
    debug_html_path = WORKDIR / f"debug_page_{profile['key']}.html"
    debug_png_path = WORKDIR / f"debug_page_{profile['key']}.png"

    def _dump_debug(page):
        # На сервере нет монитора, чтобы посмотреть, что реально показал
        # банк (капча/блокировка по IP/изменившаяся вёрстка) - сохраняем и
        # HTML, и скриншот (скриншот работает и в headless-режиме), чтобы
        # это можно было разобрать постфактум.
        try:
            debug_html_path.write_text(page.content(), encoding="utf-8")
        except Exception:
            pass
        try:
            page.screenshot(path=str(debug_png_path), full_page=True)
        except Exception:
            pass

    # Всё, что происходит внутри Playwright (запуск браузера, вход, снятие
    # остатка) оборачиваем в try/except: раньше исключение здесь (например,
    # браузер не смог запуститься на сервере без экрана) пробрасывалось
    # наверх и роняло весь процесс бота, а не только текущий профиль.
    try:
        with sync_playwright() as p:
            browser = None
            try:
                launch_args = ["--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage"]
                # Аргументы для скрытия автоматизации от бот-детектора:
                # --disable-blink-features=AutomationControlled убирает
                # navigator.webdriver=true, который Playwright выставляет;
                # TrustBank (и многие другие банки) проверяют это свойство
                # и при обнаружении рвут соединение (ERR_CONNECTION_CLOSED).
                ignore_default = []
                if is_trustbank:
                    launch_args.append("--disable-blink-features=AutomationControlled")
                    # TrustBank обращается с HTTPS-страницы к локальному приложению
                    # iABS7-Client на localhost:8181 (оно снимает MAC-адрес устройства).
                    # Начиная с недавних версий Chrome такие запросы к локальной сети
                    # перехватывает Local/Private Network Access - отсюда и всплывающее
                    # окно "Разрешить/Не разрешить". Отключаем эту проверку флагом
                    # запуска, чтобы окно не появлялось вовсе.
                    launch_args.append(
                        "--disable-features=PrivateNetworkAccessChecks,LocalNetworkAccessChecks,PrivateNetworkAccessRespectPreflightResults"
                    )
                    # --enable-automation добавляется Playwright по умолчанию -
                    # именно его банковские сайты чаще всего детектят. Убираем.
                    ignore_default = ["--enable-automation"]
                browser = p.chromium.launch(
                    headless=_resolve_headless(is_trustbank),
                    args=launch_args,
                    ignore_default_args=ignore_default,
                )

                context_kwargs = {"ignore_https_errors": True}
                if is_trustbank:
                    # Реальный User-Agent вместо дефолтного Playwright-овского
                    # (в котором есть "HeadlessChrome" - ещё один маркер бота).
                    context_kwargs["user_agent"] = (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/137.0.0.0 Safari/537.36"
                    )
                # TrustBank при заходе показывает системный попап Chrome с запросом
                # разрешения (уведомления/геолокация/камера, доступ к локальной сети
                # и т.п.). Выдаём разрешения заранее на уровне контекста браузера -
                # тогда сам попап не появляется
                # и не нужно каждый раз нажимать "Разрешить" вручную.
                if is_trustbank:
                    context_kwargs["permissions"] = [
                        "notifications",
                        "geolocation",
                        "camera",
                        "microphone",
                        "clipboard-read",
                        "clipboard-write",
                        "local-network-access",
                    ]
                    # Переиспользуем сохранённую сессию (cookie X-SESSION-ID), если она
                    # есть - это позволяет не проходить капчу/СМС каждый раз заново.
                    if state_path.exists():
                        context_kwargs["storage_state"] = str(state_path)

                try:
                    context = browser.new_context(**context_kwargs)
                except Exception:
                    # Если эта версия Chromium/Playwright не знает про permission
                    # "local-network-access" - пробуем ещё раз без него, остальные
                    # разрешения и флаг запуска --disable-features=...Checks всё
                    # равно решают задачу.
                    if "permissions" in context_kwargs and "local-network-access" in context_kwargs["permissions"]:
                        context_kwargs["permissions"] = [
                            p for p in context_kwargs["permissions"] if p != "local-network-access"
                        ]
                        context = browser.new_context(**context_kwargs)
                    else:
                        raise
                page = context.new_page()
                page.set_default_timeout(ELEMENT_TIMEOUT_MS)
                page.set_default_navigation_timeout(NAVIGATION_TIMEOUT_MS)

                if is_trustbank:
                    # Дополнительная маскировка: убираем остаточные следы
                    # автоматизации, которые не покрывает --disable-blink-features.
                    # Выполняется ДО любой навигации (add_init_script),
                    # чтобы сайт не успел проверить navigator.webdriver.
                    page.add_init_script("""
                        Object.defineProperty(navigator, 'webdriver', {
                            get: () => undefined
                        });
                    """)

                print_status("Открываю сайт банка и выполняю вход...")
                try:
                    bank["login_fn"](page, login, password)
                except Exception as exc:
                    print_status(f"Ошибка на этапе входа: {exc}", ok=False)
                    _dump_debug(page)
                    try:
                        context.storage_state(path=str(state_path))
                    except Exception:
                        pass
                    return {
                        "ok": False, "profile": profile, "balance": None,
                        "error": f"Ошибка входа: {_short_error(exc)}",
                        "retryable": _is_transient_error(exc),
                    }

                balance = extract_with_retry(extract_fn, page)
                error = None
                if balance:
                    print_status(f"Остаток ({profile['title']}): {format_balance(balance)}")
                else:
                    error = "Вход выполнен, но остаток на странице не найден (банк не успел загрузить данные)."
                    print_status(error, ok=False)
                    _dump_debug(page)

                incoming_data = _collect_incoming_data(bank, page, creds) if collect_incoming else {}
                got_incoming = incoming_data.get("incoming") is not None or bool(incoming_data.get("accounts"))

                try:
                    context.storage_state(path=str(state_path))
                    print_status(f"Состояние сохранено в {state_path.name}", ok=True)
                except Exception:
                    pass

                return {
                    "ok": bool(balance), "profile": profile, "balance": balance, "error": error,
                    "retryable": not balance and not got_incoming,
                    **incoming_data,
                }
            finally:
                if browser is not None:
                    try:
                        browser.close()
                    except Exception:
                        pass
    except Exception as exc:
        print_status(f"Непредвиденная ошибка: {exc}", ok=False)
        return {
            "ok": False, "profile": profile, "balance": None,
            "error": f"Сбой браузера: {_short_error(exc)}",
            "retryable": _is_transient_error(exc),
        }


def run_profiles_parallel(profiles):
    """
    Проверка "все банки сразу" раньше шла строго по очереди - 5 отдельных
    запусков браузера один за другим, поэтому общее время было суммой всех
    пяти (около минуты). Каждый профиль независим (свой браузер, свой
    контекст, свой файл состояния) - гонок за общие данные нет, поэтому
    можно просто запускать все профили одновременно в отдельных потоках:
    общее время станет равно времени самого медленного банка, а не сумме.
    run_profile() уже не бросает исключений наружу (см. try/except внутри
    неё), так что ThreadPoolExecutor.map тут ничего дополнительно ловить не
    должен.
    """
    with ThreadPoolExecutor(max_workers=len(profiles)) as executor:
        return list(executor.map(run_profile, profiles))


def telegram_request(method, payload=None, timeout=20):
    """
    Вызов Bot API. Всегда возвращает dict в формате Telegram:
    {"ok": True, "result": ...} или {"ok": False, "error_code": ..., "description": ...}.
    Ошибки сети помечаются "network_error": True - их имеет смысл повторить.
    """
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(f"{TELEGRAM_API_BASE}/{method}", data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=TELEGRAM_SSL_CONTEXT) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # 400/403/409/429 и т.п. - Telegram кладёт причину в тело ответа,
        # без его разбора в логе было бы только "HTTP Error 400: Bad Request".
        try:
            body = json.loads(exc.read().decode("utf-8"))
            if isinstance(body, dict):
                return body
        except Exception:
            pass
        return {"ok": False, "error_code": exc.code, "description": str(exc)}
    except Exception as exc:
        return {"ok": False, "description": f"нет связи с Telegram: {exc}", "network_error": True}


def _is_retryable_telegram_error(result):
    code = result.get("error_code") or 0
    return bool(result.get("network_error")) or code == 429 or code >= 500


TELEGRAM_MESSAGE_LIMIT = 4000  # у Telegram предел 4096 символов


def _split_message(text, limit=TELEGRAM_MESSAGE_LIMIT):
    """Режет длинный текст по строкам (теги <b> у нас всегда внутри одной строки)."""
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current or not chunks:
        chunks.append(current)
    return chunks


def _send_chunk(chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup

    result = {}
    for attempt in range(3):
        result = telegram_request("sendMessage", payload)
        if result.get("ok"):
            return result
        description = str(result.get("description", "")).lower()
        if result.get("error_code") == 429:
            retry_after = (result.get("parameters") or {}).get("retry_after", 3)
            time.sleep(min(float(retry_after), 30) + 0.5)
            continue
        if result.get("error_code") == 400 and "parse" in description and "parse_mode" in payload:
            # Разметка не разобралась - отправляем тот же текст без HTML,
            # чтобы человек получил ответ в любом случае.
            payload.pop("parse_mode")
            payload["text"] = html.unescape(re.sub(r"</?b>", "", text))
            continue
        if _is_retryable_telegram_error(result) and attempt < 2:
            time.sleep(2 * (attempt + 1))
            continue
        break
    return result


def send_message(chat_id, text, reply_markup=None):
    """Отправка с повторами; длинный текст уходит несколькими сообщениями
    (клавиатура - у последнего). Результат - ответ на последнюю часть, или
    первая неудачная часть."""
    chunks = _split_message(text)
    result = {}
    for index, chunk in enumerate(chunks):
        result = _send_chunk(chat_id, chunk, reply_markup if index == len(chunks) - 1 else None)
        if not result.get("ok"):
            print_status(f"Telegram: сообщение в chat_id={chat_id} не отправлено: {result.get('description')}", ok=False)
            return result
    return result


def delete_message(chat_id, message_id):
    if not message_id:
        return
    telegram_request("deleteMessage", {"chat_id": chat_id, "message_id": message_id})


def send_result(chat_id, text, loading_message_id=None):
    """Отправляет финальный ответ и убирает за собой сообщение "⏳ ...". Если
    ответ так и не ушёл - "⏳" не удаляем, а превращаем в сообщение об ошибке."""
    sent = send_message(chat_id, text)
    if sent.get("ok"):
        delete_message(chat_id, loading_message_id)
    elif loading_message_id:
        telegram_request("editMessageText", {
            "chat_id": chat_id,
            "message_id": loading_message_id,
            "text": "⚠️ Данные собраны, но Telegram не принял ответ. Повторите запрос.",
        })


def build_keyboard():
    return {
        "inline_keyboard": [
            [{"text": "Все банки сразу", "callback_data": "profile:all"}],
            [{"text": "🏦 Hayot Retail", "callback_data": "profile:1"}],
            [{"text": "📱 Hayot Mobile", "callback_data": "profile:2"}],
            [{"text": "🏦 Aloqa Retail", "callback_data": "profile:3"}],
            [{"text": "📱 Aloqa Mobile", "callback_data": "profile:4"}],
            [{"text": "🏦 TrustBank", "callback_data": "profile:5"}],
            [{"text": "🔔 Проверить приход/расход сейчас", "callback_data": "incoming:check"}],
            [{"text": "📈 Анализ прихода и расхода", "callback_data": "report:menu"}],
            [
                {"text": "📊 Статус", "callback_data": "incoming:status"},
                {"text": "🧪 Пример уведомлений", "callback_data": "incoming:test"},
            ],
        ]
    }


def setup_telegram_menu():
    """
    Регистрирует нативное меню команд Telegram (setMyCommands) - кнопку
    "Menu"/список автоподсказок при наборе "/" рядом с полем ввода.
    Без этого пользователь мог выбирать банк только через inline-кнопки
    build_keyboard(), которые нужно было сначала вызвать командой /start.
    setChatMenuButton явно переключает кнопку меню в режим "commands" -
    на случай, если раньше для этого бота стоял другой тип кнопки.
    """
    result = telegram_request("setMyCommands", {"commands": TELEGRAM_COMMANDS})
    if result.get("ok"):
        print_status("Меню команд Telegram установлено")
    else:
        print_status(f"Не удалось установить меню команд Telegram: {result}", ok=False)

    telegram_request("setChatMenuButton", {"menu_button": {"type": "commands"}})


def _parse_command(text):
    """
    Достаёт имя команды без "/" и без "@ИмяБота" (Telegram добавляет
    "@BotName" к командам в групповых чатах) из текста сообщения.
    Возвращает "", если text не похож на команду.
    """
    if not text.startswith("/"):
        return ""
    first_word = text.split()[0]
    return first_word[1:].split("@", 1)[0].lower()


# ---------------------------------------------------------------------------
# УВЕДОМЛЕНИЯ О ПОСТУПЛЕНИЯХ
# ---------------------------------------------------------------------------
def _load_incoming_state():
    """
    seen     - id уже отправленных операций по профилям;
    seen_ops - строки списка операций Hayot, уже виденные раньше (новые
               строки - первые кандидаты на "от кого" при росте остатка);
    balances - последние остатки счетов (для банков без выписки);
    health   - сколько проверок подряд не удались и когда пробовать снова;
    outbox   - уведомления, которые не удалось доставить (нет связи с
               Telegram) - досылаются при следующей проверке.
    """
    state = {}
    if INCOMING_STATE_PATH.exists():
        try:
            state = json.loads(INCOMING_STATE_PATH.read_text(encoding="utf-8"))
        except Exception as exc:
            print_status(f"{INCOMING_STATE_PATH.name} повреждён ({exc}) - начинаю с чистого состояния", ok=False)
            state = {}
    if not isinstance(state, dict):
        state = {}
    for name in ("seen", "seen_ops", "balances", "health"):
        if not isinstance(state.get(name), dict):
            state[name] = {}
    if not isinstance(state.get("outbox"), list):
        state["outbox"] = []
    return state


def _save_incoming_state(state):
    # Через временный файл + os.replace: если процесс прервут посреди записи,
    # старый файл останется целым, а не превратится в обрезанный JSON.
    tmp_path = INCOMING_STATE_PATH.with_name(INCOMING_STATE_PATH.name + ".tmp")
    try:
        tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp_path, INCOMING_STATE_PATH)
    except Exception as exc:
        print_status(f"Не удалось сохранить {INCOMING_STATE_PATH.name}: {exc}", ok=False)


def _format_amount(value, currency):
    return f"{value:,.2f}".replace(",", " ") + (f" {currency}" if currency else "")


# Подписи для прихода и расхода: заголовок, знак суммы, кто контрагент,
# куда/откуда движутся деньги.
_DIRECTION_TEXT = {
    "in": {"head": "💰 <b>Поступление</b>", "sign": "+", "who": "От", "who_acc": "Счёт отправителя", "acc": "На счёт"},
    "out": {"head": "💸 <b>Расход</b>", "sign": "−", "who": "Кому", "who_acc": "Счёт получателя", "acc": "Со счёта"},
}


def format_transaction_message(title, tx):
    """Операция с полными данными от банка (Aloqa): приход или расход."""
    esc = html.escape
    words = _DIRECTION_TEXT[tx.get("direction", "in")]
    lines = [
        f"{words['head']} | {esc(title)}",
        f"Сумма: <b>{words['sign']}{esc(_format_amount(tx['amount'], tx['currency']))}</b>",
    ]
    if tx.get("date"):
        lines.append(f"Дата: {esc(tx['date'])}")
    lines.append(f"{words['who']}: <b>{esc(tx.get('counterpart') or 'не указан')}</b>")
    if tx.get("counterpart_account"):
        lines.append(f"{words['who_acc']}: {esc(str(tx['counterpart_account']))}")
    if tx.get("purpose"):
        lines.append(f"Назначение: {esc(_truncate(tx['purpose'], 300))}")
    if tx.get("account"):
        lines.append(f"{words['acc']}: {esc(str(tx['account']))}")
    return "\n".join(lines)


def _truncate(text, limit):
    text = str(text).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def format_balance_change_message(title, account, previous, operations=None):
    """
    Приход или расход, найденный по изменению остатка (знак - по тому, вырос
    остаток или уменьшился). operations - строки из списка операций банка на
    эту же сумму (одна или несколько, в сумме дающие изменение остатка): из
    них берутся контрагент и назначение. None - у банка нет списка операций
    (только остаток), [] - список есть, но строки на эту сумму не нашлось.
    """
    esc = html.escape
    currency = account["currency"]
    delta = account["balance"] - previous
    words = _DIRECTION_TEXT["in" if delta > 0 else "out"]
    now = datetime.now()
    lines = [
        f"{words['head']} | {esc(title)}",
        f"Сумма: <b>{words['sign']}{esc(_format_amount(abs(delta), currency))}</b>",
    ]
    if operations and len(operations) == 1:
        op = operations[0]
        op_date = op.get("date")
        date_text = op_date if op_date and op_date != f"{now:%d.%m.%Y}" else f"{now:%d.%m.%Y %H:%M}"
        lines.append(f"Дата: {esc(date_text)}")
        lines.append(f"{words['who']}: <b>{esc(op.get('counterpart') or 'не указан')}</b>")
        if op.get("purpose"):
            lines.append(f"Назначение: {esc(_truncate(op['purpose'], 300))}")
    elif operations:
        lines.append(f"Дата: {now:%d.%m.%Y %H:%M}")
        lines.append(f"{words['who']}:")
        for op in operations:
            lines.append(
                f"• <b>{esc(op.get('counterpart') or 'не указан')}</b> - {esc(_format_amount(op['amount'], currency))}"
            )
            if op.get("purpose"):
                lines.append(f"   {esc(_truncate(op['purpose'], 150))}")
    else:
        lines.append(f"Дата: {now:%d.%m.%Y %H:%M}")
        reason = ("банк показывает только остаток" if operations is None
                  else "в списке операций банка нет операции на эту сумму")
        lines.append(f"{words['who']}: не определён ({reason})")
    if account["account"]:
        lines.append(f"{words['acc']}: {esc(account['account'])}")
    lines.append(
        f"Остаток: {esc(_format_amount(previous, currency))} → {esc(_format_amount(account['balance'], currency))}"
    )
    return "\n".join(lines)


def _detect_incoming(state, result):
    """
    Сравнивает свежие данные профиля с сохранённым состоянием.
    Возвращает ([(направление "in"/"out", текст уведомления)], удалась ли проверка).
    Самая первая удачная проверка профиля только запоминает текущее
    положение (операции/остатки) и ничего не шлёт - иначе при первом
    запуске пришли бы все операции за последние дни разом.
    """
    profile = result["profile"]
    key = profile["key"]

    if "incoming" in result:
        transactions = result["incoming"]
        if transactions is None:
            return [], False
        # В журнал для аналитики - все операции (в т.ч. загруженная история),
        # уведомления - только о свежих (за INCOMING_LOOKBACK_DAYS дней).
        ledger_add([_ledger_record(
            profile, tx["direction"], tx["amount"], tx["currency"], tx.get("counterpart"),
            tx.get("purpose"), tx.get("account"), _iso_day(tx.get("date")), f"{key}:tx:{tx['key']}",
        ) for tx in transactions])
        oldest_day = (date.today() - timedelta(days=INCOMING_LOOKBACK_DAYS)).isoformat()
        recent = [tx for tx in transactions if (_iso_day(tx.get("date")) or oldest_day) >= oldest_day]

        messages = []
        # Приходы и расходы учитываются раздельно (расходы - под ключом
        # "<профиль>:out"): у кого раньше были только приходы, при первой
        # проверке с расходами старые расходы не придут разом.
        for direction, bucket in (("in", key), ("out", f"{key}:out")):
            if direction == "out" and not EXPENSE_NOTIFICATIONS_ENABLED:
                continue
            seen_list = state["seen"].get(bucket)
            seen = set(seen_list or [])
            new = []
            for tx in recent:
                if tx["direction"] == direction and tx["key"] not in seen:
                    seen.add(tx["key"])
                    new.append(tx)
            state["seen"][bucket] = ((seen_list or []) + [tx["key"] for tx in new])[-3000:]
            if seen_list is None:
                kind = "приходов" if direction == "in" else "расходов"
                print_status(f"{profile['title']}: первая проверка {kind}, запомнено операций: {len(new)}")
                continue
            messages += [(direction, format_transaction_message(profile["title"], tx)) for tx in new]
        return messages, True

    accounts = result.get("accounts") or []
    # None - у банка нет списка операций (TrustBank), [] - не прочитался.
    operations = result.get("operations")
    seen_ops_list = state["seen_ops"].get(key)
    seen_ops = set(seen_ops_list or [])
    # Строка списка операций объясняет только одно изменение остатка: уже
    # записанные в журнал строки повторно не подставляются.
    used = ledger_op_keys(key) if operations else set()
    messages = []
    records = []
    for account in accounts:
        balance_key = f"{key}:{account['id']}"
        previous = state["balances"].get(balance_key)
        state["balances"][balance_key] = account["balance"]
        if previous is None:
            continue
        delta = account["balance"] - previous
        if abs(delta) <= 0.009:
            continue
        direction = "in" if delta > 0 else "out"
        matched = None
        if operations is not None:
            matched = _match_operations(
                abs(delta), operations, seen_ops, used,
                allow_combinations=seen_ops_list is not None,
            )
            used.update(op["key"] for op in matched)
        records += _balance_change_records(profile, account, direction, abs(delta), matched)
        if direction == "out" and not EXPENSE_NOTIFICATIONS_ENABLED:
            continue
        messages.append((direction, format_balance_change_message(profile["title"], account, previous, matched)))
    ledger_add(records)

    if operations:
        new_keys = [op["key"] for op in operations if op["key"] not in seen_ops]
        state["seen_ops"][key] = list(dict.fromkeys((seen_ops_list or []) + new_keys))[-2000:]
    return messages, bool(accounts)


def _match_operations(delta, operations, seen_keys, used_keys, allow_combinations):
    """
    Какие строки списка операций дают ровно это изменение остатка (delta -
    сумма без знака, для прихода и для расхода одинаково).
    1) новая (ещё не виденная) строка с такой суммой;
    2) любая сегодняшняя строка с такой суммой (если строка появилась в
       списке раньше, чем изменился остаток);
    3) несколько новых строк, в сумме дающих изменение остатка (несколько
       платежей между проверками).
    Ничего не подошло - [] (уведомление уйдёт без контрагента).
    """
    def same(a, b):
        return abs(a - b) < 0.005

    available = [op for op in operations if op["key"] not in used_keys]
    fresh = [op for op in available if op["key"] not in seen_keys]
    today = f"{datetime.now():%d.%m.%Y}"

    for op in fresh:
        if any(same(amount, delta) for amount in op["amounts"]):
            return [op]
    for op in available:
        if op.get("date") in ("", today) and any(same(amount, delta) for amount in op["amounts"]):
            return [op]
    if allow_combinations:
        pool = [op for op in fresh if op.get("amount") and 0 < op["amount"] < delta][:15]
        for size in range(2, min(4, len(pool)) + 1):
            for combo in itertools.combinations(pool, size):
                if same(sum(op["amount"] for op in combo), delta):
                    return list(combo)
    return []


def _update_health(state, result, checked):
    """
    Учёт неудачных проверок. После INCOMING_FAILURE_ALERT_AFTER неудач подряд -
    одно предупреждение и растущая пауза для этого банка; после восстановления -
    сообщение, что всё снова работает. Возвращает тексты для Telegram.
    """
    profile = result["profile"]
    key = profile["key"]
    title = html.escape(profile["title"])
    health = state["health"].get(key) or {}

    if checked:
        state["health"][key] = {"failures": 0}
        if health.get("alerted"):
            return [f"✅ <b>{title}</b>: проверка поступлений снова работает."]
        return []

    failures = int(health.get("failures", 0)) + 1
    health["failures"] = failures
    messages = []
    if failures >= INCOMING_FAILURE_ALERT_AFTER:
        pause = min(
            INCOMING_CHECK_MINUTES * 2 ** (failures - INCOMING_FAILURE_ALERT_AFTER),
            INCOMING_MAX_BACKOFF_MINUTES,
        )
        health["retry_at"] = time.time() + pause * 60
        if not health.get("alerted"):
            health["alerted"] = True
            reason = result.get("error") or "банк не отдал операции/остатки"
            messages.append(
                f"⚠️ <b>{title}</b>: не удаётся проверить поступления ({failures} раза подряд).\n"
                f"Причина: {html.escape(str(reason))}\n"
                f"Продолжаю пробовать реже, напишу, когда заработает."
            )
    state["health"][key] = health
    return messages


def _profile_skip_reason(profile, creds, state, now):
    """Почему профиль не проверяется (или None, если проверять)."""
    profile_creds = creds.get(profile["key"]) or {}
    if not str(profile_creds.get("login", "")).strip() or not str(profile_creds.get("password", "")).strip():
        return "нет логина/пароля в credentials.json"
    if profile["bank"] == "trustbank" and not TRUSTBANK_ENABLED:
        return "отключён (TRUSTBANK_ENABLED=0)"
    retry_at = (state["health"].get(profile["key"]) or {}).get("retry_at", 0)
    if retry_at > now:
        return f"пауза после ошибок, следующая попытка в {datetime.fromtimestamp(retry_at):%H:%M}"
    return None


def _monitored_profiles(state):
    """Профили для фоновой проверки: с логином/паролем, не отключённые и не на паузе."""
    creds = load_all_credentials()
    now = time.time()
    return [p for p in PROFILES.values() if _profile_skip_reason(p, creds, state, now) is None]


def _flush_outbox(state):
    """Досылает очередь уведомлений. Если Telegram недоступен - остаток очереди
    ждёт следующей проверки (ничего не теряется); если сообщение отклонено
    окончательно (например, пользователь заблокировал бота) - выбрасываем."""
    outbox = state["outbox"]
    delivered = 0
    while outbox:
        item = outbox[0]
        result = send_message(item["chat_id"], item["text"])
        if result.get("ok"):
            delivered += 1
        elif _is_retryable_telegram_error(result):
            print_status(f"Telegram недоступен, в очереди осталось уведомлений: {len(outbox)}", ok=False)
            break
        outbox.pop(0)
        time.sleep(0.3)
    state["outbox"] = outbox[-500:]
    return delivered


def check_incoming_once(state):
    """
    Одна проверка всех банков: шлёт уведомления о новых приходах/расходах и
    возвращает итог для отчёта - {"found", "found_in", "found_out",
    "started_at", "finished_at", "profiles": [{"title", "status":
    ok|baseline|error|skipped, "new_in", "new_out", "note"}]}.
    """
    started_at = time.time()
    creds = load_all_credentials()
    report = {}
    profiles = []
    for profile in PROFILES.values():
        reason = _profile_skip_reason(profile, creds, state, started_at)
        if reason:
            report[profile["key"]] = {
                "title": profile["title"], "status": "skipped", "new_in": 0, "new_out": 0, "note": reason,
            }
        else:
            profiles.append(profile)

    found_in = found_out = 0
    if profiles:
        with ThreadPoolExecutor(max_workers=len(profiles)) as executor:
            results = list(executor.map(lambda p: run_profile(p, collect_incoming=True), profiles))

        for result in results:
            key = result["profile"]["key"]
            had_history = key in state["seen"] or any(k.startswith(f"{key}:") for k in state["balances"])
            found, checked = _detect_incoming(state, result)
            new_in = sum(1 for direction, _ in found if direction == "in")
            new_out = len(found) - new_in
            found_in += new_in
            found_out += new_out

            if not checked:
                status, note = "error", result.get("error") or "банк не отдал операции/остатки"
            elif not had_history:
                status, note = "baseline", ""
            else:
                status, note = "ok", ""
            report[key] = {
                "title": result["profile"]["title"], "status": status,
                "new_in": new_in, "new_out": new_out, "note": note,
            }

            messages = [text for _, text in found] + _update_health(state, result, checked)
            for text in messages:
                for chat_id in TELEGRAM_ALLOWED_CHAT_IDS:
                    state["outbox"].append({"chat_id": chat_id, "text": text})
        # Сначала сохраняем (новые операции уже помечены как увиденные, а
        # уведомления лежат в очереди), потом отправляем - так при сбое
        # посреди отправки уведомления не теряются.
        _save_incoming_state(state)

    if state["outbox"]:
        _flush_outbox(state)
        _save_incoming_state(state)

    return {
        "found": found_in + found_out,
        "found_in": found_in,
        "found_out": found_out,
        "started_at": started_at,
        "finished_at": time.time(),
        "profiles": [report[p["key"]] for p in PROFILES.values() if p["key"] in report],
    }


# Одно состояние на процесс и одна проверка за раз: фоновый цикл и кнопка
# "Проверить поступления" в Telegram работают через run_incoming_check().
_INCOMING_STATE = None
_INCOMING_CHECK_LOCK = threading.Lock()
_LAST_CHECK = None           # итог последней проверки (для "Статус")
_NEXT_AUTO_CHECK_AT = None   # когда фоновый цикл проверит в следующий раз


def run_incoming_check():
    global _INCOMING_STATE, _LAST_CHECK
    with _INCOMING_CHECK_LOCK:
        if _INCOMING_STATE is None:
            _INCOMING_STATE = _load_incoming_state()
        summary = check_incoming_once(_INCOMING_STATE)
        _LAST_CHECK = summary
        print_status(
            f"Проверка операций завершена за {summary['finished_at'] - summary['started_at']:.0f} с, "
            f"новых: приход {summary['found_in']}, расход {summary['found_out']}"
        )
        return summary


def _describe_new(item):
    parts = []
    if item["new_in"]:
        parts.append(f"приход: {item['new_in']}")
    if item["new_out"]:
        parts.append(f"расход: {item['new_out']}")
    return ", ".join(parts) if parts else "новых нет"


_CHECK_STATUS_LINES = {
    "ok": ("✅", _describe_new),
    "baseline": ("🆕", lambda p: "первая проверка: текущие операции запомнены, дальше пишу о новых"),
    "error": ("❌", lambda p: p["note"]),
    "skipped": ("⏸", lambda p: f"не проверяется: {p['note']}"),
}


def format_check_summary(summary, header="🔔 <b>Проверка прихода и расхода</b>"):
    lines = [f"{header} - {datetime.fromtimestamp(summary['finished_at']):%d.%m.%Y %H:%M}"]
    for item in summary["profiles"]:
        icon, describe = _CHECK_STATUS_LINES[item["status"]]
        lines.append(f"{icon} {html.escape(item['title'])} - {html.escape(describe(item))}")
    lines.append(f"\nНовых: приход <b>{summary['found_in']}</b>, расход <b>{summary['found_out']}</b>")
    return "\n".join(lines)


def _monitor_scope_text():
    return "приход и расход" if EXPENSE_NOTIFICATIONS_ENABLED else "только приход"


def format_monitor_status():
    if INCOMING_MONITOR_ENABLED:
        lines = [f"📊 <b>Мониторинг операций</b> ({_monitor_scope_text()}): включён, "
                 f"проверка каждые {INCOMING_CHECK_MINUTES:g} мин"]
    else:
        lines = [f"📊 <b>Мониторинг операций</b> ({_monitor_scope_text()}): автопроверка выключена "
                 "(INCOMING_MONITOR=0), проверять можно кнопкой «Проверить сейчас»"]
    if _INCOMING_CHECK_LOCK.locked():
        lines.append("⏳ Прямо сейчас идёт проверка.")
    if _NEXT_AUTO_CHECK_AT and INCOMING_MONITOR_ENABLED:
        lines.append(f"Следующая автопроверка: ~{datetime.fromtimestamp(_NEXT_AUTO_CHECK_AT):%H:%M}")
    if _INCOMING_STATE and _INCOMING_STATE["outbox"]:
        lines.append(f"⚠️ Не доставлено (ждут связи с Telegram): {len(_INCOMING_STATE['outbox'])}")
    if _LAST_CHECK:
        lines.append("")
        lines.append(format_check_summary(_LAST_CHECK, header="Последняя проверка"))
    else:
        lines.append("\nПроверок ещё не было - нажмите «🔔 Проверить приход/расход сейчас».")
    return "\n".join(lines)


def build_test_notifications():
    """Примеры уведомлений в точности в боевом формате, но с явной пометкой."""
    today = datetime.now().strftime("%d.%m.%Y")
    sample_in = {
        "direction": "in", "amount": 12_500_000.0, "currency": "UZS", "date": today,
        "counterpart": '"PRIMER SAVDO" MChJ', "counterpart_account": "20208000100000000001",
        "purpose": "Оплата по договору №15 от 01.10.2026 за товар", "account": "20208000900000000001",
    }
    sample_out = {
        "direction": "out", "amount": 3_200_000.0, "currency": "UZS", "date": today,
        "counterpart": '"PRIMER LOGISTIC" MChJ', "counterpart_account": "20208000300000000007",
        "purpose": "Оплата за транспортные услуги по счёту №88", "account": "20208000900000000001",
    }
    account_after_in = {"account": "20208000500000000001", "balance": 4_750_000.0, "currency": "UZS"}
    account_after_out = {"account": "20208000500000000001", "balance": 4_150_000.0, "currency": "UZS"}
    op_in = {"amount": 1_250_000.0, "date": today, "counterpart": '"PRIMER MARKET" MChJ',
             "purpose": "00667 За оплату по счёту №42"}
    op_out = {"amount": 600_000.0, "date": today, "counterpart": "IP PRIMEROV",
              "purpose": "00440 Аренда склада за октябрь"}
    note = "🧪 <b>ПРИМЕР</b> - так выглядит уведомление. Это не настоящий платёж.\n\n"
    samples = [
        note + format_transaction_message("Aloqa Bank Retail", sample_in),
        note + format_balance_change_message("Hayot Bank Retail", account_after_in, 3_500_000.0, [op_in]),
    ]
    if EXPENSE_NOTIFICATIONS_ENABLED:
        samples += [
            note + format_transaction_message("Aloqa Bank Retail", sample_out),
            note + format_balance_change_message("Hayot Bank Retail", account_after_out, 4_750_000.0, [op_out]),
        ]
    return samples


def incoming_monitor_loop():
    global _NEXT_AUTO_CHECK_AT
    print_status(f"Мониторинг поступлений: проверка каждые {INCOMING_CHECK_MINUTES:g} мин")
    while True:
        started = time.time()
        try:
            run_incoming_check()
        except Exception as exc:
            print_status(f"Ошибка проверки поступлений: {exc}", ok=False)
        pause = max(30.0, INCOMING_CHECK_MINUTES * 60 - (time.time() - started))
        _NEXT_AUTO_CHECK_AT = time.time() + pause
        time.sleep(pause)


def start_incoming_monitor():
    if not INCOMING_MONITOR_ENABLED:
        print_status("Мониторинг поступлений выключен (INCOMING_MONITOR=0)", ok=False)
        return
    threading.Thread(target=incoming_monitor_loop, name="incoming-monitor", daemon=True).start()


# ---------------------------------------------------------------------------
# ЖУРНАЛ ОПЕРАЦИЙ И АНАЛИТИКА
# ---------------------------------------------------------------------------
# operations_ledger.jsonl - по строке JSON на каждую операцию (приход/расход),
# которую увидел бот: {key, ts, day, profile, bank, direction, amount,
# currency, counterpart, purpose, account, op_key}. Только дописывается;
# повреждённые строки при чтении пропускаются.
_LEDGER_LOCK = threading.Lock()
_LEDGER_KEYS = None  # ключи уже записанных строк (загружаются один раз)


def _ledger_path():
    return WORKDIR / "operations_ledger.jsonl"


def _iso_day(value):
    """'14.10.2026' / '2026-10-14...' -> '2026-10-14', иначе None."""
    text = str(value or "").strip()
    match = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", text)
    if match:
        return f"{match.group(3)}-{match.group(2)}-{match.group(1)}"
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    return match.group(0) if match else None


def _ledger_record(profile, direction, amount, currency, counterpart, purpose, account, day, record_key, op_key=None):
    return {
        "key": record_key,
        "ts": time.time(),
        "day": day or date.today().isoformat(),
        "profile": profile["key"],
        "bank": profile["title"],
        "direction": direction,
        "amount": round(float(amount), 2),
        "currency": currency or "UZS",
        "counterpart": (counterpart or "").strip() or None,
        "purpose": (purpose or "").strip() or None,
        "account": account,
        "op_key": op_key,
    }


def _balance_change_records(profile, account, direction, amount, matched):
    """Записи журнала для изменения остатка: по одной на каждую найденную
    строку списка операций, либо одна запись без контрагента."""
    if matched:
        amounts = [amount] if len(matched) == 1 else [op["amount"] for op in matched]
        return [
            _ledger_record(
                profile, direction, op_amount, account["currency"], op.get("counterpart"), op.get("purpose"),
                account["account"], _iso_day(op.get("date")), f"{profile['key']}:op:{op['key']}", op_key=op["key"],
            )
            for op, op_amount in zip(matched, amounts)
        ]
    return [_ledger_record(
        profile, direction, amount, account["currency"], None, None, account["account"], None,
        f"{profile['key']}:bal:{account['id']}:{time.time():.3f}:{amount:.2f}",
    )]


def ledger_records():
    records = []
    try:
        with open(_ledger_path(), encoding="utf-8") as ledger_file:
            for line in ledger_file:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("key"):
                    records.append(record)
    except FileNotFoundError:
        pass
    except Exception as exc:
        print_status(f"Не удалось прочитать журнал операций: {exc}", ok=False)
    return records


def _ledger_keys():
    global _LEDGER_KEYS
    if _LEDGER_KEYS is None:
        _LEDGER_KEYS = {record["key"] for record in ledger_records()}
    return _LEDGER_KEYS


def ledger_add(records):
    """Дописывает в журнал записи, которых там ещё нет. Возвращает, сколько добавлено."""
    with _LEDGER_LOCK:
        keys = _ledger_keys()
        new = []
        for record in records:
            if record["key"] not in keys:
                keys.add(record["key"])
                new.append(record)
        if not new:
            return 0
        try:
            with open(_ledger_path(), "a", encoding="utf-8") as ledger_file:
                for record in new:
                    ledger_file.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as exc:
            keys.difference_update(record["key"] for record in new)
            print_status(f"Не удалось записать журнал операций: {exc}", ok=False)
            return 0
        return len(new)


def ledger_has_key(record_key):
    with _LEDGER_LOCK:
        return record_key in _ledger_keys()


def ledger_op_keys(profile_key):
    """Строки списка операций банка, уже привязанные к изменению остатка."""
    return {r["op_key"] for r in ledger_records() if r.get("profile") == profile_key and r.get("op_key")}


REPORT_PERIODS = {
    "today": "Сегодня",
    "yesterday": "Вчера",
    "week": "7 дней",
    "month": "Этот месяц",
    "30d": "30 дней",
}
PROFILE_BY_KEY = {info["key"]: info for info in PROFILES.values()}


def _period_bounds(period, today=None):
    today = today or date.today()
    if period == "yesterday":
        day = today - timedelta(days=1)
        return day, day
    if period == "week":
        return today - timedelta(days=6), today
    if period == "month":
        return today.replace(day=1), today
    if period == "30d":
        return today - timedelta(days=29), today
    return today, today


def _previous_period(period, start, end):
    """Такой же отрезок перед текущим (для месяца - те же числа прошлого месяца)."""
    if period == "month":
        prev_end_of_month = start - timedelta(days=1)
        prev_start = prev_end_of_month.replace(day=1)
        return prev_start, min(prev_start + (end - start), prev_end_of_month)
    length = end - start
    prev_end = start - timedelta(days=1)
    return prev_end - length, prev_end


def _counterparty_key(name):
    # "ALFA" MChJ, «Alfa»  MCHJ, ALFA MChJ -> одна группа
    return re.sub(r"[\s\"'«»`.,]+", " ", str(name).upper()).strip()


def _group_counterparties(records):
    groups = {}
    for record in records:
        if not record.get("counterpart"):
            continue
        group = groups.setdefault(_counterparty_key(record["counterpart"]),
                                  {"name": record["counterpart"], "total": 0.0, "count": 0})
        group["total"] += record["amount"]
        group["count"] += 1
    return sorted(groups.values(), key=lambda g: g["total"], reverse=True)


def _pct_text(current, previous):
    if not previous:
        return "нет данных" if not current else "было 0"
    change = (current - previous) / previous * 100
    arrow = "▲" if change > 0 else "▼" if change < 0 else "="
    return f"{arrow} {abs(change):.0f}%"


def _report_currency_block(records, prev_records, currency, by_bank):
    esc = html.escape

    def money(value):
        return esc(_format_amount(value, currency))

    ins = [r for r in records if r["direction"] == "in"]
    outs = [r for r in records if r["direction"] == "out"]
    total_in = sum(r["amount"] for r in ins)
    total_out = sum(r["amount"] for r in outs)
    net = total_in - total_out
    lines = [
        (f"💰 Приход: <b>+{money(total_in)}</b> ({len(ins)} шт., в среднем {money(total_in / len(ins))})"
         if ins else "💰 Приход: нет"),
        (f"💸 Расход: <b>−{money(total_out)}</b> ({len(outs)} шт., в среднем {money(total_out / len(outs))})"
         if outs else "💸 Расход: нет"),
        f"📊 Итог: <b>{'+' if net >= 0 else '−'}{money(abs(net))}</b> - "
        + ("в плюсе" if net > 0 else "в минусе" if net < 0 else "в ноль"),
    ]
    if total_in and total_out:
        lines.append(f"Расход составил {total_out / total_in * 100:.0f}% от прихода")

    prev_in = sum(r["amount"] for r in prev_records if r["direction"] == "in")
    prev_out = sum(r["amount"] for r in prev_records if r["direction"] == "out")
    if prev_in or prev_out:
        lines.append(f"↕️ К прошлому периоду: приход {_pct_text(total_in, prev_in)}, расход {_pct_text(total_out, prev_out)}")

    for title, items, sign, who in (("Крупнейший приход", ins, "+", "от"), ("Крупнейший расход", outs, "−", "кому")):
        if items:
            top = max(items, key=lambda r: r["amount"])
            name = esc(top.get("counterpart") or "не определён")
            lines.append(f"🔝 {title}: {sign}{money(top['amount'])} - {who} {name}, {_short_day(top['day'])}")

    if by_bank:
        banks = {}
        for record in records:
            bank = banks.setdefault(record.get("bank") or record.get("profile"), [0.0, 0.0])
            bank[0 if record["direction"] == "in" else 1] += record["amount"]
        if banks:
            lines.append("\n🏦 <b>По банкам</b>:")
            for bank_title, (bank_in, bank_out) in sorted(banks.items(), key=lambda b: b[1][0] - b[1][1], reverse=True):
                bank_net = bank_in - bank_out
                lines.append(
                    f"• {esc(bank_title)}: +{money(bank_in)} / −{money(bank_out)} → "
                    f"<b>{'+' if bank_net >= 0 else '−'}{money(abs(bank_net))}</b>"
                )

    senders = _group_counterparties(ins)
    if senders:
        lines.append("\n👥 <b>Больше всех прислали</b>:")
        for place, group in enumerate(senders[:5], 1):
            lines.append(f"{place}. {esc(group['name'])} - {money(group['total'])} "
                         f"({group['count']} шт., ср. {money(group['total'] / group['count'])})")
        if len(senders) >= 3 and total_in:
            share = sum(g["total"] for g in senders[:3]) / total_in * 100
            lines.append(f"Топ-3 отправителя дали {share:.0f}% всего прихода")
        if len(senders) > 5:
            # только те, кто не попал в топ-5 выше
            lines.append("🐢 <b>Меньше всех прислали</b>:")
            for group in senders[5:][-3:][::-1]:
                lines.append(f"• {esc(group['name'])} - {money(group['total'])} ({group['count']} шт.)")

    recipients = _group_counterparties(outs)
    if recipients:
        lines.append("\n🧾 <b>Кому больше всего заплатили</b>:")
        for place, group in enumerate(recipients[:5], 1):
            lines.append(f"{place}. {esc(group['name'])} - {money(group['total'])} ({group['count']} шт.)")

    unknown = [r for r in records if not r.get("counterpart")]
    if unknown:
        lines.append(f"\n❓ Без отправителя/получателя: {len(unknown)} шт. на {money(sum(r['amount'] for r in unknown))} "
                     "(банк показал только изменение остатка)")

    days = {}
    for record in records:
        day = days.setdefault(record["day"], [0.0, 0.0])
        day[0 if record["direction"] == "in" else 1] += record["amount"]
    if len(days) > 1:
        best_in = max(days.items(), key=lambda d: d[1][0])
        best_out = max(days.items(), key=lambda d: d[1][1])
        lines.append("")
        if best_in[1][0]:
            lines.append(f"📅 Самый доходный день: {_short_day(best_in[0])} - +{money(best_in[1][0])}")
        if best_out[1][1]:
            lines.append(f"📅 Самый расходный день: {_short_day(best_out[0])} - −{money(best_out[1][1])}")
    return lines


def _short_day(iso_day):
    try:
        return datetime.strptime(iso_day, "%Y-%m-%d").strftime("%d.%m")
    except (TypeError, ValueError):
        return str(iso_day)


def build_report(period, profile_key=None, today=None):
    """Аналитика прихода/расхода за период - по всем банкам или по одному профилю."""
    start, end = _period_bounds(period, today)
    prev_start, prev_end = _previous_period(period, start, end)
    all_records = [r for r in ledger_records() if r.get("type") != "marker" and r.get("direction") in ("in", "out")]
    if profile_key:
        all_records = [r for r in all_records if r.get("profile") == profile_key]

    def between(record, first, last):
        return first.isoformat() <= str(record.get("day")) <= last.isoformat()

    records = [r for r in all_records if between(r, start, end)]
    prev_records = [r for r in all_records if between(r, prev_start, prev_end)]

    title = PROFILE_BY_KEY[profile_key]["title"] if profile_key else "все банки"
    span = f"{start:%d.%m.%Y}" if start == end else f"{start:%d.%m} – {end:%d.%m.%Y}"
    lines = [f"📈 <b>Анализ: {html.escape(title)}</b>", f"{REPORT_PERIODS[period]} ({span})"]

    if not records:
        lines.append("\nЗа этот период операций нет.")
    else:
        currencies = sorted({r.get("currency") or "UZS" for r in records}, key=lambda c: (c != "UZS", c))
        for currency in currencies:
            if len(currencies) > 1:
                lines.append(f"\n<b>— {html.escape(currency)} —</b>")
            else:
                lines.append("")
            lines += _report_currency_block(
                [r for r in records if (r.get("currency") or "UZS") == currency],
                [r for r in prev_records if (r.get("currency") or "UZS") == currency],
                currency,
                by_bank=not profile_key,
            )

    tracked_days = sorted(str(r.get("day")) for r in all_records if r.get("day"))
    if not tracked_days:
        lines.append("\nℹ️ Журнал операций пока пуст - данные появятся после первых приходов и расходов.")
    elif tracked_days[0] > start.isoformat():
        lines.append(f"\nℹ️ Учёт операций ведётся с {_short_day(tracked_days[0])}.{tracked_days[0][:4]} - "
                     "раньше этой даты данных нет.")
    return "\n".join(lines)


def build_report_keyboard(period=None, profile_key=None):
    """Выбор периода, а после отчёта - ещё и разбивка по каждому банку."""
    def period_button(code):
        target = f"report:{code}:{profile_key}" if profile_key else f"report:{code}"
        mark = "✓ " if code == period else ""
        return {"text": mark + REPORT_PERIODS[code], "callback_data": target}

    rows = [
        [period_button("today"), period_button("yesterday")],
        [period_button("week"), period_button("month"), period_button("30d")],
    ]
    if period:
        bank_buttons = [
            {"text": ("✓ " if info["key"] == profile_key else "") + info["title"].replace(" Bank", ""),
             "callback_data": f"report:{period}:{info['key']}"}
            for info in PROFILES.values()
        ]
        rows += [bank_buttons[i:i + 2] for i in range(0, len(bank_buttons), 2)]
        rows.append([{"text": ("✓ " if not profile_key else "") + "🌐 Все банки", "callback_data": f"report:{period}"}])
    return {"inline_keyboard": rows}


def _help_text():
    text = (
        f"Нажмите на значок меню (☰/\"/\") рядом с полем ввода и выберите банк, "
        f"нажмите кнопку ниже, или отправьте 1-{len(PROFILES)}."
    )
    if INCOMING_MONITOR_ENABLED:
        text += (f"\n\n🔔 О новых операциях ({_monitor_scope_text()}) бот пишет сам "
                 f"(проверка каждые {INCOMING_CHECK_MINUTES:g} мин).")
    text += (
        "\n\n🔔 /incoming - проверить приход/расход прямо сейчас"
        "\n📊 /status - статус мониторинга (без входа в банки)"
        "\n🧪 /test - примеры уведомлений"
        "\n📈 /report - анализ: сколько пришло и ушло, итог, кто больше/меньше присылает"
    )
    return text


# Запросы, которые сейчас выполняются: (chat_id, что запрошено). Повторное
# нажатие той же кнопки, пока первый запрос ещё идёт, не запускает второй
# вход в банк, а просто сообщает, что ответ уже готовится.
_INFLIGHT_REQUESTS = set()
_INFLIGHT_LOCK = threading.Lock()


def _start_request(chat_id, request_key):
    with _INFLIGHT_LOCK:
        if (chat_id, request_key) in _INFLIGHT_REQUESTS:
            send_message(chat_id, "⏳ Этот запрос уже выполняется - ответ придёт сюда, как только банк ответит.")
            return False
        _INFLIGHT_REQUESTS.add((chat_id, request_key))
        return True


def _finish_request(chat_id, request_key):
    with _INFLIGHT_LOCK:
        _INFLIGHT_REQUESTS.discard((chat_id, request_key))


def _run_incoming_request(chat_id):
    """Кнопка "Проверить поступления сейчас". Если проверка уже идёт (фоновая
    или с другой кнопки) - не запускаем вторую, а дожидаемся её итога."""
    if not _start_request(chat_id, "incoming"):
        return
    try:
        already_running = _INCOMING_CHECK_LOCK.locked()
        loading = send_message(
            chat_id,
            "⏳ Проверка уже идёт - дождусь её и пришлю итог..." if already_running
            else "⏳ Проверяю приход и расход во всех банках...",
        )
        loading_message_id = (loading.get("result") or {}).get("message_id")
        if already_running:
            with _INCOMING_CHECK_LOCK:
                summary = _LAST_CHECK
        else:
            summary = run_incoming_check()
        text = format_check_summary(summary) if summary else "⚠️ Проверка не завершилась, смотрите лог бота."
        send_result(chat_id, text, loading_message_id)
    finally:
        _finish_request(chat_id, "incoming")


def _run_balance_request(chat_id, target):
    """target - номер профиля из PROFILES или "all"."""
    if not _start_request(chat_id, target):
        return

    try:
        title = "все банки" if target == "all" else PROFILES[target]["title"]
        loading = send_message(chat_id, f"⏳ Собираю данные: {html.escape(title)}...")
        loading_message_id = (loading.get("result") or {}).get("message_id")

        if target == "all":
            text = build_all_profiles_message()
        else:
            result = run_profile(PROFILES[target])
            text = get_profile_summary(result["profile"], result["balance"], result["error"], result.get("fetched_at"))
        send_result(chat_id, text, loading_message_id)
    finally:
        _finish_request(chat_id, target)


def _handle_report_request(chat_id, text, command, edit_message_id=None):
    """
    /report [период] или кнопки "report:<период>[:<профиль>]". Отчёт
    считается из журнала операций - в банки не заходит, отвечает сразу.
    Нажатие кнопки под отчётом меняет это же сообщение, а не шлёт новое.
    """
    if command == "report":
        parts = ["report"] + text.split()[1:2]
    else:
        parts = text.split(":")
    period = parts[1] if len(parts) > 1 else None
    profile_key = parts[2] if len(parts) > 2 else None

    if period in (None, "menu"):
        body = "📈 <b>Анализ прихода и расхода</b>\nВыберите период:"
        keyboard = build_report_keyboard()
    elif period not in REPORT_PERIODS or (profile_key and profile_key not in PROFILE_BY_KEY):
        send_message(chat_id, "⚠️ Неверный период. Доступно: " + ", ".join(REPORT_PERIODS), reply_markup=build_report_keyboard())
        return
    else:
        body = build_report(period, profile_key)
        keyboard = build_report_keyboard(period, profile_key)

    if edit_message_id and len(body) <= TELEGRAM_MESSAGE_LIMIT:
        edited = telegram_request("editMessageText", {
            "chat_id": chat_id, "message_id": edit_message_id, "text": body,
            "parse_mode": "HTML", "reply_markup": keyboard,
        })
        if edited.get("ok") or "not modified" in str(edited.get("description", "")):
            return
    send_message(chat_id, body, reply_markup=keyboard)


def handle_update(update):
    message = update.get("message") or {}
    callback_query = update.get("callback_query") or {}
    chat_id = None
    text = ""

    if callback_query:
        chat_id = (callback_query.get("message") or {}).get("chat", {}).get("id")
        text = callback_query.get("data") or ""
    elif message:
        chat_id = (message.get("chat") or {}).get("id")
        text = (message.get("text") or "").strip()

    if not chat_id:
        return

    if TELEGRAM_ALLOWED_CHAT_IDS and chat_id not in TELEGRAM_ALLOWED_CHAT_IDS:
        print_status(f"Отклонён запрос от chat_id={chat_id}", ok=False)
        return

    command = _parse_command(text)

    if command == "start" or text == "start":
        send_message(chat_id, "Выберите банк для проверки баланса:", reply_markup=build_keyboard())
        return
    if command == "help" or text == "help":
        send_message(chat_id, _help_text(), reply_markup=build_keyboard())
        return
    if command == "incoming" or text == "incoming:check":
        _run_incoming_request(chat_id)
        return
    if command == "status" or text == "incoming:status":
        send_message(chat_id, format_monitor_status())
        return
    if command == "test" or text == "incoming:test":
        for sample in build_test_notifications():
            send_message(chat_id, sample)
        return
    if command == "report" or text.startswith("report:"):
        callback_message_id = (callback_query.get("message") or {}).get("message_id") if callback_query else None
        _handle_report_request(chat_id, text, command, callback_message_id)
        return

    target = None
    if text.startswith("profile:"):
        target = text.split(":", 1)[1]
    elif command in TELEGRAM_COMMAND_TO_PROFILE_NUM:
        target = TELEGRAM_COMMAND_TO_PROFILE_NUM[command]
    elif text in PROFILES:
        target = text

    if target is None:
        send_message(chat_id, "Выберите банк через меню (☰) или кнопки ниже:", reply_markup=build_keyboard())
        return
    if target != "all" and target not in PROFILES:
        send_message(chat_id, "⚠️ Неверный выбор", reply_markup=build_keyboard())
        return

    _run_balance_request(chat_id, target)


def _handle_update_safe(update):
    # Любая ошибка при обработке одного обновления не должна ронять бота.
    try:
        handle_update(update)
    except Exception as exc:
        print_status(f"Ошибка обработки обновления Telegram: {exc}", ok=False)


def start_telegram_bot():
    print_status("Telegram bot started")
    setup_telegram_menu()
    offset = 0
    # Каждое обновление обрабатывается в своём потоке: раньше, пока шёл,
    # например, "Все банки сразу" (до минуты), бот не реагировал ни на что
    # другое. Одновременных входов в один и тот же банк всё равно не будет -
    # см. _PROFILE_LOCKS.
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="telegram") as executor:
        while True:
            data = telegram_request(
                "getUpdates",
                {"timeout": 30, "offset": offset, "allowed_updates": ["message", "callback_query"]},
                timeout=45,
            )
            if not data.get("ok"):
                if data.get("error_code") == 409:
                    print_status(
                        "Telegram: этот бот уже запущен в другом месте (409 Conflict) - "
                        "остановите лишнюю копию (вторая служба/задача планировщика/окно консоли).",
                        ok=False,
                    )
                elif data.get("error_code") == 401:
                    print_status("Telegram: неверный токен бота (401) - проверьте TELEGRAM_BOT_TOKEN.", ok=False)
                else:
                    print_status(f"Telegram API error: {data.get('description') or data}", ok=False)
                time.sleep(5)
                continue

            for update in data.get("result") or []:
                offset = max(offset, update.get("update_id", 0) + 1)
                callback_query = update.get("callback_query")
                if callback_query and callback_query.get("id"):
                    # Сразу убирает "часики" на нажатой кнопке - иначе Telegram
                    # крутит их, пока бот не ответит, и кажется, что бот завис.
                    telegram_request("answerCallbackQuery", {"callback_query_id": callback_query["id"]})
                executor.submit(_handle_update_safe, update)


def main():
    if len(sys.argv) > 1:
        arg = sys.argv[1].strip().lower()
        if arg in {"bot", "telegram", "--bot"}:
            # Доп. страховка на случай непредвиденной ошибки, которая всё же
            # выберется наружу из start_telegram_bot() - раньше это молча
            # убивало процесс бота (как было видно из логов: приходилось
            # руками перезапускать "python3 bank.py bot" после каждого
            # падения). Теперь процесс сам перезапускает цикл через 5 секунд.
            start_incoming_monitor()
            while True:
                try:
                    start_telegram_bot()
                except Exception as exc:
                    print_status(f"Бот неожиданно завершился, перезапуск через 5 секунд: {exc}", ok=False)
                    time.sleep(5)
            return
        if arg == "all":
            results = run_profiles_parallel([PROFILES[key] for key in PROFILES])
            total_line = format_total_line(compute_total(results))
            if total_line:
                print("\n" + total_line)
            return
        if arg == "report":
            # python bank.py report [today|yesterday|week|month|30d] [профиль]
            period = sys.argv[2].strip().lower() if len(sys.argv) > 2 else "today"
            profile_key = sys.argv[3].strip().lower() if len(sys.argv) > 3 else None
            if period not in REPORT_PERIODS or (profile_key and profile_key not in PROFILE_BY_KEY):
                print(f"Период: {', '.join(REPORT_PERIODS)}; профиль: {', '.join(PROFILE_BY_KEY)}")
                return
            print(html.unescape(re.sub(r"</?b>", "", build_report(period, profile_key))))
            return
        if arg == "incoming":
            # Разовая проверка поступлений (то же, что делает бот в фоне) -
            # удобно проверить на сервере, не дожидаясь интервала.
            summary = run_incoming_check()
            print("\n" + html.unescape(re.sub(r"</?b>", "", format_check_summary(summary))))
            return
        profile = choose_profile(arg)
    else:
        profile = choose_profile()

    # run_profile() уже печатает причину ошибки сам (через print_status) на
    # каждом пути отказа - повторный print_status здесь только дублировал
    # то же сообщение вторым разом.
    run_profile(profile)


if __name__ == "__main__":
    main()