import type { JWT } from 'next-auth/jwt';
import { createHmac } from 'node:crypto';

/**
 * バックエンド（api.atoriba.jp）を本人として呼ぶための短命トークン（HS256）。サーバー側だけで使う。
 * 署名鍵 IRINA_API_SIGNING_KEY は Vercel と Pi の .env にだけある（検証は backend/app/services/app_auth.py）。
 */
const TTL_SEC = 15 * 60;

const b64url = (buf: Buffer | string) =>
  Buffer.from(buf).toString('base64').replace(/=+$/, '').replace(/\+/g, '-').replace(/\//g, '_');

export function signIrinaToken(token: JWT, sub: string, key: string): { token: string; expiresAt: number } {
  const now = Math.floor(Date.now() / 1000);
  const header = b64url(JSON.stringify({ alg: 'HS256', typ: 'JWT' }));
  const payload = b64url(
    JSON.stringify({
      sub,
      name: typeof token.name === 'string' ? token.name : '',
      image: typeof token.picture === 'string' ? token.picture : '',
      iss: 'irina-web',
      aud: 'irina-api',
      iat: now,
      exp: now + TTL_SEC,
    })
  );
  const signature = b64url(createHmac('sha256', key).update(`${header}.${payload}`).digest());
  return { token: `${header}.${payload}.${signature}`, expiresAt: (now + TTL_SEC) * 1000 };
}
