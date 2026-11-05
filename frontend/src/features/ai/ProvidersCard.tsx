import { useId, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';

import { errorMessage } from '../../api/errors';
import {
  Button,
  Callout,
  Card,
  Chip,
  Dropdown,
  Field,
  FieldShell,
  KeyValue,
  Modal,
  Skeleton,
  Toggle,
  useToast,
} from '../../components';
import { formatDateTime } from '../../lib/format';
import {
  useProviderActions,
  useProviders,
  type ProviderConnection,
  type ProviderId,
  type ProviderPrice,
  type ProviderSave,
  type ProviderScope,
  type ProviderSettings,
  type ProvidersResponse,
} from './useProviders';
import './ProvidersCard.css';

const MODEL_ROLES = ['parse_model', 'news_model', 'analysis_model', 'postmortem_model'] as const;
const PRICE_FIELDS = [
  'input',
  'output',
  'cache_read',
  'cache_write_5m',
  'cache_write_1h',
  'search_price',
] as const;
type PriceField = (typeof PRICE_FIELDS)[number];
type ModelRole = (typeof MODEL_ROLES)[number];
type PriceDraft = Record<PriceField, string>;
type Action = { kind: 'save'; body: ProviderSave } | { kind: 'activate' } | { kind: 'remove' };
const CONSOLES: Record<ProviderId, string> = {
  anthropic: 'https://platform.claude.com/',
  openai: 'https://platform.openai.com/',
  deepseek: 'https://platform.deepseek.com/',
  kimi: 'https://platform.moonshot.ai/',
  qwen: 'https://modelstudio.console.alibabacloud.com/',
  gemini: 'https://aistudio.google.com/',
};

function priceDraft(price?: ProviderPrice): PriceDraft {
  return Object.fromEntries(
    PRICE_FIELDS.map((field) => [
      field,
      price ? String(price[field] ?? 0) : field === 'input' || field === 'output' ? '' : '0',
    ]),
  ) as PriceDraft;
}

function decimal(value: string): string | null {
  const normal = value.trim().replace(',', '.');
  return /^(?:0|[1-9]\d*)(?:\.\d{1,4})?$/.test(normal) && Number(normal) <= 10000
    ? String(Number(normal))
    : null;
}

/** Сохранение подключения и его выбор для новых анализов — разные действия. */
export function ProvidersCard({
  scope,
  canEditPrices = scope === 'admin',
}: {
  scope: ProviderScope;
  canEditPrices?: boolean;
}) {
  const { t } = useTranslation();
  const query = useProviders(scope);
  const [selected, setSelected] = useState<ProviderId | null>(null);
  const id = useId();
  if (query.isPending)
    return (
      <Card title={t('providers.title')}>
        <Skeleton lines={4} height={18} />
      </Card>
    );
  if (query.isError)
    return (
      <Card title={t('providers.title')}>
        <Callout kind="bad" icon="alert">
          {errorMessage(query.error)}
        </Callout>
        <Button onClick={() => void query.refetch()}>{t('providers.retry')}</Button>
      </Card>
    );
  const data = query.data;
  const chosen =
    data.connections.find((item) => item.provider === (selected ?? data.active_provider)) ??
    data.connections[0];
  if (!chosen) return null;
  return (
    <Card
      id={scope === 'admin' ? 'adm-key' : 'profile-key-own'}
      title={t(scope === 'admin' ? 'providers.adminTitle' : 'providers.ownTitle')}
      subtitle={t('providers.subtitle')}
      className="providers-card"
    >
      <Callout kind="accent" icon="brain">
        {scope === 'own' && data.mode === 'shared'
          ? t('providers.sharedActive')
          : t('providers.activeSummary', { provider: t(`providers.names.${data.active_provider}`) })}
      </Callout>
      <FieldShell id={`${id}-choice`} label={t('providers.provider')}>
        <Dropdown
          id={`${id}-choice`}
          label={t('providers.provider')}
          value={chosen.provider}
          options={data.connections.map((item) => ({
            value: item.provider,
            label: t(`providers.names.${item.provider}`),
          }))}
          onChange={setSelected}
        />
      </FieldShell>
      <ProviderEditor
        key={`${scope}-${chosen.provider}`}
        scope={scope}
        connection={chosen}
        mode={data.mode}
        canEditPrices={canEditPrices}
      />
    </Card>
  );
}

function ProviderEditor({
  scope,
  connection,
  mode,
  canEditPrices,
}: {
  scope: ProviderScope;
  connection: ProviderConnection;
  mode: ProvidersResponse['mode'];
  canEditPrices: boolean;
}) {
  const { t } = useTranslation();
  const toast = useToast();
  const actions = useProviderActions(scope);
  const initial = connection.settings ?? connection.defaults;
  const [models, setModels] = useState<Record<ModelRole, string>>({
    parse_model: initial.parse_model,
    news_model: initial.news_model,
    analysis_model: initial.analysis_model,
    postmortem_model: initial.postmortem_model ?? initial.analysis_model,
  });
  const [newsEnabled, setNewsEnabled] = useState(connection.settings?.news_enabled ?? true);
  const [key, setKey] = useState('');
  const [prices, setPrices] = useState<Record<string, PriceDraft>>(() =>
    Object.fromEntries(
      (connection.settings?.prices ?? connection.published_prices ?? []).map((price) => [
        price.model,
        priceDraft(price),
      ]),
    ),
  );
  const [error, setError] = useState<string | null>(null);
  const [dialog, setDialog] = useState<Action | null>(null);
  const current = connection.active && (scope === 'admin' || mode === 'own');
  const pending = actions.save.isPending || actions.activate.isPending || actions.remove.isPending;
  const modelNames = [
    ...new Set(
      MODEL_ROLES.filter((role) => role !== 'news_model' || newsEnabled)
        .map((role) => models[role].trim())
        .filter(Boolean),
    ),
  ];
  const knownPrice = (model: string) =>
    (connection.settings?.prices ?? []).find((price) => price.model === model) ??
    connection.published_prices?.find((price) => price.model === model);
  const draftPrice = (model: string) => prices[model] ?? priceDraft(knownPrice(model));
  const dirty =
    key.length > 0 ||
    JSON.stringify(models) !==
      JSON.stringify({
        parse_model: initial.parse_model,
        news_model: initial.news_model,
        analysis_model: initial.analysis_model,
        postmortem_model: initial.postmortem_model ?? initial.analysis_model,
      }) ||
    newsEnabled !== (connection.settings?.news_enabled ?? true) ||
    modelNames.some((model) => {
      const base = knownPrice(model);
      return PRICE_FIELDS.some(
        (field) => decimal(draftPrice(model)[field]) !== decimal(priceDraft(base)[field]),
      );
    });

  function settings(): ProviderSettings | null {
    if (newsEnabled && !connection.news_supported) {
      setError(t('providers.newsUnavailableHint'));
      return null;
    }
    if (!MODEL_ROLES.every((role) => /^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$/.test(models[role].trim()))) {
      setError(t('providers.modelInvalid'));
      return null;
    }
    const tariffs: ProviderPrice[] = [];
    for (const model of modelNames) {
      if (!canEditPrices && !knownPrice(model)) {
        setError(t('providers.priceMissing', { model }));
        return null;
      }
      const draft = draftPrice(model);
      const parsed = Object.fromEntries(PRICE_FIELDS.map((field) => [field, decimal(draft[field])]));
      if (PRICE_FIELDS.some((field) => parsed[field] === null)) {
        setError(t('providers.priceInvalid', { model }));
        return null;
      }
      tariffs.push({ ...knownPrice(model), model, ...parsed } as ProviderPrice);
    }
    return {
      ...Object.fromEntries(MODEL_ROLES.map((role) => [role, models[role].trim()])),
      news_enabled: newsEnabled,
      prices: tariffs,
    } as ProviderSettings;
  }

  async function run(action: Action, code?: string) {
    if (action.kind === 'save')
      await actions.save.mutateAsync({
        provider: connection.provider,
        body: { ...action.body, ...(code ? { totp_code: code } : {}) },
      });
    else if (action.kind === 'activate')
      await actions.activate.mutateAsync({ provider: connection.provider, totpCode: code });
    else await actions.remove.mutateAsync({ provider: connection.provider, totpCode: code });
  }

  async function direct(action: Action) {
    setError(null);
    try {
      await run(action);
      setKey('');
      toast.show(t(`providers.done.${action.kind}`), { icon: 'check' });
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setKey('');
      actions.save.reset();
    }
  }

  function save(event: FormEvent) {
    event.preventDefault();
    setError(null);
    if ((!connection.has_key || key.trim()) && (key.trim().length < 16 || key.trim().length > 512)) {
      setError(t('providers.keyInvalid'));
      return;
    }
    const config = settings();
    if (!config) return;
    const action: Action = {
      kind: 'save',
      body: { settings: config, ...(key.trim() ? { key: key.trim() } : {}) },
    };
    if (scope === 'admin') setDialog(action);
    else void direct(action);
  }

  return (
    <div className="providers-editor">
      <div className="providers-status">
        <Chip
          kind={connection.ready ? 'good' : connection.has_key ? 'warn' : 'outline'}
          icon={connection.ready ? 'check' : 'key'}
        >
          {t(
            connection.ready
              ? 'providers.ready'
              : connection.has_key
                ? 'providers.needsCheck'
                : 'providers.noKey',
          )}
        </Chip>
        {current && <Chip kind="accent">{t('providers.active')}</Chip>}
        {connection.last4 && <code>{t('providers.mask', { last4: connection.last4 })}</code>}
      </div>
      {connection.verified_at && (
        <p className="small soft">
          {t('providers.verified', { when: formatDateTime(connection.verified_at) })}
        </p>
      )}
      <form className="providers-form" onSubmit={save} noValidate>
        <Field
          label={t(connection.has_key ? 'providers.replaceKey' : 'providers.key')}
          type="password"
          value={key}
          autoComplete="off"
          maxLength={512}
          onChange={(event) => {
            setKey(event.target.value);
            setError(null);
          }}
          hint={t(connection.has_key ? 'providers.keyKeepHint' : 'providers.keyHint')}
        />
        <div className="providers-models">
          {MODEL_ROLES.map((role) => (
            <Field
              key={role}
              label={t(`providers.roles.${role}`)}
              value={models[role]}
              maxLength={128}
              autoComplete="off"
              onChange={(event) => {
                setModels((previous) => ({ ...previous, [role]: event.target.value }));
                setError(null);
              }}
            />
          ))}
        </div>
        <Toggle
          label={t('providers.newsEnabled')}
          hint={t('providers.newsHint')}
          checked={newsEnabled}
          onChange={setNewsEnabled}
        />
        {connection.provider === 'qwen' && (
          <Callout kind="info" icon="info">
            {t('providers.qwenHint')}
          </Callout>
        )}
        <details className="providers-prices">
          <summary>{t('providers.pricesTitle')}</summary>
          <p className="small soft">{t(canEditPrices ? 'providers.pricesHint' : 'providers.ownPriceHint')}</p>
          {modelNames.map((model) => (
            <fieldset key={model} className="providers-price-group">
              <legend>{model}</legend>
              <div className="providers-price-fields">
                {PRICE_FIELDS.map((field) => (
                  <Field
                    key={field}
                    label={t(`providers.prices.${field}`)}
                    aria-label={t('providers.priceLabel', { field: t(`providers.prices.${field}`), model })}
                    inputMode="decimal"
                    readOnly={!canEditPrices}
                    value={draftPrice(model)[field]}
                    onChange={(event) => {
                      const value = event.target.value;
                      setPrices((previous) => ({
                        ...previous,
                        [model]: { ...draftPrice(model), [field]: value },
                      }));
                      setError(null);
                    }}
                  />
                ))}
              </div>
            </fieldset>
          ))}
        </details>
        {error && (
          <Callout kind="bad" icon="alert">
            {error}
          </Callout>
        )}
        <div className="row providers-actions">
          <Button type="submit" icon="key" loading={actions.save.isPending}>
            {t('providers.save')}
          </Button>
          <a href={CONSOLES[connection.provider]} target="_blank" rel="noopener noreferrer" className="small">
            {t('providers.console')}
          </a>
        </div>
      </form>
      <KeyValue
        items={[
          {
            key: 'search',
            label: t('providers.search'),
            value: t(connection.news_supported ? 'providers.searchSupported' : 'providers.searchUnavailable'),
          },
          {
            key: 'schema',
            label: t('providers.outputSchema'),
            value: t(
              connection.structured_output_supported
                ? 'providers.schemaSupported'
                : 'providers.schemaUnavailable',
            ),
          },
          {
            key: 'price',
            label: t('providers.priceStatus'),
            value: t(connection.prices_ready ? 'providers.priceKnown' : 'providers.priceRequired'),
          },
        ]}
      />
      <Callout kind="info" icon="info">
        {t('providers.capabilitiesHint')}
      </Callout>
      <div className="providers-activate">
        <Button
          kind="primary"
          icon="check"
          disabled={!connection.ready || current || pending || dirty}
          onClick={() =>
            scope === 'admin' ? setDialog({ kind: 'activate' }) : void direct({ kind: 'activate' })
          }
        >
          {t(current ? 'providers.using' : 'providers.activate')}
        </Button>
        {dirty && <p className="small soft">{t('providers.saveFirst')}</p>}
        <p className="small soft">{t('providers.switchHint')}</p>
        {connection.has_key && (
          <Button
            kind="ghost"
            icon="trash"
            disabled={pending || current}
            onClick={() => setDialog({ kind: 'remove' })}
          >
            {t('providers.remove')}
          </Button>
        )}
        {current && <p className="small soft">{t('providers.activeRemoveHint')}</p>}
      </div>
      {dialog && (
        <ProviderDialog
          action={dialog}
          admin={scope === 'admin'}
          provider={connection.provider}
          run={(code) => run(dialog, code)}
          onDone={() => {
            const kind = dialog.kind;
            setDialog(null);
            setKey('');
            actions.save.reset();
            toast.show(t(`providers.done.${kind}`), { icon: 'check' });
          }}
          onClose={() => {
            setDialog(null);
            setKey('');
            actions.save.reset();
          }}
        />
      )}
      <p className="xsmall muted">{t('providers.billingHint')}</p>
    </div>
  );
}

function ProviderDialog({
  action,
  admin,
  provider,
  run,
  onDone,
  onClose,
}: {
  action: Action;
  admin: boolean;
  provider: ProviderId;
  run: (code?: string) => Promise<unknown>;
  onDone: () => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const id = useId();
  const [code, setCode] = useState('');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (pending || (admin && !/^\d{6}$/.test(code))) return;
    setPending(true);
    setError(null);
    try {
      await run(admin ? code : undefined);
      onDone();
    } catch (failure) {
      setError(errorMessage(failure));
      setCode('');
      setPending(false);
    }
  }
  return (
    <Modal
      open
      onClose={onClose}
      title={t(`providers.confirm.${action.kind}`, { provider: t(`providers.names.${provider}`) })}
      footer={
        <>
          <Button onClick={onClose}>{t('providers.cancel')}</Button>
          <Button
            type="submit"
            form={id}
            kind={action.kind === 'remove' ? 'danger' : 'primary'}
            loading={pending}
            disabled={!pending && admin && !/^\d{6}$/.test(code)}
          >
            {t(`providers.confirmButton.${action.kind}`)}
          </Button>
        </>
      }
    >
      <form id={id} className="stack" noValidate onSubmit={(event) => void submit(event)}>
        <p className="small soft">{t(`providers.confirmHint.${action.kind}`)}</p>
        {admin && (
          <Field
            label={t('providers.otp')}
            value={code}
            inputMode="numeric"
            autoComplete="one-time-code"
            maxLength={6}
            onChange={(event) => setCode(event.target.value.replace(/\D/g, '').slice(0, 6))}
          />
        )}
        {error && (
          <Callout kind="bad" icon="alert">
            {error}
          </Callout>
        )}
      </form>
    </Modal>
  );
}
