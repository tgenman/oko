# Запуск читателя из checkout

Поддерживаемый способ запуска — из репозитория с установленными зависимостями.

```sh
npm run build
uv run --locked python -m oko --database-url-file "$OKO_DATABASE_URL_FILE"
```

В работающем Око `/docs` показывает Swagger, `/openapi.json` — canonical contract. Кнопка Authorize принимает token локальной сессии; после неё Try it out → Execute отправляет запрос. Авторизация находится в памяти страницы и пропадает после загрузки нового документа. Swagger не получает token автоматически и не создаёт reader lease. Око продолжает работу независимо от открытых страниц.

Когда читатель остановлен, используйте самостоятельный просмотр:

```sh
npm run api:docs
```

Его адрес — `http://127.0.0.1:8766/docs`; там нет API-вызовов и авторизации. Оба варианта используют локальные assets и не ослабляют CSP.

## Самостоятельный API v3

```sh
uv run --locked python -m oko --api-only --database-url-file "$OKO_DATABASE_URL_FILE"
```

Explicit-профиль работает до `POST /api/v3/stop`, без веб-сборки, Node и heartbeat. Обычный и persistent-запуск также используют explicit lifetime. Client-session endpoints возвращают прежний типизированный 409 lifetime_policy_incompatible; браузер их не вызывает. Remote auth и мобильное приложение не поставляются.
