import {test} from 'node:test';
import assert from 'node:assert/strict';
import {expect} from 'playwright/test';
import {productionReader} from './http-reader';
import {openAdmin, openReading} from './admin-navigation';

test(
  'admin direct URL, navigation, power and status use the real server without browser leases',
  {timeout: 45000},
  async (t) => {
    const {page, context, origin, token, api} = await productionReader(t);
    const sessions: string[] = [];
    context.on('request', (r) => {
      if (r.url().includes('/client-sessions')) sessions.push(r.url());
    });
    await page.goto(origin + '/admin#token=' + token);
    await expect(page.locator('#admin-page')).toBeVisible();
    await expect(page.locator('#stop')).toBeEnabled();
    await expect(page.locator('#reading-page')).toBeHidden();
    await page.locator('#stop').click();
    await expect(page.locator('#stop')).toHaveText('Start');
    await expect(page.locator('#collect')).toBeDisabled();
    await openReading(page);
    await expect(page.locator('#reading-page')).toBeVisible();
    await expect(page.locator('#admin-controls')).toBeHidden();
    await expect(page.locator('#settings-open')).toBeVisible();
    await expect(page.locator('#feeds-open')).toBeVisible();
    await openAdmin(page);
    await expect(page.locator('#stop')).toHaveText('Start');
    await page.locator('#stop').click();
    await expect(page.locator('#stop')).toHaveText('Stop');
    await page.locator('#status-toggle').click();
    await expect(page.locator('#status-panel')).toBeVisible();
    await page.locator('#status-journal-open').click();
    await page.locator('#status-close').click();
    await page.locator('#admin-problems').click();
    await expect(page.locator('#status-body')).toBeVisible();
    await expect(page.locator('#status-journal')).toBeHidden();
    await page.goBack();
    await expect(page.locator('#status-panel')).toBeHidden();
    await expect(page.locator('#reading-page')).toBeVisible();
    const adminHref = await page.locator('#admin-link').getAttribute('href');
    assert.ok(adminHref?.includes('#token='));
    const other = await context.newPage();
    await other.goto(new URL(adminHref!, origin).href);
    await expect(other.locator('#stop')).toBeEnabled();
    await other.close();
    await openAdmin(page);

    await page.locator('#collection-progress').click();
    await expect(page.locator('.collection-dialog')).toBeVisible();
    await page.goBack();
    await expect(page.locator('.collection-dialog')).toBeHidden();
    await openAdmin(page);
    await page.setViewportSize({width: 390, height: 844});
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
    await openReading(page);
    await page.locator('#app-menu summary').click();
    const link = page.locator('#admin-link');
    await expect(link).toBeVisible();
    await expect
      .poll(() =>
        link.evaluate((el) => {
          const r = el.getBoundingClientRect();
          return el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
        }),
      )
      .toBe(true);
    await page.locator('.reader-toolbar-scroll').evaluate((el) => {
      const button = el.querySelector('#app-menu summary')!.getBoundingClientRect();
      const bounds = el.getBoundingClientRect();
      el.scrollLeft -= bounds.right - button.right + button.width / 2;
    });
    await expect(link).toBeVisible();
    await expect
      .poll(() =>
        link.evaluate((el) => {
          const r = el.getBoundingClientRect();
          return r.left >= 0 && r.right <= innerWidth;
        }),
      )
      .toBe(true);
    await page.locator('.reader-toolbar-scroll').evaluate((el) => {
      el.scrollLeft = 0;
    });
    await expect(page.locator('#app-menu')).not.toHaveAttribute('open', '');
    await page.locator('#app-menu summary').click();
    await expect(link).toBeVisible();
    await link.click();
    await expect(page.locator('#admin-page')).toBeVisible();
    await page.close();
    assert.equal((await api('status')).runtime_state, 'running');
    assert.equal((await api('status')).work_allowed, true);
    await api('collect', 'POST');
    const reopened = await context.newPage();
    await reopened.goto(origin + '/admin#token=' + token);
    await expect(reopened.locator('#stop')).toBeEnabled();
    assert.deepEqual(sessions, []);
  },
);
