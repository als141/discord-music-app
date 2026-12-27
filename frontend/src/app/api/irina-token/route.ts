import { NextRequest, NextResponse } from 'next/server';
import { getToken } from 'next-auth/jwt';
import { signIrinaToken } from '@/lib/irina-token';

/**
 * バックエンド（api.atoriba.jp）を本人として呼ぶための短命トークン（HS256, 15 分）。
 *
 * NextAuth のセッション（Discord ログイン）を確かめたうえで、Discord のユーザー ID を sub に入れて署名する。
 * getToken は読み取りのみ（Discord トークンのリフレッシュはここでは起こさない。userGuilds と同じ理由）。
 */
export const dynamic = 'force-dynamic';

export async function GET(req: NextRequest) {
  const key = process.env.IRINA_API_SIGNING_KEY;
  if (!key) {
    return NextResponse.json({ code: 'NOT_CONFIGURED' }, { status: 503 });
  }
  const token = await getToken({ req, secret: process.env.NEXTAUTH_SECRET });
  const sub = typeof token?.id === 'string' ? token.id : undefined;
  if (!sub) {
    return NextResponse.json({ code: 'NO_SESSION' }, { status: 401 });
  }
  return NextResponse.json(signIrinaToken(token!, sub, key), { headers: { 'Cache-Control': 'no-store' } });
}
