# 「遊ぶ」タブ（自分たちで作ったゲームの棚）

オーナーの方針（2026-12-27）: 音楽アプリをゲームの入口にする。ブラウザのゲームも、インストールが必要な Unreal のゲームも、ここから始める。

- 棚の中身: `backend/app/play/games.json`。画面: `frontend/src/components/play/PlayScreen.tsx`。API: `GET /play/{guild}/games`（メンバーだけ）
- テスト: `scripts/play-ui-test.mjs`

## ゲームを足す
1. 1280×720 の画像（文字なし。左下に題名が載る）を `frontend/public/play/<id>.webp` に置く
2. `games.json` に 1 件足す。並びは書いた順で、遊んでいる人がいるゲームが先に出る
3. push する（音楽は止まらない）

| 項目 | 中身 |
|---|---|
| `title` `line` | 題名は英語。`line` は何をするゲームかを 1 文で |
| `players` | `[最少, 最大]`。未定は `null` |
| `state` | `ready` / `trial`（試作）/ `making`（制作中） |
| `run`（ブラウザ） | `{"kind":"browser","url":…}`。`label` でボタンの文字、`phone: true` でスマホでも開ける。スマホでは別のことができるなら `on_phone: {"label":…, "url":…}` |
| `run`（インストール） | `{"kind":"install","url":…,"size_mb":…,"version":…,"open":"irina-xxx://play"}`。Windows の人にだけボタンが出る |
| `health` | 任意。ゲームのサーバーが `{"players": 人数}` を返す Pi の中の URL。画面には渡さない |

ログインはゲーム側の入口が行う: Cookie が無ければ `/api/maou/login` → アプリのログインで本人を確かめ、`GET /play/{guild}/me` でメンバーかを聞く → 60 秒・1 回限りの入場券 → ゲーム。アプリにログイン済みなら画面は出ない（利用者の Discord トークンは使わない。アプリのログインより先に切れるため）。

## インストールするゲーム（まだ作っていない。最初の Unreal のビルドができたら始める）
棚の表示とボタンだけは先に入れてある。残りは次の順で作る。

1. **置き場**: Cloudflare R2 を候補にする。10GB まで無料、超えた分は 1GB あたり月 $0.015、ダウンロードの転送料は無料（https://developers.cloudflare.com/r2/pricing/ 、2026-12-27 確認）。Pi からは配らない（空き 11GB、家の回線）
2. **配り方**: ダウンロードの URL はメンバー確認のあとに短い期限つきで出す。`games.json` に直接は書かない
3. **ログイン**: ゲームがブラウザを開き、いまの入場券と同じ仕組みで受け取る。パスワードや鍵はゲームに入れない
4. **更新と起動**: Windows 用の小さなランチャー。変わった所だけ落とし、アプリの「起動」から `irina-…://` で立ち上げる
5. **署名**: 署名の無い exe は Windows の警告が出る。身内で使うあいだは手順で案内し、必要になったら買う
