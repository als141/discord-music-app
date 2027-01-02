#!/usr/bin/env node
/**
 * 「遊ぶ」タブの画面テスト（/dev-preview + モック）。棚の中身は本番と同じ games.json に、インストールするゲームの見本を 1 本足したもの。
 *   cd frontend && NEXT_PUBLIC_BUILD_ID=test-a NEXT_PUBLIC_API_URL=https://api.atoriba.jp bunx next dev -p 3100
 *   PREVIEW_BASE=http://localhost:3100 node scripts/play-ui-test.mjs
 */
import { createRequire } from 'node:module';
import { existsSync, mkdirSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const { chromium } = createRequire(join(ROOT, 'frontend/package.json'))('playwright');
const BASE = process.env.PREVIEW_BASE || 'http://localhost:3100';
const OUT = join(ROOT, 'scripts/screenshots');
mkdirSync(OUT, { recursive: true });
const GUILD = '1093915551174234212';
const WIN = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36';
const MAC = WIN.replace('Windows NT 10.0; Win64; x64', 'Macintosh; Intel Mac OS X 10_15_7');
const catalog = JSON.parse(readFileSync(join(ROOT, 'backend/app/play/games.json'), 'utf8')).map(({ health, ...g }) => ({ ...g, playing: health ? 0 : null, top: g.id === 'there' ? { name: 'テストさん', result: '8部屋', people: 3 } : g.id === 'ten-second-cut' ? { name: 'ABCDEFGHIJKLMNOPQRSTUVWX', result: '1,240', people: null } : null }));
const sample = { id: 'sample', title: 'SAMPLE', line: 'インストールするゲームの見本', cover: catalog[0].cover, players: [2, 6], state: 'trial', run: { kind: 'install', url: 'https://example.com/a.exe', size_mb: 12300, version: '0.1.0', open: 'irina-sample://play' }, playing: null };

let failures = 0;
const check = (name, ok, detail = '') => { console.log(`${ok ? 'OK  ' : 'FAIL'} ${name}${detail ? ` — ${detail}` : ''}`); if (!ok) failures++; };
const json = (r, body, status = 200) => r.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
const browser = await chromium.launch();

async function open(vp, games, { ua = WIN, tab = 'play', card = false, status = 200 } = {}) {
  const context = await browser.newContext({ viewport: { width: vp[0], height: vp[1] }, isMobile: !!vp[2], hasTouch: !!vp[2], locale: 'ja-JP', ...(vp[2] ? {} : { userAgent: ua }), permissions: ['clipboard-read', 'clipboard-write'] });
  await context.addInitScript(({ guild, tab, card }) => {
    localStorage.setItem('irina.tabs.v14', '1');
    localStorage.setItem('homeActiveTab', 'games'); // SSR の既定に合わせて始め、あとで目当てのタブへ移る
    localStorage.setItem('guild-storage', JSON.stringify({ state: { activeServerId: guild, activeChannelId: null, mutualServers: [{ id: guild, name: 'ドデカサーバー' }] }, version: 0 }));
    if (!card) localStorage.setItem('irina-guide', JSON.stringify({ state: { seenNoticeIds: ['2026-12-play'], promoHandledIds: ['2026-12-play'], tours: {}, visitedTabs: ['play'] }, version: 1 }));
    localStorage.setItem('irina-device', JSON.stringify({ state: { nudge: { lastShownAt: Date.now(), count: 9 } }, version: 1 }));
    document.addEventListener('DOMContentLoaded', () => { const st = document.createElement('style'); st.textContent = 'nextjs-portal{display:none!important}'; document.head.appendChild(st); });
  }, { guild: GUILD, tab, card });
  const state = { games, status, calls: 0 };
  await context.route(/api\.atoriba\.jp/, (r) => json(r, {}, 404));
  await context.route('**/api/auth/session', (r) => json(r, { user: { id: '000000000000000001', name: 'tester', image: null }, expires: new Date(Date.now() + 864e5).toISOString() }));
  await context.route('**/api/irina-token', (r) => json(r, { token: 'x.y.z', expiresAt: Date.now() + 9e5 }));
  await context.route('**/api/discord/userGuilds', (r) => json(r, [{ id: GUILD, name: 'ドデカサーバー', permissions: '0' }]));
  await context.route(/\/play\/\d+\/games/, (r) => { state.calls++; return state.status === 200 ? json(r, { games: state.games }) : json(r, { detail: 'このサーバーのメンバーだけが見られます' }, state.status); });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(String(e).slice(0, 160)));
  await page.goto(`${BASE}/dev-preview`, { waitUntil: 'domcontentloaded' });
  const t = page.getByRole('tab', { name: tab === 'play' ? /^遊ぶ/ : /^音楽/ });
  await t.waitFor({ timeout: 40000 });
  for (let i = 0; i < 20 && (await t.getAttribute('aria-selected')) !== 'true'; i++) { await t.click(); await page.waitForTimeout(300); }
  return { page, state, errors, context };
}
const titles = (page) => page.locator('[data-play]').evaluateAll((xs) => xs.map((x) => x.getAttribute('data-play')));
const noOverflow = (page) => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1);

async function desktop() {
  const { page, state, errors, context } = await open([1376, 900], catalog);
  await page.locator('[data-play]').first().waitFor({ timeout: 40000 });
  const lead = [catalog.find((g) => g.id !== 'five'), catalog.find((g) => g.id === 'five')]; // 大きい2つ: いちばん新しいゲームと FIVE A DAY
  check(`PC: ${catalog.length}本。大きい2つのあとは games.json の順`, JSON.stringify(await titles(page)) === JSON.stringify([...lead, ...catalog.filter((g) => !lead.includes(g))].map((g) => g.id)));
  check('PC: 遊び方を言葉で出す（同時に・時間をずらして・1人用）', /1〜8人で同時に/.test(await page.locator('[data-play="sender"]').innerText()) && /時間をずらして友だちと/.test(await page.locator('[data-play="tip"]').innerText()) && /1人用/.test(await page.locator('[data-play="forty-two"]').innerText()) && catalog.every((g) => ['live', 'relay', 'solo'].includes(g.how)));
  for (const g of catalog) {
    const a = page.locator(`[data-play="${g.id}"] a`);
    check(`PC: ${g.title} のボタン`, (await a.getAttribute('href')) === g.run.url && (await a.getAttribute('target')) === '_blank' && (await a.getAttribute('aria-label')) === `${g.title}（${g.run.label ?? '遊ぶ'}）`);
    check(`PC: ${g.title} の画像`, existsSync(join(ROOT, 'frontend/public', g.cover)) && (await page.locator(`[data-play="${g.id}"] img`).evaluate(async (i) => { await i.decode().catch(() => {}); return i.naturalWidth; })) === 1280);
  }
  check('PC: きょうの1位が、記録のあるゲームにだけ出る', (await page.locator('[data-play-top]').count()) === 2 && /きょうの1位 テストさん 8部屋 · 3人が挑戦/.test((await page.locator('[data-play="there"] [data-play-top]').innerText()).replace(/\s+/g, ' ')));
  check('PC: いる人が0人なら人数を出さない', (await page.getByText(/いま\d+人/).count()) === 0);
  await page.screenshot({ path: join(OUT, 'play-desktop.png') });
  const PH = await page.evaluate(() => Math.max(...[...document.querySelectorAll('[data-play]')].map((x) => x.getBoundingClientRect().bottom))); console.log('     PC の長さ', Math.round(PH));
  state.games = catalog.map((g) => (g.id === 'maou-castle' ? { ...g, playing: 3 } : g));
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange'))); // ゲームのタブから戻った
  await page.getByText('いま3人').waitFor({ timeout: 5000 });
  check('PC: 遊んでいる人がいるゲームが先頭に来る', (await titles(page))[0] === 'maou-castle');
  check('PC: 横にはみ出さない・例外なし', (await noOverflow(page)) && !errors.length, errors[0]);
  await context.close();
}
async function phones() {
  for (const w of [390, 375, 360]) {
    const { page, errors, context } = await open([w, 844, true], catalog);
    await page.locator('[data-play]').first().waitFor({ timeout: 40000 });
    const nav = await page.locator('nav[role=tablist]').boundingBox();
    check(`スマホ ${w}: 5つのタブが1行に収まる`, nav.x >= 0 && nav.x + nav.width <= w, `${Math.round(nav.x)}〜${Math.round(nav.x + nav.width)}`);
    check(`スマホ ${w}: 横にはみ出さない・例外なし`, (await noOverflow(page)) && !errors.length, errors[0]);
    if (w === 390) {
      await page.screenshot({ path: join(OUT, 'play-phone.png') });
      console.log('     スマホの長さ', Math.round(await page.evaluate(() => Math.max(...[...document.querySelectorAll('[data-play]')].map((x) => x.getBoundingClientRect().bottom)))));
      await page.locator('[data-play-rest]').scrollIntoViewIfNeeded(); await page.locator('[data-play="close"]').scrollIntoViewIfNeeded(); await page.waitForTimeout(600); await page.screenshot({ path: join(OUT, 'play-phone-2.png') });
      const web = catalog.filter((g) => g.run.kind === 'browser'), touch = web.filter((g) => g.run.phone), desk = web.filter((g) => !g.run.phone && !g.run.on_phone);
      for (const g of touch) check(`スマホ: ${g.title} はそのまま遊べる`, (await page.locator(`[data-play="${g.id}"] a`).first().getAttribute('href')) === g.run.url);
      if (desk[0]) {
        await page.getByRole('button', { name: `${desk[0].title}のリンクをコピー` }).click();
        check(`スマホ: PC用のゲームはリンクをコピー（${desk[0].title}）`, (await page.evaluate(() => navigator.clipboard.readText())) === desk[0].run.url);
      }
      const staff = catalog.find((g) => g.id === 'house-staff');
      if (!staff.run.phone) check('スマホ: 声の登録はそのまま開ける', (await page.locator('[data-play="house-staff"] a').getAttribute('href'))?.endsWith('/staff/voice/'));
    }
    await context.close();
  }
}
async function install() {
  const w = await open([1100, 800], [sample]);
  await w.page.locator('[data-play]').first().waitFor({ timeout: 40000 });
  check('Windows: インストールと起動', (await w.page.getByRole('link', { name: 'SAMPLEをインストール' }).getAttribute('href')) === sample.run.url && (await w.page.getByRole('link', { name: 'SAMPLEを起動' }).getAttribute('href')) === sample.run.open);
  check('Windows: 容量が出る', (await w.page.getByText('Windows 12.3GB').count()) === 1);
  await w.context.close();
  const m = await open([1100, 800], [sample], { ua: MAC });
  await m.page.getByText('Windowsで遊べます').waitFor({ timeout: 40000 });
  check('Mac: インストールを出さない', (await m.page.locator('[data-play] a').count()) === 0);
  await m.context.close();
}
async function others() {
  const n = await open([1376, 900], catalog, { tab: 'home', card: true });
  const btn = n.page.getByRole('button', { name: '開く', exact: true });
  await btn.waitFor({ timeout: 40000 });
  check('新機能カードが出る・タブに NEW', (await n.page.getByRole('tab', { name: /遊ぶ.*新機能/ }).count()) === 1);
  await btn.click();
  await n.page.locator('[data-play]').first().waitFor({ timeout: 8000 });
  check('新機能カードの「開く」で遊ぶタブへ', true);
  await n.context.close();
  const e = await open([1376, 900], catalog, { status: 403 });
  await e.page.getByText('このサーバーのメンバーだけが見られます').waitFor({ timeout: 40000 });
  e.state.status = 200;
  await e.page.getByRole('button', { name: 'もう一度読み込む' }).click();
  await e.page.locator('[data-play]').first().waitFor({ timeout: 8000 });
  check('読めないときは理由を出し、やり直せる', true);
  await e.context.close();
}
const done = await Promise.allSettled([desktop(), phones(), install(), others()]);
for (const d of done) if (d.status === 'rejected') check('途中で止まった', false, String(d.reason).slice(0, 300));
await browser.close();
console.log(failures ? `\n${failures} 件失敗` : '\nすべて OK');
process.exit(failures ? 1 : 0);
