"""Localize known editorial labels, without rewriting facts, quotes or code."""

import re

_LABELS = {
    "common mistakes": "Типичные ошибки",
    "self-check": "Самопроверка",
    "self check": "Самопроверка",
    "key takeaways": "Главное",
    "worked example": "Пример",
    "worked examples": "Примеры",
}
_LABEL = re.compile(
    r"^(\s{0,3}(?:#{1,6}\s+)?(?:\*\*|__)?)(common mistakes|self[- ]check|key takeaways|worked examples?)((?::)?(?:\*\*|__)?(?::)?\s*)$",
    re.IGNORECASE,
)


def localize_editorial_labels(text: str, language: str | None) -> str:
    if str(language).lower().replace("_", "-").split("-")[0] not in {"ru", "russian", "русский"}:
        return text
    lines = []
    fence = None
    for line in text.splitlines(keepends=True):
        delimiter = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if delimiter:
            mark = delimiter.group(1)
            if fence is None:
                fence = mark
            elif mark[0] == fence[0] and len(mark) >= len(fence):
                fence = None
            lines.append(line)
            continue
        if fence is None:
            line = _LABEL.sub(lambda match: match[1] + _LABELS[match[2].lower()] + match[3], line)
        lines.append(line)
    return "".join(lines)
