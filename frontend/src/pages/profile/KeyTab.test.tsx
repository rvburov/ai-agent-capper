import { onlineManager } from '@tanstack/react-query';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';

import { adminBudget, adminKey } from '../../features/admin/testData';
import { aiBudget } from '../../features/ai/testData';
import type { AiBudget } from '../../features/ai/types';
import { providerConnection, providersResponse } from '../../features/ai/providersTestData';
import i18n from '../../i18n';
import { apiError, json, ME_ADMIN, ME_MEMBER, mockFetch, type Handler } from '../../test/fetchMock';
import { renderPage } from '../../test/renderPage';
import { setViewportWidth } from '../../test/setup';
import { ProfilePage } from './ProfilePage';

type Me = typeof ME_MEMBER | typeof ME_ADMIN;

const OWN_KEY = { last4: '7Qx2', verified_at: '2026-10-02T18:30:00Z', last_error: null };
function routes(me: Me, budget: AiBudget | (() => AiBudget), extra: Record<string, Handler> = {}): Record<string, Handler> {
  return {
    'GET /api/auth/csrf': () => json({ csrf_token: 'csrf' }),
    'GET /api/me': () => json(me),
    'GET /api/me/sessions': () => json([]),
    'GET /api/me/login-events': () => json([]),
    'GET /api/me/recovery-codes': () => json({ left: 8, total: 8, created_at: '2026-06-30T10:00:00Z' }),
    'GET /api/me/trusted-devices': () => json([]),
    'GET /api/ai/budget': () => json(typeof budget === 'function' ? budget() : budget),
    'GET /api/admin/ai/key': () => json(adminKey()),
    'GET /api/me/ai-providers': () => {
      const data = typeof budget === 'function' ? budget() : budget;
      const connection = providerConnection('anthropic', {
        has_key: data.own_key !== null,
        last4: data.own_key?.last4 ?? null,
        verified_at: data.own_key?.verified_at ?? null,
        ready: data.own_key !== null && data.own_key.verified_at !== null && !data.own_key.last_error,
        active: data.mode === 'own',
      });
      return json(providersResponse('own', { mode: data.mode, connections: [connection] }));
    },
    ...extra,
  };
}

function renderKey(me: Me = ME_MEMBER) {
  const { router } = renderPage(<ProfilePage />, {
    path: '/profile/:tab?',
    url: '/profile/key',
    me,
    stubs: { '/admin/:tab?': 'Администрирование', '/costs': 'ИИ и расходы' },
  });
  return { router };
}

async function bodyOf(request: Request): Promise<unknown> {
  return JSON.parse(await request.clone().text());
}

const toast = (text: string | RegExp) => screen.findByText(text, { selector: '.toast span' });
const card = async (title: string) => (await screen.findByRole('heading', { name: title })).closest('section')!;

describe('Личный кабинет: ключ ИИ, участник на ключе администратора', () => {
  it('лимит, расход, полоса с порогом, анализы сегодня и что будет на 80% и 100%', async () => {
    mockFetch(routes(ME_MEMBER, aiBudget()));
    renderKey();
    const modes = await screen.findByRole('radiogroup', { name: i18n.t('profile.key.mode.title') });
    expect(within(modes).getByRole('radio', { name: /Ключ администратора/ })).toBeChecked();
    expect(within(modes).getByText('Ничего вводить не нужно. Платит администратор, у вас лимит $10 в месяц.')).toBeInTheDocument();
    expect(within(modes).getByText('Действует')).toBeInTheDocument();

    const limit = await card('Ключ администратора');
    expect(within(limit).getByText('Подключено')).toBeInTheDocument();
    expect(within(limit).getByText('Расход за октябрь · обновляется после каждого запуска')).toBeInTheDocument();
    expect(limit.querySelector('.profile-keyline')).toHaveTextContent(
      'Подключено к ключу администратора · ваш лимит $10 в месяц · израсходовано $1,93 · осталось $8,07',
    );
    const meter = within(limit).getByRole('meter', { name: 'Расход лимита на ИИ за октябрь' });
    expect(meter).toHaveAttribute('aria-valuetext', '$1,93 из $10');
    expect(within(limit).getByText('80% · $8')).toBeInTheDocument();
    expect(within(limit).getByText('1 из 3')).toBeInTheDocument();
    expect(within(limit).getByText('≈ $0,13')).toBeInTheDocument();
    expect(within(limit).getByText('$8 — уведомление')).toBeInTheDocument();
    expect(within(limit).getByText('$10 — анализы останавливаются')).toBeInTheDocument();
    expect(within(limit).getByText('Лимит меняет администратор. С 1 ноября расход начнется заново.')).toBeInTheDocument();
    expect(within(limit).getByRole('link', { name: 'Подробнее в «ИИ и расходы»' })).toHaveAttribute('href', '/costs');
    expect(screen.getByRole('heading', { name: 'Как подключить API' })).toBeInTheDocument();
    expect(screen.getByText(/Выберите провайдера, создайте ключ в его консоли/)).toBeInTheDocument();
  });

  it('у порога уведомления — метка и точка у вкладки; пауза и анализы на сегодня — причина из API', async () => {
    mockFetch(routes(ME_MEMBER, aiBudget({ spent_usd: 8.5, left_usd: 1.5, limit_share: 0.85 })));
    const first = renderKey();
    expect(await screen.findByText('Больше 80% лимита')).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: new RegExp(i18n.t('profile.tabs.key') + '\\s*\\(есть что проверить\\)') })).toBeInTheDocument();
    first.router.dispose();
  });

  it('остатка лимита меньше, чем может стоить вызов ИИ: анализы остановлены, но не «исчерпан»', async () => {
    mockFetch(
      routes(
        ME_MEMBER,
        aiBudget({ monthly_usd: 1, spent_usd: 0.67, left_usd: 0.33, reason_code: 'ai.monthly_limit', reason_params: { limit: '1,00' } }),
      ),
    );
    renderKey();
    const limit = await card('Ключ администратора');
    expect(within(limit).getByText('Анализы остановлены')).toBeInTheDocument();
    const why = limit.querySelector('.callout');
    expect(why).toHaveTextContent(
      'Остатка лимита ($0,33) не хватает на вызов ИИ — анализы остановлены до решения администратора. Он может поднять лимит. Или перейдите на свой ключ — это можно сразу.',
    );
    // совет «поднять лимит или свой ключ» — один раз, а не дважды подряд
    expect(why?.textContent?.match(/свой ключ/g)).toHaveLength(1);
    expect(within(limit).queryByText(/Лимит исчерпан/)).not.toBeInTheDocument();
    expect(limit.querySelector('.profile-keyline')).toHaveTextContent('осталось $0,33');
  });

  it('пауза администратора и «на сегодня анализы закончились»', async () => {
    mockFetch(routes(ME_MEMBER, aiBudget({ paused: true, reason_code: 'ai.paused' })));
    renderKey();
    expect(await screen.findByText('Анализы на паузе — решение администратора')).toBeInTheDocument();
    expect(screen.getByText(/Новые анализы на ключе администратора не запускаются/)).toBeInTheDocument();
  });

  it('на сегодня анализы закончились: текст причины из ru.json по коду и параметрам', async () => {
    mockFetch(routes(ME_MEMBER, aiBudget({ analyses_today: 3, reason_code: 'ai.daily_limit', reason_params: { daily: 3 } })));
    renderKey();
    expect(await screen.findByText('На сегодня анализы закончились: 3 в день.')).toBeInTheDocument();
    expect(screen.getByText(/Новые — после полуночи по вашему времени/)).toBeInTheDocument();
  });

  it('свой API: ключ проверяется без смены режима, затем подключение включается отдельно', async () => {
    const user = userEvent.setup();
    let saved = false;
    let activated = false;
    let attempt = 0;
    const own = () => providersResponse('own', {
      mode: activated ? 'own' : 'shared',
      active_provider: activated ? 'openai' : 'anthropic',
      connections: [providerConnection('anthropic'), providerConnection('openai', {
        has_key: saved, last4: saved ? '7Qx2' : null, verified_at: saved ? '2026-10-07T09:00:00Z' : null,
        ready: saved, active: activated, settings: saved ? { ...providerConnection('openai').defaults, news_enabled: true, prices: providerConnection('openai').published_prices } : null,
      })],
    });
    const { calls } = mockFetch(routes(ME_MEMBER, () => activated ? aiBudget({ mode: 'own', key_source: 'own', own_key: OWN_KEY }) : aiBudget(), {
      'GET /api/me/ai-providers': () => json(own()),
      'PUT /api/me/ai-providers/openai': () => ++attempt === 1
        ? apiError(400, 'ai.key_rejected', 'Провайдер не принял ключ API')
        : (saved = true, json(own())),
      'POST /api/me/ai-providers/openai/activate': () => { activated = true; return json(own()); },
    }));
    renderKey();
    await user.click(await screen.findByRole('radio', { name: /Свой ключ/ }));
    const setup = await card('Мои подключения ИИ');
    await user.click(within(setup).getByRole('button', { name: /^Провайдер:/ }));
    await user.click(screen.getByRole('option', { name: 'OpenAI · ChatGPT API' }));
    const input = within(setup).getByLabelText('Ключ API');
    expect(input).toHaveAttribute('type', 'password');
    await user.type(input, 'short');
    await user.click(within(setup).getByRole('button', { name: 'Проверить и сохранить' }));
    expect(within(setup).getByText('Введите ключ целиком: от 16 до 512 символов.')).toBeInTheDocument();
    expect(calls.some(request => request.method === 'PUT')).toBe(false);
    await user.clear(input);
    await user.type(input, 'test-openai-api-key-7Qx2');
    await user.click(within(setup).getByRole('button', { name: 'Проверить и сохранить' }));
    expect(await within(setup).findByText('Провайдер не принял ключ API')).toBeInTheDocument();
    expect(input).toHaveValue('');
    expect(activated).toBe(false);
    await user.type(input, 'test-openai-api-key-7Qx2');
    await user.click(within(setup).getByRole('button', { name: 'Проверить и сохранить' }));
    expect(await toast('Подключение проверено и сохранено. Активный провайдер не изменен.')).toBeInTheDocument();
    expect(await within(setup).findByText('Ключ ····7Qx2')).toBeInTheDocument();
    expect(input).toHaveValue('');
    expect(activated).toBe(false);
    expect(calls.some(request => request.url.endsWith('/activate'))).toBe(false);
    await user.click(within(setup).getByRole('button', { name: 'Использовать для новых анализов' }));
    expect(await toast('Подключение выбрано для новых анализов.')).toBeInTheDocument();
    expect(activated).toBe(true);
    expect(await bodyOf(calls.find(request => request.method === 'PUT')!)).toMatchObject({ key: 'test-openai-api-key-7Qx2' });
    expect(await bodyOf(calls.find(request => request.url.endsWith('/activate'))!)).toEqual({});
    expect(within(screen.getByRole('radiogroup')).getByRole('radio', { name: /Свой ключ/ })).toBeChecked();
  });

  it('без сети проверка API сразу показывает ошибку, а не откладывает отправку ключа', async () => {
    const user = userEvent.setup();
    mockFetch(routes(ME_MEMBER, aiBudget(), {
      'PUT /api/me/ai-providers/anthropic': () => { throw new TypeError('Failed to fetch'); },
    }));
    renderKey();
    await user.click(await screen.findByRole('radio', { name: /Свой ключ/ }));
    const setup = await card('Мои подключения ИИ');
    await user.type(within(setup).getByLabelText('Ключ API'), 'test-provider-api-key-7Qx2');
    onlineManager.setOnline(false);
    try {
      await user.click(within(setup).getByRole('button', { name: 'Проверить и сохранить' }));
      expect(await within(setup).findByText('Нет связи с сервером. Проверьте интернет и повторите.')).toBeInTheDocument();
      expect(within(setup).getByRole('button', { name: 'Проверить и сохранить' })).toBeEnabled();
    } finally { onlineManager.setOnline(true); }
  });

  it('сохраненное свое подключение включается отдельным действием после выбора режима', async () => {
    const user = userEvent.setup();
    const { calls } = mockFetch(routes(ME_MEMBER, aiBudget({ own_key: OWN_KEY }), {
      'POST /api/me/ai-providers/anthropic/activate': () => json(providersResponse('own', { mode: 'own' })),
    }));
    renderKey();
    await user.click(await screen.findByRole('radio', { name: /Свой ключ/ }));
    const own = await card('Мои подключения ИИ');
    expect(calls.some(request => request.method === 'PUT' || request.method === 'POST')).toBe(false);
    await user.click(within(own).getByRole('button', { name: 'Использовать для новых анализов' }));
    expect(await toast('Подключение выбрано для новых анализов.')).toBeInTheDocument();
    expect(calls.filter(request => request.url.endsWith('/activate'))).toHaveLength(1);
  });
});

describe('Личный кабинет: ключ ИИ, участник на своем ключе', () => {
  const OWN = aiBudget({
    mode: 'own',
    key_source: 'own',
    monthly_usd: null,
    left_usd: null,
    daily_analyses: null,
    spent_usd: 3.4,
    own_key: OWN_KEY,
    own_cap_usd: 1,
    avg_analysis_usd: 0.31,
  });

  it('свой API: только последние символы, свой потолок и удаление с подтверждением', async () => {
    const user = userEvent.setup();
    const gemini = providerConnection('gemini');
    const savedGemini = providerConnection('gemini', {
      has_key: true, last4: 'Gm42', verified_at: OWN_KEY.verified_at, ready: true,
      settings: { ...gemini.defaults, news_enabled: true, prices: gemini.published_prices },
    });
    const { calls } = mockFetch(routes(ME_MEMBER, OWN, {
      'GET /api/me/ai-providers': () => json(providersResponse('own', {
        mode: 'own', connections: [providerConnection('anthropic', { last4: OWN_KEY.last4 }), savedGemini],
      })),
      'PUT /api/me/ai-cap': async request => json(await bodyOf(request)),
      'DELETE /api/me/ai-providers/gemini': () => new Response(null, { status: 204 }),
    }));
    renderKey();
    const own = await card('Мои подключения ИИ');
    expect(within(own).getByText('Ключ ····7Qx2')).toBeInTheDocument();
    expect(within(own).getByLabelText('Новый ключ API · для замены')).toHaveValue('');
    expect(within(own).getByRole('button', { name: 'Удалить подключение' })).toBeDisabled();
    const cap = screen.getByLabelText('Свой потолок на один анализ, $');
    expect(cap).toHaveValue('1');
    const capCard = cap.closest('section')!;
    expect(within(capCard).getByText(/Средний анализ сейчас ≈ \$0,31/)).toBeInTheDocument();
    await user.clear(cap);
    await user.type(cap, '25');
    await user.click(within(capCard).getByRole('button', { name: 'Сохранить' }));
    expect(within(capCard).getByText('От $0,10 до $20')).toBeInTheDocument();
    await user.clear(cap);
    await user.type(cap, '2,5');
    await user.click(within(capCard).getByRole('button', { name: 'Сохранить' }));
    expect(await toast('Потолок на анализ: $2,50')).toBeInTheDocument();
    expect(await bodyOf(calls.find(request => request.url.endsWith('/ai-cap'))!)).toEqual({ per_analysis_usd: '2.50' });
    await user.click(within(own).getByRole('button', { name: /^Провайдер:/ }));
    await user.click(screen.getByRole('option', { name: 'Google · Gemini' }));
    await user.click(within(own).getByRole('button', { name: 'Удалить подключение' }));
    const dialog = screen.getByRole('dialog', { name: 'Удалить подключение Google · Gemini' });
    expect(calls.some(request => request.method === 'DELETE')).toBe(false);
    await user.click(within(dialog).getByRole('button', { name: 'Удалить подключение' }));
    expect(await toast('Подключение удалено.')).toBeInTheDocument();
    expect(calls.some(request => request.method === 'DELETE')).toBe(true);
  });

  it('ключ не прошел проверку: подключение нельзя включить, сохраненное значение не раскрывается', async () => {
    mockFetch(routes(ME_MEMBER, { ...OWN, own_key: { ...OWN_KEY, verified_at: null, last_error: 'rejected:401' } }));
    renderKey();
    const own = await card('Мои подключения ИИ');
    expect(within(own).getByText('Нужна проверка настроек')).toBeInTheDocument();
    expect(within(own).getByLabelText('Новый ключ API · для замены')).toHaveValue('');
    expect(within(own).getByRole('button', { name: 'Используется для новых анализов' })).toBeDisabled();
  });

  it('ключа нет: форма API и точка у вкладки', async () => {
    mockFetch(routes(ME_MEMBER, { ...OWN, has_key: false, own_key: null, reason_code: 'ai.no_own_key' }));
    renderKey();
    const setup = await card('Мои подключения ИИ');
    expect(within(setup).getByLabelText('Ключ API')).toHaveValue('');
    expect(within(setup).getByText('Не подключен')).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: new RegExp(i18n.t('profile.tabs.key') + '\\s*\\(есть что проверить\\)') })).toBeInTheDocument();
  });

  it('вернуться на ключ администратора — только просьбой (Р12), и ее можно отменить', async () => {
    const user = userEvent.setup();
    let requested: string | null = null;
    const { calls } = mockFetch(
      routes(ME_MEMBER, () => ({ ...OWN, return_requested_at: requested }), {
        'POST /api/me/ai-mode/return-request': () => {
          requested = '2026-10-06T21:15:00Z';
          return json({ requested_at: requested });
        },
        'DELETE /api/me/ai-mode/return-request': () => {
          requested = null;
          return new Response(null, { status: 204 });
        },
      }),
    );
    renderKey();
    await user.click(await screen.findByRole('radio', { name: /Ключ администратора/ }));
    const ret = await card('Вернуться на ключ администратора');
    expect(within(ret).getByText(/вернуться можно только с его разрешения/)).toBeInTheDocument();
    await user.click(within(ret).getByRole('button', { name: 'Попросить администратора вернуть ключ' }));
    expect(await toast('Просьба отправлена администратору')).toBeInTheDocument();
    expect(await within(ret).findByText('Ждет решения')).toBeInTheDocument();
    expect(screen.getByText('Запрос отправлен')).toBeInTheDocument();
    await user.click(within(ret).getByRole('button', { name: 'Отменить запрос' }));
    expect(await toast('Просьба отменена')).toBeInTheDocument();
    await waitFor(() => expect(within(ret).queryByText('Ждет решения')).not.toBeInTheDocument());
    expect(calls.filter((r) => r.url.endsWith('/return-request')).map((r) => r.method)).toEqual(['POST', 'DELETE']);
  });

  it('выбор другого провайдера не раскрывает и не заменяет сохраненный свой ключ', async () => {
    const user = userEvent.setup();
    const { calls } = mockFetch(routes(ME_MEMBER, OWN, {
      'GET /api/me/ai-providers': () => json(providersResponse('own', {
        mode: 'own', connections: [providerConnection('anthropic', { last4: '7Qx2' }), providerConnection('gemini')],
      })),
    }));
    renderKey();
    const own = await card('Мои подключения ИИ');
    await user.type(within(own).getByLabelText('Новый ключ API · для замены'), 'temporary-draft-private-key');
    await user.click(within(own).getByRole('button', { name: /^Провайдер:/ }));
    await user.click(screen.getByRole('option', { name: 'Google · Gemini' }));
    expect(within(own).getByLabelText('Ключ API')).toHaveValue('');
    expect(within(own).queryByText('Ключ ····7Qx2')).not.toBeInTheDocument();
    expect(calls.some(request => request.method === 'PUT' || request.method === 'POST')).toBe(false);
  });

});

describe('Личный кабинет: ключ ИИ у администратора', () => {
  it('плашка администратора, «Свой ключ» недоступен, общий бюджет и ключ программы', async () => {
    mockFetch(
      routes(
        ME_ADMIN,
        aiBudget({ monthly_usd: null, left_usd: null, daily_analyses: null, spent_usd: 2.4, analyses_today: 2, budget: adminBudget() }),
      ),
    );
    renderKey(ME_ADMIN);
    expect(await screen.findByText(/ваш ключ — это ключ администратора/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Открыть' })).toHaveAttribute('href', '/admin/key');
    expect(screen.getByRole('radio', { name: /Свой ключ/ })).toBeDisabled();
    expect(screen.getByText(/Ключ программы. Ваши анализы идут в общий бюджет \$60 в месяц/)).toBeInTheDocument();
    const owner = await card('Ключ администратора');
    expect(await within(owner).findByText('····m9Tq')).toBeInTheDocument();
    expect(owner.querySelector('.profile-keyline')).toHaveTextContent(
      'Общий бюджет ключа $60 в месяц · израсходовано $41,20 · осталось $18,80',
    );
    expect(within(owner).getByText('без ограничения')).toBeInTheDocument();
    expect(within(owner).getByText(/общие фоновые задачи \(\$3,10 за октябрь\)/)).toBeInTheDocument();
  });

  it('ключ администратора не задан: администратору — задать его в «Ключ и бюджет», без «Действует»', async () => {
    mockFetch(
      routes(
        ME_ADMIN,
        aiBudget({
          has_key: false,
          monthly_usd: null,
          left_usd: null,
          daily_analyses: null,
          budget: adminBudget(),
          reason_code: 'ai.no_admin_key',
        }),
        { 'GET /api/admin/ai/key': () => json(adminKey({ status: 'missing', last4: null, verified_at: null })) },
      ),
    );
    renderKey(ME_ADMIN);
    const owner = await card('Ключ администратора');
    expect(within(owner).getByText('Ключ ИИ администратора не задан. Задайте его в «Администрирование → Ключ и бюджет».')).toBeInTheDocument();
    expect(screen.queryByText(/Напишите администратору/)).not.toBeInTheDocument();
    const modes = screen.getByRole('radiogroup', { name: i18n.t('profile.key.mode.title') });
    expect(within(modes).queryByText('Действует')).not.toBeInTheDocument();
    expect(within(modes).getByText('Ключа нет')).toBeInTheDocument();
  });

  it('на телефоне — та же вкладка и выбор режима', async () => {
    setViewportWidth(375);
    mockFetch(routes(ME_MEMBER, aiBudget()));
    renderKey();
    expect(await screen.findByRole('radiogroup', { name: i18n.t('profile.key.mode.title') })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: i18n.t('profile.tabs.key') })).toHaveAttribute('aria-selected', 'true');
  });
});
