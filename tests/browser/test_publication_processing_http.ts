import {syntheticChoices} from './settings-actions.ts';
import {test} from 'node:test';
import {expect} from 'playwright/test';
import {productionReader} from './http-reader';
import {artifactPath} from './artifacts';
import {editSetting} from './settings-actions';

test(
  'latest publication keeps accepted theses after failed regeneration and hides Restore',
  {timeout: 45000},
  async (t) => {
    const r = await productionReader(t, {publicationPipeline: true});
    await r.setProcessingState('ready');
    await r.updatePublication('Открылась библиотека. Реклама: купите курс.');
    await r.api('processors/codex', 'PUT', syntheticChoices);
    await r.api('settings/oko/global', 'PATCH', {
      theses: true,
      prompt_filters: 'Убери рекламу.',
      telegram_http_rps: 10,
    });
    await r.openReader();
    await r.api('telegram/connect', 'POST', {
      source_locator: '@lateststate',
      folder: 'Inbox',
      initial_history: {mode: 'count', count: '1'},
    });
    for (const feed of (await r.api('subscriptions')).feeds)
      await r.api('feeds/' + feed.id, 'PATCH', {public_ai: true});
    await expect
      .poll(
        async () => {
          const cards = (await r.api('cards')).items;
          return (
            cards.length === 1 && (await r.api(`publication/${cards[0].id}`)).summarized_content.points !== undefined
          );
        },
        {timeout: 15000},
      )
      .toBe(true);
    await r.page.locator('[data-card]').click();
    await expect(r.page.locator('#filter-status')).toContainText('Реклама');
    await expect(r.page.getByRole('button', {name: 'Restore Item', exact: true})).toBeHidden();
    await expect(r.page.locator('#text')).toContainText('Открылась библиотека.');
    const summary = r.page.locator('#theses');
    await expect(summary).toContainText('Просмотрено удаляет текст.');
    const accepted = await summary.textContent();
    await r.setProcessingState('error');
    await r.page.getByRole('button', {name: 'Regenerate', exact: true}).click();
    await expect
      .poll(async () => {
        const cards = (await r.api('cards')).items;
        return (await r.api(`publication/${cards[0].id}`)).jobs.find((job) => job.operation === 'theses')?.status;
      })
      .toBe('pending');
    await expect(summary).toHaveText(accepted!);
    await summary.scrollIntoViewIfNeeded();
    await r.page.screenshot({path: artifactPath('publication-processing-failed-regeneration.png')});
    await r.page.locator('#settings-open').click();
    await editSetting(r.page, 'prompt_filters');
    await r.page.locator('#setting-prompt_filters').fill('');
    await r.page.getByRole('button', {name: 'Save', exact: true}).click();
    await expect(r.page.locator('#settings-message')).toHaveText('Setting saved');
    await r.page.locator('#settings-close').click();
    await expect(summary).toHaveText(accepted!);
    await expect(r.page.locator('#filter-status')).toContainText('Filter out of date');
    await expect(r.page.locator('#filter-status')).toContainText('Реклама');
    await r.page.screenshot({path: artifactPath('publication-processing-settings-retained.png')});
  },
);
