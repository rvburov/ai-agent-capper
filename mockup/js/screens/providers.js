/* Черновик для согласования: независимые ключи шести провайдеров и одно активное
   подключение на анализ. Все проверки имитируются; секреты не сохраняются. */
(function () {
  'use strict';
  const { h, card, chip, button } = UI;
  const catalog = [
    { id: 'anthropic', label: 'Anthropic · Claude', console: 'https://platform.claude.com/', billing: 'API Anthropic' },
    { id: 'openai', label: 'OpenAI · ChatGPT API', console: 'https://platform.openai.com/', billing: 'API OpenAI' },
    { id: 'deepseek', label: 'DeepSeek', console: 'https://platform.deepseek.com/', billing: 'API DeepSeek' },
    { id: 'kimi', label: 'Moonshot · Kimi', console: 'https://platform.moonshot.ai/', billing: 'API Moonshot' },
    { id: 'qwen', label: 'Alibaba Cloud · Qwen', console: 'https://modelstudio.console.alibabacloud.com/', billing: 'API Alibaba Cloud' },
    { id: 'gemini', label: 'Google · Gemini', console: 'https://aistudio.google.com/', billing: 'API Gemini' },
  ];
  const roles = [
    { id: 'parse', label: 'Разбор событий', hint: 'Из текста — события и кэфы' },
    { id: 'news', label: 'Новости игроков', hint: 'Нужен проверенный веб-поиск с источниками' },
    { id: 'analysis', label: 'Оценка матча', hint: 'Поправка вероятностей и объяснение' },
  ];
  const initial = {
    last4: DATA.admin.key.last4 || '9Qx2', verified: true, search: true,
    models: { parse: 'claude-haiku-5-5', news: 'claude-sonnet-5-5', analysis: 'claude-opus-5-5' },
  };
  const state = {
    scope: 'admin', selected: 'anthropic', activeAdmin: 'anthropic', activeOwn: null,
    mode: 'shared', scenario: 'ready', keys: { admin: { anthropic: initial }, own: {} },
    drafts: { admin: {}, own: {} }, notice: null, returnRequested: false,
  };
  let root;
  const provider = id => catalog.find(p => p.id === id);
  const saved = () => state.keys[state.scope][state.selected];
  const active = () => state.scope === 'admin' ? state.activeAdmin : state.activeOwn;
  const label = id => provider(id).label;
  const ready = item => !!(item && item.verified && item.search && roles.every(r => item.models[r.id]));
  const currentDraft = () => {
    const items = state.drafts[state.scope];
    if (!items[state.selected]) {
      const item = saved();
      items[state.selected] = { key: '', models: { ...(item ? item.models : { parse: '', news: '', analysis: '' }) } };
    }
    return items[state.selected];
  };

  UI.css('providers', `
    .providers-page { display:grid; gap:20px; min-width:0; }
    .providers-head { display:flex; gap:16px; justify-content:space-between; align-items:flex-start; flex-wrap:wrap; }
    .providers-head h1 { margin:6px 0 8px; font-size:var(--fs-2xl); }
    .providers-head p { max-width:730px; margin:0; color:var(--fg-2); font-size:var(--fs-sm); }
    .providers-layout { display:grid; grid-template-columns:minmax(0,1.4fr) minmax(280px,.8fr); gap:20px; align-items:start; }
    .providers-stack { display:grid; gap:16px; min-width:0; }
    .providers-row { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }
    .providers-status { display:flex; align-items:center; gap:8px; flex-wrap:wrap; padding:12px 0; }
    .providers-status code { font-family:var(--font-mono); }
    .providers-models { display:grid; grid-template-columns:1fr; gap:12px; margin:4px 0 16px; }
    .providers-models .input { font-family:var(--font-mono); font-size:var(--fs-sm); }
    .providers-checks { list-style:none; padding:0; margin:0; display:grid; gap:10px; }
    .providers-checks li { display:flex; justify-content:space-between; gap:12px; align-items:center; font-size:var(--fs-sm); }
    .providers-total { font-family:var(--font-display); font-size:var(--fs-2xl); font-variant-numeric:tabular-nums; }
    .providers-muted { font-size:var(--fs-sm); color:var(--fg-2); margin:0; }
    .providers-foot { display:grid; gap:12px; padding-top:16px; border-top:1px solid var(--line); }
    .providers-demo { display:flex; align-items:center; gap:12px; flex-wrap:wrap; padding:12px 16px; border:1px dashed var(--line-strong); border-radius:var(--r-md); }
    .providers-demo .field { flex:1 1 230px; margin:0; max-width:320px; }
    .providers-demo p { flex:1 1 260px; margin:0; font-size:var(--fs-xs); color:var(--fg-3); }
    .providers-page .btn { min-height:42px; }
    .providers-page .field { min-width:0; }
    .providers-page .input { width:100%; }
    @media (max-width:960px) { .providers-layout { grid-template-columns:minmax(0,1fr); } }
    @media (max-width:480px) {
      .providers-page { gap:14px; }
      .providers-head h1 { font-size:var(--fs-xl); }
      .providers-page .segmented { width:100%; }
      .providers-page .segmented button { flex:1; min-width:0; }
      .providers-checks li { align-items:flex-start; }
      .providers-status { padding-top:8px; }
      .providers-page .kv { grid-template-columns:minmax(0,1fr); gap:4px; }
      .providers-page .kv dd { margin-bottom:8px; overflow-wrap:anywhere; }
    }
  `);

  function field(o, onChange) {
    const el = UI.field(o);
    if (onChange) el.querySelector('input,select').addEventListener(o.options ? 'change' : 'input', e => onChange(e.target.value));
    return el;
  }

  function badge(item) {
    if (!item) return chip('Не подключен', 'outline', 'key');
    if (!item.verified) return chip('Ключ не принят', 'bad', 'alert');
    if (!item.search) return chip('Нужен источник новостей', 'warn', 'alert');
    return chip('Готов к анализу', 'good', 'check');
  }

  function verify() {
    const draft = currentDraft(), old = saved();
    if (!draft.key.trim() && !old) { state.notice = ['bad', 'Введите тестовый ключ для выбранного провайдера.']; draw(); return; }
    if (!roles.every(r => draft.models[r.id].trim())) { state.notice = ['bad', 'Укажите идентификаторы моделей для трех шагов анализа.']; draw(); return; }
    const apply = () => {
      if (state.scenario === 'rejected') {
        draft.key = '';
        state.notice = ['bad', 'Провайдер не принял новый ключ. Прежнее подключение сохранено; проверьте ключ в консоли провайдера.'];
        draw();
        return;
      }
      const item = {
        last4: draft.key.trim() ? draft.key.trim().slice(-4) : old.last4,
        models: Object.fromEntries(roles.map(r => [r.id, draft.models[r.id].trim()])),
        verified: state.scenario !== 'rejected', search: state.scenario === 'ready',
      };
      state.keys[state.scope][state.selected] = item;
      draft.key = '';
      state.notice = item.verified
        ? [item.search ? 'good' : 'warn', item.search ? 'Ключ и модели проверены, настройки сохранены. Подключение можно использовать для новых анализов.' : 'Ключ и модели доступны, но веб-поиск не подтвержден. Настройки сохранены; полный анализ пока недоступен.']
        : ['bad', 'Провайдер не принял ключ. Проверьте его в консоли провайдера и повторите подключение.'];
      draw();
    };
    if (state.scope !== 'admin') { apply(); return; }
    const otp = field({ id: 'provider-2fa', label: 'Код из приложения-аутентификатора', inputmode: 'numeric', autocomplete: 'one-time-code', hint: 'В макете: любые 6 цифр' });
    UI.modal({ title: 'Сохранить подключение ' + label(state.selected), body: [h('p', { class: 'providers-muted' }, 'Ключ проверим, затем сохраним зашифрованным. Активный провайдер сам не изменится.'), otp],
      actions: close => [button('Отмена', { kind: 'ghost', onClick: close }), button('Проверить и сохранить', { kind: 'primary', onClick: () => {
        if (!/^\d{6}$/.test(otp.querySelector('input').value)) { UI.toast('Введите 6 цифр', 'alert'); return; }
        close(); apply();
      } })],
    });
  }

  function activate() {
    const item = saved();
    if (!ready(item)) return;
    if (state.scope === 'admin') state.activeAdmin = state.selected;
    else { state.activeOwn = state.selected; state.mode = 'own'; state.returnRequested = false; }
    state.notice = ['good', label(state.selected) + ' выбран для новых анализов. Уже запущенные анализы закончатся с прежним подключением.'];
    draw();
  }

  function connectionCard() {
    const item = saved(), draft = currentDraft(), p = provider(state.selected), isActive = active() === p.id && (state.scope === 'admin' || state.mode === 'own');
    return card({ title: state.scope === 'admin' ? 'Подключения администратора' : 'Мои подключения', subtitle: 'Ключ и модели сохраняются отдельно для каждого провайдера', body: [
      field({ id: 'provider-choice', label: 'Провайдер', value: state.selected, options: catalog.map(x => ({ value: x.id, label: x.label })) }, value => { state.selected = value; state.notice = null; draw(); }),
      h('div', { class: 'providers-status' }, badge(item), isActive && chip('Используется', 'accent', 'check'), item && item.verified && h('code', null, 'Ключ ····' + item.last4)),
      field({ id: 'provider-secret', label: item ? 'Новый ключ API · для замены' : 'Ключ API', type: 'password', value: draft.key, autocomplete: 'off', attrs: { spellcheck: 'false' }, placeholder: 'Тестовый ключ провайдера', hint: 'Макет: используйте тестовую строку. Реальные ключи сюда не вставляйте.' }, value => { draft.key = value; }),
      p.id === 'qwen' && UI.callout('info', 'info', 'Регион и рабочая область Alibaba Cloud настраиваются на сервере. Ключ и модели должны относиться к одному региону подключения.'),
      h('p', { class: 'providers-muted', style: 'margin:0 0 16px' }, 'Подписка ChatGPT, Claude или Gemini не заменяет отдельный доступ к API и его оплату.'),
      h('h4', { style: 'margin:0 0 12px' }, 'Модели для шагов анализа'),
      h('div', { class: 'providers-models' }, roles.map(r => field({ id: 'provider-model-' + r.id, label: r.label, value: draft.models[r.id], placeholder: 'Идентификатор из API провайдера', hint: r.hint }, value => { draft.models[r.id] = value; }))),
      h('p', { class: 'providers-muted', style: 'margin-bottom:16px' }, 'Разборы ставок и обучение используют модель оценки матча. Модель можно поменять отдельно для каждого шага; провайдер у всех шагов один.'),
      h('div', { class: 'providers-row' }, button('Проверить и сохранить', { kind: 'secondary', icon: 'key', onClick: verify }), h('a', { href: p.console, target: '_blank', rel: 'noopener noreferrer', class: 'small' }, 'Консоль провайдера ↗')),
      h('div', { class: 'providers-foot', style: 'margin-top:16px' },
        button(isActive ? 'Используется для новых анализов' : state.scope === 'admin' ? 'Использовать для новых анализов' : 'Использовать свой ключ', { kind: 'primary', icon: 'check', disabled: !ready(item) || isActive, onClick: activate }),
        h('p', { class: 'providers-muted' }, 'Переключение не переносит баланс между провайдерами. Оплата идет со счета выбранного API.')),
    ] });
  }

  function checkCard() {
    const item = saved();
    const mark = (text, ok) => h('li', null, h('span', null, text), chip(item ? ok ? 'Проверено' : 'Недоступно' : 'Не проверено', item ? ok ? 'good' : 'warn' : 'outline', item && ok ? 'check' : 'info'));
    return card({ title: 'Готовность сценариев', subtitle: 'Проверяется выбранное подключение', body: [
      h('ul', { class: 'providers-checks' }, mark('Ключ и доступ к моделям', item && item.verified), mark('Ответ по заданной схеме', item && item.verified), mark('Тарифы моделей настроены', item && item.verified), mark('Веб-поиск и ссылки на источники', item && item.search)),
      h('div', { style: 'margin-top:16px' }, UI.callout(item && item.search ? 'info' : 'warn', 'info', item && item.search
        ? 'Формат запросов, поиск и пакетные задачи различаются у провайдеров. Программа использует возможности выбранного подключения.'
        : 'Без проверенного поиска полный анализ с новостями не запускается. Автоматической подмены провайдера нет.')),
      h('p', { class: 'providers-muted', style: 'margin-top:12px' }, 'Без известных тарифов модели анализ не запускается. Пакетная обработка — если ее поддерживает API; иначе задача идет обычным запросом с обычной ценой. Доступ к моделям не подтверждает баланс API.'),
    ] });
  }

  function budgetCard() {
    const own = state.scope === 'own', b = DATA.ai.budget();
    return card({ title: own ? 'Расходы на своем ключе' : 'Общий бюджет программы', subtitle: own ? 'Оплачиваются отдельно от бюджета администратора' : 'Один бюджет для всех провайдеров', body: [
      own ? h('div', { class: 'providers-total' }, 'До $1 на анализ') : h('div', { class: 'providers-total' }, UI.fmt.usd(b.spent) + ' / ' + UI.fmt.usd(b.monthly, 0)),
      !own && UI.meter(b.spent, b.monthly),
      h('p', { class: 'providers-muted', style: 'margin:12px 0' }, own ? 'Потолок анализа задаете вы. Лимит трат в консоли провайдера — дополнительная защита.' : 'Смена провайдера не обнуляет месячный расход и лимиты участников. Сохраняется учет токенов, стоимости и модели каждого вызова.'),
      own && field({ id: 'provider-cap', label: 'Потолок на анализ, $', value: '1,00', inputmode: 'decimal' }),
      UI.kv(own ? [['Кто платит', 'Вы · счет выбранного API'], ['Ключ видит администратор', 'Нет']] : [['Участнику по умолчанию', '$10 в месяц · 3 анализа в день'], ['Фоновые задачи', 'Провайдер администратора']]),
    ] });
  }

  function sharedCard() {
    const item = state.keys.admin[state.activeAdmin];
    return card({ title: 'Ключ администратора', subtitle: 'Подключение выбирает администратор, ключ вводить не нужно', actions: [chip('Подключено', 'good', 'check')], body: [
      UI.kv([['Провайдер', label(state.activeAdmin)], ['Ваш лимит', '$10 в месяц · 3 анализа в день'], ['Потолок на анализ', '$1'], ['Оплата', 'Администратор']]),
      h('h4', null, 'Модели анализа'), UI.kv(roles.map(r => [r.label, item.models[r.id]])),
      UI.callout('info', 'lock', 'Сам ключ администратора недоступен участникам. Лимиты одинаково действуют при смене провайдера.'),
      button('Подключить свой API', { kind: 'secondary', icon: 'key', onClick: () => { state.scope = 'own'; state.mode = 'setup'; state.selected = state.activeOwn || 'anthropic'; draw(); } }),
    ] });
  }

  function privacyCard() {
    return card({ title: 'Ключи и переключение', body: [
      UI.kv([['На сервере', 'Ключи зашифрованы'], ['После сохранения', 'Только последние 4 символа'], ['Уже запущенные анализы', 'Прежний провайдер и модели']]),
      h('p', { class: 'providers-muted' }, 'Ключ одного API никогда не передается другому провайдеру. В истории остается название провайдера и модели каждого вызова.'),
      state.scope === 'own' && state.mode === 'own' && button(state.returnRequested ? 'Запрос администратору отправлен' : 'Попросить вернуть ключ администратора', { kind: 'ghost', icon: 'key', disabled: state.returnRequested, onClick: () => { state.returnRequested = true; draw(); UI.toast('Администратор получил просьбу о возврате', 'key'); } }),
    ] });
  }

  function draw() {
    if (!root) return;
    UI.clear(root);
    const personal = state.scope === 'own', shared = personal && state.mode === 'shared';
    root.appendChild(h('div', { class: 'providers-page' },
      h('div', { class: 'providers-head' }, h('div', null, h('div', { class: 'eyebrow' }, 'Черновик · требуется согласование'), h('h1', null, 'Подключения ИИ'), h('p', null, 'Anthropic, OpenAI, DeepSeek, Kimi, Qwen и Gemini. Несколько сохраненных подключений, один провайдер для каждого нового анализа.')),
        UI.segmented({ active: state.scope, label: 'Чей экран смотреть', items: [{ id: 'admin', label: 'Администратор' }, { id: 'own', label: 'Участник' }], onChange: value => { state.scope = value; state.selected = active() || 'anthropic'; state.notice = null; draw(); } })),
      UI.callout('accent', 'brain', h('span', null, h('b', null, 'Для новых анализов: '), personal ? state.mode === 'own' ? label(state.activeOwn) + ' · свой ключ' : label(state.activeAdmin) + ' · ключ администратора' : label(state.activeAdmin) + ' · ключ администратора')),
      personal && UI.segmented({ active: state.mode === 'shared' ? 'shared' : 'own', label: 'Чей ключ использовать', items: [{ id: 'shared', label: 'Ключ администратора' }, { id: 'own', label: 'Свой ключ' }], onChange: value => {
        if (value === 'shared' && state.mode === 'own') { state.returnRequested = true; UI.toast('Просьба отправлена. До решения действует свой ключ', 'key'); draw(); return; }
        state.mode = value === 'shared' ? 'shared' : state.activeOwn ? 'own' : 'setup'; state.notice = null; draw();
      } }),
      state.notice && UI.callout(state.notice[0], state.notice[0] === 'good' ? 'check' : 'alert', state.notice[1]),
      h('div', { class: 'providers-layout' }, h('div', { class: 'providers-stack' }, shared ? sharedCard() : connectionCard()), h('div', { class: 'providers-stack' }, !shared && checkCard(), budgetCard(), privacyCard())),
      !shared && h('div', { class: 'providers-demo' }, field({ id: 'provider-demo-state', label: 'Демо-состояние проверки', value: state.scenario, options: [{ value: 'ready', label: 'Все возможности подтверждены' }, { value: 'no-search', label: 'Ключ принят, поиска нет' }, { value: 'rejected', label: 'Ключ не принят' }] }, value => { state.scenario = value; }), h('p', null, 'Только для проверки макета: выберите результат и нажмите «Проверить и сохранить». Запросов в API нет, данные сбрасываются при перезагрузке.')),
      h('div', { class: 'providers-row' }, h('a', { href: '#admin-key', class: 'small' }, 'Согласованный экран администратора'), h('a', { href: '#profile-key', class: 'small' }, 'Согласованный личный кабинет')),
    ));
    UI.enhanceSelects(root);
  }

  UI.aiProviders = {
    previewLink(scope) {
      return UI.callout('info', 'brain', h('div', { class: 'providers-row' }, h('span', null, 'Черновик: Claude и еще пять провайдеров API'), h('a', { href: '#providers-' + scope }, 'Посмотреть изменения →')));
    },
  };
  UI.register('providers', { title: 'Подключения ИИ · черновик', nav: 'admin', crumbs: ['Управление', 'Подключения ИИ'], render(el, param) {
    root = el;
    state.scope = param === 'own' ? 'own' : 'admin';
    state.selected = active() || 'anthropic';
    state.notice = null;
    draw();
  } });
}());
