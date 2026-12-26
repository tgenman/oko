import {test} from 'node:test';
import {expect} from 'playwright/test';
import {productionReader} from './http-reader';

test(
  'refresh minutes and Telegram request limits validate, persist and reset independently',
  {timeout: 40000},
  async (t) => {
    const {page, api, openReader} = await productionReader(t);
    await openReader();
    for (const [endpoint, title, label, original, changed, invalid] of [
      ['settings/feed-refresh', 'Feed Refresh Interval', 'Interval (minutes)', 15, 25, ['0', '1441', '1.5', '']],
      ['settings/telegram-http', 'Telegram Request Limit', 'Requests per second', 2, 0.5, ['0', '10.1', '0.09', '']],
    ] as const) {
      const settings = () => api(endpoint);
      const open = async () => {
        await page.locator('#settings-open').click();
        await page.getByRole('button', {name: title, exact: true}).click();
      };
      await open();
      const input = page.getByRole('spinbutton', {name: label, exact: true});
      const save = page.getByRole('button', {name: 'Save', exact: true});
      await expect(input).toHaveValue(String(original));
      await input.fill(String(changed));
      expect((await settings()).value).toBe(original);
      await save.click();
      await expect(page.locator('#settings-message')).toHaveText('Setting saved');
      expect((await settings()).value).toBe(changed);
      for (const value of invalid) {
        await input.fill(value);
        await save.click();
        expect(await input.evaluate((node: HTMLInputElement) => node.validity.valid)).toBe(false);
        expect((await settings()).value).toBe(changed);
      }
      await page.getByRole('button', {name: 'Discard Change', exact: true}).click();
      await expect(input).toHaveValue(String(changed));
      await page.locator('#settings-close').click();
      await open();
      await expect(input).toHaveValue(String(changed));
      await page.getByRole('button', {name: 'Reset', exact: true}).click();
      await expect(input).toHaveValue(String(original));
      expect((await settings()).origin.scope).toBe('default');
      await page.setViewportSize({width: 390, height: 844});
      expect(await page.locator('#settings-dialog').evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(
        true,
      );
      await page.locator('#settings-close').click();
      await page.setViewportSize({width: 1280, height: 900});
    }
  },
);
