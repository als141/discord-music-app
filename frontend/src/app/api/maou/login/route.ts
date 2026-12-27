import { NextRequest, NextResponse } from 'next/server';
import { getToken } from 'next-auth/jwt';
import { createHmac, randomUUID } from 'node:crypto';
import { signIrinaToken } from '@/lib/irina-token';

/**
 * ドデカ専用のゲーム（https://api.atoriba.jp/maou/ 以下）の入口。
 *
 * アプリのログイン（NextAuth）で本人を確かめ、メンバーかどうかはバックエンドに聞き（イリーナが見ているいまのメンバー一覧）、
 * 60 秒・1 回限りの入場券を渡してゲームへ戻す。利用者の Discord トークンは使わない
 * （アプリのログインより先に切れて、ゲームのたびにログインを求めてしまうため）。
 * 券の鍵は IRINA_API_SIGNING_KEY から導いたゲーム専用の鍵で、音楽アプリの API には使えない（ゲームのサーバーは元の鍵を持たない）。
 */
export const dynamic = 'force-dynamic';

const GUILD_ID = '1093915551174234212';
const API_URL = process.env.NEXT_PUBLIC_API_URL || 'https://api.atoriba.jp';
const GAME_URL = 'https://api.atoriba.jp/maou/auth';

const page = (status: number, title: string, body: string) =>
  new NextResponse(
    `<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${title}</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#05070c;color:#ece7df;font-family:system-ui,sans-serif}main{padding:24px;max-width:420px}h1{font-size:22px}p{line-height:1.7}a{color:#ff9a78}</style><main><h1>${title}</h1><p>${body}</p></main>`,
    { status, headers: { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' } }
  );

export async function GET(req: NextRequest) {
  const key = process.env.IRINA_API_SIGNING_KEY;
  if (!key) return page(503, '準備中です', 'しばらくしてから開き直してください。');

  const signIn = () => {
    const url = new URL('/api/auth/signin', req.nextUrl.origin);
    url.searchParams.set('callbackUrl', new URL('/api/maou/login', req.nextUrl.origin).toString());
    return NextResponse.redirect(url, { headers: { 'Cache-Control': 'no-store' } });
  };

  const token = await getToken({ req, secret: process.env.NEXTAUTH_SECRET });
  if (typeof token?.id !== 'string') return signIn();

  let status = 0;
  try {
    const res = await fetch(`${API_URL}/play/${GUILD_ID}/me`, {
      headers: { Authorization: `Bearer ${signIrinaToken(token, token.id, key).token}` },
      cache: 'no-store',
      signal: AbortSignal.timeout(12000),
    });
    status = res.status;
  } catch {
    /* つながらない。下でやり直してもらう */
  }
  if (status === 403) {
    return page(403, 'ドデカのメンバー専用です', 'このDiscordアカウントでは入れません。別のアカウントなら<a href="/api/auth/signout?callbackUrl=/api/maou/login">ログインし直す</a>');
  }
  if (status !== 200) return page(502, 'ゲームにつながりません', '少し待ってから<a href="/api/maou/login">もう一度試す</a>');

  const gameKey = createHmac('sha256', key).update('maou-castle').digest('hex');
  const payload = Buffer.from(JSON.stringify({
    k: 'ticket', id: token.id, name: typeof token.name === 'string' ? token.name : 'メンバー',
    j: randomUUID(), exp: Math.floor(Date.now() / 1000) + 60,
  })).toString('base64url');
  const sig = createHmac('sha256', gameKey).update(payload).digest('base64url');
  return NextResponse.redirect(`${GAME_URL}?t=${payload}.${sig}`, { headers: { 'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer' } });
}
