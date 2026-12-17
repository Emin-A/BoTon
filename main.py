"""Точка входа BoTon: дежурный режим.
Проверяет таблицу каждые 5 минут. Если врачей нет — ОДНО письмо заведующему
за день, дальше молча ждёт. Как только врачи появились — рассылка и выход.
Журнал BoTon_Log сам себе добавляет место, ручное обслуживание не нужно.
"""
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

try:
    from report import send_morning_status
except ImportError:
    send_morning_status = None
    print("ℹ️ В report.py нет send_morning_status — утренние статусы отключены")

CHECK_INTERVAL_MINUTES = 5      # как часто проверять таблицу
MAX_WATCH_MINUTES = 350         # сколько живёт одно дежурство (лимит GitHub 6 ч)

CHECK_INTERVAL_SECONDS = CHECK_INTERVAL_MINUTES * 60
MAX_WATCH_SECONDS = MAX_WATCH_MINUTES * 60

# ============================================================
# A + B: ЖУРНАЛ САМ СЕБЕ ГОТОВИТ МЕСТО
# ============================================================
LOG_MIN_FREE_ROWS = 500     # если свободно меньше — расширяем
LOG_ROWS_CHUNK = 5000       # сколько строк добавляем за раз
LOG_NEEDED_COLS = 10        # журнал использует только A..J (10 колонок)


def ensure_log_capacity(log_sheet):
    """Гарантирует место в журнале перед записью.
    B: сжимает лишние колонки (данные только в A..J).
    A: добавляет строки, если свободного места мало.
    Ничего не удаляет — вся история сохраняется.
    """
    try:
        total_rows = int(log_sheet.row_count)
        total_cols = int(log_sheet.col_count)
    except Exception as exc:
        print(f"⚠️ Не удалось узнать размер журнала: {exc}")
        return

    # --- B: сжимаем колонки, если правее J ничего нет ---
    if total_cols > LOG_NEEDED_COLS:
        try:
            values = log_sheet.get_all_values()
            used_cols = max((len(r) for r in values), default=0)
            if used_cols <= LOG_NEEDED_COLS:
                log_sheet.resize(cols=LOG_NEEDED_COLS)
                total_cols = LOG_NEEDED_COLS
                print(f"📐 Журнал: колонки {total_cols if False else ''}"
                      f"сжаты до {LOG_NEEDED_COLS} (данные только в A–J)")
            else:
                print(f"ℹ️ Журнал: правее J есть данные ({used_cols} колонок) "
                      f"— колонки не трогаю")
        except Exception as exc:
            print(f"⚠️ Не удалось сжать колонки журнала: {exc}")

    # --- A: добавляем строки, если места мало ---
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


def notify(target_date, log_sheet, code, sheet_name="", stats=None, rows_count=None):
    """Статус заведующему. Защита от повторов — внутри report.py (1 раз в день)."""
    if send_morning_status is None:
        return
    try:
        send_morning_status(target_date, log_sheet, code, sheet_name, stats, rows_count)
    except Exception as exc:
        print(f"⚠️ Не удалось отправить статус '{code}': {exc}")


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

    # A + B: готовим место в журнале ДО любой записи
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


def should_stop(result):
    """Продолжать проверки или завершить дежурство."""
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
    print(f"   Письмо заведующему о проблеме — строго ОДИН раз в день")

    cycle = 0
    while True:
        now = now_moscow()

        if now >= deadline:
            print("\n⏹️ Дежурство окончено: вышло время запуска.")
            return

        if now.hour >= ASSIGNMENT_HOUR_END:
            print(f"\n⏹️ Окно рассылки закрыто ({now.strftime('%H:%M')} МСК). Выход.")
            return

        if now.hour < ASSIGNMENT_HOUR_START:
            print(f"⏳ Сейчас {now.strftime('%H:%M')} МСК — рано. "
                  f"Жду {ASSIGNMENT_HOUR_START:02d}:00.")
            sleep(min(CHECK_INTERVAL_SECONDS,
                      max(1, int((deadline - now).total_seconds()))))
            continue

        cycle += 1
        result = None
        try:
            result = run_once(cycle)
        except Exception as exc:
            print(f"❌ Ошибка проверки №{cycle}: {exc}")
            print(f"   Повторю через {CHECK_INTERVAL_MINUTES} минут.")

        stop, reason = should_stop(result)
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
