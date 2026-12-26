from typing import Any

from oko.storage.database import Cursor, Database


def mark_viewed(db: Database, items: list[str]) -> None:
    db.execute('UPDATE publications SET viewed=true WHERE id=ANY(%s)', (items,))


def restore(db: Database, body: str, item: str) -> None:
    db.execute('UPDATE publications SET viewed=false,processing_metadata=%s WHERE id=%s', (body, item))


def change_url(db: Database, url: str, item: str) -> None:
    db.execute('UPDATE publications SET url=%s WHERE id=%s', (url, item))


def delete_media(db: Database, item: str) -> None:
    db.execute('DELETE FROM media_files WHERE publication_id = %s', (item,))


def insert_media(db: Database, row: dict[str, Any]) -> None:
    db.execute(
        'INSERT INTO media_files ( id , publication_id , resource_key , source_locator , source_url , name , mime_type , size_bytes , storage_key , status , resource_identity ) VALUES ( %(id)s , %(publication_id)s , %(resource_key)s , %(source_locator)s , %(source_url)s , %(name)s , %(mime_type)s , %(size_bytes)s , %(storage_key)s , %(status)s , %(resource_identity)s )',
        row,
    )


def publish(db: Database, body: str, media: str, title: str, status: str, item: str) -> None:
    db.execute(
        'UPDATE publications SET content = %s , media_ids = %s , title = %s , status = %s WHERE id = %s',
        (body, media, title, status, item),
    )


def metadata(db: Database, body: str, item: str) -> None:
    db.execute('UPDATE publications SET processing_metadata = %s WHERE id = %s', (body, item))


def filtered(db: Database, body: str, item: str) -> None:
    db.execute('UPDATE publications SET filtered_content = %s WHERE id = %s', (body, item))


def filter_result(db: Database, body: str, status: str, item: str) -> None:
    db.execute('UPDATE publications SET filtered_content = %s , status = %s WHERE id = %s', (body, status, item))


def summary_result(db: Database, body: str, item: str) -> None:
    db.execute("UPDATE publications SET summarized_content = %s , status = 'ready' WHERE id = %s", (body, item))


def status(db: Database, status: str, item: str) -> None:
    db.execute('UPDATE publications SET status = %s WHERE id = %s', (status, item))


def clear_results(db: Database, item: str) -> None:
    db.execute("UPDATE publications SET filtered_content='{}',summarized_content='{}' WHERE id=%s", (item,))


def discover(
    db: Database, item: str, url: str, body: str, platform: str, external: str, published: float | None, now: float
) -> Cursor:
    return db.execute(
        'INSERT INTO publications (id, url, content, platform, external_id, published_at, discovered_at) VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s) ON CONFLICT DO NOTHING',
        (item, url, body, platform, external, published, now),
    )


def pending(db: Database, item: str) -> None:
    db.execute("UPDATE publications SET status='pending_collection' WHERE id=%s", (item,))


def published_at(db: Database, timestamp: float, item: str) -> None:
    db.execute('UPDATE publications SET published_at = %s WHERE id = %s', (timestamp, item))


def telegram_members(db: Database, body: str, item: str) -> None:
    db.execute(
        "UPDATE publications SET content=jsonb_set(content,'{extra}',COALESCE(content->'extra','{}'::jsonb) || jsonb_build_object('telegram',COALESCE(content #> '{extra,telegram}','{}'::jsonb) || jsonb_build_object('members',%s::jsonb)),true) WHERE id = %s",
        (body, item),
    )


def accept_file(
    db: Database,
    identity: str,
    key: str,
    size: int,
    locator: str,
    url: str | None,
    mime: str | None,
    name: str | None,
    media_id: str,
) -> None:
    db.execute(
        "UPDATE media_files SET id = %s , status = 'ready' , storage_key = %s , size_bytes = %s , source_locator = %s , source_url = %s , mime_type = %s , name = %s WHERE id = %s",
        (identity, key, size, locator, url, mime, name, media_id),
    )


def content_media(db: Database, body: str, media: str, item: str) -> None:
    db.execute('UPDATE publications SET content = %s , media_ids = %s WHERE id = %s', (body, media, item))


def unavailable(db: Database, identity: str, media_id: str) -> None:
    db.execute(
        "UPDATE media_files SET id = %s , status = 'unavailable' , storage_key = NULL , size_bytes = NULL WHERE id = %s",
        (identity, media_id),
    )


def media_status(db: Database, status: str, media_id: str) -> None:
    db.execute('UPDATE media_files SET status = %s WHERE id = %s', (status, media_id))


def content(db: Database, body: str, item: str) -> None:
    db.execute('UPDATE publications SET content=%s WHERE id=%s', (body, item))


def missing(db: Database, media_id: str | None) -> None:
    db.execute("UPDATE media_files SET status='pending_download',storage_key=NULL WHERE id=%s", (media_id,))


def metadata_batch(db: Database, items: list[str], bodies: list[str]) -> None:
    db.execute(
        'UPDATE publications p SET processing_metadata=v.body FROM unnest(%s::text[],%s::text[]) AS v(id,body) WHERE p.id=v.id',
        (items, bodies),
    )


def status_batch(db: Database, items: list[str], statuses: list[str]) -> None:
    db.execute(
        """UPDATE publications i SET status=v.status FROM unnest(%s::text[],%s::text[]) AS v(id,status)
                WHERE i.id=v.id AND i.status IS DISTINCT FROM v.status""",
        (items, statuses),
    )


def lost_file(db: Database, media_id: str) -> None:
    db.execute(
        "UPDATE media_files SET status='pending_download',storage_key=NULL WHERE id=%s AND status='ready'", (media_id,)
    )


def redownload(db: Database, media_id: str) -> None:
    db.execute("UPDATE media_files SET status = 'pending_download' WHERE id = %s AND status != 'ready'", (media_id,))


def create_link(db: Database, item: str, url: str, platform: str, external: str, now: float) -> None:
    db.execute(
        'INSERT INTO publications(id,url,platform,external_id,discovered_at) VALUES (%s,%s,%s,%s,%s)',
        (item, url, platform, external, now),
    )


def invalidate_media(db: Database, feed: str) -> None:
    db.execute(
        "UPDATE media_files SET status='unavailable' WHERE status<>'ready' AND publication_id IN (SELECT id FROM publications WHERE feed_id=%s)",
        (feed,),
    )


def invalidate_publications(db: Database, feed: str) -> None:
    db.execute(
        "UPDATE publications SET status = 'pending_collection' WHERE id IN (SELECT p.id FROM publications p WHERE p.feed_id=%s)",
        (feed,),
    )
