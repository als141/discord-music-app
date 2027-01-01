'use client';

import React, { useCallback, useEffect, useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { useToast } from '@/hooks/use-toast';
import { appApi, PlayGame } from '@/lib/app-api';
import { Meta } from '@/components/games/ui';

/**
 * 「遊ぶ」タブ。自分たちで作ったゲームの棚で、ここから始める。
 *
 * - 中身は backend/app/play/games.json（足し方は docs/play_platform_ja.md）。画面は増えても変えなくてよい
 * - 種類で分けない。遊んでいる人がいるゲームが上、あとは games.json の順
 * - ブラウザのゲームは新しいタブで開く（音楽は流れたまま）。インストールするゲームは Windows だけ
 */

const REFRESH_MS = 20_000;
let cache: { guildId: string; games: PlayGame[] } | null = null;

const STATE_LABEL: Record<PlayGame['state'], string | null> = { ready: null, trial: '試作', making: '制作中' };

function playersText(p: PlayGame['players']): string | null {
  if (!p) return null;
  return p[0] === p[1] ? `${p[0]}人` : `${p[0]}〜${p[1]}人`;
}

function sizeText(mb: number): string {
  return mb >= 1000 ? `${(mb / 1000).toFixed(1)}GB` : `${mb}MB`;
}

const BUTTON = 'inline-flex h-10 flex-shrink-0 items-center justify-center rounded-full px-5 text-[15px] font-semibold transition-colors';
const MAIN = `${BUTTON} bg-primary text-primary-foreground hover:bg-primary/90`;
const SUB = `${BUTTON} bg-secondary text-foreground hover:bg-secondary/70`;

/** この端末。サーバー側の描画では分からないので、分かるまではPCとして出す */
function useMachine() {
  const [machine, setMachine] = useState({ phone: false, windows: true });
  useEffect(() => {
    setMachine({
      phone: window.matchMedia('(hover: none) and (pointer: coarse)').matches,
      windows: /Windows NT/.test(navigator.userAgent),
    });
  }, []);
  return machine;
}

function PlayAction({ game, phone, windows }: { game: PlayGame; phone: boolean; windows: boolean }) {
  const { toast } = useToast();
  const { run, title } = game;
  if (run.kind === 'browser') {
    if (!phone || run.phone) {
      return (
        <a href={run.url} target="_blank" rel="noopener" className={MAIN} aria-label={`${title}（${run.label ?? '遊ぶ'}）`}>
          {run.label ?? '遊ぶ'}
        </a>
      );
    }
    // スマホで遊べなくても、スマホでできることがあるゲーム（声の登録など）
    if (run.on_phone) {
      return (
        <a href={run.on_phone.url} target="_blank" rel="noopener" className={SUB} aria-label={`${title}（${run.on_phone.label}）`}>
          {run.on_phone.label}
        </a>
      );
    }
    const copy = async () => {
      try {
        await navigator.clipboard.writeText(run.url);
        toast({ title: 'リンクをコピーしました', description: 'PCのブラウザで開くと遊べます' });
      } catch {
        toast({ title: 'コピーできませんでした', description: run.url, variant: 'destructive' });
      }
    };
    return (
      <button type="button" onClick={copy} className={SUB} aria-label={`${title}のリンクをコピー`}>
        リンクをコピー
      </button>
    );
  }
  if (phone || !windows) return <span className="flex-shrink-0 text-[13px] text-muted-foreground">Windowsで遊べます</span>;
  return (
    <span className="flex flex-shrink-0 items-center gap-2">
      <a href={run.url} className={run.open ? SUB : MAIN} aria-label={`${title}をインストール`}>
        インストール
      </a>
      {run.open && (
        <a href={run.open} className={MAIN} aria-label={`${title}を起動`}>
          起動
        </a>
      )}
    </span>
  );
}

function PlayCard({ game, phone, windows }: { game: PlayGame; phone: boolean; windows: boolean }) {
  const { run } = game;
  const where = run.kind === 'install' ? `Windows ${sizeText(run.size_mb)}` : run.phone ? null : 'PCのブラウザ';
  return (
    <article className="min-w-0" data-play={game.id}>
      <div className="relative overflow-hidden rounded-2xl bg-secondary" style={{ aspectRatio: '16 / 9' }}>
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src={game.cover} alt="" className="absolute inset-0 h-full w-full object-cover" />
        <div className="absolute inset-0 bg-gradient-to-t from-black/80 via-black/10 to-transparent" />
        {!!game.playing && (
          <span className="absolute left-3 top-3 inline-flex items-center gap-1.5 rounded-full bg-white px-2.5 py-1 text-[13px] font-semibold text-black">
            <span className="h-2 w-2 rounded-full bg-primary" aria-hidden="true" />
            いま{game.playing}人
          </span>
        )}
        <h2 className="absolute inset-x-0 bottom-0 p-4 text-[22px] font-bold leading-tight tracking-tight text-white sm:text-[26px]">{game.title}</h2>
      </div>
      <div className="flex items-center justify-between gap-4 px-1 pt-3">
        <div className="min-w-0">
          {/* 言葉の途中で折り返さない（対応していないブラウザでは今までどおり） */}
          <p className="text-[15px] leading-snug text-foreground" style={{ wordBreak: 'auto-phrase' }}>{game.line}</p>
          <Meta className="mt-1 block" parts={[STATE_LABEL[game.state], playersText(game.players), where]} />
          {game.top && (
            <p className="mt-1 truncate text-[13px] text-muted-foreground" data-play-top>
              きょうの1位 <span className="font-semibold text-foreground">{game.top.name}</span> <span className="text-foreground">{game.top.result}</span>
              {!!game.top.people && game.top.people > 1 && ` · ${game.top.people}人が挑戦`}
            </p>
          )}
        </div>
        <PlayAction game={game} phone={phone} windows={windows} />
      </div>
    </article>
  );
}

export function PlayScreen({ guildId }: { guildId: string | null }) {
  const [games, setGames] = useState<PlayGame[] | null>(cache && cache.guildId === guildId ? cache.games : null);
  const [error, setError] = useState<string | null>(null);
  const machine = useMachine();

  const load = useCallback(async () => {
    if (!guildId) return;
    try {
      const res = await appApi.playGames(guildId);
      cache = { guildId, games: res.games };
      setGames(res.games);
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : '読み込めませんでした');
    }
  }, [guildId]);

  useEffect(() => {
    setGames(cache && cache.guildId === guildId ? cache.games : null);
    void load();
    const refresh = () => {
      if (document.visibilityState === 'visible') void load();
    };
    const timer = window.setInterval(refresh, REFRESH_MS);
    document.addEventListener('visibilitychange', refresh); // ゲームのタブから戻ったとき
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', refresh);
    };
  }, [guildId, load]);

  if (!guildId) return <p className="px-6 py-16 text-center text-[15px] text-muted-foreground">サーバーを選ぶと、ゲームが並びます。</p>;
  if (!games && error) {
    return (
      <div className="flex flex-col items-center gap-3 px-6 py-16 text-center">
        <p className="text-[15px] text-muted-foreground">{error}</p>
        <Button variant="secondary" onClick={() => void load()}>
          <RefreshCw className="mr-2 h-4 w-4" />
          もう一度読み込む
        </Button>
      </div>
    );
  }

  const sorted = games && [...games].sort((a, b) => (b.playing ?? 0) - (a.playing ?? 0));
  return (
    <div className="mx-auto max-w-6xl px-4 pb-10 pt-5 sm:px-6" data-tour="play-list">
      <div className="grid gap-x-6 gap-y-8 md:grid-cols-2" aria-busy={!sorted}>
        {sorted
          ? sorted.map((g) => <PlayCard key={g.id} game={g} {...machine} />)
          : [0, 1, 2, 3].map((i) => <div key={i} className="animate-pulse rounded-2xl bg-secondary" style={{ aspectRatio: '16 / 9' }} />)}
      </div>
    </div>
  );
}
