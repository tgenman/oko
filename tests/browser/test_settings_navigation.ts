import {addSources} from './connections';
import {test} from 'node:test';
import {reader, expect} from './support.ts';
import {editSetting, settingsHome} from './settings-actions.ts';

test('folder field resets preserve other overrides and new drafts', async () => {
  const r = await reader();
  try {
    const plan = await addSources(r.api, [['https://source.test/feed', 'Источник', 'Наука']]);
    const folder = plan.folders[0],
      feed = plan.feeds[0];
    await r.api('settings/oko/global', 'PATCH', {prompt_theses: 'Global prompt'});
    await r.api(`settings/folder/${folder.id}`, 'PATCH', {prompt_theses: 'Folder prompt', originals: false});
    await r.start([]);
    await r.page.evaluate(
      ({folder, feed}) => {
        readerTransport.native.add('/api/v3/subscriptions');
        for (const path of ['oko/global', 'folder/' + folder.id, 'feed/' + feed.id])
          readerTransport.native.add('/api/v3/settings/' + path);
      },
      {folder, feed},
    );
    await r.page.locator('#feeds-open').click();
    await r.page.locator('#feed-tree').getByRole('button', {name: 'Наука', exact: true}).click();
    await editSetting(r.page, 'prompt_theses');
    await expect(r.page.locator('#setting-prompt_theses')).toHaveValue('Folder prompt');
    await r.page.getByRole('button', {name: 'Reset', exact: true}).click();
    await expect(r.page.locator('#setting-prompt_theses')).toHaveValue('Global prompt');
    const result = await r.api(`settings/folder/${folder.id}`);
    expect(result.overrides.originals).toBe(false);
    expect(result.overrides.prompt_theses).toBeUndefined();
    await r.page.locator('#setting-prompt_theses').fill('Unsaved prompt');
    await r.page.locator('#feed-tree').getByRole('button', {name: 'Источник', exact: true}).click();
    await expect(r.page.getByRole('button', {name: 'Объединение событий', exact: true})).toHaveCount(0);
    await expect(r.page.locator('#feed-folder')).toBeVisible();
    await r.page.getByRole('button', {name: 'Reading', exact: true}).click();
    await expect(r.page.getByRole('button', {name: /Show Original Publication/})).toHaveCount(0);
    await expect(r.page.locator('#setting-originals')).toHaveCount(0);
    await settingsHome(r.page);
    await r.page.getByRole('button', {name: 'Connection and Options', exact: true}).click();
    await expect(r.page.locator('#feed-folder')).toBeHidden();
    await r.page.locator('#feed-tree').getByRole('button', {name: 'Наука', exact: true}).click();
    await editSetting(r.page, 'prompt_theses');
    await expect(r.page.locator('#setting-prompt_theses')).toHaveValue('Unsaved prompt');
    expect((await r.api(`settings/folder/${folder.id}`)).effective.prompt_theses.value).toBe('Global prompt');
    expect(r.errors).toEqual([]);
  } finally {
    await r.close();
  }
});

test('prompts, empty filtering save via HTTP without saving adjacent drafts', async () => {
  const r = await reader();
  try {
    await r.start([]);
    await r.page.evaluate(() => {
      readerTransport.replies.set('/api/v3/subscriptions', {body: {folders: [], feeds: []}});
      readerTransport.native.add('/api/v3/settings/oko/global');
    });
    await r.api('settings/oko/global', 'PATCH', {prompt_filters: 'Оставлять важное', filter_enabled: true});
    await r.page.locator('#settings-open').click();
    await r.page.locator('[data-settings-target="filters"]').click();
    await r.page.locator('[data-settings-target="field/filter_enabled"]').click();
    await r.page.locator('#setting-filter_enabled').uncheck();
    await r.page.locator('#setting-save-filter_enabled').click();
    await expect(r.page.locator('#settings-message')).toHaveText('Setting saved');
    const saved = await r.api('settings/oko/global');
    expect(saved.effective.filter_enabled.value).toBe(false);
    expect(saved.effective.prompt_filters.value).toBe('Оставлять важное');
    await editSetting(r.page, 'prompt_theses');
    await r.page.locator('#setting-prompt_theses').fill('Мой черновик');
    await editSetting(r.page, 'prompt_filters');
    await r.page.locator('#setting-prompt_filters').fill('');
    await r.page.getByRole('button', {name: 'Save', exact: true}).click();
    await expect(r.page.locator('#settings-message')).toHaveText('Setting saved');
    expect((await r.api('settings/oko/global')).effective.prompt_filters.value).toBe('');
    await editSetting(r.page, 'prompt_theses');
    await expect(r.page.locator('#setting-prompt_theses')).toHaveValue('Мой черновик');
    expect((await r.api('settings/oko/global')).effective.prompt_theses.value).not.toBe('Мой черновик');
    expect(r.errors).toEqual([]);
  } finally {
    await r.close();
  }
});
