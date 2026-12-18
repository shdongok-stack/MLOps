import json
import os
import secrets
import urllib.request

from core import IDENTITIES


class Problem(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


# Определяем пользователя по токену
def identity(token):
    for user_id, user in IDENTITIES.items():
        name = "TOKEN_" + user_id.upper()
        expected = os.getenv(name)
        if expected:
            bearer = "Bearer " + expected
            if secrets.compare_digest(token.encode(), bearer.encode()):
                return user

    raise Problem(401, "Неверный токен")

# Отправляем HTTP-запрос
def call(url, token="", body=None, timeout=10):
    data = None

    if body is not None:
        data = json.dumps(body).encode()

    headers = {
        "Authorization": token,
        "Content-Type": "application/json"
    }

    request = urllib.request.Request(
        url,
        data=data,
        headers=headers
    )

    return urllib.request.urlopen(request, timeout=timeout)
