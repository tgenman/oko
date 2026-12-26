from tests.support.storage import Store


def test_configure_codex_resumes_only_jobs_waiting_for_a_model(tmp_path, postgres_url):
    from oko.processing.execution import CodexChoice, CodexSettings
    from tests.support.storage_action import storage_action

    store = Store(tmp_path, lambda _: None, database_url=postgres_url)
    try:
        with store.db:
            for item, code in [
                ('choice', 'codex-choice'),
                ('private', 'ai-permission'),
                ('failure', 'processing-failed'),
            ]:
                store.db.execute("INSERT INTO publications(id,platform,external_id) VALUES (%s,'rss',%s)", (item, item))
                store.db.execute(
                    "INSERT INTO jobs(kind,item,status,next,reason_code,reason_message) VALUES ('filter',%s,'pending',123,%s,'waiting')",
                    (item, code),
                )
        choice = CodexChoice(model='synthetic', reasoning_effort='low', fast=False)
        storage_action(store.effects, 'configure_codex', CodexSettings(filter=choice, theses=choice))
        assert [
            tuple(row)
            for row in store.db.execute(
                "SELECT item,next,reason_code,reason_message FROM jobs WHERE kind='filter' ORDER BY item"
            )
        ] == [
            ('choice', 0, None, None),
            ('failure', 123, 'processing-failed', 'waiting'),
            ('private', 123, 'ai-permission', 'waiting'),
        ]
    finally:
        store.db.close()
