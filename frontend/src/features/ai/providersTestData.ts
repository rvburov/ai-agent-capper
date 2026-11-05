import type { ProviderConnection, ProviderId, ProviderScope, ProvidersResponse } from './useProviders';

const PROVIDERS: readonly ProviderId[] = ['anthropic', 'openai', 'deepseek', 'kimi', 'qwen', 'gemini'];
const MODELS = {
  anthropic: ['claude-haiku-5-5', 'claude-sonnet-5-5', 'claude-opus-5-5'],
  openai: ['gpt-test-mini', 'gpt-test-search', 'gpt-test'],
  deepseek: ['deepseek-test', 'deepseek-test', 'deepseek-test'],
  kimi: ['kimi-test', 'kimi-test', 'kimi-test'],
  qwen: ['qwen-test', 'qwen-test', 'qwen-test'],
  gemini: ['gemini-test-flash', 'gemini-test-flash', 'gemini-test-pro'],
} as const;

export function providerConnection(provider: ProviderId, over: Partial<ProviderConnection> = {}): ProviderConnection {
  const [parse, news, analysis] = MODELS[provider];
  const models = { parse_model: parse, news_model: news, analysis_model: analysis, postmortem_model: analysis };
  const prices: NonNullable<ProviderConnection['published_prices']> = [...new Set(MODELS[provider])].map(model => ({
    model, input: '1', output: '5', cache_read: '0.1', cache_write_5m: '1.25', cache_write_1h: '2', search_price: '0.01',
  }));
  const connected = provider === 'anthropic';
  return {
    provider,
    label: provider,
    has_key: connected,
    last4: connected ? 'm9Tq' : null,
    verified_at: connected ? '2026-10-07T09:00:00Z' : null,
    active: connected,
    settings: connected ? { ...models, news_enabled: true, prices } : null,
    defaults: models,
    legacy: connected,
    ready: connected,
    prices_ready: true,
    news_supported: true,
    structured_output_supported: true,
    published_prices: prices,
    ...over,
  };
}

export function providersResponse(scope: ProviderScope = 'admin', over: Partial<ProvidersResponse> = {}): ProvidersResponse {
  return {
    scope,
    mode: 'shared',
    active_provider: 'anthropic',
    connections: PROVIDERS.map(provider => providerConnection(provider)),
    ...over,
  };
}
