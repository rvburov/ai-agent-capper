import { screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import { apiError, json, ME_ADMIN, ME_MEMBER } from '../../test/fetchMock';
import { renderPage } from '../../test/renderPage';
import { ProvidersCard } from './ProvidersCard';
import { providerConnection, providersResponse } from './providersTestData';
import type { ProviderSave, ProvidersResponse } from './useProviders';

async function selectProvider(user: ReturnType<typeof renderPage>['user'], name: string) {
  await user.click(await screen.findByRole('button', { name: /^Провайдер:/ }));
  await user.click(await screen.findByRole('option', { name }));
}

describe('Подключения ИИ: ключ, настройки и выбор провайдера', () => {
  it('просмотр другого провайдера не включает его и не переносит введенный ключ', async () => {
    const { user, calls } = renderPage(<ProvidersCard scope="admin" />, {
      path: '/providers',
      me: ME_ADMIN,
      api: { 'GET /api/admin/ai/providers': () => json(providersResponse()) },
    });
    const key = await screen.findByLabelText('Новый ключ API · для замены');
    await user.type(key, 'private-test-credential');
    await selectProvider(user, 'OpenAI · ChatGPT API');
    expect(screen.getByLabelText('Ключ API')).toHaveValue('');
    expect(screen.getByText('Для новых анализов: Anthropic · Claude')).toBeInTheDocument();
    expect(calls.filter((request) => request.method !== 'GET')).toHaveLength(0);
    expect(document.body.textContent).not.toContain('private-test-credential');
    await selectProvider(user, 'Anthropic · Claude');
    expect(screen.getByLabelText('Новый ключ API · для замены')).toHaveValue('');
  });

  it('свой ключ сохраняется отдельно от активации, токены одного API не уходят другому', async () => {
    let data = providersResponse('own');
    data = {
      ...data,
      connections: data.connections.map((connection) =>
        connection.provider === 'openai'
          ? {
              ...connection,
              published_prices: connection.published_prices?.map((price) => ({
                ...price,
                long_input_threshold: 100000,
                long_multiplier: '5',
              })),
            }
          : connection,
      ),
    };
    const payloads: ProviderSave[] = [];
    const { user, calls } = renderPage(<ProvidersCard scope="own" />, {
      path: '/providers',
      me: ME_MEMBER,
      api: {
        'GET /api/me/ai-providers': () => json(data),
        'PUT /api/me/ai-providers/openai': async (request) => {
          const body = (await request.json()) as ProviderSave;
          payloads.push(body);
          data = {
            ...data,
            connections: data.connections.map((item) =>
              item.provider === 'openai'
                ? {
                    ...item,
                    settings: body.settings,
                    has_key: true,
                    last4: 'a123',
                    verified_at: '2026-11-05T10:00:00Z',
                    ready: true,
                  }
                : item,
            ),
          } as ProvidersResponse;
          return json(data.connections.find((item) => item.provider === 'openai'));
        },
        'POST /api/me/ai-providers/openai/activate': () => {
          data = {
            ...data,
            mode: 'own',
            active_provider: 'openai',
            connections: data.connections.map((item) => ({ ...item, active: item.provider === 'openai' })),
          };
          return json(data);
        },
      },
    });
    await selectProvider(user, 'OpenAI · ChatGPT API');
    await user.type(screen.getByLabelText('Ключ API'), 'openai-test-private-a123');
    await user.click(screen.getByRole('button', { name: 'Проверить и сохранить' }));
    await screen.findByText('Подключение проверено и сохранено. Активный провайдер не изменен.');
    expect(data.mode).toBe('shared');
    expect(data.active_provider).toBe('anthropic');
    expect(payloads[0]?.key).toBe('openai-test-private-a123');
    expect(payloads[0]?.settings.parse_model).toBe('gpt-test-mini');
    expect(payloads[0]?.settings.prices?.[0]).toMatchObject({
      long_input_threshold: 100000,
      long_multiplier: '5',
    });
    expect(calls.filter((request) => request.method === 'POST')).toHaveLength(0);
    expect(screen.getByLabelText('Новый ключ API · для замены')).toHaveValue('');
    const use = screen.getByRole('button', { name: 'Использовать для новых анализов' });
    await waitFor(() => expect(use).toBeEnabled());
    await user.click(use);
    await screen.findByText('Для новых анализов: OpenAI · ChatGPT API');
    expect(data.mode).toBe('own');
    expect(
      calls.filter((request) => request.method === 'POST').map((request) => new URL(request.url).pathname),
    ).toEqual(['/api/me/ai-providers/openai/activate']);
    expect(localStorage.getItem('api-key')).toBeNull();
  });

  it('администратор подтверждает сохранение кодом 2FA; отклоненный ключ не меняет действующее подключение', async () => {
    const original = providersResponse();
    const { user, calls } = renderPage(<ProvidersCard scope="admin" />, {
      path: '/providers',
      me: ME_ADMIN,
      api: {
        'GET /api/admin/ai/providers': () => json(original),
        'PUT /api/admin/ai/providers/anthropic': () =>
          apiError(400, 'providers.key_rejected', 'Провайдер не принял ключ'),
      },
    });
    await user.type(
      await screen.findByLabelText('Новый ключ API · для замены'),
      'rejected-private-credential',
    );
    await user.click(screen.getByRole('button', { name: 'Проверить и сохранить' }));
    const dialog = await screen.findByRole('dialog');
    const confirm = within(dialog).getByRole('button', { name: 'Проверить и сохранить' });
    expect(confirm).toBeDisabled();
    expect(calls.filter((request) => request.method === 'PUT')).toHaveLength(0);
    await user.type(within(dialog).getByLabelText('Код из приложения-аутентификатора'), '123456');
    await user.click(confirm);
    expect(await within(dialog).findByText('Провайдер не принял ключ')).toBeInTheDocument();
    const request = calls.find((item) => item.method === 'PUT');
    expect(await request?.clone().json()).toMatchObject({
      totp_code: '123456',
      key: 'rejected-private-credential',
    });
    expect(screen.getByText('Ключ ····m9Tq')).toBeInTheDocument();
    await user.click(within(dialog).getByRole('button', { name: 'Отмена' }));
    expect(screen.getByLabelText('Новый ключ API · для замены')).toHaveValue('');
    expect(original.active_provider).toBe('anthropic');
  });

  it('участник не меняет тарифы и не подключает модель без опубликованной цены', async () => {
    const { user, calls } = renderPage(<ProvidersCard scope="own" />, {
      path: '/providers',
      me: ME_MEMBER,
      api: { 'GET /api/me/ai-providers': () => json(providersResponse('own')) },
    });
    await selectProvider(user, 'DeepSeek');
    await user.type(screen.getByLabelText('Ключ API'), 'deepseek-private-credential');
    await user.click(screen.getByText('Тарифы моделей и поиска'));
    expect(screen.getByRole('textbox', { name: 'Вход, $ / млн · deepseek-test' })).toHaveAttribute(
      'readonly',
    );
    const model = screen.getByLabelText('Оценка матча');
    await user.clear(model);
    await user.type(model, 'unknown-model');
    await user.click(screen.getByRole('button', { name: 'Проверить и сохранить' }));
    expect(
      await screen.findByText(
        'Для модели unknown-model пока нет опубликованного тарифа. Обратитесь к администратору.',
      ),
    ).toBeInTheDocument();
    expect(calls.filter((request) => request.method === 'PUT')).toHaveLength(0);
  });

  it('неполное подключение не активируется и текущий провайдер остается прежним', async () => {
    const data = providersResponse('own', {
      connections: [
        providerConnection('deepseek', { has_key: true, last4: 'd123', ready: false, news_supported: false }),
        providerConnection('anthropic'),
      ],
    });
    const { user, calls } = renderPage(<ProvidersCard scope="own" />, {
      path: '/providers',
      me: ME_MEMBER,
      api: { 'GET /api/me/ai-providers': () => json(data) },
    });
    await selectProvider(user, 'DeepSeek');
    expect(screen.getByRole('button', { name: 'Использовать для новых анализов' })).toBeDisabled();
    expect(screen.getByText('Нужна проверка настроек')).toBeInTheDocument();
    expect(calls.filter((request) => request.method === 'POST')).toHaveLength(0);
  });
});
