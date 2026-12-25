import {addSources} from './connections';
import {test} from 'node:test';
import {expect} from 'playwright/test';
import {productionReader} from './http-reader.ts';
import {artifactPath} from './artifacts.ts';

test(
  'production HTTP saves choices, reads provenance and recreates material from the browser',
  {timeout: 30000},
  async (t) => {
    const {page, api, openReader} = await productionReader(t);
    const errors: string[] = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await api('settings/oko/global', 'PATCH', {theses: false, prompt_filters: ''});
    const plan = await addSources(api, [['https://a.test/feed', 'Статьи', 'Наука']]);
    const feed = plan.feeds[0];
    await openReader();
    await expect(page.locator('#collect')).toBeEnabled();
    await page.locator('#settings-open').click();
    await page.locator('[data-settings-target="models"]').click();
    await page.locator('[data-settings-target="codex"]').click();
    await expect(page.locator('#codex-theses-model')).toHaveValue('synthetic');
    await page.locator('#codex-save').click();
    await expect(page.locator('#codex-choice-status')).toContainText('saved');
    expect((await api('processors/codex')).configuration!.theses).toEqual({
      model: 'synthetic',
      reasoning_effort: 'low',
      fast: false,
    });
    await page.locator('#settings-close').click();
    await api('feeds/' + feed.id, 'PATCH', {public_ai: true});
    await api('settings/oko/global', 'PATCH', {theses: true});
    await expect
      .poll(
        async () =>
          (await Promise.all((await api('cards')).items.map((c) => api(`publication/${c.id}`)))).some(
            (c) => c.summarized_content.points,
          ),
        {timeout: 10000},
      )
      .toBe(true);
    await page.locator('#cards button').click();
    await page.locator('#processing-details summary').click();
    await expect(page.locator('#processing-provenance')).toContainText('synthetic');
    await expect(page.locator('#processing-provenance')).toContainText('Fast disabled');
    const completed = page.waitForResponse(
      (response) => response.url().endsWith('/regenerate') && response.request().method() === 'POST',
    );
    await page.locator('#regenerate').click();
    expect((await completed).status()).toBe(200);
    await expect(page.locator('#ai-status')).toHaveText('Summary ready');
    expect(errors).toEqual([]);
  },
);

test(
  'model screens save connection and independent Codex choices through production HTTP',
  {timeout: 30000},
  async (t) => {
    const {page, api, openReader} = await productionReader(t);
    await page.setViewportSize({width: 1280, height: 900});
    await openReader();
    await expect(page.locator('#collect')).toBeEnabled();
    await page.locator('#settings-open').click();
    await page.locator('[data-settings-target="models"]').click();
    await page.getByRole('button', {name: 'llama.cpp', exact: true}).click();
    await page.locator('#llamacpp-endpoint').fill('http://127.0.0.1:18080');
    await page.locator('#llamacpp-model').fill('synthetic-local');
    await page.locator('#llamacpp-local').check();
    await page.locator('#llamacpp-save').click();
    await expect(page.locator('#llamacpp-status')).toContainText('saved');
    expect((await api('processors/llamacpp')).configuration).toMatchObject({
      endpoint: 'http://127.0.0.1:18080',
      model: 'synthetic-local',
      local_execution: true,
    });
    await page.locator('#settings-dialog .settings-back').click();
    await page.getByRole('button', {name: 'Codex', exact: true}).click();
    await expect(page.locator('#codex-choices fieldset')).toHaveCount(2);
    await expect(page.locator('#codex-theses-effort')).toHaveValue('low');
    await expect(page.locator('#codex-theses-fast')).not.toBeChecked();
    await page.locator('#codex-save').click();
    await expect(page.locator('#codex-choice-status')).toContainText('saved');
    const config = (await api('processors/codex')).configuration;
    expect(config!.theses).toEqual({model: 'synthetic', reasoning_effort: 'low', fast: false});
    expect(Object.keys(config!).sort()).toEqual(['filter', 'theses']);
    expect(config!.filter).toEqual({model: 'synthetic', reasoning_effort: 'low', fast: false});
    const width = await page
      .locator('#settings-dialog')
      .evaluate((dialog) => ({scroll: dialog.scrollWidth, client: dialog.clientWidth}));
    expect(width.scroll).toBeLessThanOrEqual(width.client + 1);
    const screenshot = artifactPath('react-models-desktop.png');
    await page.screenshot({path: screenshot, fullPage: true});
    console.log('Models screenshot: ' + screenshot);
  },
);
