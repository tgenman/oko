import {openReading} from './admin-navigation';
import {test} from 'node:test';
import {expect} from 'playwright/test';
import {productionReader} from './http-reader.ts';

test('lost settings response reloads saved state once and keeps a newer draft', {timeout: 20000}, async (t) => {
  const {page, origin, token} = await productionReader(t);
  let sent = 0;
  let release: () => void = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route('**/api/v3/settings/oko/global', async (route) => {
    if (route.request().method() !== 'PATCH') return route.continue();
    sent++;
    await route.fetch();
    await held;
    await route.abort();
  });
  await page.goto(origin + '/#token=' + token);
  await openReading(page);
  await page.locator('#settings-open').click();
  await page.locator('[data-settings-target="prompts"]').click();
  await page.locator('[data-settings-target="field/prompt_theses"]:visible').click();
  await page.locator('#setting-prompt_theses').fill('Сохранённый текст');
  await page.locator('#setting-save-prompt_theses').click();
  await expect.poll(() => sent).toBe(1);
  await page.locator('#setting-prompt_theses').fill('Более новый черновик');
  release();
  await expect(page.locator('#setting-save-prompt_theses')).toBeEnabled();
  await expect(page.locator('#setting-prompt_theses')).toHaveValue('Более новый черновик');
  await expect(page.locator('.reader-failure')).toContainText('Connection to Oko lost');
  expect(sent).toBe(1);
  const response = await page.request.get(origin + '/api/v3/settings/oko/global', {
    headers: {Authorization: 'Bearer ' + token},
  });
  expect((await response.json()).effective.prompt_theses.value).toBe('Сохранённый текст');
});
