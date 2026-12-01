#!/usr/bin/env python3
"""Togo picture gallery のサムネイルを生成する。

1. togotv-api から全画像のファイル名一覧を取得
2. 既存サムネイル一覧（`aws s3 ls` の出力ファイル）と突き合わせ、未生成のものだけ選ぶ
3. 元画像を dbarchive からダウンロードし、長辺 480px の WebP を OUT_DIR に書き出す

出力: OUT_DIR/<元ファイル名の拡張子を .webp に置換>
例:   202610_zelkova_serrata_leaves.png -> 202610_zelkova_serrata_leaves.webp

使い方:
  aws s3 ls s3://$BUCKET/thumbs/ > existing.txt || true
  python3 scripts/make_thumbs.py --out thumbs --existing existing.txt
  aws s3 sync thumbs/ s3://$BUCKET/thumbs/ --acl public-read
"""
import argparse
import io
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image

API = "https://togotv-api.dbcls.jp/api/entries?target=pictures&from={page}&rows=1000"
SRC = "https://dbarchive.biosciencedbc.jp/data/togo-pic/image/{name}"
MAX_SIDE = 480
QUALITY = 80
MAX_DOWNLOAD = 200 * 1024 * 1024  # 元画像の上限（現状の最大は約19MB）
Image.MAX_IMAGE_PIXELS = 300_000_000  # 現状最大 約7700万px


def fetch(url, limit=None, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": "togotv-thumbnailer"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(limit + 1 if limit else -1)
    if limit and len(data) > limit:
        raise ValueError(f"too large: {url}")
    return data


def list_pictures():
    names, page = [], 1
    while True:
        d = json.loads(fetch(API.format(page=page)))
        names += [p["png"] for p in d.get("data", []) if p.get("png")]
        if page >= int(d.get("last_page", 1)):
            break
        page += 1
    return sorted(set(names))


def thumb_name(png):
    return os.path.splitext(png)[0] + ".webp"


def is_safe(name):
    return (
        name
        and "/" not in name
        and "\\" not in name
        and not name.startswith(".")
        and all(ord(c) >= 0x20 for c in name)
    )


def read_existing(path):
    """`aws s3 ls` の出力（日付 時刻 サイズ 名前）から名前を取り出す。"""
    names = set()
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                parts = line.rstrip("\n").split(None, 3)
                if len(parts) == 4:
                    names.add(parts[3])
    return names


class ThumbError(Exception):
    """ログにそのまま出す、人が読んで分かる失敗理由。"""


def download_original(png):
    url = SRC.format(name=urllib.parse.quote(png))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "togotv-thumbnailer"})
        with urllib.request.urlopen(req, timeout=120) as r:
            ctype = r.headers.get("Content-Type", "")
            final_url = r.geturl()
            data = r.read(MAX_DOWNLOAD + 1)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise ThumbError(f"元画像が dbarchive にありません (HTTP 404) {url}")
        raise ThumbError(f"元画像のダウンロードに失敗しました (HTTP {e.code}) {url}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ThumbError(f"dbarchive に接続できませんでした ({e}) {url}")
    if not ctype.startswith("image/"):
        # dbarchive は存在しないファイルを 404 ページへリダイレクトする
        raise ThumbError(
            f"元画像が dbarchive にありません（画像ではなく {ctype or '不明な形式'} が返りました"
            f"{'、転送先 ' + final_url if final_url != url else ''}）{url}"
        )
    if len(data) > MAX_DOWNLOAD:
        raise ThumbError(f"元画像が大きすぎます（{MAX_DOWNLOAD // 1024 // 1024}MB 超）{url}")
    return data


def make_thumb(png, out_path):
    raw = download_original(png)
    try:
        convert(raw, out_path)
    except Exception as e:
        if os.path.exists(out_path):
            os.remove(out_path)  # 壊れた途中ファイルをアップロードしない
        raise ThumbError(f"画像の変換に失敗しました（{type(e).__name__}: {e}）")


def convert(raw, out_path):
    with Image.open(io.BytesIO(raw)) as im:
        im.draft("RGB", (MAX_SIDE, MAX_SIDE))
        im = im.convert("RGBA")
        im.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
        im.save(out_path, "WEBP", quality=QUALITY, method=6)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="thumbs")
    ap.add_argument("--existing", help="`aws s3 ls s3://BUCKET/thumbs/` の出力ファイル")
    ap.add_argument("--limit", type=int, default=0, help="生成枚数の上限（試験用）")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    existing = read_existing(args.existing) | set(os.listdir(args.out))
    try:
        pictures = list_pictures()
    except Exception as e:
        print(f"::error::画像一覧を togotv-api から取得できませんでした（{type(e).__name__}: {e}）"
              if os.environ.get("GITHUB_ACTIONS") == "true"
              else f"エラー: 画像一覧を togotv-api から取得できませんでした（{type(e).__name__}: {e}）")
        sys.exit(1)
    todo = [p for p in pictures if thumb_name(p) not in existing]
    if args.limit:
        todo = todo[: args.limit]
    print(f"pictures={len(pictures)} existing={len(existing)} todo={len(todo)}")

    failures = []  # (ファイル名, 理由)
    for i, png in enumerate(todo, 1):
        try:
            if not is_safe(png):
                raise ThumbError("ファイル名に使えない文字（/ や \\ など）が含まれているためスキップしました")
            make_thumb(png, os.path.join(args.out, thumb_name(png)))
            print(f"[{i}/{len(todo)}] OK  {png}")
        except Exception as e:  # 1枚の失敗で全体を止めない
            reason = str(e) if isinstance(e, ThumbError) else f"想定外のエラー（{type(e).__name__}: {e}）"
            failures.append((png, reason))
            print(f"[{i}/{len(todo)}] NG  {png}")
            print(f"      理由: {reason}")

    report(len(todo), failures)
    # 1枚でも失敗したらステップを失敗（✗）にして気づけるようにする
    if failures:
        sys.exit(1)


def report(total, failures):
    ok = total - len(failures)
    print()
    print("=" * 70)
    print(f"サムネイル生成結果: 対象 {total} 枚 / 成功 {ok} 枚 / 失敗 {len(failures)} 枚")
    if failures:
        print("-" * 70)
        print("【失敗したファイル】")
        for png, reason in failures:
            print(f"  ✗ {png}")
            print(f"      理由: {reason}")
    print("=" * 70)

    # GitHub Actions 上では、実行結果ページの上部にも警告として表示する
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for png, reason in failures:
            msg = f"{png} : {reason}".replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
            print(f"::warning title=サムネイル生成に失敗::{msg}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                f.write("## サムネイル生成結果\n\n")
                f.write(f"対象 {total} 枚 / 成功 {ok} 枚 / **失敗 {len(failures)} 枚**\n\n")
                if failures:
                    f.write("| ファイル名 | 理由 |\n|---|---|\n")
                    for png, reason in failures:
                        f.write(f"| `{png}` | {reason.replace('|', '/')} |\n")


if __name__ == "__main__":
    main()
