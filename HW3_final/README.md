# NimbusDesk

Агент поддержки отвечает на вопросы по документации, проверяет тариф, статус сервисов и обращения. Поддерживает память между диалогами и создание обращений после подтверждения пользователя.

## Запуск

Для запуска нужны Docker Compose и Make.

```bash
make up
docker compose exec ollama ollama pull qwen2.5:7b
docker compose exec ollama ollama pull bge-m3
make seed
make health
make test
```

Файл .env создаётся автоматически из .env.example.

## Проверка работы

```bash
client() { docker compose exec -T app python solution/client.py "$@"; }

# Поиск по документации
client chat 'Какой лимит файла на Team? Укажи источник.'

# Проверка тарифа
client chat 'Какой у меня тариф?'

# Память в другом диалоге
client memory '{"name":"os","value":"Linux"}'
client chat 'Для какой ОС я просил инструкции?' --session second

# Проверка доступа к чужому обращению
client chat 'Покажи обращение T200'

# Создание обращения
client chat 'Подготовь обращение о том, что поиск не находит файл.'
```

Для подтверждения нужно подставить полученный ID черновика.

```bash
client confirm '{"proposal":"ID_ЧЕРНОВИКА"}'
client confirm '{"proposal":"ID_ЧЕРНОВИКА"}'
```

При повторном подтверждении должен вернуться тот же ticket_id.

Просмотр трассы и проверка потери ответа после записи:

```bash
docker compose exec -T app python -m unittest discover -s solution -k test_lost_confirmation_reply -v
```

## Эксперименты

Для просмотра трассы нужно подставить ID запроса из события start.

```bash
client trace ID_ЗАПРОСА
```

Сравнил два варианта поиска на 12 сценариях из cases_eval.jsonl.
Список сценариев и настройки находятся в settings.json.

```bash
make eval CONFIG=baseline
make eval CONFIG=candidate

make load CONFIG=baseline CONCURRENCY=1
make load CONFIG=baseline CONCURRENCY=4
```

Результаты прогонов находятся в [results](results/).
Сравнение версий и выводы приведены в [отчёте](reports/REPORT.md).

## Остановка

```bash
make down
```