import {test} from 'node:test';
import {expect} from 'playwright/test';
import {productionReader} from './http-reader';
import {artifactPath} from './artifacts';
import {feedOptions} from './settings-actions';

test('real HTTP Telegram web: connection, duplicate, local removal and restoration', {timeout: 45000}, async (t) => {
  const {page, api, origin, token} = await productionReader(t);
  const chooseFolder = async () => {
    const picker = page.locator('#telegram-folder');
    if (
      await picker
        .locator('option')
        .filter({hasText: /^News$/})
        .count()
    )
      await picker.selectOption({label: 'News'});
    else await page.locator('#telegram-folder-new').fill('News');
  };
  await api('v3/settings/oko/global', 'PATCH', {theses: false, prompt_filters: ''});
  await page.goto(origin + '/#token=' + token);
  await page.locator('#add-open').click();
  await page.locator('#add-telegram-tab').click();
  await page.locator('#telegram-peer').fill('@fixture');
  await page.screenshot({path: artifactPath('telegram-connect-desktop.png')});
  await page.setViewportSize({width: 390, height: 844});
  await page.locator('#telegram-add').scrollIntoViewIfNeeded();
  await page.screenshot({path: artifactPath('telegram-connect-mobile.png')});
  await page.setViewportSize({width: 1280, height: 900});
  const created = page.waitForResponse(
    (r) => r.url().endsWith('/api/v3/telegram/connect') && r.request().method() === 'POST',
  );
  await chooseFolder();
  await page.locator('#telegram-add').click();
  const connected = await created;
  expect(connected.status(), await connected.text()).toBe(200);
  const old = (await connected.json()).feed_id;
  await expect(page.locator('#feeds-dialog')).toBeVisible();
  await feedOptions(page);
  await expect(page.locator('#feed-options')).toContainText('Web Access');
  await expect(page.locator('#history-progress')).toContainText('20');
  await page.locator('#feeds-close').click();
  await page.locator('[data-card]').first().click();
  await expect(page.locator('#text')).toContainText('Веб-публикация без аккаунта');
  await expect(page.locator('#text')).toContainText('Полный текст статьи сохранён локально.');
  await expect(page.locator('.linked-publication img')).toBeVisible();
  await expect(page.locator('#completeness')).toContainText('External embed not saved locally');
  await page.locator('#add-open').click();
  await page.locator('#add-telegram-tab').click();
  await page.locator('#telegram-peer').fill('https://t.me/s/fixture/11');
  await chooseFolder();
  await page.locator('#telegram-add').click();
  await expect(page.getByRole('dialog', {name: 'Source already added'})).toBeVisible();
  await expect(page.locator('#telegram-duplicate')).toContainText('Web Access');
  await page.screenshot({path: artifactPath('telegram-duplicate-mobile.png')});
  await page.locator('#telegram-duplicate-close').click();
  await page.locator('#add-close').click();
  await page.locator('#feeds-open').click();
  await page.locator('#feed-tree [data-owner="feed/' + old + '"]').click();
  await feedOptions(page);
  await page.locator('#feed-delete').click();
  await expect(page.locator('#feed-delete-confirm')).toContainText('will not be deleted or marked as read');
  await page.screenshot({path: artifactPath('telegram-delete-mobile.png')});
  await page.locator('#feed-delete-confirm-action').click();
  await expect(page.locator('#feed-tree [data-owner="feed/' + old + '"]')).toHaveCount(0);
  await page.locator('#feeds-close').click();
  await page.locator('#add-open').click();
  await page.locator('#add-telegram-tab').click();
  await page.locator('#telegram-peer').fill('@fixture');
  const again = page.waitForResponse(
    (r) => r.url().endsWith('/api/v3/telegram/connect') && r.request().method() === 'POST',
  );
  await chooseFolder();
  await page.locator('#telegram-add').click();
  expect((await (await again).json()).feed_id).toBe(old);
  await expect(page.locator('#feeds-dialog')).toBeVisible();
  await page.locator('#feeds-close').click();
});
