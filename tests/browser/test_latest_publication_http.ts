import {text, loading} from './publication-facts';
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {expect} from 'playwright/test';
import {productionReader} from './http-reader';
import {artifactPath} from './artifacts';

test('retry preserves collected text and media without stored history', {timeout: 30000}, async (t) => {
  const r = await productionReader(t, {publicationPipeline: true});
  await r.api('settings/oko/global', 'PATCH', {
    theses: false,
    prompt_filters: '',
    telegram_http_rps: 10,
    retry_initial_seconds: 60,
    retry_max_seconds: 60,
  });
  await r.openReader();
  await r.api('telegram/connect', 'POST', {
    source_locator: '@lateststate',
    folder: 'Inbox',
    initial_history: {mode: 'count', count: '1'},
  });
  await expect(r.page.locator('[data-card]')).toHaveCount(1);
  await expect
    .poll(async () => {
      const cards = (await r.api('cards')).items;
      return !!cards[0] && !cards[0].loading;
    })
    .toBe(true);
  await r.page.locator('[data-card]').click();
  await expect(r.page.locator('#text')).toContainText('Initial publication');
  await expect(r.page.locator('#images img')).toHaveAttribute('src', /^blob:/);
  const cards = (await r.api('cards')).items,
    id = cards[0].id;
  await r.updatePublication('Updated publication');
  await r.api(`materials/${id}/retry`, 'POST');
  await expect
    .poll(async () => {
      const material = await r.api(`publication/${id}`);
      return material.status !== 'pending_collection' && text(material) === 'Initial publication' && !loading(material);
    })
    .toBe(true);
  await r.page.reload();
  await expect(r.page.locator('[data-card]')).toHaveCount(1);
  await r.page.locator('[data-card]').click();
  await expect(r.page.locator('#text')).toContainText('Initial publication');
  await expect(r.page.locator('#images img')).toHaveAttribute('src', /^blob:/);
  await expect(r.page.locator('#versions')).toBeHidden();
  const current = await r.api(`publication/${id}`);
  assert.notEqual(current.status, 'pending_collection');
  assert.equal('previous_versions' in current, false);
  await r.page.screenshot({path: artifactPath('latest-publication-desktop.png')});
  await r.page.setViewportSize({width: 390, height: 844});
  await r.page.locator('#text').scrollIntoViewIfNeeded();
  await r.page.screenshot({path: artifactPath('latest-publication-mobile.png')});
  await r.page.locator('#viewed').click();
  await expect(r.page.locator('[data-card]')).toHaveCount(0);
  await expect(r.page.locator('#text')).toContainText('Initial publication');
  await r.page.reload();
  await expect(r.page.locator('#material')).toBeHidden();
});

test('reader rebuilds the publication from its context menu', {timeout: 30000}, async (t) => {
  const r = await productionReader(t, {publicationPipeline: true});
  await r.api('settings/oko/global', 'PATCH', {
    theses: false,
    prompt_filters: '',
    telegram_http_rps: 10,
    retry_initial_seconds: 60,
    retry_max_seconds: 60,
  });
  await r.openReader();
  await r.api('telegram/connect', 'POST', {
    source_locator: '@lateststate',
    folder: 'Inbox',
    initial_history: {mode: 'count', count: '1'},
  });
  await expect(r.page.locator('[data-card]')).toHaveCount(1);
  await expect
    .poll(async () => {
      const cards = (await r.api('cards')).items;
      return !!cards[0] && !cards[0].loading;
    })
    .toBe(true);
  const id = (await r.api('cards')).items[0].id;
  await r.page.locator('[data-card]').click();
  await expect(r.page.locator('#text')).toContainText('Initial publication');
  await r.updatePublication('Rebuilt publication');
  await r.setMediaState('held');
  await r.page.locator('[data-card]').click({button: 'right'});
  const command = r.page.waitForResponse(
    (response) => response.url().endsWith(`/materials/${id}/rebuild`) && response.request().method() === 'POST',
  );
  await r.page.getByRole('menuitem', {name: 'Reload Publication', exact: true}).click();
  assert.equal((await command).status(), 200);
  await expect
    .poll(async () => {
      const publication = await r.api(`publication/${id}`);
      return publication.jobs.some((job: any) => job.operation === 'rebuild' && job.status === 'running');
    })
    .toBe(true);
  await expect(r.page.locator('#text')).toContainText('Initial publication');
  await expect(r.page.locator('#images img')).toHaveAttribute('src', /^blob:/);
  await r.page.screenshot({path: artifactPath('publication-rebuild-waiting-desktop.png')});
  await r.setMediaState('error');
  await expect
    .poll(async () => {
      const publication = await r.api(`publication/${id}`);
      return publication.jobs.some(
        (job: any) => job.operation === 'rebuild' && job.status === 'pending' && job.reason_message,
      );
    })
    .toBe(true);
  await expect(r.page.locator('#text')).toContainText('Initial publication');
  await r.setMediaState('ready');
  await r.advanceClock(61);
  await expect
    .poll(async () => {
      const publication = await r.api(`publication/${id}`);
      return text(publication);
    })
    .toBe('Rebuilt publication');
  await r.page.reload();
  await r.page.locator('[data-card]').click();
  await expect(r.page.locator('#text')).toContainText('Rebuilt publication');
  await expect(r.page.locator('#images img')).toHaveAttribute('src', /^blob:/);
  await r.page.screenshot({path: artifactPath('publication-rebuilt-desktop.png')});
});
