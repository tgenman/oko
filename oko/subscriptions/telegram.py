"""Durable Telegram bindings, verified profiles and source claim ownership.

All mutations run on the existing Subscriptions PostgreSQL connection under shared
admission. No network, credentials, SDK or file deletion belongs here.
"""

import re
from typing import Any
from urllib.parse import urlsplit


class TelegramConflict(Exception):
    def __init__(self, code: str, details: dict[str, Any], message: str, status: int = 409) -> None:
        self.code, self.details, self.status = code, details, status
        super().__init__(message)


def locator(value: str) -> tuple[str, str | int]:
    value = value.strip()
    if re.fullmatch(r'-[1-9][0-9]*', value):
        return 'peer', int(value)
    if value.startswith('@'):
        value = value[1:]
    elif '://' in value or value.startswith(('t.me/', 'telegram.me/')):
        parsed = urlsplit(value if '://' in value else 'https://' + value)
        if (
            parsed.scheme not in ('http', 'https')
            or parsed.hostname not in ('t.me', 'telegram.me')
            or parsed.username
            or parsed.password
            or parsed.port
        ):
            raise ValueError('Нужен адрес Telegram без учётных данных')
        parts = parsed.path.strip('/').split('/')
        if parts[0] == 's':
            parts = parts[1:]
        if len(parts) >= 2 and parts[0] == 'c' and parts[1].isdigit():
            if len(parts) not in (3, 4) or not all(v.isdigit() for v in parts[2:]):
                raise ValueError('Неверная ссылка на сообщение группы')
            return 'peer', -int('100' + parts[1])
        if not parts or len(parts) > 3 or any(not v.isdigit() for v in parts[1:]):
            raise ValueError('Нужна ссылка на источник или сообщение Telegram')
        value = parts[0]
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{3,31}', value):
        raise ValueError('Нужен публичный username или marked ID доступной группы')
    return 'username', value.lower()
