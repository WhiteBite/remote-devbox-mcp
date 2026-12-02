"""Маскировка секретов в аудит-логе: единый примитив для argv и произвольного текста.

SECRETISH ловит три класса. Присваивания секретоподобных имён
(token|key|secret|password|passwd|bearer, затем = или :) — в том числе JSON-форму
"token":"value" с кавычками вокруг ключа/значения. Характерные machine-token
shape'ы GitHub/AWS/Slack маскируются в любом месте текста. Голый сгенерированный
hex-токен (32+ hex-символов) — только если вся строка им является: якоря ^...$
без re.MULTILINE не маскируют hex-подстроки внутри обычного текста, иначе маска
съедала бы длинные слова-аргументы.
"""

import re

_ASSIGNMENT = (
    r"(?:token|key|secret|password|passwd|bearer)[\"']?\s*[=:]\s*"
    r"(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;}]+)"
)
_TOKEN_SHAPES = (
    r"ghp_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    # secrets.token_urlsafe(32) (HOSTMCP/ingress tokens) — 43+ urlsafe chars.
    # В audit-контексте ложное срабатывание на длинной base64-ish строке лучше,
    # чем утечка bearer; границы класса символов снижают шум внутри слов.
    r"|(?<![A-Za-z0-9_\-])[A-Za-z0-9_\-]{40,}(?![A-Za-z0-9_\-])"
)
SECRETISH = re.compile(rf"{_ASSIGNMENT}|{_TOKEN_SHAPES}|^[A-Fa-f0-9]{{32,}}$", re.I)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}")


_SECRET_FLAG = re.compile(r"^--?.*(token|key|secret|password|passwd|bearer|credential|auth)", re.I)


def redact_argv(argv: list[str]) -> list[str]:
    # секрет идёт либо внутри элемента (--token=x / Bearer x / 32+hex), либо
    # значением следующего за секрет-флагом элемента (--token x)
    out: list[str] = []
    mask_next = False
    for a in argv:
        if mask_next or SECRETISH.search(a) or _BEARER.search(a):
            out.append("[REDACTED]")
        else:
            out.append(a)
        mask_next = bool(_SECRET_FLAG.match(a)) and not SECRETISH.search(a)
    return out


def redact_text(text: str) -> str:
    return _BEARER.sub("Bearer [REDACTED]", SECRETISH.sub("[REDACTED]", text))
