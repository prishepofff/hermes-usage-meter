// usage-meter — десктопная часть: статус-бар, компактная панель, страница «Расход».
// Данные берёт у бэкенда плагина (/api/plugins/usage-meter/*). Без сборки, только createElement.
import { host, useQuery, useQueryClient, useValue, atom, Popover, PopoverTrigger, PopoverContent, ROUTES_AREA, SIDEBAR_NAV_AREA, PALETTE_AREA, STATUSBAR_AREAS } from '@hermes/plugin-sdk'
import { createElement as h, useState, useMemo, useEffect, useRef, Fragment } from 'react'

const ID = 'usage-meter'
const RANGES = [
  ['session', 'Сессия'],
  ['5h', '5 часов'],
  ['day', 'Сегодня'],
  ['week', '7 дней'],
  ['month', '30 дней']
]
const C = {
  text2: 'var(--ui-text-secondary)',
  text3: 'var(--ui-text-tertiary)',
  text4: 'var(--ui-text-quaternary)',
  line: 'var(--ui-stroke-secondary)',
  accent: 'var(--ui-accent)',
  warn: '#f5c518',
  bad: 'var(--ui-danger, tomato)'
}

// ---------- форматирование ----------
const nf = new Intl.NumberFormat('ru-RU')
const full = n => nf.format(Math.round(n || 0))
function short(n) {
  n = n || 0
  if (n >= 1e9) return (n / 1e9).toFixed(2) + ' млрд'
  if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e8 ? 0 : n >= 1e7 ? 1 : 2) + ' млн'
  if (n >= 1e3) return (n / 1e3).toFixed(n >= 1e5 ? 0 : 1) + ' тыс'
  return String(Math.round(n))
}
const pct = (v, d = 0) => (v == null ? '—' : v.toFixed(v < 10 && d === 0 ? 1 : d) + '%')
function rub(v) {
  v = v || 0
  return (v < 10 ? v.toFixed(2) : v < 1000 ? v.toFixed(1) : full(v)) + ' ₽'
}
function dur(sec) {
  if (sec == null) return '—'
  if (sec <= 0) return 'сейчас'
  const m = Math.floor(sec / 60), hh = Math.floor(m / 60), d = Math.floor(hh / 24)
  if (d >= 1) return `${d} д ${hh % 24} ч`
  if (hh >= 1) return `${hh} ч ${String(m % 60).padStart(2, '0')} м`
  return `${m} м`
}
function clock(ts) {
  if (!ts) return ''
  const d = new Date(ts * 1000)
  const t = d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })
  const today = new Date().toDateString() === d.toDateString()
  return today ? t : d.toLocaleDateString('ru-RU', { day: '2-digit', month: '2-digit' }) + ' ' + t
}
const barColor = p => (p >= 85 ? C.bad : p >= 60 ? C.warn : C.accent)
// Недельный лимит: жёлтый > 50%; красный > 75%, если до сброса больше 2 суток (иначе лимит скоро обновится — жёлтый)
const isWeek = w => /week/i.test(w?.label || '')
function weekColor(w) {
  const p = w?.used_percent || 0
  const left = w?.resets_at ? w.resets_at - Date.now() / 1000 : 0
  if (p > 75 && left > 2 * 86400) return C.bad
  if (p > 50) return C.warn
  return null
}
const winColor = w => (isWeek(w) ? weekColor(w) || C.accent : barColor(w?.used_percent || 0))
// Режим показа процентов: «used» — израсходовано, «left» — осталось (запоминается в хранилище плагина)
const modeAtom = atom('used')
let _ctx = null
function setMode(m) { modeAtom.set(m); try { _ctx && _ctx.storage.set('mode', m) } catch (e) { /* ignore */ } }
const shownPct = (p, mode) => (p == null ? null : mode === 'left' ? Math.max(0, 100 - p) : p)
const modeWord = mode => (mode === 'left' ? 'осталось' : 'израсходовано')

// Часы для живых обратных отсчётов (обновляются сами, без перезапроса данных)
function useNow(ms = 30000) {
  const [n, setN] = useState(() => Date.now())
  useEffect(() => { const t = setInterval(() => setN(Date.now()), ms); return () => clearInterval(t) }, [ms])
  return n
}

// Окно лимита уже сбросилось, а новый снимок ещё не пришёл — старые проценты показывать нельзя
const expired = (w, nowMs = Date.now()) => Boolean(w?.resets_at && w.resets_at * 1000 < nowMs - 30000)

// Лимиты из самого Hermes (RPC model.options): работают без серверной части плагина; поддерживает пулы аккаунтов
const rpcAccountNumbers = new Map()
function rpcLimits(catalog, nowSec = Date.now() / 1000) {
  const out = []
  for (const p of catalog?.providers || []) {
    const u = p.usage
    if (!u) continue
    const base = p.name || p.label || p.slug
    const groups = u.accounts?.length
      ? u.accounts.map((a, i) => {
        const id = p.slug + ':' + (a.id || a.label || i)
        if (p.slug === 'openai-codex' && !rpcAccountNumbers.has(id)) rpcAccountNumbers.set(id, rpcAccountNumbers.size + 1)
        const n = p.slug === 'openai-codex' ? rpcAccountNumbers.get(id) : null
        return { id, label: n ? `${base} · аккаунт ${n}` : `${base} · ${a.label || a.id}`, windows: a.windows, accountNumber: n }
      })
      : [{ id: p.slug, label: base, windows: u.windows }]
    for (const g of groups) {
      const wins = (g.windows || [])
        .filter(w => (!w.scope || w.scope === 'account') && typeof w.used_percent === 'number' && w.used_percent >= 0 && w.used_percent <= 100)
        .map(w => { const ra = w.resets_at ? Date.parse(w.resets_at) / 1000 : null; return { label: w.label, used_percent: w.used_percent, resets_at: Number.isFinite(ra) ? ra : null, resets_in: Number.isFinite(ra) ? ra - nowSec : null, detail: null } })
      if (wins.length || g.accountNumber) out.push({ provider: g.id, label: g.label, account_number: g.accountNumber, kind: 'subscription', stale: false, snapshot: { windows: wins, plan: null, details: [], fetched_at: nowSec } })
    }
  }
  return { fetched_at: nowSec, providers: out, source: 'rpc', forecast: [], alerts: [], budgets: {}, guard: null, settings: null }
}

function winName(label) {
  const l = (label || '').toLowerCase()
  if (l.includes('week')) return l.includes('opus') || l.includes('sonnet') ? 'Неделя · ' + label.replace(/.*(opus|sonnet).*/i, '$1') : 'Недельный лимит'
  if (l.includes('session')) return '5-часовой лимит'
  return label
}
function provColor(name) {
  let x = 0
  for (const ch of name || '') x = (x * 31 + ch.charCodeAt(0)) % 360
  return `hsl(${x} 55% 55%)`
}

// ---------- мелкие компоненты ----------
const box = (extra = {}) => ({ border: `1px solid ${C.line}`, borderRadius: 8, padding: '10px 12px', ...extra })
const muted = (extra = {}) => ({ color: C.text3, fontSize: 11, ...extra })

function Bar({ value, color }) {
  const v = Math.max(0, Math.min(100, value || 0))
  return h('div', { style: { height: 6, borderRadius: 3, background: C.line, overflow: 'hidden', flex: 1 } },
    h('div', { style: { width: v + '%', height: '100%', background: color || barColor(v), transition: 'width .3s' } }))
}

function Tabs({ value, onChange, items, disabled }) {
  return h('div', { style: { display: 'inline-flex', gap: 2, border: `1px solid ${C.line}`, borderRadius: 8, padding: 2 } },
    items.map(([k, label]) =>
      h('button', {
        key: k, type: 'button', disabled: disabled && disabled[k], onClick: () => onChange(k),
        style: {
          padding: '3px 10px', fontSize: 12, borderRadius: 6, border: 0, cursor: disabled && disabled[k] ? 'not-allowed' : 'pointer',
          background: value === k ? C.accent : 'transparent', color: value === k ? 'var(--ui-accent-foreground, white)' : C.text2,
          opacity: disabled && disabled[k] ? 0.4 : 1
        }
      }, label)))
}

function Stat({ label, value, sub }) {
  return h('div', { style: box({ minWidth: 120, flex: '1 1 130px' }) },
    h('div', { style: muted() }, label),
    h('div', { style: { fontSize: 18, fontWeight: 600 } }, value),
    sub ? h('div', { style: muted() }, sub) : null)
}

// ---------- данные ----------
function useLimits(ctx) {
  const connection = useValue(host.state.connectionId)
  const gateway = useValue(host.state.gateway)
  const q = useQuery({
    queryKey: [ID, 'limits', connection], queryFn: () => ctx.rest('/limits'),
    refetchInterval: 60000, retry: 1, staleTime: 30000
  })
  // Серверной части нет/сломана — берём лимиты из Hermes напрямую (только подписки, без прогноза/защиты/истории)
  const rpc = useQuery({
    queryKey: [ID, 'rpc', connection], enabled: q.isError && gateway === 'open',
    queryFn: () => host.request('model.options', {}), refetchInterval: 60000, retry: false, staleTime: 30000
  })
  if (!q.data && q.isError && rpc.data) return { ...q, data: rpcLimits(rpc.data), isError: false, isFallback: true }
  return q
}
function useStats(ctx, range, sid) {
  return useQuery({
    queryKey: [ID, 'stats', range, range === 'session' ? sid : ''],
    enabled: range !== 'session' || Boolean(sid),
    queryFn: () => ctx.rest(`/stats?range=${range}` + (range === 'session' ? '&session_id=' + encodeURIComponent(sid) : '')),
    refetchInterval: range === 'session' || range === '5h' ? 20000 : 60000, retry: 1, staleTime: 10000
  })
}

// ---------- карточки лимитов ----------
function useAnalytics(ctx, range) {
  return useQuery({ queryKey: [ID, 'analytics', range], queryFn: () => ctx.rest('/analytics?range=' + range),
    refetchInterval: 120000, retry: 1, staleTime: 60000 })
}
function useActivity(ctx) {
  return useQuery({ queryKey: [ID, 'activity'], queryFn: () => ctx.rest('/activity?days=365'),
    refetchInterval: 300000, retry: 1, staleTime: 120000 })
}
// Уровень яркости ячейки heatmap 0..4 относительно пика
const heatLevel = (v, peak) => (!v || !peak ? 0 : Math.max(1, Math.min(4, Math.ceil((v * 4) / peak))))
const heatColor = lvl => (lvl === 0 ? C.line : `color-mix(in srgb, ${C.accent} ${lvl * 25}%, transparent)`)

// Ход агента: токены и запросы текущего/прошлого хода по живой статистике сессии
function useTurn() {
  const u = useValue(host.state.focusedUsage)
  const busy = useValue(host.state.busy)
  const sid = useValue(host.state.focusedSessionId)
  const ref = useRef({ base: null, sid: null, last: null })
  const r = ref.current
  const total = typeof u?.total === 'number' ? u.total : null
  const calls = typeof u?.calls === 'number' ? u.calls : 0
  if (r.sid !== sid) { r.sid = sid; r.base = null; r.last = null }
  if (busy && !r.base && total != null) r.base = { total, calls }
  if (!busy && r.base) { if (total != null) r.last = { tokens: total - r.base.total, calls: calls - r.base.calls }; r.base = null }
  const turn = busy && r.base && total != null ? { tokens: total - r.base.total, calls: calls - r.base.calls } : null
  return { busy, turn, last: r.last }
}
const iterColor = (n, max) => (!max ? C.text2 : n >= max ? C.bad : n >= max * 0.75 ? C.warn : C.text2)

function ProviderNotes({ limits, e }) {
  const er = limits?.errors?.[e.provider]
  const bal = e.balance
  const fx = e.fetch_state
  return h(Fragment, null,
    e.peak_now ? h('div', { style: { fontSize: 11, color: C.warn } }, '⚡ сейчас пиковый тариф DeepSeek (×2)') : null,
    er && er.recent > 0 ? h('div', { style: { fontSize: 11, color: er.recent >= 3 ? C.bad : C.warn } },
      `⚠ ${er.recent} неудачных запросов за 15 мин` + (er.last ? ` (последняя: ${er.last})` : '')) : null,
    er && er.day > 0 && !(er.recent > 0) ? h('div', { style: muted() }, `ошибок за сутки: ${er.day}` + (er.last ? ` (${er.last})` : '')) : null,
    fx ? h('div', { style: muted() }, `обновление лимитов не удалось (×${fx.fail}), повтор через ${dur(fx.retry_in)}`) : null,
    bal && bal.kind === 'openrouter' && bal.usd ? h('div', { style: { fontSize: 12, marginBottom: 4 } },
      bal.usd.limit_remaining != null ? ['Остаток лимита ключа: ', h('strong', { key: 'l' }, `$${bal.usd.limit_remaining.toFixed(2)} (≈${rub(bal.rub.limit_remaining)})`), ' · '] : null,
      `сегодня $${(bal.usd.usage_daily ?? 0).toFixed(2)} · неделя $${(bal.usd.usage_weekly ?? 0).toFixed(2)} · месяц $${(bal.usd.usage_monthly ?? 0).toFixed(2)}`,
      bal.stale ? h('span', { style: muted() }, ' · устарело') : null) : null)
}

function LimitCards({ limits, stats, compact }) {
  const mode = useValue(modeAtom)
  const nowMs = useNow()
  const provs = limits?.providers ?? []
  const statBy = {}
  for (const p of stats?.providers ?? []) statBy[p.provider] = p
  if (!provs.length) return h('div', { style: muted() }, 'Провайдеры не найдены')
  return h('div', { style: { display: 'flex', flexDirection: compact ? 'column' : 'row', flexWrap: 'wrap', gap: 8 } },
    provs.map(e => {
      const snap = e.snapshot
      const wins = snap?.windows ?? []
      const st = statBy[e.provider]
      return h('div', { key: e.provider, style: box({ flex: compact ? undefined : '1 1 280px', minWidth: compact ? 0 : 260 }) },
        h('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', marginBottom: 6 } },
          h('strong', { style: { fontSize: 13 } }, e.label),
          h('span', { style: muted() }, (e.kind === 'subscription' ? (snap?.plan ? 'подписка · ' + snap.plan : 'подписка') : 'API · оплата по факту') + (e.stale && snap ? ' · данные от ' + clock(snap.fetched_at) : ''))),
        wins.map((w, i) =>
          h('div', { key: i, style: { marginBottom: 6 } },
            h('div', { style: { display: 'flex', justifyContent: 'space-between', fontSize: 12 } },
              h('span', { style: { color: C.text2 } }, winName(w.label)),
              h('span', { style: { fontWeight: 600 } }, expired(w, nowMs) ? '—' : w.used_percent == null ? '—' : Math.round(shownPct(w.used_percent, mode)) + '%' + (mode === 'left' ? ' ост.' : ''))),
            expired(w, nowMs)
              ? h('div', { style: muted() }, 'лимит обновился — ждём свежие данные')
              : h(Fragment, null,
                h('div', { style: { display: 'flex', alignItems: 'center', gap: 6 } }, h(Bar, { value: shownPct(w.used_percent, mode), color: winColor(w) })),
                h('div', { style: muted() }, w.resets_at
                  ? `сброс через ${dur(w.resets_at - nowMs / 1000)} · ${clock(w.resets_at)}`
                  : (w.detail || '')),
                forecastLine(limits, e.provider, w)))),
        e.kind !== 'subscription' && e.balance?.infos?.length
          ? h('div', { style: { fontSize: 12, marginBottom: 4 } }, 'Баланс: ',
            e.balance.infos.map((b, i) => h('strong', { key: i }, `${b.amount} ${b.currency}` + (b.rub ? ` (≈${rub(b.rub)})` : '')
              + (b.granted ? ` · бонус ${b.granted}` : '') + (b.topped_up ? ` · пополнено ${b.topped_up}` : ''))),
            e.balance.stale ? h('span', { style: muted() }, ' · устарело') : null)
          : null,
        h(ProviderNotes, { limits, e }),
        !wins.length && e.kind === 'subscription' ? h('div', { style: muted() }, snap?.unavailable_reason || 'нет данных о лимитах') : null,
        e.kind !== 'subscription' && st
          ? h('div', { style: { fontSize: 12, color: C.text2 } }, `${statLabel(stats)}: `, h('strong', null, rub(st.rub)), ` · ${short(st.tokens.total)} ток.`)
          : null,
        e.kind === 'subscription' && st
          ? h('div', { style: muted() }, `${statLabel(stats)}: ${short(st.tokens.total)} ток.` +
            (st.pct_5h != null ? ` · ≈${pct(st.pct_5h, 0)} от 5ч-лимита` : ''))
          : null,
        snap?.details?.length && !compact ? h('div', { style: muted({ marginTop: 4 }) }, snap.details.join(' · ')) : null)
    }))
}
function forecastLine(limits, provider, w) {
  const f = (limits.forecast || []).find(x => x.provider === provider && x.window === w.label)
  if (!f || !f.reliable) return f ? h('div', { style: muted() }, 'прогноз: мало данных') : null
  if (f.run_out_before_reset) {
    return h('div', { style: { fontSize: 11, color: C.bad } },
      `⚠ при темпе ${f.rate_per_hour.toFixed(1)}%/ч кончится через ${dur(f.eta_seconds)} — раньше сброса`)
  }
  return h('div', { style: muted() }, `темп ${f.rate_per_hour.toFixed(1)}%/ч · к сбросу ≈${Math.min(100, Math.round(f.projected_at_reset))}% — хватит`)
}

function Budgets({ limits }) {
  const b = limits?.budgets || {}
  const keys = Object.keys(b)
  if (!keys.length) return null
  return h('div', { style: box() },
    h('div', { style: muted() }, 'Бюджет API'),
    keys.map(k => h('div', { key: k, style: { marginTop: 4 } },
      h('div', { style: { display: 'flex', justifyContent: 'space-between', fontSize: 12 } },
        h('span', null, k === 'day_rub' ? 'На день' : 'На месяц'),
        h('strong', null, `${rub(b[k].spent)} из ${full(b[k].limit)} ₽`)),
      h(Bar, { value: b[k].percent }))))
}

function Alerts({ limits }) {
  const list = limits?.alerts || []
  if (!list.length) return null
  return h('div', { style: { display: 'flex', flexDirection: 'column', gap: 4 } },
    list.map(a => h('div', { key: a.id, style: { fontSize: 12, padding: '6px 10px', borderRadius: 6,
      border: `1px solid ${a.level === 'crit' ? C.bad : C.warn}`, color: a.level === 'crit' ? C.bad : C.warn } }, (a.level === 'crit' ? '⛔ ' : '⚠ ') + a.text)))
}

const statLabel = s => ({ session: 'Сессия', '5h': 'За 5 ч', day: 'Сегодня', week: 'За 7 дн', month: 'За 30 дн' }[s?.range] || '')

// ---------- живая статистика сессии (host.state.focusedUsage, без запросов к серверу) ----------
const ctxColor = p => (p > 95 ? C.bad : p >= 80 ? C.bad : p >= 50 ? C.warn : C.accent)
function LiveSession({ maxTurns }) {
  const u = useValue(host.state.focusedUsage)
  const { turn, last } = useTurn()
  if (!u) return null
  const num = v => typeof v === 'number' && Number.isFinite(v) && v >= 0
  const hasCtx = num(u.context_used) && num(u.context_max) && u.context_max > 0
  const cp = hasCtx ? (num(u.context_percent) ? u.context_percent : (u.context_used / u.context_max) * 100) : null
  return h('div', { style: box() },
    h('div', { style: muted() }, 'Текущая сессия · вживую'),
    num(u.total) ? h('div', { style: { fontSize: 15, fontWeight: 600 } }, full(u.total) + ' токенов') : null,
    h('div', { style: muted() }, [num(u.input) ? `вх ${short(u.input)}` : null, num(u.output) ? `вых ${short(u.output)}` : null,
      num(u.calls) ? `запросов ${u.calls}` : null].filter(Boolean).join(' · ')),
    turn ? h('div', { style: { fontSize: 12, color: iterColor(turn.calls, maxTurns) } },
      `Ход идёт: +${short(turn.tokens)} ток. · запросов ${turn.calls}` + (maxTurns ? ` из ${maxTurns}` : '')) : last
      ? h('div', { style: muted() }, `Прошлый ход: ${short(last.tokens)} ток. · запросов ${last.calls}`) : null,
    hasCtx ? h('div', { style: { marginTop: 6 } },
      h('div', { style: { display: 'flex', justifyContent: 'space-between', fontSize: 12 } },
        h('span', null, u.context_estimated ? 'Контекст (оценка)' : 'Контекст'), h('strong', null, Math.round(cp) + '%')),
      h(Bar, { value: cp, color: ctxColor(cp) }),
      h('div', { style: muted() }, `${full(u.context_used)} из ${full(u.context_max)} токенов`)) : null)
}

function ModeToggle() {
  const mode = useValue(modeAtom)
  return h('div', { style: { display: 'flex', gap: 6, alignItems: 'center' } },
    h('span', { style: muted() }, 'Показывать:'),
    h(Tabs, { value: mode, onChange: setMode, items: [['used', 'израсходовано'], ['left', 'осталось']] }))
}

// ---------- панель ----------
function Pane({ ctx }) {
  const sid = useValue(host.state.focusedStoredSessionId)
  const limits = useLimits(ctx)
  const day = useStats(ctx, 'day', '')
  const ses = useStats(ctx, 'session', sid)
  return h('section', { style: { padding: 12, overflow: 'auto', display: 'flex', flexDirection: 'column', gap: 10, fontSize: 12, color: C.text2 } },
    h('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center' } },
      h('strong', { style: { fontSize: 13 } }, 'Лимиты и расход'),
      h('button', { type: 'button', onClick: () => host.navigate('/usage'), style: { fontSize: 11, background: 'none', border: 0, color: C.accent, cursor: 'pointer' } }, 'Подробнее →')),
    limits.isFallback ? h('div', { style: muted() }, 'Серверная часть плагина не отвечает — лимиты получены напрямую из Hermes (без прогноза, защиты и истории).') : null,
    limits.isError ? h('div', { style: { color: C.bad } }, 'Бэкенд плагина недоступен. Добавьте usage-meter в plugins.enabled и перезапустите Hermes.')
      : limits.isPending ? h('div', { style: muted() }, 'Загрузка…')
        : h(Fragment, null, h(GuardBar, { ctx, limits: limits.data, onChange: () => limits.refetch() }), h(Alerts, { limits: limits.data }), h(LimitCards, { limits: limits.data, stats: day.data, compact: true }), h(Budgets, { limits: limits.data })),
    h(LiveSession, { maxTurns: limits.data?.agent_max_turns }),
    sid && ses.data ? h('div', { style: box() },
      h('div', { style: muted() }, 'Эта сессия (с субагентами)'),
      h('div', { style: { fontSize: 15, fontWeight: 600 } }, full(ses.data.totals.tokens.total) + ' токенов'),
      h('div', { style: muted() }, `вх ${short(ses.data.totals.tokens.input)} · вых ${short(ses.data.totals.tokens.output)} · кэш ${short(ses.data.totals.tokens.cache_read + ses.data.totals.tokens.cache_write)}`),
      h('div', { style: muted() }, `запросов ${ses.data.totals.calls}` + (ses.data.totals.api_rub ? ` · API ${rub(ses.data.totals.api_rub)}` : '')),
      ses.data.providers.filter(p => p.kind === 'subscription' && p.pct_5h != null).map(p =>
        h('div', { key: p.provider, style: muted() }, `${p.label}: ≈${pct(p.pct_5h)} от 5ч-лимита`))) : null,
    h(ModeToggle, null))
}

// ---------- статус-бар ----------
// Цвет по недельному лимиту; если недельного окна нет — по единственному окну, без правила «2 суток»
function chipColor(wins, wk) {
  if (wk) return weekColor(wk) || C.text2
  const p = Math.max(...wins.map(w => w.used_percent || 0))
  return p > 75 ? C.bad : p > 50 ? C.warn : C.text2
}

function Chip({ ctx }) {
  const limits = useLimits(ctx)
  const day = useStats(ctx, 'day', '')
  const mode = useValue(modeAtom)
  const nowMs = useNow(30000)
  const busy = useValue(host.state.busy)
  const live = useValue(host.state.focusedUsage)
  const { turn } = useTurn()
  const qc = useQueryClient()
  const [open, setOpen] = useState(false)
  const prev = useRef({ busy: false, at: 0 })
  useEffect(() => {  // конец хода — самое время обновить цифры (не чаще раза в 30 с)
    const p = prev.current
    if (p.busy && !busy && Date.now() - p.at > 30000) { p.at = Date.now(); qc.invalidateQueries({ queryKey: [ID] }) }
    p.busy = busy
  }, [busy])
  const parts = []
  const tip = []
  const alertsKey = (limits.data?.alerts || []).map(a => a.id).join('|') + '#' + (limits.data?.guard?.violations || []).map(v => v.rule).join('|') + (limits.data?.guard?.snoozed ? 's' : '')
  useEffect(() => {
    const seen = ctx.storage.get('notified', {})
    const now = Date.now()
    const ch = limits.data?.settings?.alerts?.channels || {}
    const cool = (limits.data?.settings?.alerts?.cooldown_hours ?? 6) * 3600 * 1000
    let changed = false
    for (const a of limits.data?.alerts || []) {
      if (seen[a.id] && now - seen[a.id] < cool) continue
      seen[a.id] = now
      changed = true
      if (ch.toast !== false) host.notify({ kind: a.level === 'crit' ? 'error' : 'warning', title: 'Лимиты', message: a.text })
      if (ch.os) { try { ctx.os.notify({ title: 'Hermes · лимиты', body: a.text }) } catch (e) { /* нет разрешения */ } }
    }
    for (const v of limits.data?.guard?.violations || []) {
      const id = 'guard|' + v.rule + '|' + v.provider
      if (limits.data.guard.snoozed || (seen[id] && now - seen[id] < cool)) continue
      seen[id] = now
      changed = true
      if (ch.toast !== false) host.notify({ kind: 'error', title: 'Защита от перерасхода', message: v.text })
      if (ch.os) { try { ctx.os.notify({ title: 'Hermes · защита', body: v.text }) } catch (e) { /* нет разрешения */ } }
    }
    if (changed) ctx.storage.set('notified', seen)
  }, [alertsKey])
  for (const e of limits.data?.providers ?? []) {
    const short_ = (e.label || e.provider).split(' ')[0].slice(0, 8) + (e.account_number ? ` ${e.account_number}` : '')
    const wins = (e.snapshot?.windows ?? []).filter(w => !expired(w, nowMs))
    if (e.kind === 'subscription' && wins.length) {
      const five = wins.find(w => /session/i.test(w.label)) || wins[0]
      const wk = wins.find(w => /week/i.test(w.label))
      const risky = (limits.data?.forecast || []).some(f => f.provider === e.provider && f.run_out_before_reset)
      const sp = w => Math.round(shownPct(w.used_percent, mode))
      parts.push({ text: `${short_}${mode === 'left' ? ' ост.' : ''} ${sp(five)}%` + (wk && wk !== five ? `·${sp(wk)}%` : '') + (risky ? ' ⚠' : ''), color: chipColor(wins, wk) })
      tip.push(`${e.label}: ` + wins.map(w => {
        const f = (limits.data?.forecast || []).find(x => x.provider === e.provider && x.window === w.label && x.reliable)
        return `${winName(w.label)} ${Math.round(w.used_percent)}% израсходовано (сброс через ${dur(w.resets_at - nowMs / 1000)})` +
          (f ? `, темп ${f.rate_per_hour.toFixed(1)}%/ч → к сбросу ≈${Math.min(100, Math.round(f.projected_at_reset))}%` : '')
      }).join('; '))
    } else if (e.kind === 'subscription' && e.account_number) {
      parts.push({ text: `${short_} н/д`, color: C.text3 })
      tip.push(`${e.label}: нет данных о лимитах`)
    } else if (e.kind !== 'subscription') {
      const st = day.data?.providers?.find(p => p.provider === e.provider)
      const r_ = st ? st.rub : 0
      parts.push({ text: `${short_} ${rub(r_)}`, color: C.text2 })
      tip.push(`${e.label}: сегодня ${rub(r_)}, ${full(st ? st.tokens.total : 0)} токенов`)
    }
  }
  for (const [prov, er] of Object.entries(limits.data?.errors || {})) {
    if (er.recent > 0) {
      parts.push({ text: `⚡${prov.split('-')[0].slice(0, 8)}×${er.recent}`, color: er.recent >= 3 ? C.bad : C.warn })
      tip.push(`${prov}: ${er.recent} неудачных запросов за 15 мин (${er.last || 'ошибка'})`)
    }
  }
  const cpx = typeof live?.context_percent === 'number' ? live.context_percent
    : (live?.context_max > 0 ? (live.context_used / live.context_max) * 100 : null)
  if (cpx != null && cpx >= 70) parts.push({ text: `Ctx ${Math.round(cpx)}%`, color: ctxColor(cpx) })
  const maxT = limits.data?.agent_max_turns
  if (turn && maxT) parts.push({ text: `⟳ ${turn.calls}/${maxT}`, color: iterColor(turn.calls, maxT) })
  const gd = limits.data?.guard
  if (gd && gd.mode !== 'off') parts.push({ text: gd.snoozed ? '🛡⏸' : gd.violations?.length ? '🛡⛔' : '🛡', color: gd.violations?.length && !gd.snoozed ? C.bad : C.text3 })
  if (limits.isError) return h('span', { style: { fontSize: 11, color: C.text4, padding: '0 6px' } }, 'usage: н/д')
  if (!parts.length) return null
  const trigger = h('button', {
    type: 'button', title: tip.join('\n') + '\n(клик — подробности)',
    style: { display: 'inline-flex', gap: 8, fontSize: 11, padding: '0 6px', background: 'none', border: 0, cursor: 'pointer', color: C.text2, height: '100%', alignItems: 'center', whiteSpace: 'nowrap', fontVariantNumeric: 'tabular-nums' }
  }, parts.map((p, i) => h('span', { key: i, style: { color: p.color } }, p.text)))
  return h(Popover, { open, onOpenChange: setOpen },
    h(PopoverTrigger, { asChild: true }, trigger),
    h(PopoverContent, { side: 'top', align: 'end', sideOffset: 8, style: { width: 380, maxWidth: 'calc(100vw - 24px)', maxHeight: '75vh', overflow: 'auto', padding: 12 } },
      h('div', { style: { display: 'flex', flexDirection: 'column', gap: 8, fontSize: 12, color: C.text2 } },
        limits.isFallback ? h('div', { style: muted() }, 'Серверная часть плагина не отвечает — лимиты напрямую из Hermes.') : null,
        h(GuardBar, { ctx, limits: limits.data, onChange: () => limits.refetch() }),
        h(Alerts, { limits: limits.data }),
        h(LimitCards, { limits: limits.data, stats: day.data, compact: true }),
        h(Budgets, { limits: limits.data }),
        h(LiveSession, { maxTurns: limits.data?.agent_max_turns }),
        h(ModeToggle, null),
        h('button', { type: 'button', style: { ...btn, alignSelf: 'flex-start' }, onClick: () => { setOpen(false); host.navigate('/usage') } }, 'Полная статистика →'))))
}

// ---------- график ----------
function Timeline({ data, metric }) {
  const buckets = data?.buckets ?? []
  const provs = useMemo(() => {
    const s = new Set()
    buckets.forEach(b => Object.keys(b.by_provider).forEach(k => s.add(k)))
    return [...s]
  }, [data])
  if (!buckets.length) return h('div', { style: muted() }, 'Нет данных')
  const val = (b, p) => (b.by_provider[p] ? b.by_provider[p][metric] : 0)
  const tot = b => provs.reduce((a, p) => a + val(b, p), 0)
  const max = Math.max(1, ...buckets.map(tot))
  const W = 900, H = 150, pad = 4
  const bw = (W - pad * 2) / buckets.length
  const step = data.step
  const lab = t => {
    const d = new Date(t * 1000)
    return step >= 86400 ? d.toLocaleDateString('ru-RU', { day: '2-digit', month: '2-digit' }) : d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })
  }
  const every = Math.max(1, Math.ceil(buckets.length / 10))
  return h('div', null,
    h('svg', { viewBox: `0 0 ${W} ${H + 18}`, style: { width: '100%', height: 'auto' }, preserveAspectRatio: 'none' },
      buckets.map((b, i) => {
        let y = H
        const x = pad + i * bw
        return h('g', { key: i },
          h('title', null, `${lab(b.t)}: ${metric === 'tokens' ? full(tot(b)) + ' ток.' : rub(tot(b))}`),
          provs.map(p => {
            const v = val(b, p)
            const hh = (v / max) * (H - 4)
            y -= hh
            return hh > 0 ? h('rect', { key: p, x: x + 1, y, width: Math.max(1, bw - 2), height: hh, fill: provColor(p) }) : null
          }),
          i % every === 0 ? h('text', { x: x, y: H + 13, fontSize: 10, fill: 'currentColor', opacity: 0.55 }, lab(b.t)) : null)
      })),
    h('div', { style: { display: 'flex', gap: 10, flexWrap: 'wrap', marginTop: 4 } },
      provs.map(p => h('span', { key: p, style: { ...muted(), display: 'inline-flex', alignItems: 'center', gap: 4 } },
        h('i', { style: { width: 8, height: 8, borderRadius: 2, background: provColor(p), display: 'inline-block' } }), p))))
}

// ---------- таблицы ----------
const TH = { textAlign: 'right', padding: '4px 8px', fontWeight: 500, color: C.text3, fontSize: 11, whiteSpace: 'nowrap', borderBottom: `1px solid ${C.line}` }
const TD = { textAlign: 'right', padding: '4px 8px', fontSize: 12, whiteSpace: 'nowrap', fontVariantNumeric: 'tabular-nums' }
const TL = { textAlign: 'left' }

function costCell(kind, g) {
  if (kind === 'subscription') {
    const a = g.pct_5h, w = g.pct_week
    return h('span', { title: `≈ ${g.usd ? '$' + g.usd.toFixed(2) : '—'} по тарифам API` }, a != null || w != null
      ? `≈${a != null ? pct(a) + ' 5ч' : ''}${a != null && w != null ? ' · ' : ''}${w != null ? pct(w) + ' нед' : ''}` : '—')
  }
  return rub(g.rub)
}

function TokCells(t) {
  return [t.total, t.input, t.output, t.cache_read, t.cache_write, t.reasoning].map((v, i) =>
    h('td', { key: i, style: { ...TD, fontWeight: i === 0 ? 600 : 400 }, title: full(v) }, full(v)))
}
const TOKH = ['Всего', 'Вход', 'Выход', 'Кэш: чтение', 'Кэш: запись', 'Reasoning']

function ProviderTable({ stats }) {
  const [open, setOpen] = useState({})
  return h('div', { style: { overflowX: 'auto' } }, h('table', { style: { borderCollapse: 'collapse', width: '100%' } },
    h('thead', null, h('tr', null, h('th', { style: { ...TH, ...TL } }, 'Провайдер'),
      TOKH.map(x => h('th', { key: x, style: TH }, x)), h('th', { style: TH }, 'Запросов'),
      h('th', { style: TH }, 'Стоимость / доля лимита'))),
    h('tbody', null, stats.providers.map(p => {
      const rows = [
        h('tr', { key: p.provider, style: { cursor: 'pointer', borderTop: `1px solid ${C.line}` }, onClick: () => setOpen({ ...open, [p.provider]: !open[p.provider] }) },
          h('td', { style: { ...TD, ...TL, fontWeight: 600 } }, (open[p.provider] ? '▾ ' : '▸ ') + p.label,
            h('span', { style: muted({ marginLeft: 6 }) }, p.kind === 'subscription' ? 'подписка' : 'API')),
          TokCells(p.tokens), h('td', { style: TD }, full(p.calls)), h('td', { style: { ...TD, fontWeight: 600 } }, costCell(p.kind, p)))
      ]
      if (open[p.provider]) {
        for (const [name, g] of [['основной агент', p.main], ['субагенты', p.sub]]) {
          if (g.tokens.total) rows.push(h('tr', { key: p.provider + name, style: { color: C.text2 } },
            h('td', { style: { ...TD, ...TL, paddingLeft: 24 } }, '↳ ' + name), TokCells(g.tokens),
            h('td', { style: TD }, full(g.calls)), h('td', { style: TD }, costCell(p.kind, g))))
        }
        for (const m of p.models) rows.push(h('tr', { key: p.provider + m.model, style: { color: C.text3 } },
          h('td', { style: { ...TD, ...TL, paddingLeft: 24 } }, '· ' + m.model), TokCells(m.tokens),
          h('td', { style: TD }, full(m.calls)),
          h('td', { style: TD }, p.kind === 'subscription' ? (m.usd ? '≈$' + m.usd.toFixed(2) + ' API' : '') : (m.unpriced ? 'цена неизвестна' : rub(m.rub)))))
      }
      return h(Fragment, { key: p.provider }, rows)
    }))))
}

function SessionTable({ stats }) {
  const [flt, setFlt] = useState('all')
  const [limit, setLimit] = useState(25)
  const list = stats.sessions.filter(s => flt === 'all' || (flt === 'sub') === s.is_subagent)
  return h('div', null,
    h('div', { style: { display: 'flex', gap: 8, alignItems: 'center', marginBottom: 6 } },
      h(Tabs, { value: flt, onChange: setFlt, items: [['all', 'Все'], ['main', 'Основные'], ['sub', 'Субагенты']] }),
      h('span', { style: muted() }, `${list.length} шт.`)),
    h('div', { style: { overflowX: 'auto' } }, h('table', { style: { borderCollapse: 'collapse', width: '100%' } },
      h('thead', null, h('tr', null, h('th', { style: { ...TH, ...TL } }, 'Сессия / субагент'), h('th', { style: { ...TH, ...TL } }, 'Модель'),
        TOKH.map(x => h('th', { key: x, style: TH }, x)), h('th', { style: TH }, 'Запр.'), h('th', { style: TH }, 'Расход'),
        h('th', { style: TH }, 'Последняя активность'))),
      h('tbody', null, list.slice(0, limit).map(s => {
        const kind = stats.providers.find(p => p.provider === s.provider)?.kind
        return h('tr', { key: s.id, style: { borderTop: `1px solid ${C.line}` }, title: s.id },
          h('td', { style: { ...TD, ...TL, maxWidth: 280, overflow: 'hidden', textOverflow: 'ellipsis' } },
            s.is_subagent ? h('span', { style: muted({ marginRight: 4 }) }, '🤖' + (s.subagent_id ? ' ' + s.subagent_id : '')) : h('span', { style: muted({ marginRight: 4 }) }, `[${s.source}]`),
            s.title, s.approx ? h('span', { style: muted(), title: 'часть данных получена из итогов сессии (оценка по времени)' }, ' ≈') : null),
          h('td', { style: { ...TD, ...TL, color: C.text3 } }, s.model || ''),
          TokCells(s.tokens), h('td', { style: TD }, full(s.calls)),
          h('td', { style: TD }, costCell(kind, s)), h('td', { style: { ...TD, color: C.text3 } }, clock(s.last_activity_at)))
      })))),
    list.length > limit ? h('button', { type: 'button', onClick: () => setLimit(limit + 50), style: { marginTop: 6, fontSize: 12, background: 'none', border: 0, color: C.accent, cursor: 'pointer' } }, `Показать ещё (${list.length - limit})`) : null)
}

function delta(cur, prev, money) {
  if (prev == null || prev === 0) return null
  const d = (cur / prev - 1) * 100
  return `${d >= 0 ? '▲' : '▼'} ${Math.abs(d).toFixed(0)}% к прошлому периоду (${money ? rub(prev) : short(prev)})`
}

function download(name, mime, content) {
  const url = URL.createObjectURL(new Blob([content], { type: mime + ';charset=utf-8' }))
  const a = document.createElement('a')
  a.href = url; a.download = name
  document.body.appendChild(a); a.click(); a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 2000)
}

const btn = { fontSize: 12, padding: '3px 10px', border: `1px solid ${C.line}`, borderRadius: 6, background: 'none', color: C.text2, cursor: 'pointer' }
const inp = { fontSize: 12, padding: '3px 6px', width: 90, border: `1px solid ${C.line}`, borderRadius: 6, background: 'transparent', color: 'inherit' }

const numOrNull = v => (v === '' || v == null ? null : Number(v))
const txt = v => (v == null ? '' : String(v))

function Field({ label, hint, children }) {
  return h('label', { style: { display: 'flex', alignItems: 'center', gap: 8, fontSize: 12, flexWrap: 'wrap' } },
    h('span', { style: { width: 260, color: C.text2 } }, label), children, hint ? h('span', { style: muted() }, hint) : null)
}

function Group({ title, note, children }) {
  return h('div', { style: box({ display: 'flex', flexDirection: 'column', gap: 8 }) },
    h('strong', { style: { fontSize: 12 } }, title), note ? h('div', { style: muted() }, note) : null, children)
}

function Settings({ ctx, limits, onSaved }) {
  const s = limits?.settings || {}
  const a = s.alerts || {}, ch = a.channels || {}, g = s.guard || {}
  const [f, setF] = useState(() => ({
    usd_rub: txt(s.usd_rub), day: txt(s.budgets?.day_rub), month: txt(s.budgets?.month_rub),
    th: (a.thresholds || [80, 95]).join(', '), en: a.enabled !== false, fc: a.forecast !== false, cool: txt(a.cooldown_hours ?? 6),
    toast: ch.toast !== false, os: !!ch.os, tg: !!ch.telegram, chat: !!ch.chat, tgid: a.telegram?.chat_id || '',
    mode: g.mode || 'off', stopAll: txt(g.stop_all_percent), stopDel: txt(g.stop_delegation_percent),
    budgetBlock: g.budget_block !== false, sCap: txt(g.session_token_cap), subCap: txt(g.subagent_token_cap), rubCap: txt(g.session_rub_cap),
    toolCap: txt(g.session_tool_cap), dayTool: txt(g.day_tool_cap), cronRes: txt(g.cron_reserve_percent),
    prices: JSON.stringify(s.prices || {})
  }))
  const [msg, setMsg] = useState('')
  const set = k => ev => setF({ ...f, [k]: ev.target.type === 'checkbox' ? ev.target.checked : ev.target.value })
  const num = k => h('input', { style: inp, value: f[k], onChange: set(k), placeholder: 'нет' })
  const chk = k => h('input', { type: 'checkbox', checked: f[k], onChange: set(k) })
  const save = async () => {
    try {
      let prices = {}
      try { prices = f.prices.trim() ? JSON.parse(f.prices) : {} } catch { throw new Error('цены моделей: неверный JSON') }
      const st = await ctx.rest('/settings', { method: 'POST', body: {
        usd_rub: numOrNull(f.usd_rub),
        budgets: { day_rub: numOrNull(f.day), month_rub: numOrNull(f.month) },
        alerts: { enabled: f.en, forecast: f.fc, cooldown_hours: numOrNull(f.cool) ?? 6,
          thresholds: f.th.split(/[,\s]+/).filter(Boolean).map(Number),
          channels: { toast: f.toast, os: f.os, telegram: f.tg, chat: f.chat }, telegram: { chat_id: f.tgid.trim() } },
        guard: { mode: f.mode, stop_all_percent: numOrNull(f.stopAll), stop_delegation_percent: numOrNull(f.stopDel),
          budget_block: f.budgetBlock, session_token_cap: numOrNull(f.sCap), subagent_token_cap: numOrNull(f.subCap),
          session_rub_cap: numOrNull(f.rubCap), session_tool_cap: numOrNull(f.toolCap), day_tool_cap: numOrNull(f.dayTool),
          cron_reserve_percent: numOrNull(f.cronRes) },
        prices } })
      setMsg('✓ Сохранено'); onSaved && onSaved(st)
    } catch (e) { setMsg('Ошибка: ' + (e && e.message ? e.message : e)) }
  }
  const tgTest = async () => {
    setMsg('Отправка…')
    try {
      await save()
      const r = await ctx.rest('/telegram/test', { method: 'POST', body: {} })
      setMsg(r.ok ? '✓ Тест отправлен в Telegram' : 'Telegram: ' + r.error)
    } catch (e) { setMsg('Ошибка: ' + (e && e.message ? e.message : e)) }
  }
  const sel = h('select', { style: { ...inp, width: 'auto' }, value: f.mode, onChange: set('mode') },
    h('option', { value: 'off' }, 'выключена'), h('option', { value: 'warn' }, 'только предупреждать'), h('option', { value: 'block' }, 'останавливать'))
  return h('div', { style: { display: 'flex', flexDirection: 'column', gap: 10 } },
    h(Group, { title: '🔔 Уведомления', note: 'Когда лимит близок к концу, прогноз «кончится до сброса» или превышен бюджет.' },
      h(Field, { label: 'Уведомления включены' }, chk('en')),
      h(Field, { label: 'Пороги, % (через запятую)' }, h('input', { style: inp, value: f.th, onChange: set('th') })),
      h(Field, { label: 'Прогноз «кончится до сброса»' }, chk('fc')),
      h(Field, { label: 'Не повторять одно и то же, часов' }, h('input', { style: inp, value: f.cool, onChange: set('cool') })),
      h(Field, { label: 'Всплывающее окно в приложении' }, chk('toast')),
      h(Field, { label: 'Системное уведомление ОС' }, chk('os')),
      h(Field, { label: 'Сообщение агента в чате', hint: 'агент сам упомянет предупреждение в начале ответа (тратит немного токенов)' }, chk('chat')),
      h(Field, { label: 'Telegram (через бота Hermes)' }, chk('tg')),
      h(Field, { label: 'Telegram chat id', hint: 'ваш числовой id; бот Hermes должен быть настроен' },
        h('input', { style: inp, value: f.tgid, onChange: set('tgid'), placeholder: '123456789' }),
        h('button', { type: 'button', style: btn, onClick: tgTest }, 'Тест'))),
    h(Group, { title: '🛡 Защита от перерасхода', note: 'Работает на сервере и в Telegram-сессиях тоже. «Останавливать» блокирует новые ходы и вызовы инструментов, агент сообщает причину. Снять — кнопкой «Приостановить» или /limits snooze 60.' },
      h(Field, { label: 'Режим' }, sel),
      h(Field, { label: 'Остановить всё при лимите подписки ≥, %', hint: 'любое окно (5ч или неделя) выбранного провайдера' }, num('stopAll')),
      h(Field, { label: 'Запретить запуск субагентов при ≥, %' }, num('stopDel')),
      h(Field, { label: 'Остановить API при превышении бюджета' }, chk('budgetBlock')),
      h(Field, { label: 'Лимит токенов на сессию', hint: 'без чтения кэша' }, num('sCap')),
      h(Field, { label: 'Лимит токенов на субагента', hint: 'без чтения кэша' }, num('subCap')),
      h(Field, { label: 'Лимит расхода на сессию, ₽', hint: 'только API' }, num('rubCap')),
      h(Field, { label: 'Лимит вызовов инструментов на сессию' }, num('toolCap')),
      h(Field, { label: 'Лимит вызовов инструментов за сутки' }, num('dayTool')),
      h(Field, { label: 'Резерв для интерактива: cron/фон не выше, %', hint: 'фоновые запуски останавливаются при N% лимита подписки' }, num('cronRes'))),
    h(Group, { title: '💰 Бюджет и курс' },
      h(Field, { label: 'Бюджет API на день, ₽' }, num('day')),
      h(Field, { label: 'Бюджет API на месяц, ₽' }, num('month')),
      h(Field, { label: 'Курс ₽ за $ (пусто = курс ЦБ)' }, h('input', { style: inp, value: f.usd_rub, onChange: set('usd_rub'), placeholder: 'авто' })),
      h(Field, { label: 'Цены моделей, USD / 1 млн', hint: '[вход, выход, кэш]' },
        h('input', { style: { ...inp, width: 380 }, value: f.prices, onChange: set('prices'), placeholder: '{"deepseek-v4.1-flash": [0.15, 0.6, 0.003]}' }))),
    h('div', { style: { display: 'flex', gap: 8, alignItems: 'center' } },
      h('button', { type: 'button', style: { ...btn, background: C.accent, color: 'var(--ui-accent-foreground, white)' }, onClick: save }, 'Сохранить'),
      h('span', { style: muted() }, msg)))
}

function GuardBar({ ctx, limits, onChange }) {
  const g = limits?.guard
  if (!g || g.mode === 'off') return null
  const viol = g.violations || []
  const color = g.snoozed ? C.text3 : viol.length ? (g.mode === 'block' ? C.bad : C.warn) : C.text3
  const act = minutes => ctx.rest('/guard/snooze', { method: 'POST', body: { minutes } }).then(() => onChange && onChange())
  return h('div', { style: { fontSize: 12, padding: '6px 10px', borderRadius: 6, border: `1px solid ${color}`, color } },
    h('div', { style: { display: 'flex', justifyContent: 'space-between', gap: 8, alignItems: 'center' } },
      h('span', null, `🛡 Защита: ${g.mode === 'block' ? 'останавливает' : 'предупреждает'}` +
        (g.snoozed ? ` · приостановлена до ${clock(g.snooze_until)}` : viol.length ? '' : ' · всё в норме')),
      g.snoozed ? h('button', { type: 'button', style: btn, onClick: () => act(0) }, 'Включить')
        : viol.length ? h('button', { type: 'button', style: btn, onClick: () => act(60) }, 'Приостановить на 1 ч') : null),
    !g.snoozed ? viol.map((v, i) => h('div', { key: i }, '🛑 ' + v.text)) : null)
}

const WD = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']

function Heatmap({ days }) {
  if (!days?.length) return null
  const first = new Date(days[0].d + 'T00:00:00')
  const off = (first.getDay() + 6) % 7
  const peak = Math.max(...days.map(x => x.tokens), 1)
  const cell = 12, gap = 2
  const weeks = Math.ceil((days.length + off) / 7)
  return h('div', { style: { overflowX: 'auto' } },
    h('svg', { width: weeks * (cell + gap), height: 7 * (cell + gap), style: { display: 'block' } },
      days.map((x, i) => {
        const idx = i + off
        return h('rect', { key: x.d, x: Math.floor(idx / 7) * (cell + gap), y: (idx % 7) * (cell + gap), width: cell, height: cell, rx: 2,
          fill: heatColor(heatLevel(x.tokens, peak)) }, h('title', null, `${x.d}: ${short(x.tokens)} ток., сообщений ${x.msgs}`))
      })))
}

function MiniBars({ values, labels }) {
  const max = Math.max(...values, 1)
  return h('div', { style: { display: 'flex', alignItems: 'flex-end', gap: 3, height: 60 } },
    values.map((v, i) => h('div', { key: i, title: `${labels[i]}: ${v}`, style: { flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 2 } },
      h('div', { style: { width: '100%', height: Math.max(1, (v / max) * 44), background: C.accent, opacity: v ? 0.85 : 0.2, borderRadius: 2 } }),
      h('span', { style: { fontSize: 9, color: C.text3 } }, labels[i]))))
}

function ActivitySection({ ctx }) {
  const q = useActivity(ctx)
  const a = q.data
  if (!a) return null
  return h(Section, { title: 'Активность (365 дней)' },
    h('div', { style: { display: 'flex', gap: 8, flexWrap: 'wrap' } },
      h(Stat, { label: 'Текущая серия дней', value: a.streak }),
      h(Stat, { label: 'Лучшая серия', value: a.longest_streak }),
      h(Stat, { label: 'Активных дней', value: a.active_days }),
      h(Stat, { label: 'Самый тяжёлый день', value: a.best_day ? short(a.best_day.tokens) : '—', sub: a.best_day ? a.best_day.d : '' }),
      h(Stat, { label: 'Самый активный час', value: a.best_hour != null ? String(a.best_hour).padStart(2, '0') + ':00' : '—' })),
    h(Heatmap, { days: a.days }),
    h('div', { style: { display: 'flex', gap: 16, flexWrap: 'wrap' } },
      h('div', { style: { flex: '2 1 360px' } }, h('div', { style: muted() }, 'По часам суток (сообщения)'),
        h(MiniBars, { values: a.hours, labels: a.hours.map((_, i) => (i % 3 === 0 ? String(i) : '')) })),
      h('div', { style: { flex: '1 1 200px' } }, h('div', { style: muted() }, 'По дням недели'),
        h(MiniBars, { values: a.weekdays, labels: WD }))))
}

function ModelsTable({ models, limits }) {
  const kind = {}
  for (const e of limits?.providers || []) kind[e.provider] = e.kind
  const f1 = v => (v == null ? '—' : v.toFixed(1))
  return h('div', { style: { overflowX: 'auto' } }, h('table', { style: { borderCollapse: 'collapse', width: '100%' } },
    h('thead', null, h('tr', null, h('th', { style: { ...TH, ...TL } }, 'Модель'),
      ['Запросы', 'Ток./запрос', 'Кэш', 'Ток/с', 'TTFT p50/p90', 'Ошибки', 'Цена'].map(x => h('th', { key: x, style: TH }, x)))),
    h('tbody', null, models.map(m => h('tr', { key: m.provider + m.model, style: { borderTop: `1px solid ${C.line}` } },
      h('td', { style: { ...TD, ...TL } }, m.model, h('span', { style: muted({ marginLeft: 6 }) }, m.provider)),
      h('td', { style: TD }, full(m.calls)), h('td', { style: TD }, short(m.tokens_per_call)),
      h('td', { style: TD }, m.cache_hit == null ? '—' : Math.round(m.cache_hit) + '%'),
      h('td', { style: TD }, f1(m.tps)),
      h('td', { style: TD }, m.ttft_p50 == null ? '—' : `${m.ttft_p50.toFixed(1)}/${(m.ttft_p90 ?? 0).toFixed(1)} с`),
      h('td', { style: { ...TD, color: m.errors ? C.warn : undefined } }, m.errors || '—'),
      h('td', { style: TD, title: kind[m.provider] === 'subscription' ? 'Оценка по тарифам API; по подписке вы столько не платите' : '' },
        m.rub_est == null ? '—' : kind[m.provider] === 'subscription' ? `≈${rub(m.rub_est)} API-экв.` : rub(m.rub_est)))))))
}

function AnalyticsSection({ ctx, range, limits }) {
  const q = useAnalytics(ctx, range === 'session' ? 'day' : range)
  const b = q.data
  if (!b) return q.isError ? h('div', { style: muted() }, 'Аналитика недоступна (обновите серверную часть плагина).') : null
  const c = b.cache
  return h(Fragment, null,
    c && c.hit_percent != null ? h(Section, { title: 'Кэш промптов' }, h('div', { style: { display: 'flex', gap: 8, flexWrap: 'wrap' } },
      h(Stat, { label: 'Доля чтения из кэша', value: Math.round(c.hit_percent) + '%', sub: `${short(c.cache_read)} токенов` }),
      h(Stat, { label: 'Кэш сэкономил', value: rub(c.saved_rub), sub: 'по тарифам API (для подписок — условно)' }))) : null,
    b.models?.length ? h(Section, { title: 'Сравнение моделей' }, h(ModelsTable, { models: b.models, limits })) : null,
    h('div', { style: { display: 'flex', gap: 16, flexWrap: 'wrap' } },
      b.tools?.length ? h('div', { style: { flex: '1 1 320px' } }, h(Section, { title: 'Инструменты агента' },
        b.tools.slice(0, 12).map(t => h('div', { key: t.tool, style: { display: 'flex', alignItems: 'center', gap: 8, fontSize: 12 } },
          h('span', { style: { width: 130, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' } }, t.tool),
          h(Bar, { value: (t.calls / b.tools[0].calls) * 100, color: C.accent }), h('span', { style: { width: 60, textAlign: 'right' } }, full(t.calls)))))) : null,
      b.aux?.tasks?.length ? h('div', { style: { flex: '1 1 320px' } }, h(Section, { title: 'Фоновые задачи Hermes' },
        h('div', { style: muted() }, `${short(b.aux.aux_tokens)} токенов фоном против ${short(b.aux.main_tokens)} в основных ходах`),
        b.aux.tasks.slice(0, 8).map(t => h('div', { key: t.task, style: { display: 'flex', justifyContent: 'space-between', fontSize: 12 } },
          h('span', null, t.task), h('span', { style: { color: C.text3 } }, `${short(t.tokens)} · ${full(t.calls)} вызовов`))))) : null))
}

function Section({ title, children, right }) {
  return h('div', { style: { display: 'flex', flexDirection: 'column', gap: 6 } },
    h('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center' } },
      h('strong', { style: { fontSize: 13 } }, title), right || null),
    children)
}

// ---------- страница ----------
function Page({ ctx }) {
  const sid = useValue(host.state.focusedStoredSessionId)
  const [range, setRange] = useState(() => ctx.storage.get('range', 'day'))
  const [metric, setMetric] = useState('tokens')
  const [showSet, setShowSet] = useState(false)
  const eff = range === 'session' && !sid ? 'day' : range
  const set = r => { setRange(r); ctx.storage.set('range', r) }
  const limits = useLimits(ctx)
  const q = useStats(ctx, eff, sid)
  const stats = q.data
  const t = stats?.totals
  return h('div', { style: { padding: 16, overflow: 'auto', height: '100%', display: 'flex', flexDirection: 'column', gap: 16, color: C.text2 } },
    h('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 } },
      h('strong', { style: { fontSize: 16, color: 'var(--ui-text-primary, inherit)' } }, 'Расход и лимиты'),
      h('div', { style: { display: 'flex', gap: 8, alignItems: 'center' } },
        h(Tabs, { value: eff, onChange: set, items: RANGES, disabled: { session: !sid } }),
        h('button', { type: 'button', style: btn, onClick: () => { ctx.rest('/limits?refresh=true').then(() => { q.refetch(); limits.refetch() }) } }, '↻ Обновить'),
        h('button', { type: 'button', style: btn, title: 'Скачать таблицу сессий (CSV)', onClick: () => ctx.rest(`/export?range=${eff}&format=csv` + (eff === 'session' ? '&session_id=' + encodeURIComponent(sid) : '')).then(r => download(r.filename, r.mime, r.content)) }, '⭳ CSV'),
        h('button', { type: 'button', style: btn, title: 'Скачать полные данные (JSON)', onClick: () => ctx.rest(`/export?range=${eff}&format=json` + (eff === 'session' ? '&session_id=' + encodeURIComponent(sid) : '')).then(r => download(r.filename, r.mime, r.content)) }, '⭳ JSON'),
        h('button', { type: 'button', style: btn, title: 'Скопировать текстовую сводку (для Telegram)', onClick: () => ctx.rest('/digest').then(r => ctx.os.writeClipboard(r.text).then(() => host.notify({ kind: 'success', message: 'Сводка скопирована' }))) }, '⧉ Сводка'),
        h('button', { type: 'button', style: btn, onClick: () => setShowSet(!showSet) }, '⚙ Настройки'))),
    showSet ? h(Settings, { ctx, limits: limits.data, onSaved: () => { limits.refetch(); q.refetch() } }) : null,
    h(GuardBar, { ctx, limits: limits.data, onChange: () => limits.refetch() }),
    h(Alerts, { limits: limits.data }),
    h(Budgets, { limits: limits.data }),
    limits.isError ? h('div', { style: { color: C.bad } }, 'Бэкенд плагина недоступен: добавьте usage-meter в plugins.enabled (config.yaml) и перезапустите Hermes.') : null,
    h(Section, { title: 'Лимиты подписок' }, limits.data ? h(LimitCards, { limits: limits.data, stats }) : h('div', { style: muted() }, 'Загрузка…')),
    q.isError ? h('div', { style: { color: C.bad } }, 'Не удалось получить статистику.') : null,
    !stats ? h('div', { style: muted() }, 'Загрузка статистики…') : h(Fragment, null,
      h('div', { style: { display: 'flex', gap: 8, flexWrap: 'wrap' } },
        h(Stat, { label: 'Токенов всего', value: full(t.tokens.total), sub: (stats.previous ? delta(t.tokens.total, stats.previous.tokens.total) : null) || short(t.tokens.total) }),
        h(Stat, { label: 'Вход / выход', value: `${short(t.tokens.input)} / ${short(t.tokens.output)}`, sub: `reasoning ${short(t.tokens.reasoning)}` }),
        h(Stat, { label: 'Кэш (чтение / запись)', value: `${short(t.tokens.cache_read)} / ${short(t.tokens.cache_write)}` }),
        h(Stat, { label: 'Запросов к API', value: full(t.calls), sub: `${t.sessions} сессий/субагентов` }),
        h(Stat, { label: 'Потрачено по API', value: rub(t.api_rub), sub: (stats.previous ? delta(t.api_rub, stats.previous.api_rub, true) : null) || `курс ${stats.fx.usd_rub.toFixed(2)} ₽/$ (${stats.fx.source})` })),
      h('div', { style: { display: 'flex', gap: 8, flexWrap: 'wrap' } },
        [['Основной агент', stats.split.main], ['Субагенты', stats.split.subagent]].map(([name, g]) =>
          h('div', { key: name, style: box({ flex: '1 1 260px' }) },
            h('div', { style: muted() }, name),
            h('div', { style: { fontSize: 16, fontWeight: 600 } }, full(g.tokens.total) + ' ток.'),
            h('div', { style: muted() }, `вх ${short(g.tokens.input)} · вых ${short(g.tokens.output)} · кэш ${short(g.tokens.cache_read + g.tokens.cache_write)} · запросов ${full(g.calls)}`),
            t.tokens.total ? h('div', { style: { marginTop: 4, display: 'flex', gap: 6, alignItems: 'center' } },
              h(Bar, { value: (g.tokens.total / t.tokens.total) * 100, color: C.accent }), h('span', { style: muted() }, Math.round((g.tokens.total / t.tokens.total) * 100) + '%')) : null))),
      h(Section, {
        title: 'Динамика',
        right: h(Tabs, { value: metric, onChange: setMetric, items: [['tokens', 'Токены'], ['rub', '₽ (экв.)']] })
      }, h(Timeline, { data: stats.timeline, metric })),
      h(Section, { title: 'По провайдерам и моделям (клик — раскрыть: основной агент / субагенты / модели)' }, h(ProviderTable, { stats })),
      stats.by_source.length ? h(Section, { title: 'По источникам' }, h('div', { style: { display: 'flex', gap: 8, flexWrap: 'wrap' } },
        stats.by_source.map(s => h('div', { key: s.source, style: box({ flex: '0 1 200px' }) },
          h('div', { style: muted() }, s.source), h('div', { style: { fontWeight: 600 } }, short(s.tokens.total) + ' ток.'),
          h('div', { style: muted() }, `${full(s.calls)} запр.`))))) : null,
      stats.insights?.length ? h(Section, { title: 'Подсказки' }, h('div', { style: { display: 'flex', flexDirection: 'column', gap: 4 } },
        stats.insights.map((i, k) => h('div', { key: k, style: { fontSize: 12, color: i.level === 'warn' ? C.warn : i.level === 'ok' ? C.text3 : C.text2 } },
          (i.level === 'warn' ? '⚠ ' : i.level === 'ok' ? '✓ ' : '💡 ') + i.text)))) : null,
      stats.by_project?.length ? h(Section, { title: 'По проектам (рабочая папка / git-репозиторий)' }, h('div', { style: { display: 'flex', flexDirection: 'column', gap: 3 } },
        stats.by_project.slice(0, 12).map(pr => h('div', { key: pr.project, style: { display: 'flex', alignItems: 'center', gap: 8, fontSize: 12 } },
          h('span', { style: { width: 180, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }, title: pr.project }, pr.project),
          h(Bar, { value: (pr.tokens.total / (stats.by_project[0].tokens.total || 1)) * 100, color: C.accent }),
          h('span', { style: { width: 110, textAlign: 'right' } }, short(pr.tokens.total) + ' ток.'),
          h('span', { style: { width: 80, textAlign: 'right', color: C.text3 } }, pr.rub > 0.005 ? rub(pr.rub) : ''))))) : null,
      h(AnalyticsSection, { ctx, range: eff, limits: limits.data }),
      h(ActivitySection, { ctx }),
      h(Section, { title: 'Сессии и субагенты' }, h(SessionTable, { stats })),
      h('div', { style: muted() },
        '≈ — оценка: доля лимита считается по весу токенов и калибруется по текущим окнам провайдера (включая использование вне Hermes). ' +
        (stats.events_since ? `Точная посписочная статистика ведётся с ${clock(stats.events_since)}; раньше — по итогам сессий, распределённым по времени.` : 'Точная статистика появится после первых запросов с включённым плагином.') +
        ' Для подписок «₽ (экв.)» — стоимость по тарифам API, в рублях по курсу ЦБ.')))
}

export default {
  id: ID, name: 'Usage Meter',
  register(ctx) {
    _ctx = ctx
    try { const m = ctx.storage.get('mode', 'used'); if (m === 'used' || m === 'left') modeAtom.set(m) } catch (e) { /* ignore */ }
    ctx.registerMany([
      { id: 'pane', area: 'panes', title: 'Лимиты', data: { placement: 'right', width: '300px' }, render: () => h(Pane, { ctx }) },
      { id: 'chip', area: STATUSBAR_AREAS.right, order: 110, render: () => h(Chip, { ctx }) },
      { id: 'page', area: ROUTES_AREA, data: { path: '/usage' }, render: () => h(Page, { ctx }) },
      { id: 'nav', area: SIDEBAR_NAV_AREA, data: { path: '/usage', label: 'Расход', codicon: 'graph' } },
      { id: 'open', area: PALETTE_AREA, data: { id: 'usage-meter.open', label: 'Открыть расход и лимиты', keywords: ['limits', 'usage', 'лимиты', 'расход', 'токены'], run: () => host.navigate('/usage') } }
    ])
  }
}

// Для автотестов (node --test): чистые функции без React/SDK
if (typeof globalThis !== 'undefined' && globalThis.__UM_TEST__) {
  globalThis.__UM_TEST__.fns = { weekColor, chipColor, rpcLimits, expired, shownPct, dur, short, rub, winName, C, heatLevel, iterColor }
}
