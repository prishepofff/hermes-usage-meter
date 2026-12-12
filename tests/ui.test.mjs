// node --test tests/ui.test.mjs — чистые функции десктопной части (SDK и React подменяются заглушками)
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { fileURLToPath, pathToFileURL } from 'node:url'

const dir = path.dirname(fileURLToPath(import.meta.url))
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'um-'))
fs.writeFileSync(path.join(tmp, 'sdk.mjs'), `
const a = v => ({ get: () => v, set() {} })
export const host = { state: {} }
export const useQuery = () => ({}), useQueryClient = () => ({}), useValue = () => null, atom = a
export const Popover = null, PopoverTrigger = null, PopoverContent = null
export const ROUTES_AREA = 'r', SIDEBAR_NAV_AREA = 'n', PALETTE_AREA = 'p', STATUSBAR_AREAS = { right: 's' }
`)
fs.writeFileSync(path.join(tmp, 'react.mjs'), `
export const createElement = () => null, useState = v => [v, () => {}], useMemo = f => f(), useEffect = () => {}, useRef = v => ({ current: v }), Fragment = null
`)
let src = fs.readFileSync(path.join(dir, '..', 'desktop', 'plugin.js'), 'utf8')
src = src.replace("'@hermes/plugin-sdk'", "'./sdk.mjs'").replace("'react'", "'./react.mjs'")
fs.writeFileSync(path.join(tmp, 'plugin.mjs'), src)
globalThis.__UM_TEST__ = {}
await import(pathToFileURL(path.join(tmp, 'plugin.mjs')).href)
const F = globalThis.__UM_TEST__.fns
const now = Date.now() / 1000
const W = (p, days, label = 'Current week') => ({ label, used_percent: p, resets_at: now + days * 86400 })

test('недельный цвет: жёлтый >50, красный >75 при сбросе >2 суток', () => {
  assert.equal(F.weekColor(W(34, 5)), null)
  assert.equal(F.weekColor(W(50, 5)), null)
  assert.equal(F.weekColor(W(51, 5)), F.C.warn)
  assert.equal(F.weekColor(W(87, 3.6)), F.C.bad)
  assert.equal(F.weekColor(W(87, 1.5)), F.C.warn)
  assert.equal(F.weekColor(W(75, 4)), F.C.warn)
})

test('цвет чипа без недельного окна', () => {
  assert.equal(F.chipColor([{ used_percent: 80 }], null), F.C.bad)
  assert.equal(F.chipColor([{ used_percent: 60 }], null), F.C.warn)
  assert.equal(F.chipColor([{ used_percent: 10 }], null), F.C.text2)
})

test('режим «осталось»', () => {
  assert.equal(F.shownPct(33, 'used'), 33)
  assert.equal(F.shownPct(33, 'left'), 67)
  assert.equal(F.shownPct(null, 'left'), null)
})

test('сброшенное окно считается устаревшим', () => {
  assert.equal(F.expired({ resets_at: now - 120 }), true)
  assert.equal(F.expired({ resets_at: now + 600 }), false)
  assert.equal(F.expired({}), false)
})

test('rpcLimits: одиночный аккаунт, фильтрация мусора', () => {
  const cat = { providers: [
    { slug: 'openai-codex', name: 'ChatGPT', usage: { windows: [
      { label: 'Session', used_percent: 20, resets_at: new Date((now + 3600) * 1000).toISOString(), scope: 'account' },
      { label: 'Weekly', used_percent: 48, resets_at: new Date((now + 5 * 86400) * 1000).toISOString() },
      { label: 'Bad', used_percent: 150 }, { label: 'Model', used_percent: 10, scope: 'model' }] } },
    { slug: 'x', usage: null }] }
  const r = F.rpcLimits(cat, now)
  assert.equal(r.providers.length, 1)
  assert.deepEqual(r.providers[0].snapshot.windows.map(w => w.label), ['Session', 'Weekly'])
  assert.equal(r.source, 'rpc')
})

test('rpcLimits: пул аккаунтов не усредняется', () => {
  const cat = { providers: [{ slug: 'openai-codex', name: 'ChatGPT', usage: { accounts: [
    { label: 'A', windows: [{ label: 'Weekly', used_percent: 10 }] },
    { label: 'B', windows: [{ label: 'Weekly', used_percent: 90 }] }] } }] }
  const r = F.rpcLimits(cat, now)
  assert.deepEqual(r.providers.map(p => p.label), ['ChatGPT · аккаунт 1', 'ChatGPT · аккаунт 2'])
  assert.deepEqual(r.providers.map(p => p.snapshot.windows[0].used_percent), [10, 90])
})

test('форматирование', () => {
  assert.equal(F.dur(90 * 60), '1 ч 30 м')
  assert.equal(F.dur(3 * 86400 + 5 * 3600), '3 д 5 ч')
  assert.equal(F.dur(0), 'сейчас')
  assert.match(F.short(2500000), /млн/)
  assert.match(F.rub(1234.5), /₽/)
})

test('heatmap: уровни 0..4 относительно пика', () => {
  assert.equal(F.heatLevel(0, 100), 0)
  assert.equal(F.heatLevel(1, 100), 1)
  assert.equal(F.heatLevel(50, 100), 2)
  assert.equal(F.heatLevel(100, 100), 4)
  assert.equal(F.heatLevel(500, 100), 4)
  assert.equal(F.heatLevel(5, 0), 0)
})

test('счётчик итераций хода: цвет по доле от потолка', () => {
  assert.equal(F.iterColor(10, 60), F.C.text2)
  assert.equal(F.iterColor(45, 60), F.C.warn)
  assert.equal(F.iterColor(60, 60), F.C.bad)
  assert.equal(F.iterColor(99, null), F.C.text2)
})
