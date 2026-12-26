# Проверки в рабочей ветке

Для тестов хранения нужна отдельная [временная PostgreSQL](postgresql.md)
в `OKO_TEST_POSTGRES_URL`.

## Подготовка нового worktree

После установки зависимостей в основном checkout:

```sh
./scripts/prepare-worktree
```

Команда находит основной Git worktree, связывает отсутствующие `.venv` и
`node_modules` с уже установленными зависимостями, собирает frontend и вызывает
`validate_frontend()`. Другой checkout задаётся через `--from /absolute/path`.
Существующие пути остаются на месте. При отсутствующей зависимости, ошибке
сборки или валидации команда завершается с ошибкой; успех означает готовность
assets к целевым HTTP/Python-проверкам. Установки пакетов и переноса `.env` или
данных приложения нет. Созданные ссылки сохраняются и при ошибке сборки.

## Локальный запуск

```sh
./scripts/check python --files tests/development/test_check_runner.py
./scripts/check browser --files tests/browser/test_material_list.ts
./scripts/check tools
./scripts/check all --compact
```

Все команды работают прямо в worktree задачи. Во время проверки не меняйте файлы.
Runner сравнивает состояние до и после тестов. Любое изменение проверяемых
файлов даёт `FAIL checkout_changed` и ошибку, даже если все тесты прошли.
Для повтора используйте команду Retry из лога. Отчёт можно прочитать отдельно:

```sh
./scripts/check-report .scratch/check-runs/<run>/report.json
```

Перед коммитом выполните `git diff --check`, `git diff --cached --check`,
`.venv/bin/ruff format --check .` и `npm run format:check`.

## Выбор проверок

`python` запускает проверки приложения, `tools` — инструментов разработки.
В `all` и `tools --if-changed` [runner](../../scripts/check) объединяет наборы
по изменённым путям. Неизвестный вход инструментов или ошибка сравнения
включает все их тесты. Явный `--files` имеет приоритет.

## CI

[Планировщик](../../scripts/ci_shards.py) распределяет файлы между заданиями по
медиане успешных запусков или размеру файла. Задания проверяют ревизию и состав
плана. Итоговая проверка сверяет отчёты всех шардов и покрытие плана.
Команды и параметры запуска задаёт [Checks](../../.github/workflows/check.yml).
