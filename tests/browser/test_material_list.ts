import {openAdmin, openReading} from './admin-navigation';
import {test} from 'node:test';
import {reader, material, card, expect} from './support.ts';

test('keyboard focus does not open content and viewing focuses next without opening it', async () => {
  const r = await reader();
  try {
    await r.start([
      material('one'),
      material('two'),
      material('three', {description: 'Описание из Atom', text: 'Сохранённые субтитры'}),
    ]);
    await r.page.evaluate(() => {
      const t = readerTransport,
        [one, , three] = t.replies.get('/api/v3/cards')!.body!.items;
      for (const [id, rows] of [
        ['two', [one, three]],
        ['three', [one]],
        ['one', []],
      ] as const)
        t.replies.set('POST /api/v3/materials/' + id + '/viewed', {
          body: {ok: true},
          next: [['/api/v3/cards', {body: window.readerFixtures.cardPage([...rows])}]],
        });
    });
    await expect(r.page.locator('[data-card="one"]')).not.toContainText('Updated');
    await expect(r.page.locator('[data-card="one"] [aria-label="Публикация недоступна"]')).toHaveCount(0);
    await expect(r.page.locator('#list-title')).toHaveText('All Items');
    await expect(r.page.locator('#count-label')).toHaveText('3');
    await expect(r.page.locator('#cards .card-snippet')).toHaveCount(0);
    await expect(r.page.locator('#cards .card-kind')).toHaveCount(0);
    await expect(r.page.locator('#cards .card-preview')).toHaveCount(3);
    await r.page.locator('[data-card="one"]').focus();
    await r.page.keyboard.press('ArrowDown');
    await expect(r.page.locator('[data-card="two"]')).toBeFocused();
    await expect(r.page.locator('#material')).toBeHidden();
    await r.page.keyboard.press('Enter');
    await expect(r.page.locator('#title')).toHaveText('two');
    await openReading(r.page);
    await r.page.locator('#viewed').click();
    await expect(r.page.locator('[data-card="two"]')).toHaveCount(0);
    await expect(r.page.locator('[data-card="three"]')).toBeFocused();
    await expect(r.page.locator('#text')).toHaveText('Текст two');
    await expect(r.page.locator('#material-retained')).toBeHidden();
    await r.page.keyboard.press('Enter');
    await expect(r.page.locator('#title')).toHaveText('three');
    await expect(r.page.locator('#description')).toHaveText('Описание из Atom');
    await expect(r.page.locator('#text p').last()).toHaveText('Сохранённые субтитры');

    await openReading(r.page);
    await r.page.locator('#viewed').click();
    await expect(r.page.locator('[data-card="one"]')).toBeFocused();
    await r.page.keyboard.press('Enter');
    await openReading(r.page);
    await r.page.locator('#viewed').click();
    await expect(r.page.locator('#list-status')).toHaveText('No items');
    await expect(r.page.locator('#list-menu-toggle')).toBeFocused();
    expect(r.errors).toEqual([]);
  } finally {
    await r.close();
  }
});

test('date groups, saved sorting and displayed hidden card count use current rows', async () => {
  const r = await reader();
  try {
    const now = Date.now() / 1000;
    const input = [
      material('today', {published_at: new Date(now * 1000).toISOString()}),
      material('yesterday', {published_at: new Date((now - 86400) * 1000).toISOString()}),
      material('unknown', {published_at: null}),
    ];
    const rows = input.map(card),
      withHidden = [rows[0], {...rows[0], id: 'hidden', hidden: true}, ...rows.slice(1)];
    const hiddenPage = {items: withHidden, total: withHidden.length, next_cursor: null};
    await r.start(input, undefined, {
      '/api/v3/cards?sort=newest&show_hidden=true': hiddenPage,
      '/api/v3/cards?sort=oldest&show_hidden=true': hiddenPage,
      '/api/v3/cards?sort=oldest': hiddenPage,
    });
    await expect(r.page.locator('.date-group')).toHaveText(['Today', 'Yesterday', 'Unknown date']);
    await expect(r.page.locator('#count-label')).toHaveText('3');
    await r.page.locator('#list-menu-toggle').click();
    await r.page.locator('#show-hidden').check();
    await expect(r.page.locator('#count-label')).toHaveText('4');
    await r.page.locator('#sort').selectOption('oldest');
    await expect(r.page.locator('.date-group')).toHaveCount(3);
    await r.page.reload();
    await expect(r.page.locator('#sort')).toHaveValue('oldest');
    await expect(r.page.locator('.date-group')).toHaveCount(3);
    expect(r.errors).toEqual([]);
  } finally {
    await r.close();
  }
});

test('polling preserves row focus and anchored scroll, and returning restores area position', async () => {
  const r = await reader();
  try {
    const items = Array.from({length: 30}, (_, i) =>
      material('item-' + String(i).padStart(2, '0'), {
        published_at: new Date((1000 - i) * 1000).toISOString(),
        feed_id: i % 2 ? 'second' : 'feed',
      }),
    );
    await r.start(items);
    await r.page.evaluate((rows) => window.readerFixtures.cardWindows(rows), items.map(card));
    await r.page.evaluate(
      (items) => {
        const t = readerTransport;
        t.replies.set('/api/v3/cards?sort=newest&feed=feed', {
          body: window.readerFixtures.cardPage([
            {...items[0], id: 'new', title: 'Новый материал', published_at: new Date(2000 * 1000).toISOString()},
            ...items,
          ]),
        });
      },
      items.filter((_, index) => index % 2 === 0).map(card),
    );
    await r.page.locator('[data-card="item-20"]').focus();
    const before = await r.page.locator('[data-card="item-20"]').evaluate((n) => n.getBoundingClientRect().top);
    await r.page.evaluate(() => {
      const page = readerTransport.replies.get('/api/v3/cards')!.body!;
      page.items.unshift({
        ...page.items[0],
        id: 'new',
        title: 'Новый материал',
        published_at: new Date(2000 * 1000).toISOString(),
      });
      page.total = page.items.length;
      window.readerFixtures.cardWindows(page.items);
    });
    await expect(r.page.locator('#cards-new')).toBeVisible();
    await expect(r.page.locator('#cards-new')).toBeInViewport();
    await expect(r.page.locator('[data-card="new"]')).toHaveCount(0);
    await expect(r.page.locator('#cards button')).toHaveCount(30);
    await expect(r.page.locator('[data-card="item-20"]')).toBeFocused();
    expect(await r.page.locator('[data-card="item-20"]').evaluate((n) => n.getBoundingClientRect().top)).toBe(before);
    const allPosition = await r.page.locator('#card-scroll').evaluate((n) => n.scrollTop);
    await r.page.locator('[data-feed="feed"]').click();
    await expect(r.page.locator('#cards button')).toHaveCount(16);
    await expect(r.page.locator('#card-scroll')).toHaveJSProperty('scrollTop', 0);
    await r.page.locator('#all-folders').click();
    await expect(r.page.locator('#cards button')).toHaveCount(30);
    expect(await r.page.locator('#card-scroll').evaluate((n) => n.scrollTop)).toBe(allPosition);
    await r.page.locator('#cards-new').click();
    await expect(r.page.locator('#cards button')).toHaveCount(31);
    await expect(r.page.locator('[data-card="new"]')).toBeVisible();
    expect(r.errors).toEqual([]);
  } finally {
    await r.close();
  }
});

test('failed refresh keeps rows and retry updates current area, late failed selection is ignored', async () => {
  const r = await reader();
  try {
    await r.start([material('one'), material('two', {feed_id: 'second'})]);
    await r.page.locator('[data-card="one"]').click();
    await expect(r.page.locator('#text')).toContainText('Текст one');
    await r.page.evaluate(() => {
      const t = readerTransport;
      const folder = t.replies.get('/api/v3/navigation')!.body!.folders[0];
      folder.feeds = folder.feeds
        .filter((f) => f.id !== 'second')
        .concat(window.readerFixtures.navigationFeed({id: 'second', title: 'second', count: 1}));
      t.replies.set('/api/v3/cards?sort=newest&feed=second', {
        body: window.readerFixtures.cardPage([t.replies.get('/api/v3/cards')!.body!.items[1]]),
      });
    });
    await r.page.evaluate(() =>
      readerTransport.replies.set('/api/v3/cards?sort=newest', {status: 500, body: {detail: 'Сбой списка'}}),
    );
    await expect(r.page.locator('#list-status')).toContainText('Сбой списка');
    await expect(r.page.locator('#cards button')).toHaveCount(2);
    await expect(r.page.locator('#list-retry')).toBeVisible();
    await expect(r.page.locator('#stop')).toBeEnabled();
    await expect(r.page.locator('#text')).toContainText('Текст one');
    await r.page.evaluate(() =>
      document
        .getElementById('list-retry')!
        .addEventListener('click', () => readerTransport.replies.delete('/api/v3/cards?sort=newest'), {
          capture: true,
          once: true,
        }),
    );
    await r.page.locator('#list-retry').click();
    await expect(r.page.locator('#list-retry')).toBeHidden();
    await r.page.evaluate(() => readerTransport.held.set('/api/v3/cards?sort=newest&feed=feed', true));
    await r.page.locator('[data-feed="feed"]').click();
    await r.page.waitForFunction(() => readerTransport.pending.has('/api/v3/cards?sort=newest&feed=feed'));
    await expect(r.page.locator('#list-status')).toHaveText('Loading items…');
    await expect(r.page.locator('#cards button')).toHaveCount(0);
    await r.page.locator('[data-feed="second"]').click();
    await expect(r.page.locator('[data-card="two"]')).toBeVisible();
    await r.page.evaluate(() =>
      readerTransport.release('/api/v3/cards?sort=newest&feed=feed', {detail: 'Старый сбой'}, 500),
    );
    await expect(r.page.locator('#list-retry')).toBeHidden();
    await expect(r.page.locator('#list-title')).toHaveText('second');
    await expect(r.page.locator('#cards button')).toHaveCount(1);
    await openAdmin(r.page);
    await r.page.locator('#status-toggle').click();
    await r.page.locator('#status-journal-open').click();
    await expect(r.page.locator('#debug-errors')).toContainText('Сбой списка');
    expect(r.errors).toEqual([]);
  } finally {
    await r.close();
  }
});

test('Markdown uses safe semantic body links and plain labels in accessible titles', async () => {
  const r = await reader();
  try {
    const text =
      '# Заголовок\n\n**Важно** и *выделение*. [Статья](https://example.net/a_(b)?x=1&y=2) и [Относительная](../story).\n\n[По ссылке][ref]\n\n[ref]: https://example.net/ref\n\n<https://example.net/auto> https://example.net/plain\n\n- Первый\n- Второй\n\n> Цитата\n\n`[Код](https://code.test)`\n\n<script>alert(1)</script>\n\n[Опасно](javascript:alert(1)) [Файл](file:///etc/passwd) [Почта](mailto:reader@example.net)\n\n![Подпись изображения](https://image.test/x.png)';
    const longTitle = 'Дополнительный текст заголовка. '.repeat(15).trim();
    const cases = [
      [
        '[Bloomberg](https://example.test/news/' + 'long-path-'.repeat(25) + '): ' + longTitle,
        'Bloomberg: ' + longTitle,
      ],
      [
        'У [Kai-Fu Lee](https://en.wikipedia.org/wiki/Kai-Fu_Lee) вышла книга (+ [интервью](https://t.me/example/123))',
        'У Kai-Fu Lee вышла книга (+ интервью)',
      ],
      [
        '[Статья](https://example.test/wiki/Topic_(detail)) и [обзор](https://example.test/review "Подсказка")',
        'Статья и обзор',
      ],
      ['Начало [интервью](https://t.me/pr', 'Начало интервью'],
      ['Обычный заголовок [часть 1]', 'Обычный заголовок [часть 1]'],
    ];
    await r.start([
      material('A', {text, source_url: 'https://example.org/posts/A'}),
      ...cases.map(([title], i) => material('link-' + i, {title, text: 'Текст [ссылка](https://example.test/body)'})),
    ]);
    await r.page.locator('[data-card="A"]').click();
    const body = r.page.locator('#text');
    await expect(body.getByRole('link', {name: 'Статья', exact: true})).toHaveAttribute(
      'href',
      'https://example.net/a_(b)?x=1&y=2',
    );
    await expect(body.getByRole('link', {name: 'Относительная', exact: true})).toHaveAttribute(
      'href',
      'https://example.org/story',
    );
    await expect(body.getByRole('link', {name: 'По ссылке', exact: true})).toHaveAttribute(
      'href',
      'https://example.net/ref',
    );
    await expect(body.locator('strong')).toHaveText('Важно');
    await expect(body.locator('em')).toHaveText('выделение');
    await expect(body.locator('li')).toHaveCount(2);
    await expect(body.locator('blockquote')).toHaveText('Цитата');
    await expect(body.locator('code')).toHaveText('[Код](https://code.test)');
    await expect(body.locator('script,img,iframe')).toHaveCount(0);
    await expect(body.locator('a[href^="javascript:"],a[href^="file:"]')).toHaveCount(0);
    await expect(body.getByRole('link', {name: 'Почта'})).toHaveAttribute('href', 'mailto:reader@example.net');
    await expect(body).toContainText('Подпись изображения');
    await expect(body.locator('a[href="https://example.net/auto"]')).toHaveCount(1);
    await expect(body.locator('a[href="https://example.net/plain"]')).toHaveCount(1);
    await expect(body.getByRole('link', {name: 'Статья', exact: true})).toHaveAttribute('rel', 'noopener noreferrer');
    await expect(body.getByRole('link', {name: 'Статья', exact: true})).toHaveAttribute('target', '_blank');
    for (const [i, [, title]] of cases.entries()) {
      const row = r.page.locator(`[data-card="link-${i}"]`);
      await expect(row.locator('.card-title')).toHaveText(title!);
      await expect(row.locator('.card-title')).toHaveAttribute('title', title!);
      await expect(row).toHaveAttribute('aria-label', new RegExp(title!.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')));
      await row.click();
      await expect(r.page.locator('#title')).toHaveText(title!);
      await expect(r.page.locator('#title a')).toHaveAttribute('href', new RegExp('^https?://'));
      await expect(r.page.locator('#text')).toHaveText('Текст ссылка');
      await expect(r.page.locator('#text').getByRole('link', {name: 'ссылка', exact: true})).toHaveAttribute(
        'href',
        'https://example.test/body',
      );
    }
    await r.page.locator('[data-card="link-0"]').click();
    await expect(r.page.locator('#title')).toHaveText(cases[0]![1]!);
    await expect(r.page.locator('#completeness')).toHaveText('Fully saved');
    expect(r.errors).toEqual([]);
  } finally {
    await r.close();
  }
});
