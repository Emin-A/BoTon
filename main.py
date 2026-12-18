"""Точка входа BoTon: дежурный режим с ЦЕПОЧКОЙ самозапуска.
Проверяет таблицу каждые 5 минут. Перед выходом по лимиту времени сам
запускает следующее дежурство — покрытие дня не зависит от капризов расписания.
Журнал BoTon_Log сам себе добавляет место. При сбое — честная причина в логе
и письмо заведующему с текстом ошибки.
"""
import os
import json
import inspect
import urllib.request
from time import sleep
from datetime import timedelta
import gspread
from google.oauth2.service_account import Credentials
from config import (
    TASKS_SPREADSHEET_ID,
    TASKS_SHEET_DATE_FORMAT,
    TASKS_SHEET_NAME_FALLBACK,
    DOCTORS_SPREADSHEET_ID,
    DOCTORS_SHEET_NAME,
    LOG_SPREADSHEET_ID,
    SCOPES,
    SERVICE_ACCOUNT_FILE,
    ASSIGNMENT_HOUR_START,
    ASSIGNMENT_HOUR_END,
)
from tasks import load_task_rows, print_stats
from sender import send_today_assignments
from doctors import load_doctors
from log_store import ensure_log_sheet
from report import send_summary_report
from utils import now_moscow

# Утренний статус: если report.py обновлён — умеем передавать текст ошибки.
send_morning_status = None
_STATUS_SUPPORTS_DETAIL = False
try:
    from report import send_morning_status as _sms
    send_morning_status = _sms
    _STATUS_SUPPORTS_DETAIL = "detail" in inspect.signature(_sms).parameters
except ImportError:
    print("ℹ️ В report.py нет send_morning_status — уведомления отключены")

CHECK_INTERVAL_MINUTES = 5      # как часто проверять таблицу
MAX_WATCH_MINUTES = 350         # лимит одного дежурства (GitHub убивает job на 6 ч)

CHECK_INTERVAL_SECONDS = CHECK_INTERVAL_MINUTES * 60
MAX_WATCH_SECONDS = MAX_WATCH_MINUTES * 60

# ============================================================
# ЖУРНАЛ САМ СЕБЕ ГОТОВИТ МЕСТО
# ============================================================
LOG_MIN_FREE_ROWS = 500     # если свободно меньше — расширяем
LOG_ROWS_CHUNK = 5000       # сколько строк добавляем за раз
LOG_NEEDED_COLS = 10        # журнал использует только A..J

# ============================================================
# ЦЕПОЧКА САМОЗАПУСКА
# ============================================================
DISPATCH_TOKEN = os.environ.get("BOTON_DISPATCH_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
REF = os.environ.get("GITHUB_REF_NAME", "main")
WORKFLOW_FILE = os.environ.get("BOTON_WORKFLOW_FILE", "bot.yml")


def dispatch_next_duty(reason):
    """Запускает следующее дежурство через GitHub API.
    Без токена — молча пропускает, работает только расписание."""
    if not DISPATCH_TOKEN or not REPO:
        print("ℹ️ BOTON_DISPATCH_TOKEN не задан — цепочка выключена, "
              "следующее дежурство только по расписанию")
        return False
    url = (f"https://api.github.com/repos/{REPO}"
           f"/actions/workflows/{WORKFLOW_FILE}/dispatches")
    body = json.dumps({"ref": REF}).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "Authorization": f"Bearer {DISPATCH_TOKEN}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "BoTon",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            if resp.status in (201, 204):
                print(f"🔄 ЗАПУЩЕНО СЛЕДУЮЩЕЕ ДЕЖУРСТВО ({reason})")
                return True
            print(f"⚠️ GitHub ответил {resp.status} на самозапуск")
    except Exception as exc:
        print(f"⚠️ Не удалось запустить следующее дежурство: {exc}")
    return False


def ensure_log_capacity(log_sheet):
    """Гарантирует место в журнале перед записью.
    Сжимает лишние колонки (данные только в A..J) и добавляет строки.
    Ничего не удаляет — вся история сохраняется.
    """
    try:
        total_rows = int(log_sheet.row_count)
        total_cols = int(log_sheet.col_count)
    except Exception as exc:
        print(f"⚠️ Не удалось узнать размер журнала: {exc}")
        return

    if total_cols > LOG_NEEDED_COLS:
        try:
            values = log_sheet.get_all_values()
            used_cols = max((len(r) for r in values), default=0)
            if used_cols <= LOG_NEEDED_COLS:
                log_sheet.resize(cols=LOG_NEEDED_COLS)
                print(f"📐 Журнал: колонки {total_cols} → {LOG_NEEDED_COLS} "
                      f"(данные только в A–J)")
                total_cols = LOG_NEEDED_COLS
            else:
                print(f"ℹ️ Журнал: правее J есть данные ({used_cols} колонок) "
                      f"— колонки не трогаю")
        except Exception as exc:
            print(f"⚠️ Не удалось сжать колонки журнала: {exc}")

    try:
        used_rows = len(log_sheet.col_values(1))
    except Exception as exc:
        print(f"⚠️ Не удалось посчитать строки журнала: {exc}")
        return

    free = total_rows - used_rows
    if free < LOG_MIN_FREE_ROWS:
        try:
            log_sheet.add_rows(LOG_ROWS_CHUNK)
            print(f"➕ Журнал: свободно было {free} строк → добавил {LOG_ROWS_CHUNK}. "
                  f"Теперь {total_rows + LOG_ROWS_CHUNK} строк")
        except Exception as exc:
            print(f"❌ Не удалось добавить строки в журнал: {exc}")
    else:
        print(f"Журнал: свободно {free} строк — места достаточно")


def make_client():
    creds = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPES)
    return gspread.authorize(creds)


def get_tasks_sheet_by_date(spreadsheet, target_date):
    """Вкладка с именем-датой → fallback → (None, None)."""
    sheet_name = target_date.strftime(TASKS_SHEET_DATE_FORMAT)
    try:
        sheet = spreadsheet.worksheet(sheet_name)
        print(f"✅ Открыта вкладка: {sheet_name}")
        return sheet, sheet_name
    except gspread.WorksheetNotFound:
        print(f"⚠️ Вкладка '{sheet_name}' не найдена. Пробуем '{TASKS_SHEET_NAME_FALLBACK}'")
        try:
            sheet = spreadsheet.worksheet(TASKS_SHEET_NAME_FALLBACK)
            return sheet, TASKS_SHEET_NAME_FALLBACK
        except gspread.WorksheetNotFound:
            print(f"❌ Fallback-вкладка '{TASKS_SHEET_NAME_FALLBACK}' тоже не найдена!")
            return None, None


def classify_error(text):
    """По тексту ошибки выбирает честный код причины."""
    t = (text or "").lower()
    if ("exceeds grid limits" in t or "apierror" in t or "worksheet" in t
            or "spreadsheet" in t or "quota" in t or "permission" in t):
        return "SHEET_ERROR"
    if "smtp" in t or "authentication" in t or "smtplib" in t:
        return "ERROR"
    return "CRASH"


def notify(target_date, log_sheet, code, sheet_name="", stats=None,
           rows_count=None, detail=None):
    """Уведомление заведующему. Защита от повторов — внутри report.py."""
    if send_morning_status is None:
        return
    try:
        if _STATUS_SUPPORTS_DETAIL:
            send_morning_status(target_date, log_sheet, code, sheet_name,
                                stats, rows_count, detail)
        else:
            send_morning_status(target_date, log_sheet, code, sheet_name,
                                stats, rows_count)
    except Exception as exc:
        print(f"⚠️ Не удалось отправить уведомление '{code}': {exc}")


def notify_crash(target_date, error_text):
    """Письмо заведующему о сбое. Журнал открываем отдельно:
    сбой мог случиться раньше, чем мы его получили."""
    if send_morning_status is None:
        return
    code = classify_error(error_text)
    try:
        gc = make_client()
        log_spreadsheet = gc.open_by_key(LOG_SPREADSHEET_ID)
        log_sheet = ensure_log_sheet(log_spreadsheet)
    except Exception as exc:
        print(f"⚠️ Журнал недоступен, письмо о сбое не отправить: {exc}")
        return
    print(f"📩 Сообщаю заведующему о сбое (код {code})")
    notify(target_date, log_sheet, code, "", None, None, error_text)


def run_once(cycle):
    """Одна проверка таблицы. Возвращает результат рассылки или None."""
    target_date = now_moscow().date()
    print(f"\n{'=' * 60}")
    print(f"ПРОВЕРКА №{cycle} | {now_moscow().strftime('%H:%M:%S')} МСК | "
          f"дата заданий {target_date.strftime('%d.%m.%Y')}")
    print("=" * 60)

    gc = make_client()

    log_spreadsheet = gc.open_by_key(LOG_SPREADSHEET_ID)
    log_sheet = ensure_log_sheet(log_spreadsheet)
    ensure_log_capacity(log_sheet)

    tasks_spreadsheet = gc.open_by_key(TASKS_SPREADSHEET_ID)
    tasks_sheet, used_sheet_name = get_tasks_sheet_by_date(tasks_spreadsheet, target_date)
    if tasks_sheet is None:
        notify(target_date, log_sheet, "NO_SHEET", "")
        return None

    doctors_spreadsheet = gc.open_by_key(DOCTORS_SPREADSHEET_ID)
    doctors_sheet = doctors_spreadsheet.worksheet(DOCTORS_SHEET_NAME)
    doctors = load_doctors(doctors_sheet)
    print(f"👨‍⚕️ Загружено врачей: {len(doctors)}")
    if not doctors:
        notify(target_date, log_sheet, "NO_DOCTORS", used_sheet_name)
        return None

    rows, stats, cols = load_task_rows(tasks_sheet, target_date)
    print_stats(stats)
    rows_count = len(rows)

    if not rows:
        print(f"⚠️ Данных на сегодня нет. Проверю снова через {CHECK_INTERVAL_MINUTES} мин.")
        notify(target_date, log_sheet, "NO_DATA", used_sheet_name, None, rows_count)
        return None

    result = send_today_assignments(tasks_sheet, log_sheet, doctors, rows, target_date, cols)
    print(f"\n🏁 Результат: {result}")

    if result.get("doctors", 0) > 0:
        send_summary_report(target_date, result, used_sheet_name)
        return result

    if result.get("errors", 0) > 0:
        notify(target_date, log_sheet, "ERROR", used_sheet_name, result, rows_count)
    elif result.get("not_found", 0) > 0:
        notify(target_date, log_sheet, "NOT_FOUND", used_sheet_name, result, rows_count)
    elif result.get("skipped", 0) == 0:
        notify(target_date, log_sheet, "NO_DATA", used_sheet_name, result, rows_count)

    return result


def should_stop(result, error_text=None):
    """Продолжать проверки или завершить дежурство.
    Сбой и отсутствие данных — разные причины, не путаем."""
    if error_text:
        short = error_text if len(error_text) <= 160 else error_text[:160] + "…"
        return False, f"СБОЙ ПРОВЕРКИ: {short}"

    if result is None:
        return False, "данных для рассылки пока нет"

    doctors = result.get("doctors", 0)
    errors = result.get("errors", 0)
    skipped = result.get("skipped", 0)
    not_found = result.get("not_found", 0)

    if errors > 0:
        return False, f"ошибок отправки: {errors} — повторю попытку"

    if doctors > 0:
        extra = f", не найдено в базе врачей: {not_found}" if not_found else ""
        return True, f"РАССЫЛКА ВЫПОЛНЕНА: писем отправлено {doctors}{extra}"

    if skipped > 0 and not_found == 0:
        return True, f"ВСЁ УЖЕ ОТПРАВЛЕНО РАНЕЕ ({skipped}) — повторно не отправляем"

    return False, "врачи пока не найдены — жду, письмо заведующему уже отправлено"


def main():
    started = now_moscow()
    deadline = started + timedelta(seconds=MAX_WATCH_SECONDS)
    print(f"🟢 ДЕЖУРСТВО НАЧАТО {started.strftime('%d.%m.%Y %H:%M')} МСК")
    print(f"   Окно рассылки: {ASSIGNMENT_HOUR_START:02d}:00–{ASSIGNMENT_HOUR_END:02d}:00 МСК")
    print(f"   Проверка таблицы каждые {CHECK_INTERVAL_MINUTES} минут")
    print(f"   Дежурство максимум до: {deadline.strftime('%H:%M')} МСК")
    print(f"   Журнал: место проверяется и добавляется автоматически")
    print(f"   Перед выходом по времени запущу следующее дежурство")
    print(f"   При сбое проверки в письме будет настоящий текст ошибки")

    cycle = 0
    while True:
        now = now_moscow()

        # Лимит времени: передаём эстафету, если день ещё не кончился
        if now >= deadline:
            print("\n⏹️ Дежурство окончено: вышло время запуска.")
            if now.hour < ASSIGNMENT_HOUR_END:
                dispatch_next_duty("лимит времени, окно ещё открыто")
            else:
                print("   Окно уже закрыто — цепочку не продолжаю.")
            return

        # Окно закрылось — цепочка останавливается до утра
        if now.hour >= ASSIGNMENT_HOUR_END:
            print(f"\n⏹️ Окно рассылки закрыто ({now.strftime('%H:%M')} МСК). Выход.")
            return

        # Рано утром — ждём открытия окна, потом работаем и передадим эстафету
        if now.hour < ASSIGNMENT_HOUR_START:
            print(f"⏳ Сейчас {now.strftime('%H:%M')} МСК — рано. "
                  f"Жду {ASSIGNMENT_HOUR_START:02d}:00.")
            sleep(min(CHECK_INTERVAL_SECONDS,
                      max(1, int((deadline - now).total_seconds()))))
            continue

        cycle += 1
        result = None
        error_text = None
        try:
            result = run_once(cycle)
        except Exception as exc:
            error_text = str(exc)
            print(f"❌ Ошибка проверки №{cycle}: {exc}")
            print(f"   Повторю через {CHECK_INTERVAL_MINUTES} минут.")
            notify_crash(now_moscow().date(), error_text)

        stop, reason = should_stop(result, error_text)
        if stop:
            print(f"\n{'=' * 60}")
            print(f"✅ {reason}")
            print(f"   Дежурство завершено. Таблицу больше не проверяю.")
            print(f"{'=' * 60}")
            return

        left = int((deadline - now_moscow()).total_seconds())
        if left <= 0:
            continue
        pause = min(CHECK_INTERVAL_SECONDS, left)
        print(f"\n💤 {reason}. Следующая проверка через {pause // 60} мин "
              f"(дежурство ещё {left // 60} мин)")
        sleep(pause)


if __name__ == "__main__":
    main()
