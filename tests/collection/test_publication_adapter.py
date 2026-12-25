"""The public adapter boundary: no Store or internal publication identifiers."""

import asyncio

import httpx
import pytest

from tests.support.telegram_web import page


def test_telegram_window_is_inclusive_chronological_and_fixed():
    from oko.collection.telegram.adapter import TelegramWebAdapter

    maximum = [6]
    calls = []

    def response(request):
        before = int(request.url.params.get('before', '0'))
        calls.append(before)
        ids = [i for i in (1, 3, 5, 6, 8) if i <= maximum[0] and (not before or i < before)][-2:]
        return httpx.Response(
            200, text=page([(i, f'Post {i}') for i in ids], min(ids) if ids and min(ids) > 1 else None)
        )

    async def scenario():
        adapter = TelegramWebAdapter(httpx.MockTransport(response))
        feed = await adapter.resolve_feed('https://telegram.me/s/fixture')
        assert feed.reference.key.external_id == 'https://t.me/s/fixture'
        assert await adapter.cursor_before(feed.reference, feed.latest_cursor, 0) == feed.latest_cursor
        cursor = await adapter.cursor_before(feed.reference, feed.latest_cursor, 2)
        maximum[0] = 8
        first = await adapter.discover(feed.reference, cursor, 2)
        assert [p.metadata.reference.key.external_id for p in first.publications] == [
            'https://t.me/fixture/3',
            'https://t.me/fixture/5',
        ]
        assert first.has_more
        second = await adapter.discover(feed.reference, first.next_cursor, 2)
        assert [p.metadata.reference.key.external_id for p in second.publications] == ['https://t.me/fixture/6']
        assert not second.has_more
        replay = await adapter.discover(feed.reference, cursor, 2)
        assert replay == first
        following = await adapter.discover(feed.reference, second.next_cursor, 2)
        assert [p.metadata.reference.key.external_id for p in following.publications] == ['https://t.me/fixture/8']
        assert calls

    asyncio.run(scenario())


def test_album_counts_once_and_media_streams_to_caller_owned_output():
    from io import BytesIO
    from oko.collection.telegram.adapter import TelegramWebAdapter

    anchors = ''.join(f'<a class="grouped_media_wrap" href="https://t.me/fixture/{i}?single"></a>' for i in (5, 6))
    photo = '<a class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn.example/photo\')"></a>'

    def response(request):
        if request.url.host == 'cdn.example':
            return httpx.Response(200, content=b'photo')
        before = int(request.url.params.get('before', '0'))
        rows = [(3, 'Old'), (5, 'Album' + anchors + photo), (8, 'New')]
        return httpx.Response(200, text=page([(i, text) for i, text in rows if not before or i < before]))

    async def scenario():
        adapter = TelegramWebAdapter(httpx.MockTransport(response))
        feed = await adapter.resolve_feed('https://t.me/s/fixture')
        cursor = await adapter.cursor_before(feed.reference, feed.latest_cursor, 1)
        found = await adapter.discover(feed.reference, cursor, 10)
        assert len(found.publications) == 2
        album = found.publications[0]
        assert album.content['extra']['telegram']['members'] == [5, 6]
        assert album.metadata.reference.key.external_id == 'https://t.me/fixture/5'
        output = BytesIO()
        media = await adapter.download_media(album.metadata.reference, album.media[0], output)
        assert output.getvalue() == b'photo'
        assert media.size_bytes == 5
        assert not output.closed

    asyncio.run(scenario())


def test_album_media_preserves_the_url_of_its_own_message():
    from oko.collection.telegram.adapter import TelegramWebAdapter

    photos = ''.join(
        f'<a class="grouped_media_wrap" href="https://t.me/fixture/{i}?single"><span class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn.example/{i}.jpg\')"></span></a>'
        for i in (5, 6)
    )

    async def scenario():
        adapter = TelegramWebAdapter(
            httpx.MockTransport(lambda request: httpx.Response(200, text=page([(5, 'Album' + photos)])))
        )
        feed = await adapter.resolve_feed('https://t.me/s/fixture')
        found = await adapter.discover(feed.reference, feed.latest_cursor, 10)
        assert [(m.source_url, m.publication_url) for m in found.publications[0].media] == [
            ('https://cdn.example/5.jpg', 'https://t.me/fixture/5'),
            ('https://cdn.example/6.jpg', 'https://t.me/fixture/6'),
        ]

    asyncio.run(scenario())


def test_failed_page_can_retry_same_window_without_admitting_new_posts():
    from oko.collection.adapters import AdapterException, AdapterErrorKind
    from oko.collection.telegram.adapter import TelegramWebAdapter

    failing = [False]
    maximum = [6]

    def response(request):
        before = int(request.url.params.get('before', '0'))
        if failing[0] and before == 5:
            return httpx.Response(503)
        ids = [i for i in (1, 3, 5, 6, 8) if i <= maximum[0] and (not before or i < before)][-2:]
        return httpx.Response(
            200, text=page([(i, f'Post {i}') for i in ids], min(ids) if ids and min(ids) > 1 else None)
        )

    async def scenario():
        adapter = TelegramWebAdapter(httpx.MockTransport(response))
        feed = await adapter.resolve_feed('https://t.me/s/fixture')
        cursor = await adapter.cursor_before(feed.reference, feed.latest_cursor, 2)
        failing[0] = True
        try:
            await adapter.discover(feed.reference, cursor, 10)
        except AdapterException as error:
            assert error.issue.kind == AdapterErrorKind.temporary
        else:
            raise AssertionError('A failed page must not look like end of history')
        failing[0] = False
        maximum[0] = 8
        retried = await adapter.discover(feed.reference, cursor, 10)
        assert [p.metadata.reference.key.external_id for p in retried.publications] == [
            'https://t.me/fixture/3',
            'https://t.me/fixture/5',
            'https://t.me/fixture/6',
        ]

    asyncio.run(scenario())


@pytest.mark.parametrize('broken_url', ['https://t.me/another/99', 'https://[bad/5'])
def test_broken_record_preserves_other_posts_and_known_key_for_fetch(broken_url):
    from oko.collection.telegram.adapter import TelegramWebAdapter

    bad_album = '<a class="grouped_media_wrap" href="' + broken_url + '"></a>'
    html = page([(3, 'Good'), (5, 'Malformed album' + bad_album), (6, 'Other')])

    async def scenario():
        adapter = TelegramWebAdapter(httpx.MockTransport(lambda request: httpx.Response(200, text=html)))
        feed = await adapter.resolve_feed('https://t.me/s/fixture')
        cursor = await adapter.cursor_before(feed.reference, feed.latest_cursor, 2)
        found = await adapter.discover(feed.reference, cursor, 10)
        assert [p.metadata.reference.key.external_id for p in found.publications] == [
            'https://t.me/fixture/3',
            'https://t.me/fixture/5',
            'https://t.me/fixture/6',
        ]
        assert found.publications[1].needs_fetch
        assert found.publications[1].content == {'extra': {'telegram': {'members': [5]}}}
        assert any(
            issue.publication.key.external_id == 'https://t.me/fixture/5' for issue in found.issues if issue.publication
        )

    asyncio.run(scenario())


def test_telegram_media_uses_saved_locator_without_rechecking_post():
    from io import BytesIO
    from oko.collection.telegram.adapter import TelegramWebAdapter

    path = ['old']
    calls = []

    def response(request):
        calls.append(str(request.url))
        if request.url.host == 'cdn.example':
            return httpx.Response(200, content=b'old')
        return httpx.Response(
            200,
            text=page(
                [
                    (
                        5,
                        'Photo<a class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn.example/'
                        + path[0]
                        + '\')"></a>',
                    )
                ]
            ),
        )

    async def scenario():
        adapter = TelegramWebAdapter(httpx.MockTransport(response))
        feed = await adapter.resolve_feed('https://t.me/s/fixture')
        found = await adapter.discover(feed.reference, feed.latest_cursor, 10)
        post = found.publications[0]
        path[0] = 'replacement'
        before = list(calls)
        output = BytesIO()
        await adapter.download_media(post.metadata.reference, post.media[0], output)
        assert output.getvalue() == b'old'
        assert calls == before + ['https://cdn.example/old']

    asyncio.run(scenario())


def test_no_usable_keys_is_diagnosed_instead_of_confirming_empty_source():
    from oko.collection.adapters import AdapterException, AdapterErrorKind
    from oko.collection.telegram.adapter import TelegramWebAdapter

    html = page([(3, 'Unknown identity')]).replace('data-post="fixture/3"', 'data-post="bogus"')

    async def scenario():
        adapter = TelegramWebAdapter(httpx.MockTransport(lambda request: httpx.Response(200, text=html)))
        try:
            await adapter.resolve_feed('https://t.me/s/fixture')
        except AdapterException as error:
            assert error.issue.kind == AdapterErrorKind.permanent
            assert error.issue.code == 'source_identity_unavailable'
        else:
            raise AssertionError('Malformed source must not be classified as empty')

    asyncio.run(scenario())


def test_canonical_telegram_returns_telegraph_reference_without_fetching_the_article():
    from oko.collection.telegram.adapter import TelegramWebAdapter
    from oko.collection.adapters import Platform

    calls = []

    def respond(request):
        calls.append(str(request.url))
        return httpx.Response(200, text=page([(11, 'Post <a href="https://telegra.ph/Fixture">article</a>')]))

    async def scenario():
        adapter = TelegramWebAdapter(httpx.MockTransport(respond), linked_descriptions=True)
        feed = await adapter.resolve_feed('https://t.me/s/fixture')
        result = await adapter.discover(feed.reference, feed.latest_cursor, 10)
        (value,) = result.publications
        assert not value.needs_fetch
        (ref,) = value.linked_publications
        assert ref.key.platform == Platform.telegraph and ref.key.external_id == 'https://telegra.ph/Fixture'
        fetched = await adapter.fetch(value.metadata.reference)
        assert fetched.linked_publications == (ref,)
        assert all('api.telegra.ph' not in url for url in calls)

    asyncio.run(scenario())


def test_telegram_adapter_returns_display_blocks_without_legacy_manifest():
    from oko.collection.telegram.adapter import TelegramWebAdapter

    async def scenario():
        adapter = TelegramWebAdapter(httpx.MockTransport(lambda _: httpx.Response(200, text=page([(11, 'Post text')]))))
        feed = await adapter.resolve_feed('https://t.me/s/fixture')
        result = await adapter.discover(feed.reference, feed.latest_cursor, 10)
        (value,) = result.publications
        assert value.content['extra']['telegram'] == {'members': [11]}
        assert value.content['blocks'] == [{'type': 'text', 'role': 'body', 'text': 'Post text'}]

    asyncio.run(scenario())
