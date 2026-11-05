import { lazy, Suspense } from 'react';
import { useTranslation } from 'react-i18next';

import { Card, Skeleton } from '../../components';
import type { ProviderScope } from './useProviders';

const Editor = lazy(() => import('./ProvidersCard').then((module) => ({ default: module.ProvidersCard })));

/** Подключения нужны только во вкладке ключей; остальные вкладки не загружают редактор. */
export function LazyProvidersCard(props: { scope: ProviderScope; canEditPrices?: boolean }) {
  const { t } = useTranslation();
  return (
    <Suspense
      fallback={
        <Card title={t('providers.title')}>
          <Skeleton lines={4} height={18} />
        </Card>
      }
    >
      <Editor {...props} />
    </Suspense>
  );
}
