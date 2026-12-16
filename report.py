"""Отчёт заведующему после рассылки + утренний статус (СТРОГО 1 раз в день)."""
import gspread
from config import *
from utils import now_moscow
from mailer import send_email

# Отдельный лист для отметок об утренних статусах.
# Не зависит от log_store.py — формат полностью под нашим контролем.
STATUS_SHEET_NAME = "BoTon_Status"
STATUS_HEADERS = ["Дата", "Код причины", "Время МСК", "Кому отправлено"]

# Защита внутри одного запуска: если лист недоступен, всё равно не спамим.
_notified_dates = set()

# code: (заголовок, что случилось, что делать)
STATUS_INFO = {
    "NO_DATA": (
        "В ТАБЛИЦЕ ЗАДАНИЙ НЕТ ДАННЫХ НА СЕГОДНЯ",
        "Строк на сегодняшнюю дату не найдено: вкладка пустая, "
        "или в строках нет ни одного задания.",
        "Заполните вкладку с сегодняшней датой в таблице заданий. "
        "Бот подхватит данные сам при следующей проверке.",
    ),
    "NO_SHEET": (
        "НЕ НАЙДЕНА ВКЛАДКА С СЕГОДНЯШНЕЙ ДАТОЙ",
        "В таблице заданий нет вкладки с именем ДД.ММ.ГГГГ "
        "и нет резервной вкладки.",
        "Создайте вкладку с сегодняшней датой (например, 16.12.2026) "
        "и заполните её.",
    ),
    "NO_DOCTORS": (
        "БАЗА ВРАЧЕЙ ПУСТА",
        "В листе «Врачи» нет ни одной строки с ФИО.",
        "Заполните лист «Врачи»: ФИО, Email, Филиал.",
    ),
    "NOT_FOUND": (
        "ВРАЧИ ИЗ ЗАДАНИЙ НЕ НАЙДЕНЫ В БАЗЕ ВРАЧЕЙ",
        "ФИО из таблицы заданий не совпали ни с одним ФИО в листе «Врачи».",
        "Сверьте написание ФИО в обеих таблицах. Достаточно фамилии и "
        "инициалов: «Иванов И.И.» найдёт «Иванов Иван Иванович».",
    ),
    "ERROR": (
        "ОШИБКА ОТПРАВКИ ПИСЕМ (SMTP)",
        "Письма не ушли из-за ошибки почтового сервера. "
        "Текст ошибки записан в журнал BoTon_Log и в лог запуска.",
        "Проверьте секреты SMTP_HOST / SMTP_USER / SMTP_PASSWORD "
        "и лог запуска в GitHub Actions.",
    ),
}


def _status_recipients():
    """Заведующий + резервные адреса, без повторов."""
    addrs = []
    for a in [REPORT_EMAIL] + list(RESERVE_EMAILS):
        a = (a or "").strip()
        if a and a not in addrs:
            addrs.append(a)
    return addrs


def _get_status_sheet(log_sheet):
    """Открывает (или создаёт) лист отметок об утренних статусах."""
    ss = log_sheet.spreadsheet
    try:
        return ss.worksheet(STATUS_SHEET_NAME)
    except gspread.WorksheetNotFound:
        ws = ss.add_worksheet(title=STATUS_SHEET_NAME, rows=5000, cols=4)
        ws.append_row(STATUS_HEADERS, value_input_option="RAW")
        print(f"Создан лист отметок: {STATUS_SHEET_NAME}")
        return ws


def _status_already_sent(ws, date_str):
    """Было ли уже письмо за эту дату (любая причина)."""
    values = ws.get_all_values()
    for row in values[1:]:
        if row and str(row[0]).strip() == date_str:
            return True
    return False


def send_morning_status(target_date, log_sheet, code, sheet_name="",
                        stats=None, rows_count=None):
    """Утренний статус заведующему: рассылка не ушла и почему.
    СТРОГО ОДИН РАЗ В ДЕНЬ, независимо от причины."""
    date_str = target_date.strftime("%d.%m.%Y")

    # --- защита 1: память внутри запуска ---
    if date_str in _notified_dates and not FORCE_RESEND:
        print(f"Статус за {date_str} уже отправлялся в этом запуске — пропускаю")
        return False

    # --- защита 2: отметка в листе BoTon_Status ---
    ws = None
    try:
        ws = _get_status_sheet(log_sheet)
    except Exception as exc:
        print(f"⚠️ Лист {STATUS_SHEET_NAME} недоступен: {exc}")

    if ws is not None and not FORCE_RESEND:
        try:
            if _status_already_sent(ws, date_str):
                _notified_dates.add(date_str)
                print(f"Статус за {date_str} уже отправлялся сегодня — пропускаю")
                return False
        except Exception as exc:
            print(f"⚠️ Не удалось прочитать отметки статусов: {exc}")

    recipients = _status_recipients()
    if not recipients:
        print("❌ Не заданы адреса для статуса (REPORT_EMAIL / RESERVE_EMAILS)")
        return False

    title, what, todo = STATUS_INFO.get(
        code, ("СТАТУС РАССЫЛКИ", "См. журнал BoTon_Log.", "Проверьте лог запуска.")
    )
    stats = stats or {}
    test_mark = " (ТЕСТОВЫЙ ПРОГОН)" if TEST_TO_RESERVE else ""

    # --- РЕЗЕРВИРУЕМ отметку ДО отправки: спама не будет даже при сбое ---
    _notified_dates.add(date_str)
    if ws is not None:
        try:
            ws.append_row(
                [date_str, code, now_moscow().strftime("%d.%m.%Y %H:%M"),
                 ",".join(recipients)],
                value_input_option="RAW",
            )
        except Exception as exc:
            print(f"⚠️ Не удалось записать отметку статуса: {exc}")

    rows_line = (f"  Строк с заданиями в таблице: .... {rows_count}\n"
                 if rows_count is not None else "")

    body = (
        f"УТРЕННИЙ СТАТУС РАССЫЛКИ BoTon v{VERSION}{test_mark}\n"
        f"Дата заданий: {date_str}\n"
        f"Время проверки: {now_moscow().strftime('%d.%m.%Y %H:%M')} МСК\n"
        f"{'=' * 50}\n\n"
        f"РЕЗУЛЬТАТ: РАССЫЛКА ВРАЧАМ НЕ ОТПРАВЛЕНА\n\n"
        f"ПРИЧИНА: {title}\n\n"
        f"ЧТО ПРОИЗОШЛО:\n  {what}\n\n"
        f"ЧТО ДЕЛАТЬ:\n  {todo}\n\n"
        f"ИСТОЧНИК ДАННЫХ:\n"
        f"  Вкладка: {sheet_name or 'НЕ НАЙДЕНА'}\n\n"
        f"ЦИФРЫ ЭТОЙ ПРОВЕРКИ:\n"
        f"{rows_line}"
        f"  Врач не найден в базе: .......... {stats.get('not_found', 0)}\n"
        f"  Пропущено (уже отправлено): ..... {stats.get('skipped', 0)}\n"
        f"  Ошибок отправки: ................ {stats.get('errors', 0)}\n\n"
        f"{'=' * 50}\n"
        f"Бот проверяет таблицу каждые 5 минут\n"
        f"с {ASSIGNMENT_HOUR_START:02d}:00 до {ASSIGNMENT_HOUR_END:02d}:00 МСК.\n"
        f"Как только врачи будут найдены — рассылка уйдёт автоматически,\n"
        f"и вам придёт обычный отчёт об отправке.\n\n"
        f"Это уведомление приходит ОДИН раз в день.\n"
        f"Повторно сегодня не придёт."
    )

    subject = f"[BoTon] Рассылка за {date_str} — НЕ ОТПРАВЛЕНА{test_mark}"

    ok = False
    for addr in recipients:
        try:
            send_email(addr, subject, body)
            print(f"✅ СТАТУС '{code}' ОТПРАВЛЕН на {addr} (один раз за {date_str})")
            ok = True
        except Exception as exc:
            print(f"❌ ОШИБКА ОТПРАВКИ СТАТУСА на {addr}: {exc}")
    return ok


def _format_per_doctor(per_doctor):
    """Форматирует список врачей в строки вида 'Фамилия И.О. — X заданий'."""
    if not per_doctor:
        return ["  (нет данных)"]
    sorted_docs = sorted(
        per_doctor,
        key=lambda d: d["doctor"].split()[0] if d["doctor"] else ""
    )
    lines = []
    for d in sorted_docs:
        name = d["doctor"]
        tasks = d["tasks"]
        patients = d.get("patients", 0)
        lines.append(f"  {name} — {tasks} заданий ({patients} пациентов)")
    return lines


def send_summary_report(target_date, send_stats, sheet_name):
    print("\n----- ФОРМИРОВАНИЕ И ОТПРАВКА ОТЧЁТА -----")
    resend_mark = " (ПОВТОРНАЯ ОТПРАВКА)" if FORCE_RESEND else ""
    test_mark = " (ТЕСТОВЫЙ ПРОГОН)" if TEST_TO_RESERVE else ""

    per_doctor = send_stats.get("per_doctor") or []
    per_doctor_lines = _format_per_doctor(per_doctor)

    text_body = (
        f"ОТЧЁТ СИСТЕМЫ BoTon v{VERSION}{resend_mark}{test_mark}\n"
        f"Дата формирования: {now_moscow().strftime('%d.%m.%Y %H:%M')} МСК\n"
        f"{'=' * 50}\n\n"
        f"РЕЗУЛЬТАТ: РАССЫЛКА ВРАЧАМ ОТПРАВЛЕНА\n\n"
        f"ИСТОЧНИК ДАННЫХ:\n"
        f"  Вкладка: {sheet_name or 'НЕ НАЙДЕНА'}\n\n"
        f"СТАТИСТИКА РАССЫЛКИ:\n"
        f"  Врачей обработано: .............. {send_stats.get('doctors', 0)}\n"
        f"  Успешно отправлено: ............. "
        f"{send_stats.get('doctors', 0) - send_stats.get('errors', 0)}\n"
        f"  Отправлено на резерв: ........... {send_stats.get('reserve', 0)}\n"
        f"  Ошибок отправки: ................ {send_stats.get('errors', 0)}\n"
        f"  Пропущено по журналу: ........... {send_stats.get('skipped', 0)}\n"
        f"  Врач не найден в базе: .......... {send_stats.get('not_found', 0)}\n"
        f"  Строк обновлено (комментарии): .. {send_stats.get('rows', 0)}\n"
        f"  Всего заданий в рассылке: ....... {send_stats.get('tasks', 0)}\n\n"
        f"ДЕТАЛИЗАЦИЯ ПО ВРАЧАМ:\n"
        + "\n".join(per_doctor_lines) + "\n\n"
        f"{'=' * 50}\n"
        f"Система работает автоматически.\n"
        f"По вопросам — к администратору."
    )

    subject = (
        f"[ОТЧЁТ BoTon] Рассылка за {target_date.strftime('%d.%m.%Y')}"
        f"{resend_mark}{test_mark}"
    )

    for addr in RESERVE_EMAILS:
        try:
            send_email(addr, subject, text_body)
            print(f"✅ ОТЧЁТ ОТПРАВЛЕН на {addr}")
        except Exception as exc:
            print(f"❌ ОШИБКА ОТПРАВКИ ОТЧЁТА на {addr}: {exc}")
