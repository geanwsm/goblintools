import re
from collections import Counter
from typing import FrozenSet, Tuple

CNPJ_PATTERN = re.compile(r"\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}")
CPF_PATTERN = re.compile(r"\d{3}\.?\d{3}\.?\d{3}-?\d{2}")
AMOUNT_PATTERN = re.compile(r"R\$\s?(\d{1,3}(?:\.\d{3})*,\d{2})")
DATE_PATTERN = re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b")
QUANTITY_PATTERN = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(un|unid|kg|m2|m|l|cx|pc)\b")
WORD_PATTERN = re.compile(r"\w+", re.UNICODE)

ENTITY_KINDS = ("cnpj", "cpf", "amount", "date", "quantity")


def entities(text: str) -> FrozenSet[Tuple[str, str]]:
    found = set()
    for match in CNPJ_PATTERN.finditer(text):
        digits = re.sub(r"\D", "", match.group())
        if len(digits) == 14 and _valid_cnpj(digits):
            found.add(("cnpj", digits))
    for match in CPF_PATTERN.finditer(text):
        digits = re.sub(r"\D", "", match.group())
        if len(digits) == 11 and _valid_cpf(digits):
            found.add(("cpf", digits))
    for match in AMOUNT_PATTERN.finditer(text):
        integer, cents = match.group(1).rsplit(",", 1)
        found.add(("amount", f"{integer.replace('.', '')}.{cents}"))
    for match in DATE_PATTERN.finditer(text):
        day, month, year = (int(part) for part in match.groups())
        if _valid_date(day, month, year):
            found.add(("date", f"{year:04d}-{month:02d}-{day:02d}"))
    for match in QUANTITY_PATTERN.finditer(text):
        found.add(("quantity", f"{match.group(1)} {match.group(2)}"))
    return frozenset(found)


def token_f1(reference: str, candidate: str) -> float:
    ref = Counter(word.lower() for word in WORD_PATTERN.findall(reference))
    cand = Counter(word.lower() for word in WORD_PATTERN.findall(candidate))
    if not ref and not cand:
        return 1.0
    common = sum((ref & cand).values())
    if not common:
        return 0.0
    precision = common / sum(cand.values())
    recall = common / sum(ref.values())
    return 2 * precision * recall / (precision + recall)


def _valid_date(day: int, month: int, year: int) -> bool:
    if not 1 <= month <= 12:
        return False
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    days = (31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    return 1 <= day <= days[month - 1]


def _valid_cnpj(digits: str) -> bool:
    if len(set(digits)) == 1:
        return False
    first = _mod11(digits[:12], (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2))
    second = _mod11(digits[:12] + first, (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2))
    return digits[-2:] == first + second


def _valid_cpf(digits: str) -> bool:
    if len(set(digits)) == 1:
        return False
    first = _mod11(digits[:9], tuple(range(10, 1, -1)))
    second = _mod11(digits[:9] + first, tuple(range(11, 1, -1)))
    return digits[-2:] == first + second


def _mod11(base: str, weights: Tuple[int, ...]) -> str:
    remainder = sum(int(d) * w for d, w in zip(base, weights)) % 11
    return "0" if remainder < 2 else str(11 - remainder)
