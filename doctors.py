"""Работа с базой врачей из Google Sheets."""
import re
from config import *
from utils import normalize_text, normalize_email
from google_sheets import sheets_call

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Резервные индексы столбцов (если заголовки не распознаны): A=ФИО, C=Email
FALLBACK_NAME_COL = 0
FALLBACK_EMAIL_COL = 2


def is_valid_email(value):
    """Проверяет, что значение похоже на email (есть @ и точка после неё)."""
    return bool(EMAIL_RE.match(str(value or "").strip()))


def _find_col(header, *keywords):
    """Ищет индекс столбца по ключевым словам в заголовке."""
    for i, h in enumerate(header):
        for kw in keywords:
            if kw in h:
                return i
    return None


def load_doctors(doctors_sheet):
    """Читает таблицу врачей, определяя столбцы по заголовкам."""
    values = sheets_call(lambda: doctors_sheet.get_all_values(), "чтение базы врачей")
    if not values or len(values) < 2:
        print("⚠️ Таблица врачей пуста или не имеет заголовков")
        return []

    header = [normalize_text(h) for h in values[0]]
    name_col = _find_col(header, "фио", "врач", "фамилия")
    email_col = _find_col(header, "email", "почта", "e-mail", "mail")
    branch_col = _find_col(header, "филиал", "подразделение")

    if name_col is None:
        name_col = FALLBACK_NAME_COL
    if email_col is None:
        email_col = FALLBACK_EMAIL_COL

    msg = f"Столбцы врачей: ФИО={name_col + 1}, Email={email_col + 1}"
    if branch_col is not None:
        msg += f", Филиал={branch_col + 1}"
    print(msg)

    doctors = []
    for row in values[1:]:
        if not row or len(row) <= name_col or not str(row[name_col]).strip():
            continue
        raw_email = row[email_col] if len(row) > email_col else ""
        email = normalize_email(raw_email)
        if email and not is_valid_email(email):
            print(f"⚠️ Некорректный email у врача '{str(row[name_col]).strip()}': "
                  f"'{email}' — будет использована резервная почта")
            email = ""
        doctors.append({
            "name": str(row[name_col]).strip(),
            "email": email,
            "branch": str(row[branch_col]).strip() if branch_col is not None and len(row) > branch_col else "",
        })

    print(f"Загружено врачей из таблицы: {len(doctors)}")
    return doctors


def _name_parts(value):
    """Нормализованные слова из ФИО."""
    return [p for p in normalize_text(value).split() if p]


def _surname_index(parts):
    """Фамилия — первое длинное слово.
    Работает и для «Мордовина И.П.», и для «И.П. Мордовина»."""
    for i, p in enumerate(parts):
        if len(p) > 2:
            return i
    return 0


def _initials_of(parts, skip_index=None):
    """Инициалы — короткие слова (1–2 знака) без цифр.
    Слова «кабинет», «инсультов», «ф2» инициалами не считаются."""
    out = set()
    for i, p in enumerate(parts):
        if i == skip_index:
            continue
        if len(p) <= 2 and not any(ch.isdigit() for ch in p):
            out.add(p[0])
    return out


def find_doctor_robust(source_name, doctors):
    """Ищет врача по ФИО.
    Умеет находить фамилию ВНУТРИ строки, например:
    'Кабинет инсультов инфарктов Мордовина И.П.' → 'Мордовина Ирина Петровна'.
    При однофамильцах не угадывает, а сообщает о неоднозначности.
    """
    if not source_name or not doctors:
        return None

    src = _name_parts(source_name)
    if not src:
        return None
    src_set = set(src)

    # 1. Точное совпадение после нормализации
    for doc in doctors:
        if _name_parts(doc["name"]) == src:
            return doc

    # 2. Фамилия врача встречается в любом месте строки
    candidates = []
    for doc in doctors:
        dp = _name_parts(doc["name"])
        if not dp:
            continue
        s_idx = _surname_index(dp)
        surname = dp[s_idx]
        if surname in src_set:
            candidates.append((doc, dp, s_idx, surname))

    if not candidates:
        return None

    # 3. Сверяем инициалы, если они есть с обеих сторон
    matched = []
    for doc, dp, s_idx, surname in candidates:
        src_ini = _initials_of(src, skip_index=src.index(surname))
        doc_ini = _initials_of(dp, skip_index=s_idx)
        if not src_ini or not doc_ini or (src_ini & doc_ini):
            matched.append(doc)

    if len(matched) == 1:
        doc = matched[0]
        if _name_parts(doc["name"]) != src:
            print(f"ℹ️ ФИО распознано внутри строки: '{source_name}' → '{doc['name']}'")
        return doc

    if len(matched) > 1:
        names = ", ".join(d["name"] for d in matched)
        print(f"⚠️ Неоднозначное ФИО '{source_name}': подходят {names}. "
              f"Уточните фамилию и инициалы в таблице заданий.")
        return None

    print(f"⚠️ Фамилия найдена, но инициалы не совпали: '{source_name}'")
    return None
