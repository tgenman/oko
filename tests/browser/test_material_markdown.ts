import {text} from './publication-facts';
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {reader, material, expect} from './support';
import {productionReader} from './http-reader';
import {addSources} from './connections';

test('Markdown publication links travel through the production HTTP reader unchanged', async (t) => {
  const {page, api, origin, token} = await productionReader(t);
  await api('settings/oko/global', 'PATCH', {theses: false, originals: false});
  await addSources(api, [['https://a.test/markdown-feed', 'Markdown', 'Тексты']]);
  await page.goto(origin + '/#token=' + token);
  await expect(page.locator('#cards button')).toHaveCount(1);
  await page.locator('#cards button').click();
  const link = page.locator('#text').getByRole('link', {name: 'YouTube Christa Pike 911 Calls', exact: true});
  await expect(link).toHaveAttribute('href', 'https://youtu.be/BPoce9VGatE');
  await expect(page.locator('#text').getByRole('link', {name: 'Статья', exact: true})).toHaveAttribute(
    'href',
    'https://www.upstartsmedia.com/p/tolan-raises-30m-for-ai-companion-you-trust',
  );
  const cards = (await api('cards')).items;
  const response = await api(`publication/${cards[0]!.id}`);
  assert.notEqual(response.status, 'pending_collection');
  assert.ok(text(response).includes('[YouTube\n\nChrista Pike 911 Calls](https://youtu.be/\n  BPoce9VGatE)'));
  assert.ok(
    text(response).endsWith('[Статья](https://www.upstartsmedia.com/p/tolan-raises-30m-for-ai-companion-you-trust)'),
  );
  assert.equal(await page.locator('#text').locator('xpath=ancestor::details').count(), 0);
});

test('filtered publication keeps a collapsed full original, media and restorable Markdown text', async () => {
  const r = await reader();
  try {
    const item = material('A', {
      text: '[Статья](https://example.net/story)\n\nРеклама',
      media: [
        {
          id: 'image',
          name: 'image',
          size_bytes: null,
          source_url: null,
          status: 'ready',
          reason_code: null,
          reason_message: null,
          kind: 'image',
          role: 'image',
          url: '/api/v3/materials/A/images/x.png',
          mime: null,
        },
      ],
      filtered_content: {
        hidden: false,
        reason: 'Убрана реклама',
        removed: [{publication_id: 'A', block_index: 0, text: 'Реклама'}],
        blocks: [{type: 'text', role: 'body', text: '[Статья](https://example.net/story)\n\n'}],
      },
      jobs: [
        {operation: 'filter', object_id: 'A', status: 'done', reason_code: null, reason_message: null, retry_at: null},
      ],
    });
    await r.start([item]);
    await r.page.evaluate(() =>
      readerTransport.replies.set('/api/v3/materials/A/images/x.png', {
        base64: 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jL1sAAAAASUVORK5CYII=',
        mime: 'image/png',
      }),
    );
    await r.page.locator('[data-card="A"]').click();
    await expect(r.page.locator('#filtered-text').getByRole('link', {name: 'Статья'})).toBeVisible();
    await expect(r.page.locator('#filtered-text')).not.toContainText('Реклама');
    await expect(r.page.locator('#filtered-text')).toHaveText('Статья');
    await expect(r.page.locator('#original-panel')).not.toHaveAttribute('open');
    await expect(r.page.locator('#images img')).toBeVisible();
    await r.page.locator('#original-panel summary').click();
    await expect(r.page.locator('#text').getByRole('link', {name: 'Статья'})).toBeVisible();
    await expect(r.page.locator('#text')).toContainText('Реклама');
    await expect(r.page.locator('#material img')).toHaveCount(1);
    await expect(r.page.locator('#filter-restore')).toHaveCount(0);
    const hidden = {
      ...item,
      filtered_content: {...item.filtered_content, hidden: true, reason: 'Скрыто фильтром', blocks: []},
    };
    await r.page.evaluate((hidden) => readerTransport.replies.set('/api/v3/publication/A', {body: hidden}), hidden);
    await expect(r.page.locator('#filter-status')).toContainText('Скрыто фильтром');
    await expect(r.page.locator('#text').getByRole('link', {name: 'Статья'})).toBeVisible();
    await expect(r.page.locator('#original-panel')).toHaveCount(0);
    await r.page.evaluate((item) => readerTransport.replies.set('/api/v3/publication/A', {body: item}), item);
    await expect(r.page.locator('#original-panel')).toHaveCount(1);
    await expect(r.page.locator('#original-panel')).not.toHaveAttribute('open');
    assert.deepEqual(r.errors, []);
  } finally {
    await r.close();
  }
});
