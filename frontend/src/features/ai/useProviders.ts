import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import { api, unwrap } from '../../api/client';
import { meQueryKey } from '../../api/keys';
import type { paths } from '../../api/schema';
import { invalidateAdmin } from '../admin/keys';
import { invalidateAiBudget } from './keys';

export type ProviderScope = 'admin' | 'own';
export type ProvidersResponse =
  paths['/api/admin/ai/providers']['get']['responses']['200']['content']['application/json'];
export type ProviderConnection = ProvidersResponse['connections'][number];
export type ProviderId = ProviderConnection['provider'];
export type ProviderSave =
  paths['/api/admin/ai/providers/{provider}']['put']['requestBody']['content']['application/json'];
export type ProviderSettings = ProviderSave['settings'];
export type ProviderPrice = NonNullable<ProviderSettings['prices']>[number];

const providerKeys = {
  scope: (scope: ProviderScope) => ['ai', 'providers', scope] as const,
};

export function useProviders(scope: ProviderScope) {
  return useQuery({
    queryKey: providerKeys.scope(scope),
    queryFn: () =>
      scope === 'admin'
        ? unwrap(api.GET('/api/admin/ai/providers'))
        : unwrap(api.GET('/api/me/ai-providers')),
  });
}

export function useProviderActions(scope: ProviderScope) {
  const client = useQueryClient();
  const refresh = () =>
    Promise.all([
      client.invalidateQueries({ queryKey: meQueryKey }),
      invalidateAdmin(client),
      invalidateAiBudget(client),
    ]);
  const save = useMutation({
    mutationFn: ({ provider, body }: { provider: ProviderId; body: ProviderSave }) =>
      scope === 'admin'
        ? unwrap(api.PUT('/api/admin/ai/providers/{provider}', { params: { path: { provider } }, body }))
        : unwrap(api.PUT('/api/me/ai-providers/{provider}', { params: { path: { provider } }, body })),
    networkMode: 'always',
    onSuccess: refresh,
  });
  const activate = useMutation({
    mutationFn: ({ provider, totpCode }: { provider: ProviderId; totpCode?: string }) =>
      scope === 'admin'
        ? unwrap(
            api.POST('/api/admin/ai/providers/{provider}/activate', {
              params: { path: { provider } },
              body: { totp_code: totpCode },
            }),
          )
        : unwrap(
            api.POST('/api/me/ai-providers/{provider}/activate', {
              params: { path: { provider } },
              body: {},
            }),
          ),
    networkMode: 'always',
    onSuccess: refresh,
  });
  const remove = useMutation({
    mutationFn: ({ provider, totpCode }: { provider: ProviderId; totpCode?: string }) =>
      scope === 'admin'
        ? unwrap(
            api.DELETE('/api/admin/ai/providers/{provider}', {
              params: { path: { provider } },
              body: { totp_code: totpCode },
            }),
          )
        : unwrap(api.DELETE('/api/me/ai-providers/{provider}', { params: { path: { provider } } })),
    networkMode: 'always',
    onSuccess: refresh,
  });
  return { save, activate, remove };
}
