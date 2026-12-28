import datetime

FIRST_YEAR, LAST_YEAR = 2000, 2100
MAX_ID_DIGITS = 18


def parse_id(value):
    value = value or ""
    if value.isascii() and value.isdigit() and len(value) <= MAX_ID_DIGITS:
        return int(value)
    return None


def parse_month(value):
    try:
        month = datetime.datetime.strptime(value or "", "%Y-%m").date()
    except ValueError:
        return None
    return month if FIRST_YEAR <= month.year <= LAST_YEAR else None
