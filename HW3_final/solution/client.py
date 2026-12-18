import argparse
import json
import os
import uuid
from httpio import call


# Для эксперимента собираем все события, чтобы потом проверить ответ и трассу
def request(url, user, path, body):
    token = "Bearer " + os.environ["TOKEN_" + user.upper()]
    with call(url + path, token, body, 100) as response:
        if path != "/chat":
            return json.load(response)
        return list(read_events(response))


# Сервер присылает тип события и его данные на отдельных строках
def read_events(response):
    for line in response:
        line = line.decode().strip()
        if line.startswith("event: "):
            kind = line[7:]
        if line.startswith("data: "):
            yield kind, json.loads(line[6:])


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("route", choices=["chat", "confirm", "memory", "trace"])
    p.add_argument("text", help="Вопрос для chat, ID для trace, JSON для остальных")
    p.add_argument("--session", default="demo")
    p.add_argument("--user", default="alice")
    p.add_argument("--key", default=uuid.uuid4().hex)
    args = p.parse_args()
    url = os.getenv("APP_URL", "http://127.0.0.1:8010")
    path = "/" + args.route
    if args.route == "chat":
        body = {"text": args.text, "session": args.session, "idempotency_key": args.key}
        token = "Bearer " + os.environ["TOKEN_" + args.user.upper()]
        # В терминале сразу показываем каждую часть ответа и ID для просмотра трассы
        with call(url + path, token, body, timeout=100) as response:
            for kind, data in read_events(response):
                if kind == "text":
                    print(data, end="", flush=True)
                else:
                    print("\n", kind, json.dumps(data, ensure_ascii=False), flush=True)
    else:
        if args.route == "trace":
            path += "/" + args.text
            body = None
        else:
            body = json.loads(args.text)
        result = request(url, args.user, path, body)
        print(json.dumps(result, ensure_ascii=False, indent=2))
