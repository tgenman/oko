import {test} from 'node:test';
import {expect} from 'playwright/test';
import {productionReader} from './http-reader';
import {artifactPath} from './artifacts';

test('whole Telegram post uses link card C separately from audio and large video', {timeout: 45000}, async (t) => {
  const {page, api, openReader, context} = await productionReader(t);
  await api('v3/settings/oko/global', 'PATCH', {theses: false, prompt_filters: '', telegram_http_rps: 10});
  expect((await api('status')).work_allowed).toBe(true);
  const sessions: string[] = [];
  context.on('request', (r) => {
    if (r.url().includes('/client-sessions')) sessions.push(r.url());
  });
  await api('v3/telegram/connect', 'POST', {source_locator: '@postunavailable', folder: 'News'});
  await openReader();
  const post = page.locator('[data-card]').filter({hasText: 'Пост доступен только в Telegram'});
  await expect(post).toBeVisible({timeout: 15000});
  await post.click();
  await expect(page.locator('#title')).toHaveText('Пост доступен только в Telegram');
  await expect(page.locator('#source-unavailable')).toContainText('Публикация недоступна для веб-просмотра');
  await expect(page.locator('#completeness')).toContainText('Incomplete item');
  await expect(page.locator('#source-unavailable a')).toHaveAttribute('href', 'https://t.me/postunavailable/13');
  await expect(page.locator('#source-unavailable a')).toHaveText('Open original ↗');
  await page.locator('#source-unavailable a').focus();
  await expect(page.locator('#source-unavailable a')).toBeFocused();
  await expect(page.locator('#retry')).toBeVisible();
  await expect(page.locator('#text')).toHaveText('');
  await expect(page.locator('#theses-panel')).toBeHidden();
  await expect(page.locator('#filter-panel')).toBeHidden();
  await page.locator('[data-card]').filter({hasText: 'External audio post'}).click();
  await expect(page.locator('#source-unavailable')).toHaveCount(0);
  await expect(page.locator('#text [aria-label="External media"]')).toContainText('Open original');
  await page.locator('[data-card]').filter({hasText: 'External video post'}).click();
  await expect(page.locator('#source-unavailable')).toHaveCount(0);
  await expect(page.locator('#text [aria-label="External media"]')).toContainText(
    'File exceeds the available size limit.',
  );
  await post.click();
  await expect(page.locator('#source-unavailable')).toBeVisible();
  await expect(page.locator('#text [aria-label="External media"]')).toHaveCount(0);
  await page.setViewportSize({width: 390, height: 844});
  await page.locator('#source-unavailable').screenshot({path: artifactPath('telegram-whole-post-C-narrow.png')});
  // The post stays readable through its link, but there is nothing to repair.
  const status = await api('v3/status/details');
  expect(JSON.stringify(status.problems)).not.toContain('Публикация недоступна для веб-просмотра');
  const collection = (await api('v3/collection-status')) as {sources: {error_count: number}[]};
  expect(collection.sources.map((source) => source.error_count)).toEqual([0]);
  await page.close();
  expect((await api('status')).runtime_state).toBe('running');
  expect(sessions).toEqual([]);
});
