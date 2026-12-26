import {syntheticChoices} from './settings-actions.ts';
import {test} from 'node:test';
import {expect} from 'playwright/test';
import {productionReader} from './http-reader';
import {addSources} from './connections';
import {artifactPath} from './artifacts';

for (const initial of ['ready', 'error'] as const)
  test(`common YouTube publication: ${initial} captions and independent cover`, {timeout: 45000}, async (t) => {
    const r = await productionReader(t, {publicationPipeline: true});
    await r.setYoutubeState(initial);
    await r.setMediaState('held');
    await r.api('processors/codex', 'PUT', syntheticChoices);
    await r.api('settings/oko/global', 'PATCH', {theses: true, prompt_filters: ''});
    await r.openReader();
    await addSources(r.api, [
      ['https://www.youtube.com/feeds/videos.xml?channel_id=UCaaaaaaaaaaaaaaaaaaaaaa', 'Synthetic YouTube', 'Inbox'],
    ]);
    for (const feed of (await r.api('subscriptions')).feeds)
      await r.api('feeds/' + feed.id, 'PATCH', {public_ai: true});
    await expect(r.page.locator('[data-card]')).toHaveCount(1);
    await r.page.locator('[data-card]').click();
    const card = (await r.api('cards')).items[0];
    expect(card.source_url).toBe('https://www.youtube.com/watch?v=abcdefghijk');
    if (initial === 'error') {
      await expect(r.page.locator('#completeness')).toContainText('Synthetic caption error');
      expect((await r.api(`publication/${card.id}`)).summarized_content.points).toBeUndefined();
      await r.page.screenshot({path: artifactPath('youtube-caption-error.png')});
      await r.setYoutubeState('missing');
      await r.page.getByRole('button', {name: 'Retry Download', exact: true}).click();
      await expect
        .poll(
          async () => {
            const m = await r.api(`publication/${card.id}`);
            return m.summarized_content.points?.length;
          },
          {timeout: 15000},
        )
        .toBe(0);
      // The API can be ahead of the page. Only a displayed result makes the next captions a new version.
      const update = r.page.getByRole('button', {name: 'Show new version', exact: true});
      await expect
        .poll(
          async () => {
            if (await update.isVisible()) await update.click();
            return r.page.locator('#ai-status').textContent();
          },
          {timeout: 15000},
        )
        .toBe('Summary ready');
      await r.page.screenshot({path: artifactPath('youtube-caption-missing.png')});
      await r.setYoutubeState('ready');
      await r.page.getByRole('button', {name: 'Retry Download', exact: true}).click();
      await expect(r.page.getByRole('button', {name: 'Show new version', exact: true})).toBeVisible({timeout: 15000});
      await r.page.getByRole('button', {name: 'Show new version', exact: true}).click();
    }
    await expect(r.page.locator('#text')).toContainText('Raw YouTube captions.');
    await expect
      .poll(async () => Boolean((await r.api(`publication/${card.id}`)).summarized_content.points?.length))
      .toBe(true);
    const material = await r.api(`publication/${card.id}`);
    expect(
      material.media.some(
        (a) => a.role === 'attachment' && a.kind === 'image' && a.status === 'pending_download' && a.url === null,
      ),
    ).toBe(true);
    await r.page.screenshot({path: artifactPath(`youtube-${initial}-captions-before-cover.png`)});
    await r.setMediaState('ready');
    await expect
      .poll(async () => {
        const m = await r.api(`publication/${card.id}`);
        return m.media.some(
          (a) => a.role === 'attachment' && a.kind === 'image' && a.status === 'ready' && a.url !== null,
        );
      })
      .toBe(true);
    await expect(r.page.locator('#images img')).toHaveAttribute('src', /^blob:/);
    await expect(r.page.locator('#text')).toContainText('Raw YouTube captions.');
    await expect(r.page.locator('#theses li')).toHaveCount(1);
    await r.page.screenshot({path: artifactPath(`youtube-${initial}-complete.png`)});
  });
