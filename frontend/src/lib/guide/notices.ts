/**
 * お知らせ（リリースノート）の台帳。
 *
 * 新しい機能を出すときはここに 1 件足すだけで、次の 3 か所に出る:
 *   - ヘッダーのベル（未読の点）→ お知らせ一覧
 *   - promo を付けたものは、1 回だけ画面の下に小さなカードで知らせる
 *   - newBadge を付けたものは、そのタブを一度開くまでタブに「NEW」
 *
 * 運用ルール:
 *   - id は既読管理のキーなので、出したあとに変えない
 *   - 文面は事実だけを短く（何ができるようになったか / どこにあるか）
 *   - promo は同時に 1 件まで表示される（新しいもの優先）。期限を過ぎたら一覧にだけ残る
 */

import type { TourId } from './tours';

/** 現在のアプリのバージョン（ホームのバージョン表示・お知らせ一覧の見出しに使う） */
export const APP_VERSION = '1.7.0';
export const APP_RELEASE_DATE = '2026-12-28';

export const HOME_TABS = ['play', 'games', 'shelf', 'home', 'uploaded-music'] as const;
export type HomeTab = (typeof HOME_TABS)[number];
export const isHomeTab = (t: string | null): t is HomeTab => (HOME_TABS as readonly string[]).includes(t ?? '');

export type NoticeKind = 'feature' | 'improvement' | 'info';

export const NOTICE_KIND_LABEL: Record<NoticeKind, string> = {
  feature: '新機能',
  improvement: '改善',
  info: 'お知らせ',
};

export type NoticeAction =
  | { type: 'tour'; tourId: TourId; label: string }
  | { type: 'open-tab'; tab: HomeTab; label: string }
  | { type: 'open-settings'; label: string };

export interface Notice {
  /** 既読管理のキー。公開後は変更しない */
  id: string;
  /** 公開日（JST, YYYY-MM-DD）。一覧は新しい順 */
  publishedAt: string;
  kind: NoticeKind;
  title: string;
  body: string;
  /** 関連するバージョン（任意） */
  version?: string;
  /** 1 回だけ下部のカードで知らせる。until（JST, YYYY-MM-DD, その日を含む）を過ぎたら出さない */
  promo?: { until: string; summary: string };
  /** 未読として数えない（過去の記録として一覧に残すだけ） */
  quiet?: boolean;
  /** ボタン。先頭が主ボタン */
  actions?: NoticeAction[];
  /** そのタブを一度開くまで「NEW」を付ける（promo.until まで） */
  newBadge?: { tab: HomeTab };
}

export const NOTICES: Notice[] = [
  {
    id: '2026-12-play',
    publishedAt: '2026-12-28',
    version: '1.7.0',
    kind: 'feature',
    title: 'アプリからゲームを始められます',
    body:
      '「遊ぶ」タブに、ドデカ専用のゲームが並びました。WET PAINT・魔王城から脱出・LAST NIGHT\'S CREW は、PC のブラウザですぐ遊べます。別のタブで開くので、音楽は流したままで大丈夫です。',
    promo: { until: '2027-01-27', summary: 'WET PAINTなど、ドデカ専用のゲームを「遊ぶ」タブからすぐ始められます' },
    actions: [{ type: 'open-tab', tab: 'play', label: '開く' }],
    newBadge: { tab: 'play' },
  },
  {
    id: '2026-10-reco',
    publishedAt: '2026-10-14',
    version: '1.6.0',
    kind: 'feature',
    title: '曲置き場が新しくなりました',
    body:
      'いちばん上に曲のリンクを貼るだけで置けます（YouTube・ニコニコ・Spotify なども）。その下の「いまのおすすめ」は、流れている曲や置いた曲に合わせてすぐ入れ替わり、懐かしい曲・新曲・界隈・ニコニコも一緒に並びます。押せばそのまま流れます。Discord の #曲置き場 とアプリで置いた曲は「みんなの置き場」にまとまりました。',
    promo: {
      until: '2026-11-13',
      summary: '流れている曲に合わせて、おすすめがすぐ入れ替わるようになりました',
    },
    actions: [
      { type: 'tour', tourId: 'reco', label: '使い方を見る' },
      { type: 'open-tab', tab: 'shelf', label: '開く' },
    ],
    newBadge: { tab: 'shelf' },
  },
  {
    id: '2026-10-games',
    publishedAt: '2026-10-11',
    version: '1.5.0',
    kind: 'feature',
    title: 'ゲーム置き場と曲置き場',
    body:
      'ゲーム置き場と曲置き場が、いちばん前の 2 つのタブになりました。アプリには「界隈で話題」（配信者がいまやってるゲーム・話題の新作）、VC の人数に合わせた「今夜どれ？」、期限つきの無料配布、曲置き場の「界隈の新曲」が並びます。Discord では /今夜（いまの人数で遊べる候補・投票にもできる）、/チーム分け（VC を分けて移動まで）、/イントロ（曲置き場の曲でイントロクイズ）、/界隈、/今週 が使えます。',
    promo: {
      until: '2026-11-10',
      summary: '界隈でいま話題のゲームと新曲が、ゲーム置き場と曲置き場に並ぶようになりました',
    },
    actions: [
      { type: 'tour', tourId: 'games', label: '使い方を見る' },
      { type: 'open-tab', tab: 'games', label: '開く' },
    ],
    newBadge: { tab: 'games' },
  },
  {
    id: '2026-09-push',
    publishedAt: '2026-09-28',
    version: '1.2.0',
    kind: 'feature',
    title: 'スマホに通知が届くように',
    body:
      'イリーナからの通知を受け取れるようになりました。新機能のお知らせが届きます。曲置き場に曲が置かれたとき・VC で音楽が流れ始めたときの通知も、「通知とアプリ」でオンにできます。iPhone はホーム画面に追加すると使えます。',
    actions: [{ type: 'open-settings', label: '通知をオンにする' }],
  },
  {
    id: '2026-09-shelf',
    publishedAt: '2026-09-28',
    version: '1.1.0',
    kind: 'feature',
    title: '曲置き場',
    body:
      'Discord のチャンネルに貼られた YouTube のリンクが、「曲置き場」タブに自動で並ぶようになりました。押すとそのままキューに入ります。曲名やアーティストも自動で付きます。',
    promo: {
      until: '2026-10-26',
      summary: 'Discord に貼られた曲が、アプリに自動で並ぶようになりました',
    },
    actions: [
      { type: 'tour', tourId: 'shelf', label: '使い方を見る' },
      { type: 'open-tab', tab: 'shelf', label: '開く' },
    ],
    newBadge: { tab: 'shelf' },
  },
  {
    id: '2026-09-mention',
    publishedAt: '2026-09-23',
    kind: 'feature',
    title: 'どのチャンネルでも @イリーナ',
    body: 'bot 用のチャンネル以外でも、@イリーナ を付けるか、イリーナの発言に返信すると返事をします。',
    quiet: true,
  },
  {
    id: '2026-09-now-playing',
    publishedAt: '2026-09-21',
    kind: 'feature',
    title: '再生中の曲が Discord に出るように',
    body: 'イリーナのステータスと、再生しているボイスチャンネルのステータスに、いま流れている曲が表示されます。',
    quiet: true,
  },
  {
    id: '2026-09-resume',
    publishedAt: '2026-09-21',
    kind: 'improvement',
    title: '更新中も曲が止まりにくく',
    body: 'アプリの更新が入っても、数秒で同じ曲の同じ位置から再生が続くようになりました。',
    quiet: true,
  },
  {
    id: '2026-09-login',
    publishedAt: '2026-09-21',
    kind: 'improvement',
    title: 'ログインが切れにくく',
    body: '一度ログインすれば、基本的にそのまま使い続けられるようになりました。',
    quiet: true,
  },
];

/** JST の今日（YYYY-MM-DD） */
export function todayJst(now: Date = new Date()): string {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Tokyo' }).format(now);
}

/** 新しい順 */
export function sortedNotices(): Notice[] {
  return [...NOTICES].sort((a, b) => (a.publishedAt < b.publishedAt ? 1 : a.publishedAt > b.publishedAt ? -1 : 0));
}

export function isUnread(notice: Notice, seen: readonly string[]): boolean {
  return !notice.quiet && !seen.includes(notice.id);
}

export function unreadNotices(seen: readonly string[]): Notice[] {
  return sortedNotices().filter((n) => isUnread(n, seen));
}

/** いま紹介カードを出すべきお知らせ（無ければ null） */
export function pendingPromo(seen: readonly string[], handled: readonly string[], today = todayJst()): Notice | null {
  return (
    sortedNotices().find(
      (n) => n.promo && today <= n.promo.until && !seen.includes(n.id) && !handled.includes(n.id)
    ) ?? null
  );
}

/** 「NEW」を付けるタブ */
export function newBadgeTabs(visitedTabs: readonly string[], today = todayJst()): HomeTab[] {
  return NOTICES.filter(
    (n) => n.newBadge && (!n.promo || today <= n.promo.until) && !visitedTabs.includes(n.newBadge.tab)
  ).map((n) => n.newBadge!.tab);
}

/** 「9月28日」 */
export function formatNoticeDate(ymd: string): string {
  const [, m, d] = ymd.split('-').map(Number);
  return m && d ? `${m}月${d}日` : ymd;
}
