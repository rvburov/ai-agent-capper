import { useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';

import type { Me } from '../../api/hooks/useMe';
import { paths } from '../../app/paths';
import { Callout, Card, Chip, Icon, Skeleton } from '../../components';
import { formatLimitUsd } from '../../features/admin/limits';
import type { AiBudget, AiMode } from '../../features/ai/types';
import { useAiBudget } from '../../features/ai/useAiBudget';
import { LazyProvidersCard } from '../../features/ai/LazyProvidersCard';
import { cx } from '../../lib/cx';
import { KeyStorageCard } from './KeyGuide';
import { AdminOwnerCard, MemberLimitCard } from './KeyLimitCards';
import { LoadError } from './LoadError';
import { OwnCapForm, ReturnCard } from './OwnKeyCards';

/** Какую карточку режима выбрали на экране. base — режим в тот момент: сменился режим — выбор забыт. */
interface Choice {
  base: AiMode;
  view: AiMode;
}

/** Есть что проверить во вкладке (точка у вкладки, как tabAttention в макете). */
export function keyNeedsAttention(budget: AiBudget | undefined, admin: boolean): boolean {
  if (!budget) return false;
  if (budget.mode === 'own') return !budget.has_key;
  if (admin || budget.monthly_usd === null) return false;
  // доля лимита — с сервера (limit_share)
  return budget.paused || (budget.limit_share !== null && budget.limit_share * 100 >= budget.alert_pct);
}

/**
 * Вкладка «Ключ Claude» (panelKey макета, mockup/js/screens/profile.js): чей ключ использовать,
 * лимит на ключе администратора или свой ключ, просьба вернуть ключ администратора (Р7, Р12)
 * и справка. Администратор всегда на ключе администратора: «Свой ключ» ему недоступен.
 */
export function KeyTab({ me }: { me: Me }) {
  const { t } = useTranslation();
  const budget = useAiBudget();
  const [choice, setChoice] = useState<Choice | null>(null);
  const admin = me.role === 'admin';

  if (budget.isPending) {
    return (
      <Card>
        <Skeleton lines={4} height={18} />
      </Card>
    );
  }
  if (budget.isError) {
    return (
      <Card>
        <LoadError error={budget.error} onRetry={() => void budget.refetch()} />
      </Card>
    );
  }

  const data = budget.data;
  const mode = data.mode;
  const view = choice && choice.base === mode ? choice.view : mode;
  function choose(next: AiMode) {
    setChoice({ base: mode, view: next });
  }

  let main: ReactNode;
  if (view === 'shared') {
    if (mode === 'shared')
      main = admin ? <AdminOwnerCard budget={data} /> : <MemberLimitCard budget={data} />;
    else main = <ReturnCard budget={data} admin={admin} />;
  } else {
    main = (
      <>
        <LazyProvidersCard scope="own" canEditPrices={admin} />
        {mode === 'own' && (
          <Card>
            <OwnCapForm budget={data} />
          </Card>
        )}
      </>
    );
  }

  return (
    <>
      {admin && (
        <Callout kind="accent" icon="admin">
          <div className="row-between profile-admin-note">
            <span>
              <b>{t('profile.key.adminNoteStrong')}</b> {t('profile.key.adminNote')}
            </span>
            <Link className="profile-strong-link" to={paths.admin('key')}>
              {t('profile.key.adminNoteOpen')}
            </Link>
          </div>
        </Callout>
      )}
      <ModeCard budget={data} admin={admin} view={view} onChoose={choose} />
      <div className="grid">
        <div className="col-7 profile-col">{main}</div>
        <div className="col-5 profile-col">
          <Card title={t('providers.guideTitle')}>
            <p className="small soft">{t('providers.guideText')}</p>
          </Card>
          <KeyStorageCard />
        </div>
      </div>
    </>
  );
}

interface ModeCardProps {
  budget: AiBudget;
  admin: boolean;
  view: AiMode;
  onChoose: (mode: AiMode) => void;
}

/** «Чей ключ Claude использовать» (modeCard макета): две карточки-переключателя. */
function ModeCard({ budget, admin, view, onChoose }: ModeCardProps) {
  const { t } = useTranslation();
  const actual = budget.mode;
  const requested = actual === 'own' && budget.return_requested_at !== null;
  const sharedText = admin
    ? t('profile.key.mode.sharedAdmin', { budget: formatLimitUsd(budget.budget?.budget_usd ?? 0) })
    : budget.monthly_usd !== null
      ? t('profile.key.mode.sharedMember', { limit: formatLimitUsd(budget.monthly_usd) })
      : t('profile.key.mode.sharedMemberOwn');
  const options: { id: AiMode; title: string; text: string }[] = [
    { id: 'shared', title: t('profile.key.mode.sharedTitle'), text: sharedText },
    {
      id: 'own',
      title: t('profile.key.mode.ownTitle'),
      text: admin ? t('profile.key.mode.ownAdmin') : t('profile.key.mode.ownMember'),
    },
  ];
  return (
    <Card
      id="profile-key-mode"
      className="profile-anchor"
      title={t('profile.key.mode.title')}
      subtitle={t('profile.key.mode.subtitle')}
    >
      <div className="profile-modes" role="radiogroup" aria-label={t('profile.key.mode.title')}>
        {options.map((option) => {
          const on = view === option.id;
          // Этап 3: администратор всегда на ключе администратора (свой ключ — только у участников)
          const locked = admin && option.id === 'own' && actual !== 'own';
          const inputId = `profile-mode-${option.id}`;
          return (
            <label
              key={option.id}
              htmlFor={inputId}
              className={cx('profile-mode', on && 'is-on', locked && 'is-locked')}
            >
              <input
                type="radio"
                name="profile-key-mode"
                id={inputId}
                value={option.id}
                checked={on}
                disabled={locked}
                className="profile-mode-input"
                onChange={() => onChoose(option.id)}
              />
              <span className="profile-mode-dot" aria-hidden="true" />
              <span className="profile-mode-body">
                <span className="profile-mode-title">
                  {option.title}
                  {/* администратор без ключа: режим не «действует», пока ключ не задан */}
                  {actual === option.id &&
                    (admin && option.id === 'shared' && !budget.has_key ? (
                      <Chip kind="bad" icon="alert">
                        {t('profile.key.owner.missing')}
                      </Chip>
                    ) : (
                      <Chip kind="good" icon="check">
                        {t('profile.key.mode.active')}
                      </Chip>
                    ))}
                  {option.id === 'shared' && requested && (
                    <Chip kind="info" icon="clock">
                      {t('profile.key.mode.requested')}
                    </Chip>
                  )}
                </span>
                <span className="profile-mode-text">{option.text}</span>
              </span>
            </label>
          );
        })}
      </div>
      <p className="profile-note">
        <Icon name="info" />
        <span>{admin ? t('profile.key.mode.noteAdmin') : t('profile.key.mode.noteMember')}</span>
      </p>
    </Card>
  );
}
