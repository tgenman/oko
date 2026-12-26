"""Select a due row using live membership and dependency facts in one query."""

from oko.storage.database import Connection, Row


def candidate(
    db: Connection,
    now: float,
    source_feed: str = '',
    feeds: list[str] | None = None,
    ai_only: bool = False,
    media_only: bool = False,
    captions_only: bool = False,
    dependency_feeds: list[str] | None = None,
    processing_kind: str | None = None,
) -> Row | None:
    if media_only and not ai_only:
        if processing_kind is not None:
            return None
        available = feeds if feeds is not None else [source_feed]
        dependencies = available if dependency_feeds is None else dependency_feeds
        return _media_candidate(db, now, available, dependencies, captions_only)
    query = "SELECT * FROM jobs WHERE status = 'pending' AND next <= %s AND NOT ( coalesce ( reason_code , '' ) = 'ai-permission' AND reason_message IS NOT NULL )"
    if processing_kind is not None:
        query += ' AND kind=' + ("'filter'" if processing_kind == 'filter' else "'theses'")
    if ai_only:
        query += """ AND kind IN ('filter','theses') AND NOT EXISTS (SELECT 1 FROM publications i WHERE i.id=jobs.item AND i.platform IS NOT NULL
            AND NOT ((jobs.kind='filter' AND i.status IN ('pending_filtering','filter_out'))
                  OR (jobs.kind='theses' AND (i.status IN ('pending_summary','ready')
                      OR i.status='pending_filtering'))))"""
    else:
        available = feeds if feeds is not None else [source_feed]
        placeholders = ','.join('%s' for _ in available) or "''"
        dependencies = available if dependency_feeds is None else dependency_feeds
        dependency_keys = ','.join('%s' for _ in dependencies) or "''"
        query += f""" AND kind IN ('discover','fetch','rebuild') AND id IN (WITH allowed AS MATERIALIZED (
            SELECT id FROM jobs WHERE status='pending' AND kind = 'discover' AND item IN ({placeholders})
            UNION SELECT id FROM jobs WHERE status='pending' AND kind IN ('fetch','rebuild') AND item IN (
                SELECT own.id FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) owner JOIN publications own ON own.id=owner.id
                    WHERE owner.feed_id IN ({placeholders})
                UNION SELECT i.id FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) owner JOIN publications root ON root.id=owner.id
                    JOIN publication_links l ON l.source_publication_id=root.id JOIN publications i ON i.id=l.target_publication_id
                    WHERE owner.feed_id IN ({dependency_keys})
                    AND NOT EXISTS (SELECT 1 FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) m WHERE m.id=i.id))) SELECT id FROM allowed)"""
    if media_only:
        subtitles = "SELECT 1 FROM media_files m JOIN publications i ON i . id = m . publication_id JOIN jsonb_array_elements(CASE WHEN jsonb_typeof(i.content::jsonb->'blocks')='array' THEN i.content::jsonb->'blocks' ELSE '[]'::jsonb END) b(value) ON b.value->>'media_id' = m.id WHERE m . id = jobs . item AND i . platform = 'youtube' AND b.value->>'role' = 'subtitles'"
        query += ' AND ' + ('EXISTS' if captions_only else 'NOT EXISTS') + ' (' + subtitles + ')'
    query += """ AND NOT (kind='fetch' AND (jobs.item IS NULL OR EXISTS (
        SELECT FROM history_members m JOIN initial_history h ON h.feed=m.feed
        WHERE m.item=jobs.item AND (h.paused=1 OR h.scan_complete=0) OFFSET 0)))"""
    query += " ORDER BY CASE WHEN kind='discover' THEN 1 WHEN kind='filter' THEN 2 ELSE 3 END,id LIMIT 1"
    params = (now,) if ai_only else (now, *available, *available, *dependencies)
    row = db.execute(query, params).fetchone()
    return row


def _media_candidate(
    db: Connection, now: float, feeds: list[str], dependencies: list[str], captions: bool
) -> Row | None:
    # Avoid walking every publication and media file when no due download
    # exists anywhere. The scoped query below remains authoritative when it does.
    if not db.execute(
        "SELECT 1 FROM jobs WHERE kind='download_media' AND status='pending' AND next<=%s AND NOT (coalesce(reason_code,'')='ai-permission' AND reason_message IS NOT NULL) LIMIT 1",
        (now,),
    ).fetchone():
        return None
    # LATERAL keeps the indexed search scoped to each selected publication.
    # Each media identity has one job of this kind. Keep parameterized
    # index probes instead of joining the entire foreign pending archive.
    caption = """EXISTS (SELECT 1 FROM publications own,
        LATERAL jsonb_array_elements(own.content::jsonb->'blocks') block
        WHERE own.id=m.publication_id AND own.platform='youtube'
            AND block->>'media_id'=m.id AND block->>'role'='subtitles')"""
    query = (
        """WITH selected AS MATERIALIZED (
        SELECT i.id FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) owner JOIN publications i ON i.id=owner.id
        WHERE owner.feed_id=ANY(%s)
        UNION SELECT article.id FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) owner JOIN publications root ON root.id=owner.id
        JOIN publication_links link ON link.source_publication_id=root.id JOIN publications article ON article.id=link.target_publication_id
        WHERE owner.feed_id=ANY(%s)
            AND NOT EXISTS (SELECT 1 FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) m WHERE m.id=article.id))
        SELECT candidate.* FROM selected
        CROSS JOIN LATERAL (
            SELECT id,publication_id FROM media_files
            WHERE publication_id=selected.id OFFSET 0
        ) m
        CROSS JOIN LATERAL (
            WITH matching AS MATERIALIZED (
                SELECT * FROM jobs WHERE item=m.id AND kind='download_media'
            ) SELECT j.* FROM matching j
            WHERE j.status='pending' AND j.next<=%s
                AND NOT (coalesce(j.reason_code,'')='ai-permission' AND j.reason_message IS NOT NULL)
                AND """
        + (caption if captions else 'NOT ' + caption)
        + """
            OFFSET 0
        ) candidate ORDER BY candidate.id LIMIT 1"""
    )
    return db.execute(query, (feeds, dependencies, now)).fetchone()
