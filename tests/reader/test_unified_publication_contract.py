import httpx

from tests.support.app import create_app
from tests.support.publication_pipeline import publication_root
from tests.support.publications import body_text, reasons
from tests.support.reader import HEADERS, presence, wait_for
from tests.support.rss import import_feed, wait_cards
from tests.support.v3 import TestClient


def rss_source(request):
    if request.url.host == 'cdn.example':
        return httpx.Response(200, content=b'image', headers={'content-type': 'image/png'})
    if request.url.host == 'web.example':
        return httpx.Response(
            200,
            text='<title>Article title</title><article><p>Article body</p><img src="https://cdn.example/article.png"></article>',
        )
    return httpx.Response(
        200,
        text='<rss><channel><item><guid>entry</guid><title>Announcement</title><link>https://web.example/article</link><description>Own excerpt</description></item></channel></rss>',
    )


def test_linked_article_media_and_jobs_match_saved_content(tmp_path):
    root = publication_root(tmp_path)
    with TestClient(
        create_app(root, token='test', api_only=True, rss_enabled=True, rss_transport=httpx.MockTransport(rss_source)),
        headers=HEADERS,
    ) as client:
        import_feed(client)
        presence(client, 'reader')
        item = wait_cards(client, idle=False)[0]['id']

        def collected():
            response = client.get('/api/v3/publication/' + item)
            assert response.status_code == 200
            value = response.json()
            return (
                value
                if any(
                    block.get('text') == 'Article body'
                    for article in value['linked_publications']
                    for block in article['content'].get('blocks', [])
                )
                and value.get('media')
                else None
            )

        result = wait_for(client, collected)
        assert {
            'content',
            'filtered_content',
            'summarized_content',
            'processing_metadata',
            'media',
            'linked_publications',
            'jobs',
        } <= result.keys()
        assert (
            '_revision' not in result['processing_metadata'] and '_revision_input' not in result['processing_metadata']
        )
        assert (
            not {
                'source',
                'description',
                'linked_content',
                'reply_preview',
                'post_web_unavailable',
                'external_attachments',
                'text',
                'filter',
                'theses',
                'availability',
                'revision_id',
                'completeness',
                'loading',
            }
            & result.keys()
        )
        assert not any(key.startswith('_') for key in result['content'].get('extra', {}))
        assert all(
            set(job) == {'operation', 'object_id', 'status', 'reason_code', 'reason_message', 'retry_at'}
            for job in result['jobs']
        )
        article = result['linked_publications'][0]
        assert article['title'] == 'Article title' and article['source_url'] == 'https://web.example/article'
        assert any(b.get('text') == 'Article body' for b in article['content']['blocks'])
        assert any(
            b.get('type') == 'publication'
            and b.get('publication_id') == article['id']
            and b.get('source_url') == article['source_url']
            for b in result['content']['blocks']
        )
        image = next(m for m in result['media'] if m['id'] in {b.get('media_id') for b in article['content']['blocks']})
        assert image['source_url'] == 'https://cdn.example/article.png' and image['status'] == 'ready'
        assert client.get(image['url']).content == b'image'
        assert any(
            j['operation'] == 'download_media' and j['object_id'] == image['id'] and j['status'] == 'done'
            for j in result['jobs']
        )
        assert_saved_article(root, item)


def assert_saved_article(root, item):
    from tests.support.storage import database

    with database(root) as db:
        article_row = db.execute("SELECT id,content FROM publications WHERE platform='other_web'").fetchone()
        article = article_row[1]
        parent = db.execute('SELECT content FROM publications WHERE id=%s', (item,)).fetchone()[0]
        media = db.execute(
            "SELECT id,source_url FROM media_files WHERE publication_id=(SELECT id FROM publications WHERE platform='other_web')"
        ).fetchone()
    assert any(
        b.get('type') == 'publication'
        and b.get('publication_id') == article_row[0]
        and b.get('source_url') == 'https://web.example/article'
        for b in parent['blocks']
    )
    block = next(b for b in article['blocks'] if b['type'] == 'media')
    assert block['media_id'] == media[0]
    assert block['source_url'] == media[1] == 'https://cdn.example/article.png'
    assert block['publication_url'] == 'https://web.example/article'


def test_common_content_is_readable_without_reader_metadata(tmp_path):
    from tests.support.cards import read_all_cards
    from tests.support.storage import database

    root = publication_root(tmp_path)
    with TestClient(
        create_app(root, token='test', api_only=True, rss_enabled=True, rss_transport=httpx.MockTransport(rss_source)),
        headers=HEADERS,
    ) as client:
        import_feed(client)
        presence(client, 'reader')
        item = wait_cards(client, idle=False)[0]['id']
        wait_for(
            client,
            lambda: any(
                b.get('text') == 'Article body'
                for article in client.get('/api/v3/publication/' + item).json()['linked_publications']
                for b in article['content'].get('blocks', [])
            ),
        )
        with database(root) as db:
            db.execute(
                "UPDATE publications SET content=content #- '{extra,_reader}' WHERE id=%s OR id IN (SELECT target_publication_id FROM publication_links WHERE source_publication_id=%s)",
                (item, item),
            )
            db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,source_url,name,mime_type,status) VALUES ('sample-video',%s,'video','https://cdn.example/v.mp4','https://cdn.example/v.mp4','video.mp4','video/mp4','pending_download')",
                (item,),
            )
            db.execute(
                "INSERT INTO media_files(id,publication_id,resource_key,source_locator,source_url,name,mime_type,status) VALUES ('sample-circle',%s,'circle','https://cdn.example/c.mp4','https://cdn.example/c.mp4','circle.mp4','video/mp4','pending_download')",
                (item,),
            )
            db.execute(
                'UPDATE publications SET content=jsonb_set(content,\'{blocks}\',content->\'blocks\' || \'[{"type":"media","role":"attachment","media_id":"sample-video","source_url":"https://cdn.example/v.mp4","publication_url":null},{"type":"media","role":"video","presentation":"circle","media_id":"sample-circle","source_url":"https://cdn.example/c.mp4","publication_url":null}]\'::jsonb) WHERE id=%s',
                (item,),
            )
        response = client.get('/api/v3/publication/' + item)
        assert response.status_code == 200
        assert any(block.get('text') == 'Own excerpt' for block in response.json()['content']['blocks'])
        assert next(media for media in response.json()['media'] if media['id'] == 'sample-video')['kind'] == 'video'
        assert next(media for media in response.json()['media'] if media['id'] == 'sample-circle')['kind'] == 'circle'
        card = next(card for card in read_all_cards(client, '/api/v3/cards') if card['id'] == item)
        assert card['title'] == 'Announcement' and 'post_web_unavailable' not in card


def test_unavailable_article_keeps_excerpt_and_root_retry_fetches_it_again(tmp_path):
    from tests.support.reader import wait_for

    root = publication_root(tmp_path)
    missing = [True]

    def response(request):
        if request.url.host == 'web.example':
            return (
                httpx.Response(404) if missing[0] else httpx.Response(200, text='<article>Retrieved article</article>')
            )
        return httpx.Response(
            200,
            text='<rss><channel><item><guid>entry</guid><link>https://web.example/article</link><description>Own excerpt</description></item></channel></rss>',
        )

    with TestClient(
        create_app(root, token='test', api_only=True, rss_enabled=True, rss_transport=httpx.MockTransport(response)),
        headers=HEADERS,
    ) as client:
        import_feed(client)
        presence(client, 'rss')
        card = wait_cards(client)[0]
        value = wait_for(
            client,
            lambda: value if bool(reasons(value := client.get('/api/v3/publication/' + card['id']).json())) else None,
        )
        assert body_text(value) == 'Own excerpt'
        status = client.get('/api/v3/status/details')
        assert status.status_code == 200
        assert any(
            resource == {'kind': 'material', 'material_id': card['id']}
            for problem in status.json()['problems']['current']
            for resource in problem['affected']
        )
        missing[0] = False
        client.post('/api/v3/materials/' + card['id'] + '/retry')
        wait_for(
            client, lambda: 'Retrieved article' in body_text(client.get('/api/v3/publication/' + card['id']).json())
        )
