"""投資信託 売り時・買い時サイン アプリ（ローカルWebアプリ）。

- 複数の投資信託を一覧で並べて売買判断（ウォッチリスト比較）
- 名前で投信を検索（内部DBのカタログをLIKE検索）
- 投信一覧・ウォッチリスト・価格キャッシュを内部DB(SQLite: funds.db)に格納

起動:
    python3 app.py            # ブラウザで http://127.0.0.1:5000 を開く（自動）
    python3 app.py --demo     # ネット接続なしでUIを試す（ダミーデータ）
"""
from __future__ import annotations

import argparse
import base64
import binascii
import datetime as dt
import json
import math
import os
import re
import socket
import threading
import time
import traceback
import webbrowser
from urllib.parse import urlparse, parse_qs

import requests

from flask import Flask, jsonify, render_template, request, Response
from werkzeug.exceptions import HTTPException

import fund_data
import signals as signal_mod
import db
import seed_funds
import broker_import

app = Flask(__name__)
# 静的ファイル(app.js/style.css)を毎回検証させ、更新後に古いJS/CSSが使われないようにする
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0


@app.after_request
def _no_store_static(resp):
    """アプリ更新時にブラウザが古い app.js / style.css を使い続けないようにする。"""
    if request.path.startswith("/static/") or request.path == "/":
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


DEMO_MODE = False

# フォルダを入れ替えたのに古い版が動いている、という取り違えを一目で分かるようにする。
# 更新のたびに手で上げる番号と、ファイルの日付（zipを展開した時刻が残る）の両方を出す。
APP_VERSION = "2026-12-07.2"
_VERSION_FILES = ("app.py", "static/app.js", "static/style.css", "templates/index.html")


def _app_built_at():
    """アプリ本体のファイルのうち、いちばん新しい更新日時。"""
    here = os.path.dirname(os.path.abspath(__file__))
    newest = 0.0
    for rel in _VERSION_FILES:
        try:
            newest = max(newest, os.path.getmtime(os.path.join(here, rel)))
        except OSError:
            pass
    if not newest:
        return ""
    return dt.datetime.fromtimestamp(newest).strftime("%Y-%m-%d %H:%M")


@app.route("/api/version")
def api_version():
    """いま動いているアプリの版を返す。"""
    return jsonify({"ok": True, "version": APP_VERSION, "built": _app_built_at()})


# --lan で起動すると同じネットワークの誰でもAPIを叩ける。保有の中身は本人の
# 端末どうしで見たいので開けたままにするが、次の3つだけはこのMacからに限る。
#   - バックアップの書き出し ... APIキーを平文で含む
#   - バックアップの復元     ... 記録ぜんぶを置き換えられる
#   - 設定の更新             ... APIキーを書き換えられるうえ、ローカルLLMの
#                                接続先を変えると保有情報の送り先を乗っ取れる
_LOCAL_ADDRS = {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"}


def _is_local_request():
    return (request.remote_addr or "") in _LOCAL_ADDRS


def _deny_remote(what):
    """このMac以外からの要求なら、断る応答を返す（通してよければ None）。"""
    if _is_local_request():
        return None
    return jsonify({
        "ok": False, "local_only": True,
        "error": f"{what}は、アプリを動かしているMacの画面からのみ行えます"
                 "（APIキーを含むため、ほかの端末からは扱えません）。",
    }), 403


@app.errorhandler(Exception)
def _handle_error(e):
    """APIは必ずJSONでエラーを返す（HTMLエラーページでフロントが壊れるのを防ぐ）。

    404や405のようなHTTPエラーはそのまま返す。ここで raise し直すと Flask が
    500に格上げしてしまい、ブラウザが勝手に取りに来る /favicon.ico などの
    ただの404まで「サーバー内部エラー」になって、記録が埋まってしまう。
    """
    if isinstance(e, HTTPException):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False,
                            "error": f"{e.code}: {e.name}"}), e.code
        return e                      # Flask が通常のエラーページを返す
    import traceback
    traceback.print_exc()
    if request.path.startswith("/api/"):
        return jsonify({"ok": False,
                        "error": f"サーバー内部エラー: {type(e).__name__}: {e}"}), 500
    raise e


# ------------------------------------------------------------------ 入力解析
ISIN_RE = re.compile(r"\b([A-Z]{2}[A-Z0-9]{9}\d)\b")
ASSOC_RE = re.compile(r"associFundCd=([A-Za-z0-9]+)")


def parse_identifier(text: str):
    """ユーザー入力から (isin, assoc_code) を取り出す。
    受け付ける形式:
      - toushin-libのURL（isinCd/associFundCd を含む）
      - みんかぶ/Yahoo!ファイナンス/日経のURL（協会コードを含む）
      - 楽天証券などのURL（ISINを含む）
      - "JP90C000H1T1,0331418A" / "JP90C000H1T1 0331418A"
    """
    text = (text or "").strip()
    if not text:
        return None, None

    isin = None
    assoc = None

    if "toushin-lib" in text or "isinCd=" in text or "associFundCd=" in text:
        try:
            q = parse_qs(urlparse(text).query)
            if "isinCd" in q:
                isin = q["isinCd"][0].strip().upper()
            if "associFundCd" in q:
                assoc = q["associFundCd"][0].strip()
        except Exception:
            pass

    # 各種金融サイトのURLからコードを抽出（貼り付けでの登録を楽にする）
    if isin is None:
        m = re.search(r"[?&]ID=([A-Za-z]{2}[A-Za-z0-9]{9}\d)", text)  # 楽天証券
        if m:
            isin = m.group(1).upper()
    if assoc is None:
        for pat in (r"itf\.minkabu\.jp/fund/([0-9A-Za-z]{8})",        # みんかぶ
                    r"finance\.yahoo\.co\.jp/quote/([0-9A-Za-z]{8})",  # Yahoo
                    r"[?&]fcode=([0-9A-Za-z]{8})",                     # 日経
                    r"KEY1=([0-9A-Za-z]{8})"):                         # 野村/三菱UFJ 等
            m = re.search(pat, text)
            if m:
                assoc = m.group(1)
                break

    if isin is None or assoc is None:
        parts = re.split(r"[,\s]+", text)
        for p in parts:
            p = p.strip()
            if isin is None and re.fullmatch(r"[A-Za-z]{2}[A-Za-z0-9]{9}\d", p):
                isin = p.upper()
            elif assoc is None and re.fullmatch(r"[A-Za-z0-9]{6,12}", p) and p.upper() != isin:
                assoc = p

    if isin is None:
        m = ISIN_RE.search(text.upper())
        if m:
            isin = m.group(1)
    if assoc is None:
        m = ASSOC_RE.search(text)
        if m:
            assoc = m.group(1)

    return isin, assoc


# ------------------------------------------------------------------ データ取得（キャッシュ利用）
# 取得失敗の再試行を一定時間抑制する（データ源の回数制限・連続アクセスの保護）
_FAIL_TTL_SEC = 600
_fail_cache: dict = {}

# キャッシュが「前営業日にも届いていない」＝明らかに古いときは、12時間待たずに取り直す。
# ただし祝日などで実際に新しいデータが無いこともあるため、再確認は1時間に1回までにする。
_STALE_RECHECK_SEC = 3600
_stale_recheck: dict = {}


def _prev_business_day(today=None):
    """前営業日（土日を除く）を返す。祝日は判定しない（そのぶんは再確認の間隔で吸収する）。"""
    d = (today or dt.date.today()) - dt.timedelta(days=1)
    while d.weekday() >= 5:          # 5=土, 6=日
        d -= dt.timedelta(days=1)
    return d


# 東証の立会時間。2024年11月から大引けが15:00→15:30に延長された。
# 終値が確定してデータ提供側に反映されるまでの余裕を見て、15:45を「取引終了後」とする。
_MARKET_OPEN = dt.time(9, 0)
_MARKET_CLOSE = dt.time(15, 30)
_MARKET_SETTLED = dt.time(15, 45)


def _fresh_target(kind: str = "fund"):
    """「ここまで揃っていれば新しい」とみなす日付。

    株は当日の終値が大引け（15:30）以降に出るため、取引終了後は当日を目標にする。
    投信の基準価額は当日中には公表されない（海外資産を含むものは翌営業日）ので、
    こちらは常に前営業日を目標にする。
    """
    now = dt.datetime.now()
    if kind == "stock" and now.weekday() < 5 and now.time() >= _MARKET_SETTLED:
        return now.date()
    return _prev_business_day()


# 株は場中（9:00〜15:30）に値が動くので、取引時間内はキャッシュを短くする。
# 投信の基準価額は1日1回なので12時間のままでよい。
_STOCK_TTL_OPEN_MIN = 15
# 取得に失敗したときに「最後に取れた値」で表示を続ける許容期間
_STALE_FALLBACK_HOURS = 24 * 14


def _cache_ttl_hours(kind: str = "fund") -> float:
    """キャッシュを何時間有効とみなすか。株の場中だけ短くする。"""
    if kind != "stock":
        return db.CACHE_TTL_HOURS
    now = dt.datetime.now()
    if now.weekday() < 5 and _MARKET_OPEN <= now.time() <= _MARKET_SETTLED:
        return _STOCK_TTL_OPEN_MIN / 60
    return db.CACHE_TTL_HOURS


def _is_stale(cached, kind: str = "fund") -> bool:
    """キャッシュの最終日が目標の日付より前なら、古いとみなす。"""
    dates = (cached or {}).get("dates") or []
    if not dates:
        return True
    try:
        return dt.date.fromisoformat(dates[-1]) < _fresh_target(kind)
    except (ValueError, TypeError):
        return False


def load_series(isin: str, assoc: str, name: str = "", force: bool = False,
                kind: str = "fund") -> dict:
    """価格シリーズをdictで返す。内部DBのキャッシュを使い、無ければ取得して保存。

    kind="fund" は投信協会CSV（基準価額）、kind="stock" は株価（Stooq→Yahoo）。
    取得失敗は10分間キャッシュし、画面更新のたびに再アクセスして
    データ源の回数制限を消費しないようにする（「最新に更新」なら再試行）。

    キャッシュは約12時間で切れる。以前は価格推移の表示中にセッション内で固定していたが、
    アプリを起動したままだと翌日公開された基準価額（＝昨日分）がいつまでも反映されない
    不具合があったため固定をやめた。「↻最新に更新」・アプリ再起動・12時間経過のいずれかで
    キャッシュが更新され、表やグラフにも反映される。
    """
    isin = (isin or "").strip().upper()
    assoc = (assoc or "").strip()
    key = (isin, assoc)
    if not force:
        cached = db.get_cached_series(isin, assoc, max_age_hours=_cache_ttl_hours(kind))
        if cached:
            if name and not cached.get("name"):
                cached["name"] = name
            # 前営業日にも届いていないキャッシュは、有効期限を待たずに取り直す
            # （新しい基準価額が公表されているのに反映されない、を防ぐ）。
            if not (_is_stale(cached, kind)
                    and (time.time() - _stale_recheck.get(key, 0)) > _STALE_RECHECK_SEC):
                return cached
            _stale_recheck[key] = time.time()
            try:
                fresh = (fund_data.get_stock_series(isin, name) if kind == "stock"
                         else fund_data.get_fund_series(isin, assoc, name)).to_dict()
            except Exception:
                return cached          # 取り直せなければ手持ちのキャッシュで表示を続ける
            db.set_cached_series(isin, assoc, fresh["name"], fresh)
            return fresh
        failed = _fail_cache.get(key)
        if failed and (time.time() - failed[0]) < _FAIL_TTL_SEC:
            stale = db.get_cached_series(isin, assoc, max_age_hours=_STALE_FALLBACK_HOURS)
            if stale:
                if name and not stale.get("name"):
                    stale["name"] = name
                return stale
            raise fund_data.FundDataError(failed[1])
    try:
        if kind == "stock":
            series = fund_data.get_stock_series(isin, name)
        else:
            series = fund_data.get_fund_series(isin, assoc, name)
    except fund_data.FundDataError as e:
        _fail_cache[key] = (time.time(), str(e))
        # 期限切れでも手元にデータがあれば、それで表示を続ける。
        # 株は有効期限を15分に縮めたので、一時的な取得失敗で値が消えないようにする。
        if not force:
            stale = db.get_cached_series(isin, assoc, max_age_hours=_STALE_FALLBACK_HOURS)
            if stale:
                if name and not stale.get("name"):
                    stale["name"] = name
                return stale
        raise
    _fail_cache.pop(key, None)
    d = series.to_dict()
    db.set_cached_series(isin, assoc, d["name"], d)
    return d


def _apply_range(series: dict, range_key: str):
    dates, nav, assets = series["dates"], series["nav"], series["net_assets"]
    n = len(dates)
    if range_key == "all" or n == 0:
        return dates, nav, assets
    days = {"3m": 91, "6m": 182, "1y": 365, "3y": 365 * 3, "5y": 365 * 5}.get(range_key, 365 * 3)
    last = dt.date.fromisoformat(dates[-1])
    cutoff = last - dt.timedelta(days=days)
    start = 0
    for i, d in enumerate(dates):
        if dt.date.fromisoformat(d) >= cutoff:
            start = i
            break
    return dates[start:], nav[start:], assets[start:]


def _nan_clean(seq):
    return [None if (v is None or (isinstance(v, float) and math.isnan(v))) else v for v in seq]


def _safe_num(v, default=0.0):
    """NaN/infを除いた数値を返す。NaNはJSONに出力できず、API応答全体が壊れて
    画面が「応答を返せませんでした」になるため、返す直前に必ず通す。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return default if (math.isnan(f) or math.isinf(f)) else f


def _downsample(seq, target=60):
    n = len(seq)
    if n <= target:
        return list(seq)
    step = n / target
    return [seq[min(int(i * step), n - 1)] for i in range(target)]


# ------------------------------------------------------------------ 画面
@app.route("/")
def index():
    return render_template("index.html", demo=DEMO_MODE, app_version=APP_VERSION)


# ブラウザ（とくにSafari）はページを開くたび、宣言していなくても
# /favicon.ico と /apple-touch-icon*.png を勝手に取りに来る。無いと404が並ぶので、
# ヘッダーと同じ📈のアイコンを返して黙らせる。
_ICON_SVG = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'>"
             "<text y='.9em' font-size='90'>\U0001F4C8</text></svg>")


@app.route("/favicon.ico")
@app.route("/apple-touch-icon.png")
@app.route("/apple-touch-icon-precomposed.png")
def site_icon():
    return Response(_ICON_SVG, mimetype="image/svg+xml")


def _plotly_stub_js(reason: str) -> str:
    """plotly を読み込めないときの代役。

    このJSが500で返ると <script> の読み込みが失敗し、グラフだけでなく
    画面全体が動かなくなる（銘柄一覧も設定も開けない）。代わりに
    「グラフだけ使えない」と伝える最小限の Plotly を返して、
    ほかの機能は使えるようにする。
    """
    msg = ("グラフの表示に必要な plotly を読み込めませんでした。\n"
           "アプリのフォルダで次を実行し、アプリを再起動してください：\n"
           "    ./.venv/bin/pip install plotly\n"
           f"（理由: {reason}）")
    return """(function () {
  var MSG = %s;
  function show(el) {
    var node = typeof el === "string" ? document.getElementById(el) : el;
    if (!node) return;
    node.textContent = MSG;
    node.style.whiteSpace = "pre-wrap";
    node.style.padding = "16px";
    node.style.color = "#a33";
  }
  function banner() {
    if (document.getElementById("plotly-missing")) return;
    var d = document.createElement("div");
    d.id = "plotly-missing";
    d.textContent = MSG;
    d.style.cssText = "white-space:pre-wrap;background:#fdecea;color:#a33;"
      + "padding:12px 16px;margin:0;font-size:13px;border-bottom:1px solid #f5c6cb";
    if (document.body) document.body.insertBefore(d, document.body.firstChild);
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", banner);
  } else {
    banner();
  }
  window.Plotly = {
    __missing: true,
    newPlot: function (el) { show(el); return Promise.resolve(); },
    react: function (el) { show(el); return Promise.resolve(); },
    relayout: function () { return Promise.resolve(); },
    purge: function () {},
    Plots: { resize: function () {} },
  };
  console.error(MSG);
})();
""" % json.dumps(msg, ensure_ascii=False)


@app.route("/vendor/plotly.min.js")
def plotly_js():
    try:
        from plotly.offline import get_plotlyjs
        return Response(get_plotlyjs(), mimetype="application/javascript")
    except Exception as e:                      # 未インストール・読み込み失敗
        app.logger.warning("plotly を読み込めません: %s: %s", type(e).__name__, e)
        return Response(_plotly_stub_js(f"{type(e).__name__}: {e}"),
                        mimetype="application/javascript")


# ------------------------------------------------------------------ 検索・カタログ
@app.route("/api/search")
def api_search():
    q = request.args.get("q", "")
    results = db.search_catalog(q, limit=30)
    # 売却済みの保有しか無い商品は「保有中」にしない（買い直しのときに紛らわしいため）
    active, sold_only = _watched_catalog_ids()
    for r in results:
        r["watched"] = r["id"] in active
        r["sold_out"] = r["id"] in sold_only
    return jsonify({"ok": True, "results": results})


@app.route("/api/catalog", methods=["POST"])
def api_catalog_add():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    query = (data.get("query") or "").strip()
    isin, assoc = parse_identifier(query)
    if not isin and not assoc:
        return jsonify({"ok": False, "error":
                        "協会コード（8桁）またはISIN（JP90…）を読み取れませんでした。"
                        "「協会コード」「ISIN」「ISIN,協会コード」のいずれかで入力してください。"}), 400
    try:
        row = db.add_catalog(name, isin or "", assoc or "", data.get("category", ""))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    # 追加と同時にウォッチリストへ入れる
    if data.get("watch", True):
        db.add_watch(row["id"], broker=(data.get("broker") or ""))
    return jsonify({"ok": True, "fund": row})


# ------------------------------------------------------------------ ウォッチリスト
@app.route("/api/watchlist", methods=["GET"])
def api_watchlist():
    return jsonify({"ok": True, "items": db.list_watchlist()})


@app.route("/api/watchlist", methods=["POST"])
def api_watchlist_add():
    data = request.get_json(silent=True) or {}
    catalog_id = data.get("catalog_id")
    if catalog_id is None:
        return jsonify({"ok": False, "error": "catalog_id が必要です。"}), 400
    if not db.get_catalog(int(catalog_id)):
        return jsonify({"ok": False, "error": "指定の投信が見つかりません。"}), 404
    # force=true は「すでに同じ商品を同じ証券会社で持っているが、
    # NISAと特定など別口座として分けて登録したい」場合に使う
    force = bool(data.get("force"))
    added = db.add_watch(int(catalog_id), broker=(data.get("broker") or ""), force=force)
    return jsonify({"ok": True, "added": added})


@app.route("/api/watchlist", methods=["DELETE"])
def api_watchlist_remove():
    data = request.get_json(silent=True) or {}
    watch_id = data.get("watch_id")
    if watch_id is None:
        return jsonify({"ok": False, "error": "watch_id が必要です。"}), 400
    db.remove_watch(int(watch_id))
    _set_cost_adjust(watch_id, 0)   # 取得金額の補正も一緒に捨てる（IDが使い回される）
    return jsonify({"ok": True})


def _holding_timeline(trades, current_units, current_invested=0.0, kind="fund"):
    """「その日の時点の口数と取得原価」を、いまの値から売買をさかのぼって作る。

    積立のように後から買い増した場合、いまの口数で過去を計算すると
    過去の評価額まで増えてしまう（3万円の積立が、買い増した翌日から
    過去に遡って6万円になる）。日付ごとの口数を使ってそれを防ぐ。

    取得原価も一緒に戻すのは、比率（評価額 ÷ 投資金額）を過去の日付で出すため。
    いまの投資金額で過去の評価額を割ると、売る前の口数が多かった期間の比率が
    跳ね上がってしまう（数百%の山になる）。

    さかのぼる向きで作るのは、売買の記録が一部しか無くても使えるようにするため。
    記録のある増減だけを反映し、最初の記録より前は「その時点のまま」とみなす
    （記録が1件も無ければ全期間いまの口数・投資金額＝従来どおり）。
    戻り値は ((最初の記録より前の口数, 原価), [(日付, 口数, 原価), ...])。
    """
    div = 1.0 if kind == "stock" else 10000.0
    rows = _trade_rows(trades)
    k = _cost_scale(rows, current_units, current_invested, div)
    u, c, items = _walk_back(rows, current_units, current_invested, div, k, collect=True)
    items.reverse()
    return (max(0.0, u), max(0.0, c)), items


def _trade_rows(trades):
    """売買の記録を、さかのぼる向き（新しい順）に並べた (日付, 売買, 口数, 単価, 手数料)。"""
    rows = []
    for t in sorted(trades or [], key=lambda x: ((x.get("date") or ""), x.get("id") or 0),
                    reverse=True):
        d = t.get("date") or ""
        n = float(t.get("units") or 0)
        if not d or n <= 0:
            continue
        rows.append((d, t.get("side"), n, float(t.get("price") or 0),
                     float(t.get("fee") or 0)))
    return rows


def _walk_back(rows, current_units, current_invested, div, k=1.0, collect=False):
    """いまの口数・取得原価から売買をさかのぼる。k は記録の購入額にかける縮小率。

    collect=True のとき、各売買の直後（＝その日）の状態も集める（新しい順）。
    縮小率を決める試算では collect=False・原価を0で止めずに最後まで通す
    （どれだけ足りないかを知るため）。
    """
    u = float(current_units or 0)
    c = float(current_invested or 0)
    items = [] if collect else None
    for d, side, n, p, fee in rows:
        if collect:
            items.append((d, max(0.0, u), max(0.0, c)))
        if side == "buy":
            u -= n
            c -= (n * p / div + fee) * k
        else:
            before = u + n
            # 売却は移動平均法で原価を按分するので、さかのぼるときは口数に比例して戻す。
            # 売り切っていて按分できないときは、その売買の単価で買っていたとみなす。
            c = c * (before / u) if u > 0 else c + (n * p / div) * k
            u = before
        u = max(0.0, u)
        if collect:
            c = max(0.0, c)
    return u, c, items


def _base_cost_target(base_u, current_units, current_invested):
    """記録を付け始める前から持っていた口数に、見合うだけの取得原価。

    記録に無い口数があるのに原価が0だと、その時期の比率が跳ね上がる
    （口数は多いのに分母がほぼ0）。いまの平均取得単価をあてて下限を置く。
    記録が口数をすべて説明できていれば0（＝従来どおり）。
    """
    if base_u <= 0 or not (current_units and current_units > 0):
        return 0.0
    return float(current_invested) * base_u / float(current_units)


def _cost_scale(rows, current_units, current_invested, div):
    """記録の購入額の合計が、いまの取得金額より多いときに、記録を縮める率を返す。

    分配金のうち元本払戻金（特別分配金）が出ると、口数はそのままで取得金額だけが
    下がる。毎月分配型・予想分配金提示型では普通に起きる。すると
    「記録の購入額の合計 ＞ いまの取得金額」になり、さかのぼったときに古い時期の
    原価だけが先に尽きて0に張り付く（口数は多いのに原価0）。その日の比率が
    評価額 ÷ ほぼ0 になり、グラフが数百〜数千%に跳ね上がる。

    記録の購入額を一律に縮めて、いちばん古い記録より前がちょうど0になるようにする。
    どの時期にいくら払い戻されたかは記録に無いため、期間全体へ按分する。
    """
    if not rows or not (current_invested and current_invested > 0):
        return 1.0
    base_u, c_end, _ = _walk_back(rows, current_units, current_invested, div, 1.0)
    target = _base_cost_target(base_u, current_units, current_invested)
    if c_end >= target - 0.5:
        return 1.0            # 記録と取得金額が合っている（従来どおり）
    # c_end は k について単調減少。target 以上に収まる最大の k を二分探索で求める。
    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2
        _u, c_mid, _ = _walk_back(rows, current_units, current_invested, div, mid)
        if c_mid < target:
            hi = mid
        else:
            lo = mid
    return lo


def _unit_gap(trades, current_units, kind="fund"):
    """売買の記録では説明できない口数（記録を付け始める前から持っていた分）。

    取引CSVは直近1年ぶんしか出ないことが多い。それより前から持っていた分は
    記録に無いので、さかのぼると「口数はあるのに取得原価が0」になり、
    その時期の比率が跳ね上がる。開始残高を1件入れれば直る。
    """
    div = 1.0 if kind == "stock" else 10000.0
    rows = _trade_rows(trades)
    if not rows or not (current_units and current_units > 0):
        return None
    base_u, _c, _ = _walk_back(rows, current_units, 0.0, div, 1.0)
    pct = base_u / float(current_units) * 100
    if pct < 1.0:          # 1%未満は端数。知らせても直しようがない
        return None
    return {"units": round(base_u), "pct": round(pct, 1), "first_trade": rows[-1][0]}


def _cost_gap(trades, current_units, current_invested, kind="fund"):
    """記録の購入額の合計が、いまの取得金額をどれだけ上回っているか。

    上回っていなければ None。上回っていれば、その差を返す（元本払戻金のぶん、
    または投資金額の入力が実際と違う）。
    """
    div = 1.0 if kind == "stock" else 10000.0
    rows = _trade_rows(trades)
    if not rows or not (current_invested and current_invested > 0):
        return None
    base_u, c_end, _ = _walk_back(rows, current_units, current_invested, div, 1.0)
    target = _base_cost_target(base_u, current_units, current_invested)
    # 100円に満たない差は端数（単価の丸め）。知らせても直しようがないので出さない。
    if c_end >= target - 100.0:
        return None
    # 記録に無い口数があるなら、足りないのは元本払戻金ではなく開始残高の取得金額。
    # そちらは _unit_gap が知らせるので、ここでは出さない（原因を取り違えさせない）。
    if _unit_gap(trades, current_units, kind):
        return None
    bought = sum(n * p / div + fee for _d, side, n, p, fee in rows if side == "buy")
    sold = sum(1 for _d, side, _n, _p, _f in rows if side == "sell")
    return {"short": round(-c_end), "bought": round(bought), "has_sell": sold > 0,
            "invested": round(float(current_invested)),
            "from": rows[-1][0], "to": rows[0][0]}


def _basis_series(timeline, dates, units, invested):
    """日付ごとの取得原価（比率の分母）。さかのぼった原価が壊れている日は補正する。

    売買の記録が足りない保有では、いまの投資金額から記録ぶんを引いてさかのぼると
    「口数は多いのに原価がほぼ0」という状態ができる（記録より前から持っていた分の
    買いが記録に無いため）。その日の比率が 評価額 ÷ ほぼ0 になり、グラフの縦軸が
    数十万%まで伸びて他の線が潰れる。

    口数に対して原価が極端に小さい日は、原価を戻しきれていないとみなし、
    「いまの1口あたり原価 × その日の口数」で代用する。
    """
    out, fixed = [], 0
    if not (units > 0 and invested > 0):
        # 口数か投資金額が未入力。比率は出せないので、さかのぼった値をそのまま返す。
        return [_basis_at(timeline, d) for d in dates], 0
    for d in dates:
        b = _basis_at(timeline, d)
        u_at = _units_at(timeline, d)
        if u_at <= 0:
            out.append(0.0)              # その日は持っていない（比率は出さない）
            continue
        est = invested * u_at / units    # いまの1口あたり原価で見積もった額
        # 1口あたりが現在の2%未満＝明らかに戻しきれていない。見積もりに差し替える。
        if b < est * 0.02:
            out.append(est)
            fixed += 1
        else:
            out.append(b)
    return out, fixed


def _units_at(timeline, date):
    """その日付の時点で持っていた口数。"""
    (base_u, _), items = timeline
    u = base_u
    for d, uu, _cc in items:
        if d <= date:
            u = uu
        else:
            break
    return u


def _basis_at(timeline, date):
    """その日付の時点の取得原価（投資金額）。売買の記録が無ければ、いまの投資金額のまま。"""
    (_, base_c), items = timeline
    c = base_c
    for d, _uu, cc in items:
        if d <= date:
            c = cc
        else:
            break
    return c


def _is_sold_out(pos, units):
    """全額売却済みか。買った記録があり、売り切って口数が残っていない状態を指す。

    口数が0でも「まだ入力していない」だけのことがあるため、取引履歴を根拠にする。
    （口数だけで判断すると、入力前の商品まで画面から消えてしまう）
    """
    return bool(pos and (pos.get("buy_amount") or 0) > 0
                and (pos.get("units") or 0) <= 0 and float(units or 0) <= 0)


def _watched_catalog_ids():
    """(いま持っている商品のカタログid, 売り切っただけの商品のカタログid) を返す。

    検索・ランキングの「追加済み」判定に使う。全額売却済みの保有しか無い商品は
    もう持っていないので「追加済み」にせず、買い直したときに再び追加できるようにする。
    """
    sold = _sold_out_ids()
    active, sold_only = set(), set()
    for w in db.list_watchlist():
        (sold_only if w["watch_id"] in sold else active).add(w["id"])
    return active, (sold_only - active)


def _sold_out_ids():
    """全額売却済みの保有IDの集合。銘柄一覧・価格推移から外すのに使う。"""
    by_watch = {}
    for t in db.list_trades():
        by_watch.setdefault(t["watch_id"], []).append(t)
    out = set()
    for it in db.list_watchlist():
        tr = by_watch.get(it["watch_id"])
        if not tr:
            continue
        pos = db.trade_position(tr, it.get("kind", "fund") or "fund")
        if _is_sold_out(pos, it.get("units")):
            out.add(it["watch_id"])
    return out


def _summarize_fund(row, range_key, force=False):
    """カタログ1件の現在の判定サマリを返す（一覧・ランキング共通）。"""
    summary = {
        "catalog_id": row["id"],
        "name": row["name"],
        "isin": row["isin"],
        # 画面から1銘柄ずつ価格を取り直す（/api/refresh-one）ために返す
        "assoc_code": row.get("assoc_code", "") or "",
        "category": row.get("category", ""),
        "asset_class": row.get("asset_class", "") or "",
        "kind": row.get("kind", "fund") or "fund",
    }
    try:
        series = load_series(row["isin"], row["assoc_code"], row["name"], force=force,
                             kind=row.get("kind", "fund") or "fund")
        dates, prices, _ = _apply_range(series, range_key)
        if len(prices) < 5:
            raise fund_data.FundDataError("データが不足しています")
        a = signal_mod.analyze(dates, prices)
        change = None
        if prices[0]:
            change = round((prices[-1] - prices[0]) / prices[0] * 100, 2)
        # 前日比（直近2営業日の変化率）。期間の騰落率とは別物なので分けて持つ。
        prev_change = None
        _valid = [p for p in prices if p]
        if len(_valid) >= 2 and _valid[-2]:
            prev_change = round((_valid[-1] - _valid[-2]) / _valid[-2] * 100, 2)
        # 時間軸別スコア（ポートフォリオ全体判定用・全履歴で計算）
        hz_full = signal_mod.analyze_horizons(series["dates"], series["nav"])
        hz = [{"key": h["key"], "ok": h["ok"], "score": h.get("score")} for h in hz_full]
        # 分配金/配当：協会CSVの分配金列（株はYahoo等の配当実績）から直近1年の実績を集計。
        # 利回り = 直近1年の分配金(1万口/1株あたり) ÷ 現在の基準価額/株価。
        latest = a.stats.get("latest_price")
        # 既存キャッシュにNaNが残っている場合もあるため _safe_num で必ず正規化する
        div_ttm = _safe_num(fund_data.ttm_dividend(series.get("dates"), series.get("dists")))
        _latest = _safe_num(latest)
        # 利回りは「これから1年の見込み」で出す。毎月決算型は直近3回×4（方針の変化に追いつく）
        div_annual, div_basis = fund_data.annual_dividend_estimate(series.get("dates"), series.get("dists"))
        div_annual = _safe_num(div_annual)
        div_yield = _safe_num(div_annual / _latest) if (_latest and div_annual) else 0.0
        summary.update({
            "ok": True,
            "verdict": a.verdict,
            "verdict_label": a.verdict_label,
            "score": a.score,
            "latest_price": latest,
            "latest_date": dates[-1],
            "div_ttm": round(div_ttm, 2),      # 直近1年の分配金（1万口/1株あたり・円）
            "div_annual": round(div_annual, 2),  # 利回りに使う年額の見込み（同上）
            "div_basis": div_basis,            # recent3=直近3回×4（毎月決算型）／ttm=直近1年
            "div_yield": round(div_yield, 5),  # 分配金利回り（実績・小数）
            "rsi": a.stats.get("rsi"),
            "deviation_pct": a.stats.get("deviation_pct"),
            "uptrend": (a.stats.get("sma_short") or 0) >= (a.stats.get("sma_long") or 0),
            "change_pct": change,          # 表示期間の騰落率（前日比ではない）
            "prev_change_pct": prev_change,  # 前日比
            "spark": _downsample([p for p in prices if p is not None], 60),
            "hz": hz,
        })
    except fund_data.FundDataError as e:
        summary.update({"ok": False, "error": str(e)})
    except Exception as e:  # 想定外エラーでも一覧全体を壊さず行単位で表示する
        summary.update({"ok": False, "error": f"{type(e).__name__}: {e}"})
    return summary


def _build_summaries(range_key, force=False):
    """ウォッチリスト各投信の判定サマリ一覧を作る（評価額・損益つき）。"""
    histories = db.get_all_amount_histories()
    trades_by_watch = {}
    for t in db.list_trades():
        trades_by_watch.setdefault(t["watch_id"], []).append(t)
    summaries = []
    for it in db.list_watchlist():
        s = _summarize_fund(it, range_key, force)
        s["watch_id"] = it["watch_id"]
        wid = it["watch_id"]
        # 正式なファンド名（catalog名）を表示。口座ニックネームは account に添える
        s["account"] = it.get("label") or ""
        units = float(it.get("units") or 0)
        s["invested"] = float(it.get("invested") or 0)
        s["sell_policy"] = it.get("sell_policy") or "full"
        s["broker"] = it.get("broker") or ""
        s["account_type"] = it.get("account_type") or "taxable"   # nisa=非課税 / taxable=特定
        s["dividend_mode"] = it.get("dividend_mode") or ""         # ''=自動 / receive / reinvest
        # 売買の記録があれば、平均取得単価と実現損益を添える（無ければ手入力のまま）
        _tr = trades_by_watch.get(wid)
        if _tr:
            _pos = db.trade_position(_tr, it.get("kind", "fund") or "fund")
            s["avg_price"] = _pos["avg_price"]
            s["realized"] = _pos["realized"]
            s["trade_count"] = _pos["count"]
            s["sold_out"] = _is_sold_out(_pos, it.get("units"))
        else:
            s["avg_price"] = None
            s["realized"] = 0
            s["trade_count"] = 0
            s["sold_out"] = False
        hist = histories.get(wid, {})

        stock = s.get("kind") == "stock"
        divisor = 1.0 if stock else 10000.0
        # 口数は画面で入力された値をそのまま使う（自動推定はしない）
        s["units"] = units

        # 評価額 = 現在価格 × 画面入力の口数（＝現在の評価額）。
        last_hist_date = max(hist.keys()) if hist else None
        if s.get("ok") and units > 0 and s.get("latest_price"):
            s["value"] = round(s["latest_price"] * units / divisor)
            # 当日の評価額をDBへ反映（記録期間より後の日付だけ追記＝過去の実額は壊さない）
            _persist_today_value(wid, s.get("latest_date"), s["value"])
        elif s.get("sold_out"):
            # 全額売却済み。口数0で履歴の最新額を出すと、売ったのに評価額が残り、
            # 総資産・資産配分・リバランスの売却候補にまで混ざってしまう。
            s["value"] = 0
        elif hist:
            s["value"] = round(hist[last_hist_date])     # 口数未入力/価格未取得なら履歴の最新で表示
        else:
            s["value"] = None

        inv = s["invested"]
        if s.get("value") is not None and inv > 0:
            s["pl"] = round(s["value"] - inv)
            s["pl_pct"] = round((s["value"] - inv) / inv * 100, 1)
        else:
            s["pl"] = None
            s["pl_pct"] = None
        summaries.append(s)
    return summaries


@app.route("/api/refresh-one")
def api_refresh_one():
    """1銘柄ぶんだけ価格を取り直す。

    「最新に更新」で全銘柄を1リクエストにまとめると、銘柄数 × 取得時間が積み上がって
    数十秒〜数分かかり、ブラウザが待ちきれずに接続を切る（iPadで「Load failed」）。
    画面から1銘柄ずつ呼べるようにして、1回のリクエストを短く保つ。

    直前に取り直したものは skipped=true で返す。途中で切れても押し直せば
    続きから更新できるようにするため（取得済みを何度も取りに行かない）。
    """
    isin = (request.args.get("isin") or "").strip()
    assoc = (request.args.get("assoc") or "").strip()
    name = request.args.get("name") or ""
    kind = request.args.get("kind") or "fund"
    if not isin and not assoc:
        return jsonify({"ok": False, "error": "isin か assoc_code が必要です。"}), 400
    if db.get_cached_series(isin, assoc, max_age_hours=_REFRESH_SKIP_MIN / 60.0):
        return jsonify({"ok": True, "skipped": True, "name": name})
    try:
        series = load_series(isin, assoc, name, force=True, kind=kind)
    except fund_data.FundDataError as e:
        # 1件の失敗で更新全体を止めないよう、エラーもHTTP 200で返す
        return jsonify({"ok": False, "name": name, "error": str(e)})
    dates = series.get("dates") or []
    return jsonify({"ok": True, "skipped": False, "name": series.get("name") or name,
                    "latest_date": dates[-1] if dates else None})


_REFRESH_SKIP_MIN = 10   # この分数以内に取り直した銘柄は、押し直しても取りに行かない


@app.route("/api/watchlist/analyze")
def api_watchlist_analyze():
    """ウォッチリスト各投信の判定サマリ＋保有全体（ポートフォリオ）の目安を返す。"""
    range_key = request.args.get("range", "1y")
    force = request.args.get("force") in ("1", "true", "yes")
    summaries = _build_summaries(range_key, force)
    portfolio = signal_mod.portfolio_advice(summaries)
    for s in summaries:
        s.pop("_w", None)  # portfolio_adviceが付ける内部ウェイトは返さない
    allocation = _build_allocation(summaries)
    return jsonify({"ok": True, "range": range_key, "items": summaries,
                    "portfolio": portfolio, "allocation": allocation,
                    "brokers": seed_funds.BROKERS})


def _build_allocation(summaries):
    """資産クラスごとの配分と、理想ポートフォリオとのリバランス指標を返す。"""
    ok_items = [s for s in summaries if s.get("ok")]
    if not ok_items:
        return None
    any_units = any((s.get("value") or 0) > 0 for s in ok_items)
    total = sum(s.get("value") or 0 for s in ok_items) if any_units else len(ok_items)

    by_class = {}
    for s in ok_items:
        cls = s.get("asset_class") or seed_funds.classify(s["name"], s.get("category", ""))
        w = (s.get("value") or 0) if any_units else 1
        by_class[cls] = by_class.get(cls, 0) + w

    targets = db.get_setting("targets", None) or dict(seed_funds.DEFAULT_TARGETS)
    classes = []
    for name, icon, color in seed_funds.ASSET_CLASSES:
        val = by_class.get(name, 0)
        share = (val / total * 100) if total else 0.0
        tgt = float(targets.get(name, 0))
        diff = share - tgt
        if abs(diff) <= 5:
            action, action_label = "ok", "✅ 適正"
        elif diff < 0:
            action, action_label = "buy", "⬆️ 買い足し"
        else:
            action, action_label = "reduce", "⬇️ 減らす"
        amount = round(abs(diff) / 100 * total) if (any_units and abs(diff) > 5) else None
        classes.append({
            "name": name, "icon": icon, "color": color,
            "value": round(val) if any_units else None,
            "share": round(share, 1), "target": tgt,
            "diff": round(diff, 1), "action": action,
            "action_label": action_label, "amount": amount,
        })
    # 分類がASSET_CLASSES以外になることは無い想定だが、あれば末尾に追加
    known = {c["name"] for c in classes}
    for cls, val in by_class.items():
        if cls not in known:
            share = (val / total * 100) if total else 0.0
            classes.append({"name": cls, "icon": "❓", "color": "#94a3b8",
                            "value": round(val) if any_units else None,
                            "share": round(share, 1), "target": 0,
                            "diff": round(share, 1), "action": "reduce",
                            "action_label": "⬇️ 減らす", "amount": None})
    plan = _build_rebalance_plan(summaries, classes, total, any_units)
    return {"ok": True, "weights_mode": "value" if any_units else "equal",
            "total_value": round(total) if any_units else None,
            "classes": classes, "targets": targets, "plan": plan,
            "presets": seed_funds.TARGET_PRESETS}


def _timing_score(s):
    """銘柄の現在のタイミングスコア（+=押し目/買い時, −=過熱/売り時）。"""
    scores = [h["score"] for h in (s.get("hz") or [])
              if h.get("ok") and h.get("key") in ("short", "mid") and h.get("score") is not None]
    if scores:
        return sum(scores) / len(scores)
    return s.get("score") or 0


def _long_score(s):
    """長期（1年〜）ホライズンのスコア。＋なら長期上昇トレンド＝値上がり予測。"""
    for h in (s.get("hz") or []):
        if h.get("key") == "long" and h.get("ok") and h.get("score") is not None:
            return h["score"]
    return None


PARTIAL_SELL_RATIO = 0.5  # 「一部売却可能」の売却上限（保有評価額に対する割合）


def _sell_eligibility(s):
    """売却可否の判定。(eligible, cap_ratio, exclude_reason) を返す。

    除外ルール（優先順）:
      1. 売却不可設定
      2. 長期上昇トレンド（値上がり予測）→ 無理に売らない
      3. 短中期が安値圏 → 今売ると損になりやすい
    """
    policy = s.get("sell_policy") or "full"
    if policy == "locked":
        return False, 0.0, "🔒 売却不可に設定されています"
    ls = _long_score(s)
    if ls is not None and ls >= 25:
        return False, 0.0, ("📈 長期上昇トレンド（値上がりが見込まれる形）のため、"
                            "無理に売却せず保有継続を推奨")
    if _timing_score(s) >= 20:
        return False, 0.0, "🔻 短中期が安値圏のため、今売ると損になりやすく見送り"
    cap = PARTIAL_SELL_RATIO if policy == "partial" else 1.0
    return True, cap, None


def _sell_timing(ts):
    if ts <= -15:
        return "good", "🟢 売り時（過熱・高値圏）"
    if ts >= 20:
        return "bad", "🔴 安値圏（今売ると損になりやすい）"
    return "neutral", "🟡 中立（売却可）"


def _buy_timing(ts):
    if ts >= 20:
        return "good", "🟢 買い時（押し目）"
    if ts <= -15:
        return "caution", "🟠 過熱圏（積立での購入向き）"
    return "neutral", "🟡 中立"


def _build_rebalance_plan(summaries, classes, total, any_units):
    """具体的な売買アドバイス：どれを売り、その資金でどれを買うか。

    売りはテクニカルで高値圏の銘柄を優先し、安値圏の銘柄は損失回避のため除外。
    売却候補が全て安値圏のクラスは「見送り」にする（無理にリバランスしない）。
    """
    if not any_units:
        return {"status": "no_units",
                "summary": "保有口数を入力すると、具体的な売買アドバイスを表示します。"}

    icon_of = {name: icon for name, icon, _ in seed_funds.ASSET_CLASSES}
    over = [c for c in classes if c["diff"] > 5]
    under = [c for c in classes if c["diff"] < -5]
    if not over and not under:
        return {"status": "none",
                "summary": "✅ リバランスの必要はありません。全クラスが目標との乖離±5pt以内です。"}

    ok_items = [s for s in summaries if s.get("ok") and (s.get("value") or 0) > 0]

    sells, deferred, excluded = [], [], []
    proceeds = 0.0
    policy_label = {"full": "○売却可", "partial": "△一部売却可（最大50%）", "locked": "✕売却不可"}
    for c in over:
        excess = c["diff"] / 100.0 * total
        funds = [s for s in ok_items
                 if (s.get("asset_class") or "") == c["name"]]
        funds.sort(key=_timing_score)  # 過熱（負のスコア）が先＝売り時から
        sellable = []
        for f in funds:
            eligible, cap, reason = _sell_eligibility(f)
            if eligible:
                sellable.append((f, cap))
            else:
                excluded.append({"name": f["name"], "cls": c["name"], "icon": c["icon"],
                                 "reason": reason})
        if not sellable:
            deferred.append({
                "cls": c["name"], "icon": c["icon"],
                "reason": (f"{c['name']}は目標より{c['diff']:+.1f}pt多めですが、"
                           "売却できる銘柄がありません（売却不可設定・値上がり予測・安値圏のため）。"
                           "無理に売らず、積立の配分変更や、条件が変わってからの売却がおすすめです。"),
            })
            continue
        remaining = excess
        for f, cap in sellable:
            if remaining <= total * 0.01:
                break
            max_amt = f["value"] * cap
            amt = min(remaining, max_amt)
            if amt < total * 0.01:
                continue
            ts = _timing_score(f)
            timing, timing_label = _sell_timing(ts)
            pol = f.get("sell_policy") or "full"
            sells.append({"name": f["name"], "cls": c["name"], "icon": c["icon"],
                          "amount": round(amt), "timing": timing,
                          "timing_label": timing_label,
                          "policy": pol,
                          "policy_label": policy_label.get(pol, "")})
            proceeds += amt
            remaining -= amt
        if remaining > total * 0.05:
            # 売却上限（一部売却など）で過剰分を売り切れない場合の注記
            deferred.append({
                "cls": c["name"], "icon": c["icon"],
                "reason": (f"{c['name']}は売却制限（一部売却可・売却不可・見送り銘柄）のため、"
                           f"過剰分のうち約 {round(remaining):,} 円は今回調整しきれません。"
                           "残りは積立配分での調整がおすすめです。"),
            })

    buys = []
    if under and proceeds > 0:
        shortfall_total = sum(-c["diff"] for c in under)
        for c in under:
            budget = proceeds * (-c["diff"]) / shortfall_total if shortfall_total else 0
            if budget < total * 0.01:
                continue
            cand = _buy_candidate_for_class(summaries, c["name"])
            buys.append({"name": cand["name"], "cls": c["name"], "icon": c["icon"],
                         "amount": round(budget),
                         "timing": cand["timing"], "timing_label": cand["timing_label"],
                         "in_watchlist": cand["in_watchlist"]})

    if sells:
        status = "partial" if deferred else "ok"
        summary = (f"🔁 以下の売買で目標配分に近づけられます"
                   f"（約 {round(proceeds):,} 円を移動）。")
        if deferred:
            summary += " 一部は売却制限・損失回避のため見送り/部分調整です。"
    elif deferred:
        status = "defer"
        summary = ("⏸ 配分の乖離はありますが、売却候補が「売却不可設定」「長期上昇トレンド"
                   "（値上がり予測）」「安値圏」のいずれかに該当するため、"
                   "損失回避の観点から今回のリバランスは見送りを推奨します。"
                   "無理に売らず、今後の積立配分（不足クラスを厚めに買う）での調整がおすすめです。")
        if under and any_units:
            add_names = "、".join(f"{icon_of.get(c['name'],'')}{c['name']}" for c in under)
            summary += f"（買い足すなら {add_names} が不足しています）"
    else:
        status = "none"
        summary = "✅ 大きな乖離はありません。リバランスの必要はありません。"

    return {"status": status, "summary": summary,
            "sells": sells, "buys": buys, "deferred": deferred,
            "excluded": excluded,
            "note": ("※ 取得単価が未登録のため、実際の損益ではなくテクニカルな高値圏/安値圏で"
                     "売り時・買い時を判断しています。「値上がり予測」は長期トレンドに基づく"
                     "機械的な判定で、将来を保証するものではありません。"
                     "税金・手数料・分配金は考慮していません。投資助言ではありません。")}


def _buy_candidate_for_class(summaries, cls_name):
    """不足クラスの購入候補：ウォッチリスト内 → 内蔵カタログの順で探す。"""
    in_watch = [s for s in summaries if s.get("ok")
                and (s.get("asset_class") or "") == cls_name]
    if in_watch:
        best = max(in_watch, key=_timing_score)
        timing, label = _buy_timing(_timing_score(best))
        return {"name": best["name"], "timing": timing, "timing_label": label,
                "in_watchlist": True}
    # ウォッチリストに無ければ内蔵カタログから提案（価格キャッシュがあれば買い時判定）
    rows = [r for r in db.search_catalog("", limit=500)
            if (r.get("asset_class") or "") == cls_name]
    for r in rows:
        cached = db.get_cached_series(r["isin"], r["assoc_code"], max_age_hours=24 * 7)
        if cached and len(cached.get("nav", [])) >= 90:
            hz = signal_mod.analyze_horizons(cached["dates"], cached["nav"])
            scores = [h["score"] for h in hz if h.get("ok") and h["key"] in ("short", "mid")]
            ts = sum(scores) / len(scores) if scores else 0
            timing, label = _buy_timing(ts)
            return {"name": r["name"], "timing": timing, "timing_label": label,
                    "in_watchlist": False}
    if rows:
        return {"name": rows[0]["name"], "timing": "unknown",
                "timing_label": "（一覧に追加すると買い時判定が出ます）",
                "in_watchlist": False}
    return {"name": f"{cls_name}クラスの投信（内蔵リストにありません）",
            "timing": "unknown", "timing_label": "", "in_watchlist": False}


@app.route("/api/targets", methods=["GET", "POST"])
def api_targets():
    """理想ポートフォリオ（クラス別目標%）の取得・保存。"""
    if request.method == "GET":
        t = db.get_setting("targets", None) or dict(seed_funds.DEFAULT_TARGETS)
        return jsonify({"ok": True, "targets": t,
                        "presets": seed_funds.TARGET_PRESETS})
    data = request.get_json(silent=True) or {}
    raw = data.get("targets") or {}
    targets = {}
    for name in seed_funds.ASSET_CLASS_NAMES:
        try:
            v = float(raw.get(name, 0))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": f"{name} の値が数値ではありません。"}), 400
        if v < 0 or v > 100:
            return jsonify({"ok": False, "error": f"{name} は0〜100で入力してください。"}), 400
        targets[name] = v
    total = sum(targets.values())
    if abs(total - 100) > 0.5:
        return jsonify({"ok": False,
                        "error": f"合計が100%になるようにしてください（現在 {total:.0f}%）。"}), 400
    db.set_setting("targets", targets)
    return jsonify({"ok": True, "targets": targets})


@app.route("/api/catalog/class", methods=["POST"])
def api_catalog_class():
    """商品の資産クラス（分類）を手動で変更する。"""
    data = request.get_json(silent=True) or {}
    catalog_id = data.get("catalog_id")
    asset_class = data.get("asset_class")
    if catalog_id is None or not asset_class:
        return jsonify({"ok": False, "error": "catalog_id と asset_class が必要です。"}), 400
    try:
        db.set_asset_class(int(catalog_id), asset_class)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, "asset_class": asset_class})


@app.route("/api/watchlist/broker", methods=["POST"])
def api_watchlist_broker():
    """保有先の証券会社を設定する（SBI証券 / 楽天証券 / 三菱UFJスマート証券 / 空=未設定）。
    watch_id は保有行（watchlist.id）。"""
    data = request.get_json(silent=True) or {}
    watch_id = data.get("watch_id")
    if watch_id is None:
        return jsonify({"ok": False, "error": "watch_id が必要です。"}), 400
    try:
        broker = db.set_broker(int(watch_id), data.get("broker") or "")
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, "broker": broker})


@app.route("/api/catalog/list")
def api_catalog_list():
    """内蔵＋登録済みの全商品を、資産クラス付き・追加済みフラグ付きで返す。
    ポートフォリオ画面の「プリセット商品を追加」一覧で使う。"""
    active, sold_only = _watched_catalog_ids()
    items = []
    for r in db.list_catalog():
        items.append({
            "id": r["id"], "name": r["name"], "isin": r["isin"],
            "category": r.get("category", ""),
            "asset_class": r.get("asset_class", "") or "",
            "kind": r.get("kind", "fund") or "fund",
            "watched": r["id"] in active,
            "sold_out": r["id"] in sold_only,
        })
    return jsonify({"ok": True, "items": items, "brokers": seed_funds.BROKERS})


@app.route("/api/watchlist/policy", methods=["POST"])
def api_watchlist_policy():
    """売却属性（full=売却可能 / partial=一部売却可能 / locked=売却不可）を設定する。"""
    data = request.get_json(silent=True) or {}
    watch_id = data.get("watch_id")
    policy = data.get("policy")
    if watch_id is None or policy not in db.SELL_POLICIES:
        return jsonify({"ok": False, "error": "watch_id と policy(full/partial/locked) が必要です。"}), 400
    db.set_sell_policy(int(watch_id), policy)
    return jsonify({"ok": True, "policy": policy})


@app.route("/api/watchlist/units", methods=["POST"])
def api_watchlist_units():
    """保有口数を登録する。

    record（日付・単価）が付いていれば、増減を「その日の売買」として記録する。
    口数の欄は日付を持たないため、そのまま変えると「昔からこの口数だった」ことに
    なり、金額の推移が過去に遡って書き換わる。売買として記録すると日付が入り、
    変更した日より前の評価額はそのまま残る。
    """
    data = request.get_json(silent=True) or {}
    watch_id = data.get("watch_id")
    if watch_id is None:
        return jsonify({"ok": False, "error": "watch_id が必要です。"}), 400
    try:
        units = float(data.get("units") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "口数は数値で入力してください。"}), 400
    if units < 0:
        return jsonify({"ok": False, "error": "口数は0以上で入力してください。"}), 400

    watch_id = int(watch_id)
    rec = data.get("record") or None
    it = db.get_watch(watch_id) or {}
    kind = it.get("kind") or "fund"
    try:
        prev = float(data.get("prev_units") if data.get("prev_units") is not None
                     else (it.get("units") or 0))
    except (TypeError, ValueError):
        prev = float(it.get("units") or 0)

    saved = db.set_units(watch_id, units)
    if not rec:
        return jsonify({"ok": True, "units": saved, "recorded": False})

    delta = units - prev
    if abs(delta) < 1e-9:
        return jsonify({"ok": True, "units": saved, "recorded": False,
                        "note": "口数が変わっていないため、売買は記録しませんでした。"})
    side = "buy" if delta > 0 else "sell"
    try:
        price = float(rec.get("price") or 0)
        fee = float(rec.get("fee") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "単価・手数料は数値で入力してください。"}), 400
    try:
        db.add_trade(watch_id, (rec.get("date") or "").strip(), side, abs(delta), price,
                     fee, (rec.get("note") or "口数の変更から記録").strip())
    except (ValueError, TypeError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400

    # 売買の記録だけで今の口数を説明できるなら、平均取得単価・取得原価も記録から計算し直す。
    # 説明できない（昔の購入が未記録）なら、入力された口数を尊重し、投資金額は差分だけ動かす。
    trades = db.list_trades(watch_id)
    pos = db.trade_position(trades, kind)
    if abs(pos["units"] - units) <= max(1.0, abs(units) * 0.01):
        db.set_units(watch_id, pos["units"])
        db.set_invested(watch_id, pos["cost"])
        synced = True
    else:
        div = 1.0 if kind == "stock" else 10000.0
        inv = float(it.get("invested") or 0)
        if side == "buy":
            inv += abs(delta) * price / div + fee
        elif prev > 0:
            inv = max(0.0, inv * (1 - min(1.0, abs(delta) / prev)))
        db.set_invested(watch_id, inv)
        synced = False
    cur = db.get_watch(watch_id) or {}
    return jsonify({"ok": True, "units": cur.get("units", saved), "recorded": True,
                    "side": side, "trade_units": abs(delta),
                    "invested": cur.get("invested"), "synced": synced})


@app.route("/api/watchlist/invested", methods=["POST"])
def api_watchlist_invested():
    """投資金額（元本）を登録する。watch_id は保有行（watchlist.id）。"""
    data = request.get_json(silent=True) or {}
    watch_id = data.get("watch_id")
    if watch_id is None:
        return jsonify({"ok": False, "error": "watch_id が必要です。"}), 400
    try:
        invested = float(data.get("invested") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "投資金額は数値で入力してください。"}), 400
    if invested < 0:
        return jsonify({"ok": False, "error": "投資金額は0以上で入力してください。"}), 400
    saved = db.set_invested(int(watch_id), invested)
    # 売買の記録がある保有で、記録の購入合計より少ない額を入れた場合は、その差を覚えておく。
    # 元本払戻金（特別分配金）で取得金額が下がったぶんで、記録には出てこない。
    # 覚えておかないと、次にCSVを取り込んだときに記録の合計で上書きされて元に戻ってしまう。
    adjusted = 0
    trades = db.list_trades(int(watch_id))
    if trades:
        pos = db.trade_position(trades, _watch_kind(watch_id))
        adjusted = round(max(0.0, float(pos["cost"]) - invested))
        _set_cost_adjust(watch_id, adjusted)
    return jsonify({"ok": True, "invested": saved, "cost_adjust": adjusted})


@app.route("/api/watchlist/label", methods=["POST"])
def api_watchlist_label():
    """保有ごとの表示名（口座名）を設定する。
    同じ商品を複数の口座（NISA成長枠・つみたて枠・特定など）で持つときの区別に使う。"""
    data = request.get_json(silent=True) or {}
    watch_id = data.get("watch_id")
    if watch_id is None:
        return jsonify({"ok": False, "error": "watch_id が必要です。"}), 400
    saved = db.set_label(int(watch_id), data.get("label") or "")
    return jsonify({"ok": True, "label": saved})


@app.route("/api/watchlist/account", methods=["POST"])
def api_watchlist_account():
    """口座種別を設定する（nisa=非課税 / taxable=特定・課税）。"""
    data = request.get_json(silent=True) or {}
    watch_id = data.get("watch_id")
    if watch_id is None:
        return jsonify({"ok": False, "error": "watch_id が必要です。"}), 400
    saved = db.set_account_type(int(watch_id), data.get("account_type") or "taxable")
    return jsonify({"ok": True, "account_type": saved})


# ------------------------------------------------------------------ 売買の記録
def _watch_kind(watch_id):
    """保有が投信か株かを返す（金額換算の分母が違うため）。"""
    it = db.get_watch(int(watch_id))
    return (it.get("kind") or "fund") if it else "fund"


def _add_watch_returning_id(catalog_id, broker="", account_type=""):
    """商品を一覧（ウォッチリスト）へ追加し、その保有IDを返す。

    すでに同じ商品×同じ証券会社で持っている場合は、その保有IDを返す。ただし
    口座区分（特定/NISA）を指定していて、一致する保有が無いときは別の保有として
    追加する。NISAと特定は中身も税の扱いも別なので、同じ行にまとめると
    どちらの口数・投資金額も正しくなくなる。
    db.add_watch は追加できたかの真偽値を返す（画面が使っている）ので、
    IDが必要なここでは追加後に引き当てる。"""
    if not db.get_catalog(int(catalog_id)):
        return None

    def same_rows():
        return [it for it in db.list_watchlist() if it["id"] == int(catalog_id)]

    def same_broker():
        return [it for it in same_rows() if (it.get("broker") or "") == (broker or "")]

    if account_type:
        hit = [it for it in same_broker()
               if (it.get("account_type") or "taxable") == account_type]
        if hit:
            return hit[0]["watch_id"]
        before = {it["watch_id"] for it in same_rows()}
        db.add_watch(int(catalog_id), broker=broker, force=True)   # 別口座として追加
        new = [it for it in same_rows() if it["watch_id"] not in before]
        if new:
            db.set_account_type(new[0]["watch_id"], account_type)
            return new[0]["watch_id"]

    db.add_watch(int(catalog_id), broker=broker)
    hit = same_broker()
    if hit:
        return hit[0]["watch_id"]
    # 証券会社が一致する行が無ければ、同じ商品の保有から最も新しいものを使う
    same = same_rows()
    return same[-1]["watch_id"] if same else None


_OPENING_NOTE = "開始残高（記録を付け始める前から持っていた分）"


def _ensure_opening_trade(watch_id, before_date):
    """記録を付け始める前から持っていた分を「開始残高」として1件残す。

    保有口数は、売買の記録が1件でもあると記録から計算し直す。そのため、手で入力した
    口数しか無い保有に最初の1件を記録すると、それまでの保有が消えて新しい1件だけの
    数になってしまう（100株買ったら総株数が100株になる）。先に現在の保有を
    「開始残高」として記録しておけば、足し算になる。
    """
    watch_id = int(watch_id)
    if db.list_trades(watch_id):
        return None                     # すでに記録がある＝計算の土台はそろっている
    it = db.get_watch(watch_id)
    if not it:
        return None
    units = float(it.get("units") or 0)
    if units <= 0:
        return None                     # 持っていないなら残すものが無い
    invested = float(it.get("invested") or 0)
    # 1口（1株）あたりの単価に直す。投信は1万口あたりの基準価額で記録している。
    div = 1.0 if (it.get("kind") or "fund") == "stock" else 10000.0
    price = (invested * div / units) if invested > 0 else 0.0
    # 日付は、新しい記録より前で、かつ一覧に追加した日より後にならないようにする
    try:
        d = dt.date.fromisoformat(str(before_date)[:10]) - dt.timedelta(days=1)
    except ValueError:
        d = dt.date.today() - dt.timedelta(days=1)
    added = str(it.get("added_at") or "")[:10]
    try:
        if added and dt.date.fromisoformat(added) < d:
            d = dt.date.fromisoformat(added)
    except ValueError:
        pass
    db.add_trade(watch_id, d.isoformat(), "buy", units, price, 0, _OPENING_NOTE)
    return {"units": units, "invested": invested, "date": d.isoformat()}


_COST_ADJ_KEY = "cost_adjust"      # 保有ID → 取得金額の引き下げ額（元本払戻金のぶん）


def _cost_adjust(watch_id=None):
    """元本払戻金（特別分配金）などで、記録の購入合計より取得金額が下がっているぶん。

    毎月分配型・予想分配金提示型では、分配金の一部が元本払戻金になり、口数は
    そのままで取得金額だけが下がる。これは売買の記録には出てこないので、
    記録から計算した取得原価をそのまま使うと実際より高くなる。
    利用者が証券会社の取得金額を入力したときの差を覚えておき、
    CSVを取り込み直しても上書きで消えないようにする。
    """
    adj = db.get_setting(_COST_ADJ_KEY, {}) or {}
    if not isinstance(adj, dict):
        adj = {}
    if watch_id is None:
        return adj
    try:
        return max(0.0, float(adj.get(str(int(watch_id))) or 0))
    except (TypeError, ValueError):
        return 0.0


def _set_cost_adjust(watch_id, amount):
    adj = _cost_adjust()
    key = str(int(watch_id))
    if amount and amount > 0.5:
        adj[key] = round(float(amount))
    else:
        adj.pop(key, None)
    db.set_setting(_COST_ADJ_KEY, adj)


def _sync_position_from_trades(watch_id, kind=None):
    """売買の記録から保有口数と投資金額（取得原価）を計算し、保有へ反映する。
    記録が1件も無い保有は手入力のままにする（自動で0にしない）。
    元本払戻金のぶん（利用者が入力した取得金額との差）は引いたまま保つ。"""
    trades = db.list_trades(int(watch_id))
    if not trades:
        return None
    pos = db.trade_position(trades, kind or _watch_kind(watch_id))
    db.set_units(int(watch_id), pos["units"])
    cost = max(0.0, float(pos["cost"]) - _cost_adjust(watch_id))
    db.set_invested(int(watch_id), cost)
    pos = dict(pos)
    pos["cost"] = round(cost)
    return pos


@app.route("/api/amounts")
def api_amounts():
    """ある保有の「取り込んだ評価額」と「基準価額 × その日の口数」を並べて返す。

    取り込み時に別の口座とまざっていると、口数と合わない金額が記録に残り、
    グラフの比率が跳ね上がる。どの期間が合っていないかを目で確かめられるようにする。
    """
    watch_id = request.args.get("watch_id")
    if watch_id is None:
        return jsonify({"ok": False, "error": "watch_id が必要です。"}), 400
    it = db.get_watch(int(watch_id))
    if not it:
        return jsonify({"ok": False, "error": "保有が見つかりません。"}), 404
    kind = it.get("kind") or "fund"
    div = 1.0 if kind == "stock" else 10000.0
    recorded = db.get_amount_history(int(watch_id))
    tl = _holding_timeline(db.list_trades(int(watch_id)),
                           float(it.get("units") or 0), float(it.get("invested") or 0), kind)
    prices = {}
    try:
        series = load_series(it.get("isin"), it.get("assoc_code"), it.get("name"), kind=kind)
        # 価格の列は "nav"（基準価額／株価）。"prices" ではない。
        prices = {d: p for d, p in zip(series.get("dates") or [], series.get("nav") or [])}
    except Exception:
        pass
    rows, odd = [], 0
    for d in sorted(recorded):
        u = _units_at(tl, d)
        p = prices.get(d)
        calc = round(p * u / div) if (p is not None and u > 0) else None
        # 2倍以上ずれている日は「合っていない」とみなす（値動きでは起きない差）
        bad = bool(calc and calc > 0 and (recorded[d] / calc >= 2 or recorded[d] / calc <= 0.5))
        if bad:
            odd += 1
        rows.append({"date": d, "recorded": round(recorded[d]), "calculated": calc,
                     "units": round(u), "bad": bad})
    # 基準価額が1日も取れなければ「ずれは無い」とは言えない。比べられなかったと伝える。
    compared = sum(1 for r in rows if r["calculated"] is not None)
    return jsonify({"ok": True, "watch_id": int(watch_id), "kind": kind,
                    "rows": rows, "odd": odd, "compared": compared,
                    "name": it.get("name") or "", "units": round(float(it.get("units") or 0))})


@app.route("/api/amounts", methods=["DELETE"])
def api_amounts_delete():
    """ある保有の、指定した期間の評価額の記録を消す（基準価額×口数で計算し直させる）。"""
    data = request.get_json(silent=True) or {}
    watch_id = data.get("watch_id")
    d_from = (data.get("from") or "").strip()
    d_to = (data.get("to") or "").strip()
    if watch_id is None:
        return jsonify({"ok": False, "error": "watch_id が必要です。"}), 400
    for d in (d_from, d_to):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
            return jsonify({"ok": False, "error": "日付は YYYY-MM-DD の形式で指定してください。"}), 400
    if d_from > d_to:
        return jsonify({"ok": False, "error": "開始日は終了日より前にしてください。"}), 400
    n = db.delete_amounts(int(watch_id), d_from, d_to)
    return jsonify({"ok": True, "deleted": n})


@app.route("/api/trades")
def api_trades():
    """ある保有の売買の記録と、そこから計算した平均取得単価・実現損益を返す。
    手数料の入力を省けるよう、既定の手数料率と直近の手数料も返す。"""
    watch_id = request.args.get("watch_id")
    if watch_id is None:
        return jsonify({"ok": False, "error": "watch_id が必要です。"}), 400
    it = db.get_watch(int(watch_id))
    kind = (it.get("kind") or "fund") if it else "fund"
    trades = db.list_trades(int(watch_id))
    last_fee = trades[-1].get("fee") if trades else 0
    return jsonify({"ok": True, "watch_id": int(watch_id), "kind": kind,
                    "fee_rate": (it.get("fee_rate") or 0) if it else 0,
                    "last_fee": round(float(last_fee or 0)),
                    "trades": trades, "position": db.trade_position(trades, kind)})


@app.route("/api/trades/opening", methods=["POST"])
def api_trades_opening():
    """記録を付け始める前から持っていた分を「開始残高」として1件記録する。

    保有を超える売却が記録にあると、その売却は計算で無視され、保有数が実態より
    少なく出る（売却400株・200株の後に100株買うと、総株数が100株になる）。
    不足分を開始残高として入れれば、以降は正しく積み上がる。
    """
    data = request.get_json(silent=True) or {}
    watch_id = data.get("watch_id")
    if watch_id is None:
        return jsonify({"ok": False, "error": "watch_id が必要です。"}), 400
    try:
        units = float(data.get("units") or 0)
        price = float(data.get("price") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "数値を入力してください。"}), 400
    if units <= 0:
        return jsonify({"ok": False, "error": "開始残高の数量を入力してください。"}), 400
    wid = int(watch_id)
    trades = db.list_trades(wid)
    # すでに開始残高があれば入れ替える。最初の1件を記録したときに自動で入れた開始残高が
    # 足りないこともある（その時点の口数しか分からないため）ので、直せるようにしておく。
    old = [t for t in trades if _OPENING_NOTE in (t.get("note") or "")]
    for t in old:
        db.delete_trade(int(t["id"]))
    trades = [t for t in trades if t not in old]
    # いちばん古い記録より前の日付にする（これより後だと売却に間に合わない）
    dates = sorted(str(t.get("date") or "") for t in trades if t.get("date"))
    try:
        d = dt.date.fromisoformat(dates[0][:10]) - dt.timedelta(days=1)
    except (IndexError, ValueError):
        d = dt.date.today() - dt.timedelta(days=1)
    db.add_trade(wid, d.isoformat(), "buy", units, price, 0, _OPENING_NOTE)
    pos = _sync_position_from_trades(wid)
    return jsonify({"ok": True, "position": pos, "date": d.isoformat(),
                    "replaced": bool(old)})


@app.route("/api/watchlist/fee-rate", methods=["POST"])
def api_watchlist_fee_rate():
    """売買手数料の既定値（率%）を設定する。0なら自動計算しない。"""
    data = request.get_json(silent=True) or {}
    watch_id = data.get("watch_id")
    if watch_id is None:
        return jsonify({"ok": False, "error": "watch_id が必要です。"}), 400
    try:
        saved = db.set_fee_rate(int(watch_id), data.get("fee_rate"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "手数料率は数値で入力してください。"}), 400
    return jsonify({"ok": True, "fee_rate": saved})


@app.route("/api/trades", methods=["POST"])
def api_trades_add():
    """売買を1件記録し、保有の口数・投資金額へ反映する。"""
    data = request.get_json(silent=True) or {}
    watch_id = data.get("watch_id")
    if watch_id is None:
        return jsonify({"ok": False, "error": "watch_id が必要です。"}), 400
    # 最初の1件を記録する前に、いまの保有を「開始残高」として残しておく。
    # そうしないと、これまでの保有が消えて今回の1件だけの数になってしまう。
    opening = _ensure_opening_trade(watch_id, data.get("date") or "")
    try:
        db.add_trade(int(watch_id), data.get("date") or "", data.get("side") or "buy",
                     data.get("units"), data.get("price"),
                     data.get("fee") or 0, data.get("note") or "")
    except (ValueError, TypeError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    pos = _sync_position_from_trades(watch_id)
    return jsonify({"ok": True, "position": pos, "opening": opening})


@app.route("/api/trades/import-preview", methods=["POST"])
def api_trades_import_preview():
    """証券会社の取引履歴CSVを解析し、取り込む内容を確認用に返す。
    どの保有に結び付けるかは商品名で自動判定し、絞れないものは画面で選んでもらう。"""
    # ファイル選択が使えない・アップロードが進まない環境のために、CSVの中身を
    # 貼り付ける経路も受け付ける。貼り付けは JSON で受けるので、ファイル送信
    # （multipart）が通らない場合でも取り込める。
    body = request.get_json(silent=True) or {}
    pasted = (body.get("text") or request.form.get("text") or "").strip()
    # 画面で読み込んだファイルの中身（base64）。ファイル送信（multipart）を使わず
    # JSONで送る経路。ブラウザ側でファイルを読んでから送るので、読み込めない場合に
    # 「送信中のまま止まる」のではなく、画面に理由を出せる。
    b64 = (body.get("b64") or "").strip()
    raw_b64 = b""
    if b64:
        try:
            raw_b64 = base64.b64decode(b64, validate=False)
        except (ValueError, binascii.Error):
            return jsonify({"ok": False, "error": "ファイルの中身を読み取れませんでした。"}), 400
    f = request.files.get("file")
    if f is None and not pasted and not raw_b64:
        return jsonify({"ok": False, "error": "CSVファイルを選ぶか、CSVの中身を貼り付けてください。"}), 400
    # 列の対応づけを画面で指定された場合はそれを使う（証券会社ごとの列名の違いに対応）
    mapping = body.get("mapping") if isinstance(body.get("mapping"), dict) else None
    raw_map = request.form.get("mapping")
    if mapping is None and raw_map:
        try:
            mapping = json.loads(raw_map)
        except json.JSONDecodeError:
            mapping = None

    raw = f.read() if f is not None else raw_b64
    try:
        parsed = (broker_import.parse_text(pasted, mapping) if (not raw and pasted)
                  else broker_import.parse(raw, mapping))
    except Exception as e:                      # noqa: BLE001 想定外のCSVでも画面に理由を返す
        traceback.print_exc()
        return jsonify({"ok": False,
                        "error": f"CSVを読み取れませんでした（{type(e).__name__}: {e}）。"
                                 "ターミナルの表示もあわせて確認してください。"}), 200
    if not parsed.get("ok"):
        return jsonify(parsed), 400

    saved_maps = db.get_setting("csv_mappings", {}) or {}
    sig = broker_import.header_signature(parsed.get("header"))
    if parsed.get("needs_mapping"):
        # 以前に同じ形式のCSVで指定した対応づけがあれば、それを使って読み直す
        if not mapping and sig and sig in saved_maps:
            retry = (broker_import.parse_text(pasted, saved_maps[sig]) if (not raw and pasted)
                     else broker_import.parse(raw, saved_maps[sig]))
            if retry.get("ok") and not retry.get("needs_mapping"):
                parsed = retry
        if parsed.get("needs_mapping"):
            return jsonify(parsed)      # それでも決まらなければ画面で選んでもらう
    # 手動で指定して読めた場合は、その対応づけを覚えて次回から自動で使う
    if mapping and sig and parsed.get("rows"):
        saved_maps[sig] = {k: v for k, v in (parsed.get("columns") or {}).items()}
        db.set_setting("csv_mappings", saved_maps)
        parsed["mapping_saved"] = True

    holdings = db.list_watchlist()
    matches = broker_import.match_holdings(parsed["rows"], holdings, parsed.get("broker", ""))
    # 保有に無い商品は、登録済みカタログから「一覧に追加して取り込む」候補を出す
    catalog = db.list_catalog()
    watched_ids = {h["id"] for h in holdings}
    suggests = broker_import.suggest_catalog(parsed["rows"], catalog, watched_ids)
    existing = {(t["watch_id"], t["date"], t["side"], round(float(t["units"]), 4),
                 round(float(t["price"]), 4)) for t in db.list_trades()}

    # 商品ごとにまとめて返す（画面では商品単位で対応づけを確認・変更する）
    groups = {}
    for r in parsed["rows"]:
        # 同じ商品でも口座区分（特定/NISA）が違えば別の保有に取り込む
        key = broker_import.group_key(r)
        name_key = broker_import.normalize_name(r["name"])
        g = groups.setdefault(key, {
            "key": key, "name": r["name"], "count": 0, "buy": 0, "sell": 0,
            "first": r["date"], "last": r["date"], "duplicates": 0,
            "watch_id": matches.get(key, {}).get("watch_id"),
            "how": matches.get(key, {}).get("how"),
            # 保有に無い場合の「追加候補」（カタログのid）と、候補の並び順（似ている順）
            "catalog_id": (None if matches.get(key, {}).get("watch_id")
                           else suggests.get(name_key, {}).get("catalog_id")),
            "catalog_order": suggests.get(name_key, {}).get("order", []),
            "account_type": r["account_type"], "dividend_mode": r["dividend_mode"],
        })
        g["count"] += 1
        g[r["side"]] += 1
        g["first"] = min(g["first"], r["date"])
        g["last"] = max(g["last"], r["date"])
        if g["watch_id"] and (g["watch_id"], r["date"], r["side"],
                              round(r["units"], 4), round(r["price"], 4)) in existing:
            g["duplicates"] += 1

    return jsonify({
        "ok": True, "broker": parsed.get("broker", ""),
        "groups": sorted(groups.values(), key=lambda g: -g["count"]),
        "rows": parsed["rows"], "skipped": parsed.get("skipped", []),
        "mapping_saved": bool(parsed.get("mapping_saved")),
        "holdings": [{"watch_id": h["watch_id"], "name": h.get("name") or "",
                      "label": h.get("label") or "", "broker": h.get("broker") or "",
                      "account_type": h.get("account_type") or "taxable",
                      "kind": h.get("kind") or "fund"} for h in holdings],
        # 一覧に無い商品を、その場で追加して取り込むための候補
        "catalog": [{"catalog_id": c["id"], "name": c.get("name") or "",
                     "kind": c.get("kind") or "fund"}
                    for c in catalog if c["id"] not in watched_ids],
    })


@app.route("/api/trades/import", methods=["POST"])
def api_trades_import():
    """確認済みの対応づけで取引履歴を取り込む。同じ内容の記録は重複登録しない。"""
    data = request.get_json(force=True, silent=True) or {}
    rows = data.get("rows") or []
    mapping = data.get("mapping") or {}     # {正規化名: watch_id}
    if not rows:
        return jsonify({"ok": False, "error": "取り込む取引がありません。"}), 400

    existing = {(t["watch_id"], t["date"], t["side"], round(float(t["units"]), 4),
                 round(float(t["price"]), 4)) for t in db.list_trades()}
    broker = (data.get("broker") or "").strip()
    added = skipped = dup = 0
    created = 0
    opened = 0            # 開始残高を足した保有の数（画面に出して気づけるようにする）
    touched = set()
    resolved = {}          # 対応づけの解決結果（"c:12" の追加は1回だけ行う）

    def resolve(value, acct=""):
        """対応づけの値を watch_id に変換する。
        "c:<catalog_id>" は「一覧に追加してから取り込む」指定。
        同じ商品でも口座区分が違えば別の保有になるので、口座区分も鍵に含める。"""
        ckey = (str(value), acct)
        if ckey in resolved:
            return resolved[ckey]
        wid = None
        s = str(value)
        if s.startswith("c:"):
            try:
                wid = _add_watch_returning_id(int(s[2:]), broker, acct)
            except (ValueError, TypeError):
                wid = None
        else:
            try:
                wid = int(value)
            except (ValueError, TypeError):
                wid = None
        resolved[ckey] = wid
        return wid

    for r in rows:
        key = broker_import.group_key(r)
        raw_target = mapping.get(key)
        if not raw_target:
            skipped += 1
            continue
        wid = resolve(raw_target, r.get("account_type") or "")
        if not wid:
            skipped += 1
            continue
        if str(raw_target).startswith("c:") and wid not in touched:
            created += 1
        sig = (wid, r.get("date"), r.get("side"),
               round(float(r.get("units") or 0), 4), round(float(r.get("price") or 0), 4))
        if sig in existing:
            dup += 1
            continue
        try:
            # この保有に記録が1件も無ければ、いまの保有を先に開始残高として残す
            if _ensure_opening_trade(wid, r.get("date")):
                opened += 1
            db.add_trade(wid, r.get("date"), r.get("side"), r.get("units"), r.get("price"),
                         r.get("fee") or 0, r.get("note") or "")
        except (ValueError, TypeError):
            skipped += 1
            continue
        existing.add(sig)
        touched.add(wid)
        added += 1
    # 取り込んだ保有の口数・投資金額を売買の記録から計算し直す
    for wid in touched:
        _sync_position_from_trades(wid)
    return jsonify({"ok": True, "added": added, "duplicates": dup, "skipped": skipped,
                    "holdings": len(touched), "created": created, "opened": opened})


@app.route("/api/trades", methods=["DELETE"])
def api_trades_delete():
    """売買の記録を1件削除し、保有の口数・投資金額へ反映する。"""
    data = request.get_json(silent=True) or {}
    trade_id, watch_id = data.get("trade_id"), data.get("watch_id")
    if trade_id is None or watch_id is None:
        return jsonify({"ok": False, "error": "trade_id と watch_id が必要です。"}), 400
    db.delete_trade(int(trade_id))
    pos = _sync_position_from_trades(watch_id)
    return jsonify({"ok": True, "position": pos})


# 取引履歴（Excel実額）の最終日。これより後の日付だけ当日更新で追記する
_RECORDED_MAX_DATE = db.recorded_max_date()


def _persist_today_value(watch_id, date, value):
    """当日（記録期間より後）の評価額を amount_history に追記/更新する。
    記録済みの実額（〜7/22）は書き換えない。書き込んだら True を返す。"""
    if not date or value is None:
        return False
    if _RECORDED_MAX_DATE and date <= _RECORDED_MAX_DATE:
        return False
    try:
        db.upsert_amount(int(watch_id), date, float(value))
        return True
    except Exception:
        return False


def _latest_valid(dates, values):
    """末尾から見て最初の (日付, 値)（値がNoneでないもの）を返す。無ければ (None, None)。"""
    for d, v in zip(reversed(dates or []), reversed(values or [])):
        if v is not None:
            return d, v
    return None, None


def _startup_price_refresh():
    """起動時に保有投信・株の最新価格を一度だけ「強制取得」して内部DBのキャッシュを更新し、
    当日分（記録期間より後の最新基準価額×口数）を amount_history へ反映する。

    通常アクセスは12時間キャッシュを使うため、当日新しく公開された基準価額が
    取り込まれないことがある。起動時に force 取得することで、表・グラフ・評価額を
    最新の公開データに更新する。ネットワーク取得はバックグラウンドで行い、サーバ起動を
    ブロックしない（失敗しても既存キャッシュで動作を続ける）。"""
    updated = 0
    for it in db.list_watchlist():
        isin = (it.get("isin") or "").strip()
        assoc = (it.get("assoc_code") or "").strip()
        if not isin and not assoc:
            continue
        kind = it.get("kind", "fund") or "fund"
        try:
            series = load_series(isin, assoc, it.get("name", ""), force=True, kind=kind)
        except Exception:
            continue   # 取得失敗は既存キャッシュのまま（force取得でDBキャッシュを更新済み）
        units = float(it.get("units") or 0)
        if units <= 0:
            continue
        d, p = _latest_valid(series.get("dates"), series.get("nav"))
        if d is None:
            continue
        factor = units / (10000.0 if kind != "stock" else 1.0)
        if _persist_today_value(it["watch_id"], d, round(p * factor)):
            updated += 1
    if updated:
        print(f"起動時の価格更新: {updated} 件の当日評価額を反映しました。")


@app.route("/api/actual-history")
def api_actual_history():
    """取引履歴（実額）ポートフォリオの日次推移を返す。
    - holdings: 各保有の {name, broker, asset_class, invested, dates[], amount[], ratio[]}
      ratio = 評価額 ÷ 投資金額 ×100（投資金額0の保有は ratio=null）
    - dates: 全保有の日付の和集合（古い順）
    - totals: 日付ごとの合計評価額と、合計に対する比率
    - skipped: 評価額の履歴が無くグラフ・表に出せない保有と、その理由
    """
    range_key = request.args.get("range", "1y")
    force = request.args.get("force") in ("1", "true", "yes")
    watch = db.list_watchlist()
    histories = db.get_all_amount_histories()
    trades_by_watch = {}
    for t in db.list_trades():
        trades_by_watch.setdefault(t["watch_id"], []).append(t)
    # 全額売却済みの保有はグラフ・表から外す（もう持っていないため）。
    # 実現損益は残るので、件数と合計を別に返して画面で知らせる。
    sold_ids = _sold_out_ids()
    sold_out = []
    if sold_ids:
        by_watch = {}
        for t in db.list_trades():
            by_watch.setdefault(t["watch_id"], []).append(t)
        for it in watch:
            if it["watch_id"] not in sold_ids:
                continue
            pos = db.trade_position(by_watch.get(it["watch_id"]) or [],
                                    it.get("kind", "fund") or "fund")
            sold_out.append({"watch_id": it["watch_id"], "name": it.get("name") or "",
                             "broker": it.get("broker") or "",
                             "realized": pos["realized"], "sell_amount": pos["sell_amount"]})
        watch = [it for it in watch if it["watch_id"] not in sold_ids]

    # 評価額の履歴がある保有を対象にする
    holdings = [it for it in watch if histories.get(it["watch_id"])]
    # 履歴が無く表示できない保有は、理由を添えて画面に知らせる（黙って消さない）
    skipped = []
    for it in watch:
        if histories.get(it["watch_id"]):
            continue
        units = float(it.get("units") or 0)
        invested = float(it.get("invested") or 0)
        reasons = []
        if units <= 0:
            reasons.append("口数が未入力")
        if invested <= 0:
            reasons.append("投資金額が未入力")
        if not reasons:
            reasons.append("評価額の履歴がまだありません")
        skipped.append({"watch_id": it["watch_id"], "name": it.get("name") or "",
                        "broker": it.get("broker") or "", "reasons": reasons,
                        "need_units": units <= 0, "need_invested": invested <= 0})

    excel_dates = set()          # 実額の記録がある日付（表・合計に使う）
    result = []
    mismatch = []                # 口数から計算した評価額と、記録されている実額が食い違う保有
    for it in holdings:
        excel = histories[it["watch_id"]]
        excel_dates.update(excel.keys())
        inv = float(it.get("invested") or 0)
        units = float(it.get("units") or 0)
        merged = {d: round(a) for d, a in excel.items()}   # 実額を優先
        checks = []                                        # (日付, 実額, 口数から計算した額)
        kind = it.get("kind", "fund") or "fund"
        # 日付ごとの口数・取得原価（売買の記録をいまの値からさかのぼって復元）。
        # 記録が無い期間はその時点のままとみなす。
        tl = _holding_timeline(trades_by_watch.get(it["watch_id"]) or [], units, inv, kind)
        (tl_base_u, _), tl_items = tl
        # いまは0口でも、売る前の期間は持っていたので描く
        had_units = units > 0 or tl_base_u > 0 or any(u > 0 for _, u, _c in tl_items)
        # 口数が入っていれば、実際の基準価額×口数で「過去の価格データ」を反映（実額の無い日を補完）
        if had_units and (it.get("isin") or it.get("assoc_code")):
            try:
                series = load_series(it["isin"], it["assoc_code"], it["name"], force=force, kind=kind)
                dts, prs, _ = _apply_range(series, range_key)
                div = 10000.0 if kind != "stock" else 1.0
                unit_at = (lambda d: _units_at(tl, d))
                # 取り込んだ実額（記録期間内）と「基準価額×口数」を突き合わせる（取り込みミスの検知用）。
                # 記録期間より後の実額はアプリが口数から保存した値なので、比べても意味がない。
                for d, p in zip(dts, prs):
                    if (p is not None and d in excel and unit_at(d) > 0
                            and _RECORDED_MAX_DATE and d <= _RECORDED_MAX_DATE):
                        checks.append((d, float(excel[d]), round(p * unit_at(d) / div)))
                for d, p in zip(dts, prs):
                    if p is not None and d not in merged:
                        u = unit_at(d)
                        if u > 0:            # まだ持っていない日は空欄にする（0を書かない）
                            merged[d] = round(p * u / div)
                # 記録期間より後の営業日はすべて表・合計に反映＆保存する。
                # （単に最新日だけでなく、昨日など直近の営業日や、アプリを起動しなかった
                #   日も基準価額の履歴からさかのぼって補完する）
                for d, p in zip(dts, prs):
                    if p is None:
                        continue
                    if _RECORDED_MAX_DATE and d <= _RECORDED_MAX_DATE:
                        continue
                    u = unit_at(d)
                    if u <= 0:
                        # 売り切ったあとの日。以前に自動保存した評価額が残っていると
                        # 売ったのに資産が残って見えるので、その保存分を消す
                        # （売買の記録がある場合だけ。口数未入力と区別するため）
                        if tl_items and d in merged:
                            db.upsert_amount(it["watch_id"], d, 0)
                            merged.pop(d, None)
                        continue
                    val = round(p * u / div)
                    _persist_today_value(it["watch_id"], d, val)
                    merged[d] = val
                    excel_dates.add(d)
            except Exception:
                pass
        # 記録されている実額と、口数・売買の記録から計算した評価額が大きく食い違う場合に知らせる。
        # 取引CSVを別口座の保有に取り込んでしまった場合など、口数が実際と数倍ずれていても
        # 画面上は数字が並ぶだけで気づけないため（例: 実額68万円 vs 計算616万円）。
        # しきい値は「1.8倍以上・0.55倍以下、かつ差が20万円以上」。口数を後から手で変えた
        # 場合の多少のずれで警告が出ると、本当の取り込みミスが埋もれてしまうため。
        if checks:
            d0, real, calc = checks[-1]
            r0 = (calc / real) if real > 0 else 0
            if real > 0 and (r0 >= 1.8 or r0 <= 0.55) and abs(calc - real) >= 200000:
                mismatch.append({
                    "watch_id": it["watch_id"], "name": it.get("name") or "",
                    "broker": it.get("broker") or "",
                    "account_type": it.get("account_type") or "taxable",
                    "date": d0, "recorded": round(real), "calculated": round(calc),
                    "units": round(units), "ratio": round(calc / real, 2),
                })

        # 「評価額の履歴は前からあるのに、売買の記録はあとから始まっている」保有を見つける。
        # 取引CSVは直近1年ぶんしか出ないことが多く、それより前から持っていた分は
        # 記録に無い。するとさかのぼったときに「口数は多いのに原価はほぼ0」になり、
        # 比率が跳ね上がる。開始残高を1件入れれば直るので、どの保有かを知らせる。
        opening_gap = None
        hs_trades = trades_by_watch.get(it["watch_id"]) or []
        if hs_trades and units > 0 and not any(
                _OPENING_NOTE in (t.get("note") or "") for t in hs_trades):
            rec_first = min(excel.keys()) if excel else None
            trade_first = min((t.get("date") or "") for t in hs_trades)
            if rec_first and trade_first and rec_first < trade_first:
                try:
                    gap = (dt.date.fromisoformat(trade_first)
                           - dt.date.fromisoformat(rec_first)).days
                except ValueError:
                    gap = 0
                if gap >= 20:        # 数日のずれは記録漏れとは言えない
                    opening_gap = {"from": rec_first, "to": trade_first, "days": gap}
        # 記録の購入額の合計が、いまの取得金額を上回っている保有（元本払戻金など）
        cost_gap = _cost_gap(hs_trades, units, inv, kind)
        # 売買の記録では説明できない口数（＝開始残高が足りていない）
        unit_gap = _unit_gap(hs_trades, units, kind)

        dates = sorted(merged.keys())
        amounts = [merged[d] for d in dates]
        # 比率は「その日の評価額 ÷ その日の投資金額」。いまの投資金額で過去まで割ると、
        # 売る前で口数が多かった期間の比率が跳ね上がる（数百%の山になる）。
        # 記録が足りず原価を戻しきれない日は、口数に比例させる（線を切らさない／
        # 比率が数十万%に跳ねないようにする）
        basis, basis_fixed = _basis_series(tl, dates, units, inv)
        # 比率は「その日の評価額 ÷ その日の取得原価」。売買の記録が足りないと、
        # 評価額（取り込んだ実額）と、さかのぼった口数・原価が別の状態を指してしまい、
        # 比率が数万%に跳ねてグラフの縦軸が壊れる（他の線が潰れて読めなくなる）。
        # いまの比率から大きく外れる日は「計算できない日」として出さない。
        # 基準は「その銘柄自身の水準」にする。全銘柄に同じ上限を当てると、
        # ふだん120%の銘柄が600%に跳ねても見逃す一方、本当に何倍にもなった
        # 銘柄を切ってしまう。中央値といまの値の大きいほうの3倍を上限にする。
        ratio, ratio_dropped, drop_from, drop_to = None, 0, None, None
        raw = []
        if inv > 0:
            raw = [(a / b * 100) if b > 0 else None for a, b in zip(amounts, basis)]
            vals = sorted(v for v in raw if v is not None)
            med = vals[len(vals) // 2] if vals else 100.0
            cur_r = (amounts[-1] / inv * 100) if amounts else 100.0
            limit = max(300.0, abs(med) * 3, abs(cur_r) * 3)
            ratio = []
            for d, v in zip(dates, raw):
                if v is not None and v > limit:
                    ratio.append(None)
                    ratio_dropped += 1
                    drop_from = d if drop_from is None else min(drop_from, d)
                    drop_to = d if drop_to is None else max(drop_to, d)
                else:
                    ratio.append(round(v, 2) if v is not None else None)
        # 1日で2倍以上に跳ぶ段差を探す。投資信託も株も、1日で評価額が倍になることは
        # まず無いので、そういう段差は「売買の記録と評価額の履歴が食い違っている」印。
        # 上限を超えるほど大きくない跳ね上がり（例: 110%→350%）は上では落とせないため、
        # どの銘柄のいつが怪しいかを名指しできるようにこちらで拾う。
        ratio_steps = []
        prev = None
        for d, v in zip(dates, raw):
            if v is None or v <= 0:
                prev = None
                continue
            if prev is not None:
                f = v / prev[1]
                if f >= 2.0 or f <= 0.5:
                    ratio_steps.append({"date": d, "prev_date": prev[0],
                                        "from": round(prev[1], 1), "to": round(v, 1)})
            prev = (d, v)
        official = it.get("name") or it.get("label") or ""   # catalog（正式なファンド名）
        result.append({
            "id": it["watch_id"], "name": official,
            "account": it.get("label") or "",                # 口座ニックネーム（成長/積立/旧NISA 等）
            "fund_name": official,
            "broker": it.get("broker", "") or "",
            "asset_class": it.get("asset_class", "") or "",
            "kind": it.get("kind", "fund") or "fund",
            "sell_policy": it.get("sell_policy", "full"),
            "invested": round(inv), "dates": dates, "amount": amounts, "ratio": ratio,
            "basis": [round(b) for b in basis],   # その日の投資金額（比率の分母）
            # 売買の記録が足りず、過去の投資金額を推定した日／比率を出せなかった日
            "basis_estimated": basis_fixed > 0 or ratio_dropped > 0,
            "ratio_dropped": ratio_dropped,
            # 出せなかった日の範囲。📝のどのあたりを見ればよいか分かるようにする
            "ratio_drop_from": drop_from, "ratio_drop_to": drop_to,
            # 売買の記録より前から評価額の履歴がある＝開始残高が足りていない可能性
            "opening_gap": opening_gap,
            # 記録の購入額の合計 ＞ いまの取得金額（元本払戻金のぶん按分して補正した）
            "cost_gap": cost_gap,
            # 売買の記録では説明できない口数（開始残高が足りていない）
            "unit_gap": unit_gap,
            # 1日で2倍以上に跳ぶ段差（記録と評価額の履歴の食い違い）。多くても6件まで
            "ratio_steps": ratio_steps[:6],
            "latest": amounts[-1] if amounts else None,
            "latest_ratio": ratio[-1] if ratio else None,
        })

    # グラフのX軸（全保有の日付の和集合）
    graph_dates = sorted(set().union(*[set(h["dates"]) for h in result])) if result else []
    excel_dates = sorted(excel_dates)

    # 更新が止まっている保有を知らせる（黙って「—」にしない）。
    # 口数が未入力だと株価から評価額を計算できず、その銘柄だけ更新が止まる。
    #
    # 「止まっている」の基準は表の最終列ではなく、商品の種類ごとの目標日にする。
    # 投信の基準価額は当日中には公表されないため、株が当日分を持っていて表の右端が
    # 当日になっても、投信が前営業日どまりなのは正常（表の最終列と比べると全件が
    # 「止まっている」と出てしまう）。さらに、どの保有も持っていない日付は要求しない
    # ようにして、祝日などで目標日だけが先に進むのを防ぐ。
    all_last = max((h["dates"][-1] for h in result if h["dates"]), default=None)
    if all_last:
        by_id = {it["watch_id"]: it for it in holdings}
        for h in result:
            own_last = h["dates"][-1] if h["dates"] else None
            table_last = min(_fresh_target(h["kind"]).isoformat(), all_last)
            if own_last and own_last >= table_last:
                continue
            it = by_id.get(h["id"], {})
            units = float(it.get("units") or 0)
            reasons = []
            if units <= 0:
                reasons.append("口数が未入力のため、最新の評価額を計算できません")
            else:
                reasons.append("価格を取得できず、最新の評価額を計算できません")
            skipped.append({"watch_id": h["id"], "name": h["name"], "broker": h["broker"],
                            "reasons": reasons + [f"最終 {own_last or 'なし'}（本来は {table_last} まで）"],
                            "need_units": units <= 0,
                            "need_invested": float(it.get("invested") or 0) <= 0,
                            "stale": True})

    total_inv = sum(float(it.get("invested") or 0) for it in holdings)
    # 合計は各保有の「その日以前の最新値」を積み上げる（当日更新で一部だけ更新されても
    # 合計が欠けないようにする＝キャリーフォワード）
    hmaps = []
    for h in result:
        hmaps.append(sorted((d, a) for d, a in zip(h["dates"], h["amount"])))

    def _carry(series, d):
        v = 0
        for dd, aa in series:
            if dd <= d:
                v = aa
            else:
                break
        return v

    # 合計の比率も分母を日付ごとにする（その日までに持ち始めた保有の投資金額の合計）。
    # まだ持っていない保有の投資金額まで足すと、過去の比率が実際より低く出る。
    bmaps = []
    for h in result:
        bmaps.append((h["dates"][0] if h["dates"] else None,
                      sorted((d, b) for d, b in zip(h["dates"], h["basis"]))))

    def _basis_sum(d):
        tot = 0.0
        for first, series in bmaps:
            if first is None or first > d:
                continue
            tot += _carry(series, d)
        return tot

    totals = []
    for d in excel_dates:
        ssum = round(sum(_carry(s, d) for s in hmaps))
        binv = _basis_sum(d)
        totals.append({"date": d, "amount": ssum, "invested": round(binv),
                       "ratio": round(ssum / binv * 100, 2) if binv > 0 else None})
    # 期間(range)に応じた評価額合計の推移（全保有の日付＝graph_dates で積み上げ）。
    # excel_dates 基準の totals と違い、選択期間に合わせて長さが変わる（資産プランの推移グラフ用）。
    totals_full = []
    for d in graph_dates:
        ssum = round(sum(_carry(s, d) for s in hmaps))
        binv = _basis_sum(d)
        totals_full.append({"date": d, "amount": ssum, "invested": round(binv),
                            "ratio": round(ssum / binv * 100, 2) if binv > 0 else None})
    return jsonify({"ok": True, "holdings": result, "dates": graph_dates,
                    "excel_dates": excel_dates, "range": range_key,
                    "total_invested": round(total_inv), "skipped": skipped,
                    "sold_out": sold_out, "mismatch": mismatch,
                    "totals": totals, "totals_full": totals_full,
                    "ytd": _ytd_summary(totals),
                    # 投資信託だけの年初来（個別株を含むときにサマリーへ併記する）
                    "ytd_fund": _ytd_summary(
                        _totals_of(excel_dates,
                                   [h for h in result if (h.get("kind") or "fund") != "stock"]))})


def _totals_of(dates, hs):
    """指定した保有だけで、日付ごとの合計評価額と合計取得原価を積み上げる。

    合計（全体）と同じく「その日以前の最新値」を使う（キャリーフォワード）。
    まだ持ち始めていない保有は、評価額も取得原価も足さない。
    """
    series = []
    for h in hs:
        ds = h.get("dates") or []
        series.append((ds[0] if ds else None,
                       sorted(zip(ds, h.get("amount") or [])),
                       sorted(zip(ds, h.get("basis") or []))))

    def carry(pairs, d):
        v = 0
        for dd, aa in pairs:
            if dd <= d:
                v = aa
            else:
                break
        return v

    out = []
    for d in dates:
        amt = inv = 0.0
        for first, am, bs in series:
            if first is None or first > d:
                continue
            amt += carry(am, d)
            inv += carry(bs, d)
        out.append({"date": d, "amount": round(amt), "invested": round(inv)})
    return out


def _ytd_summary(totals):
    """年初来の損益を出す。

    単純な評価額の差ではなく、**今年に足した元手（純投資額）を差し引く**。
    そうしないと、年内に買い増した金額まで「儲け」に見えてしまう。
      年初来損益 ＝（いまの評価額 − 年初の評価額）−（いまの取得原価 − 年初の取得原価）

    年初の記録が無いときは、今年いちばん古い記録を起点にして、その日付を返す
    （画面に「◯/◯から」と断って出すため）。
    """
    if not totals:
        return {"ok": False, "reason": "no_data"}
    year = dt.date.today().year
    jan1 = f"{year}-01-01"
    before = [t for t in totals if t["date"] < jan1]       # 前年までの記録
    this_year = [t for t in totals if t["date"] >= jan1]
    if not this_year:
        return {"ok": False, "reason": "no_this_year", "year": year,
                "last": totals[-1]["date"]}
    # 年初の基準は「前年最後の記録」。無ければ今年いちばん古い記録で代用する。
    start = before[-1] if before else this_year[0]
    end = this_year[-1]
    if start["date"] >= end["date"]:
        return {"ok": False, "reason": "too_short", "year": year, "from": start["date"]}
    net_in = float(end.get("invested") or 0) - float(start.get("invested") or 0)
    gain = (float(end["amount"]) - float(start["amount"])) - net_in
    base = float(start["amount"] or 0) + max(0.0, net_in)   # 今年動かした元手
    return {
        "ok": True, "year": year,
        "from": start["date"], "to": end["date"],
        # 前年の記録が無い＝本当の年初ではなく、途中からの集計
        "partial": not before,
        "start_value": round(float(start["amount"])),
        "end_value": round(float(end["amount"])),
        "net_invested": round(net_in),
        "gain": round(gain),
        "rate": round(gain / base * 100, 2) if base > 0 else None,
    }


def _monthly_returns(dates, values):
    """日次の価格系列から、月末値どうしの月次リターン（単純収益率）を作る。"""
    month_end = {}
    for d, v in zip(dates or [], values or []):
        if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
            continue
        month_end[str(d)[:7]] = (d, float(v))     # 同じ月は後の日付で上書き＝月末値
    keys = sorted(month_end)
    out = []
    for i in range(1, len(keys)):
        prev = month_end[keys[i - 1]][1]
        cur = month_end[keys[i]][1]
        if prev > 0:
            out.append((keys[i], cur / prev - 1.0))
    return out


# ---------------------------------------------------------------- 相場の稲妻
# 「稲妻が輝く瞬間に市場に居合わせなければならない」（C.エリス『敗者のゲーム』）。
# 長期の利益の多くは、ごく少ない急騰の日に生まれる。その日がいつかは予測できないが、
# 急騰の日は荒れた時期（大きく下がる日と隣り合わせ）に出やすい。
# そこで、予測ではなく「いま荒れ相場か」と「過去1年の稲妻の日」を、保有全体の値動きで示す。
LIGHTNING_UP_PCT = 2.0        # 保有全体で1日にこれ以上上がった日を「稲妻の日」とする
STORM_MOVE_PCT = 2.0          # 直近の営業日に、上下どちらかにこれ以上動いた日があれば荒れ相場
STORM_LOOKBACK_DAYS = 10      # 上の「直近」の営業日数
STORM_DRAWDOWN_PCT = 10.0     # 1年の高値からこれ以上下がっていても荒れ相場


def _portfolio_daily_returns():
    """いま持っている商品の日次リターンを、いまの評価額で加重して合成する。

    戻り値: (日付の昇順リスト, 各日の合成リターン(小数), いまの評価額合計)
    分配金の権利落ちで基準価額が下がった日を下落と数えないよう、分配金を足し戻す。
    その日に値の付いた商品が、評価額で半分に満たない日は使わない（休場日のずれ対策）。
    """
    weights, rets = {}, {}
    for it in db.list_watchlist():
        units = float(it.get("units") or 0)
        if units <= 0:
            continue
        kind = it.get("kind", "fund") or "fund"
        try:
            s = load_series(it["isin"], it["assoc_code"], it["name"], kind=kind)
        except Exception:
            continue
        dates, nav = s.get("dates") or [], s.get("nav") or []
        dists = s.get("dists") or [0] * len(dates)
        _d, p = _latest_valid(dates, nav)
        if p is None:
            continue
        weights[it["watch_id"]] = p * units / (1.0 if kind == "stock" else 10000.0)
        r, prev = {}, None
        for d, v, dv in zip(dates, nav, dists):
            if v is None:
                continue
            try:
                dv = float(dv or 0)
                if math.isnan(dv):
                    dv = 0.0
            except (TypeError, ValueError):
                dv = 0.0
            if prev:
                r[d] = (float(v) + dv) / prev - 1.0
            prev = float(v)
        rets[it["watch_id"]] = r
    total = sum(weights.values())
    if not total:
        return [], [], 0.0
    out_d, out_r = [], []
    for d in sorted(set().union(*[set(v) for v in rets.values()])):
        num = wsum = 0.0
        for wid, w in weights.items():
            x = rets[wid].get(d)
            if x is not None:
                num += w * x
                wsum += w
        if wsum >= total * 0.5:
            out_d.append(d)
            out_r.append(num / wsum)
    return out_d, out_r, total


@app.route("/api/lightning")
def api_lightning():
    """荒れ相場かどうか（通知用）と、過去1年の稲妻の日（記録）を返す。予測はしない。"""
    dates, rets, total = _portfolio_daily_returns()
    if len(dates) < 30:
        return jsonify({"ok": False, "error": "保有全体の値動きを計算できるだけの価格データがありません。"})
    last = dt.date.fromisoformat(dates[-1])
    start = (last - dt.timedelta(days=365)).isoformat()
    idx = [i for i, d in enumerate(dates) if d > start]
    yd, yr = [dates[i] for i in idx], [rets[i] for i in idx]

    # 1年の値動きを指数にして、高値からの下落率を出す
    level, peak, lv = 1.0, 1.0, []
    for r in yr:
        level *= (1 + r)
        peak = max(peak, level)
        lv.append(level)
    drawdown = (level / peak - 1) * 100 if peak else 0.0

    recent = [{"date": d, "pct": round(r * 100, 2)}
              for d, r in zip(yd[-STORM_LOOKBACK_DAYS:], yr[-STORM_LOOKBACK_DAYS:])
              if abs(r * 100) >= STORM_MOVE_PCT]
    reasons = []
    if recent:
        reasons.append(f"直近{STORM_LOOKBACK_DAYS}営業日に、保有全体が1日で±{STORM_MOVE_PCT:g}%以上動いた日が"
                       f"{len(recent)}日あります")
    if drawdown <= -STORM_DRAWDOWN_PCT:
        reasons.append(f"保有全体が、1年の高値から{drawdown:.1f}%下がっています")

    days = [{"date": d, "pct": round(r * 100, 2), "yen": round(r * total)}
            for d, r in zip(yd, yr) if r * 100 >= LIGHTNING_UP_PCT]
    days.sort(key=lambda x: -x["pct"])
    year_ret = (level - 1) * 100
    without = 1.0
    for r in yr:
        if r * 100 < LIGHTNING_UP_PCT:
            without *= (1 + r)
    return jsonify({
        "ok": True, "as_of": dates[-1], "total_value": round(total),
        "storm": bool(reasons), "reasons": reasons, "recent_moves": recent,
        "drawdown_pct": round(drawdown, 2),
        "lightning_days": days,
        "year_return_pct": round(year_ret, 2),
        "year_return_without_pct": round((without - 1) * 100, 2),
        "thresholds": {"lightning_up_pct": LIGHTNING_UP_PCT, "storm_move_pct": STORM_MOVE_PCT,
                       "storm_lookback_days": STORM_LOOKBACK_DAYS,
                       "storm_drawdown_pct": STORM_DRAWDOWN_PCT},
        "note": "いまの保有を1年間そのまま持っていた場合の試算。将来の予測ではない。",
    })


@app.route("/api/portfolio-risk")
def api_portfolio_risk():
    """保有銘柄の価格履歴から、ポートフォリオ全体の年率リターンと変動率を推定する。

    将来予測の「ブレ幅」を、想定値ではなく実際の保有商品の値動きから求めるために使う。
    各銘柄の月次リターンを現在の評価額で加重して合成し、その標準偏差を年率換算する。
    """
    years = max(1.0, min(20.0, float(request.args.get("years", 5) or 5)))
    per_fund, weights, series = [], {}, {}
    items = {}
    for it in db.list_watchlist():
        units = float(it.get("units") or 0)
        if units <= 0:
            continue
        kind = it.get("kind", "fund") or "fund"
        try:
            s = load_series(it["isin"], it["assoc_code"], it["name"], kind=kind)
        except Exception:
            continue
        rets = _monthly_returns(s.get("dates"), s.get("nav"))
        if len(rets) < 13:                     # 1年分に満たない銘柄は推定に使わない
            continue
        rets = rets[-int(years * 12):]
        d, p = _latest_valid(s.get("dates"), s.get("nav"))
        if p is None:
            continue
        value = p * units / (1.0 if kind == "stock" else 10000.0)
        weights[it["watch_id"]] = value
        series[it["watch_id"]] = dict(rets)
        items[it["watch_id"]] = it
        sd = _stdev([r for _, r in rets])
        per_fund.append({"name": it.get("name"), "value": round(value),
                         "months": len(rets),
                         "annual_return": round((_mean([r for _, r in rets])) * 12 * 100, 2),
                         "annual_vol": round(sd * math.sqrt(12) * 100, 2)})

    total = sum(weights.values())
    if not total or not series:
        return jsonify({"ok": False, "error": "変動率を推定できる保有商品がありません"
                                              "（口数の入力と価格の取得が必要です）。"})
    # 各月について、保有比率で加重した合成リターンを作る
    months = sorted(set().union(*[set(v.keys()) for v in series.values()]))
    port = []
    for m in months:
        num = wsum = 0.0
        for wid, w in weights.items():
            r = series[wid].get(m)
            if r is not None:
                num += w * r
                wsum += w
        if wsum > 0:
            port.append(num / wsum)
    if len(port) < 13:
        return jsonify({"ok": False, "error": "共通する期間の価格データが不足しています。"})
    mu = _mean(port)
    sd = _stdev(port)
    return jsonify({
        "ok": True, "months": len(port),
        "annual_return": round(mu * 12 * 100, 2),
        "annual_vol": round(sd * math.sqrt(12) * 100, 2),
        "monthly_vol": round(sd * 100, 3),
        "total_value": round(total),
        "funds": sorted(per_fund, key=lambda x: -x["value"]),
        "concentration": _concentration(weights, series, items, months, total),
    })


def _concentration(weights, series, items, months, total):
    """一番大きい保有と、それ以外に分けて変動率を推定する。

    1銘柄に偏っているとき、「持ち続ける」と「売って分散する」で将来のブレ幅が
    どれだけ変わるかを試算するために使う。合成の分散を出すには、集中している銘柄の
    変動率・それ以外の変動率に加えて、両者の相関が要る。
    """
    if len(weights) < 2:
        return None
    top = max(weights, key=lambda w: weights[w])
    rest_w = {k: v for k, v in weights.items() if k != top}
    a, b = [], []
    for m in months:
        tr = series[top].get(m)
        if tr is None:
            continue
        num = wsum = 0.0
        for wid, w in rest_w.items():
            r = series[wid].get(m)
            if r is not None:
                num += w * r
                wsum += w
        if wsum > 0:
            a.append(tr)
            b.append(num / wsum)
    if len(a) < 13:
        return None
    it = items.get(top) or {}
    invested = float(it.get("invested") or 0)
    value = weights[top]
    return {
        "watch_id": top,
        "name": it.get("name") or "",
        "kind": it.get("kind") or "fund",
        "account_type": it.get("account_type") or "taxable",
        "value": round(value),
        "invested": round(invested),
        "share": round(value / total * 100, 1) if total else 0,
        "gain_frac": round(max(0.0, (value - invested) / value), 4) if value > 0 else 0,
        "vol": round(_stdev(a) * math.sqrt(12) * 100, 2),
        "rest_vol": round(_stdev(b) * math.sqrt(12) * 100, 2),
        "corr": round(_corr(a, b), 3),
        "months": len(a),
    }


def _corr(xs, ys):
    """2系列の相関係数。片方が動かない場合は0を返す。"""
    n = min(len(xs), len(ys))
    if n < 2:
        return 0.0
    mx, my = _mean(xs[:n]), _mean(ys[:n])
    sxy = sum((xs[i] - mx) * (ys[i] - my) for i in range(n))
    sxx = sum((xs[i] - mx) ** 2 for i in range(n))
    syy = sum((ys[i] - my) ** 2 for i in range(n))
    if sxx <= 0 or syy <= 0:
        return 0.0
    return sxy / math.sqrt(sxx * syy)


def _mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def _stdev(xs):
    if len(xs) < 2:
        return 0.0
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


@app.route("/api/ranking")
def api_ranking():
    """内蔵カタログ全体をテクニカル勢い（スコア）で順位付けして返す。

    「今後利益が出る保証」ではなく、あくまで過去データに基づくテクニカル指標の
    順位付け。ウォッチリスト外の“注目候補”を見つける用途。
    """
    range_key = request.args.get("range", "1y")
    force = request.args.get("force") in ("1", "true", "yes")
    # 全額売却済みの保有しか無い商品は「追加済み」にせず、また追加できるようにする
    active, sold_only = _watched_catalog_ids()
    rows = db.search_catalog("", limit=500)
    summaries = []
    for row in rows:
        s = _summarize_fund(row, range_key, force)
        s["in_watchlist"] = row["id"] in active
        s["sold_out_only"] = row["id"] in sold_only
        summaries.append(s)
    ok = [s for s in summaries if s.get("ok")]
    ok.sort(key=lambda x: (x.get("score") or -999), reverse=True)
    failed = [s for s in summaries if not s.get("ok")]
    return jsonify({"ok": True, "range": range_key, "items": ok + failed,
                    "count": len(ok)})


# ------------------------------------------------------------------ 詳細分析
@app.route("/api/analyze")
def api_analyze():
    range_key = request.args.get("range", "3y")
    force = request.args.get("force") in ("1", "true", "yes")
    name = request.args.get("name", "")

    kind = "fund"
    catalog_id = request.args.get("catalog_id")
    if catalog_id:
        row = db.get_catalog(int(catalog_id))
        if not row:
            return jsonify({"ok": False, "error": "指定の投信が見つかりません。"}), 404
        isin, assoc, name = row["isin"], row["assoc_code"], row["name"]
        kind = row.get("kind", "fund") or "fund"
    else:
        isin, assoc = parse_identifier(request.args.get("q", ""))

    if not isin and not assoc:
        return jsonify({"ok": False, "error":
                        "協会コードまたはISINコードを読み取れませんでした。"}), 400

    try:
        series = load_series(isin, assoc, name, force=force, kind=kind)
    except fund_data.FundDataError as e:
        return jsonify({"ok": False, "error": str(e)}), 502

    dates, prices, assets = _apply_range(series, range_key)
    if len(prices) < 5:
        return jsonify({"ok": False, "error": "分析に十分な期間のデータがありません。"}), 400

    analysis = signal_mod.analyze(dates, prices)
    stats = dict(analysis.stats)
    stats["latest_date"] = dates[-1]

    # 時間軸別の保有者向け目安は、表示期間に関係なく全履歴で判定する
    # （長期判定には200日以上の履歴が必要なため）
    horizons = signal_mod.analyze_horizons(series["dates"], series["nav"])

    return jsonify({
        "ok": True,
        "horizons": horizons,
        "fund": {"name": series["name"], "isin": series["isin"],
                 "assoc_code": series["assoc_code"], "catalog_id": int(catalog_id) if catalog_id else None},
        "indicators": analysis.indicators.__dict__,
        "net_assets": _nan_clean(assets),
        "signals": [s.__dict__ for s in analysis.signals],
        "verdict": analysis.verdict,
        "verdict_label": analysis.verdict_label,
        "score": analysis.score,
        "reasons": analysis.reasons,
        "stats": stats,
    })


# ================================================================== 設定 / AIアドバイス
# クラウドのAI（Claude）に保有状況とテクニカル指標を渡して、総合コメントを1回で生成する。
# 完全に任意の機能で、既定は "off"（AIには一切送信しない）。
try:
    import anthropic  # type: ignore
    _HAS_ANTHROPIC = True
except Exception:
    _HAS_ANTHROPIC = False

# 画面の選択肢 → 実際のモデルID
_AI_MODELS = {
    "haiku": "claude-haiku-4-5",
    "sonnet": "claude-sonnet-5",
    "opus": "claude-opus-5",
}
# ローカルLLM（Ollama / LM Studio など、OpenAI互換のエンドポイント）。
# 選ぶとAPIキー不要・通信は同じMac（またはLAN内）で完結し、外部には一切送らない。
_AI_LOCAL = "local"
_AI_LOCAL_URL_DEFAULT = "http://127.0.0.1:11434/v1"   # Ollama の既定
_AI_LOCAL_MODEL_DEFAULT = "qwen3:14b"
_AI_LOCAL_TIMEOUT = 600        # ローカルは生成が遅いので長めに待つ
_AI_MODEL_KEYS = ("off", _AI_LOCAL) + tuple(_AI_MODELS.keys())   # 設定で許可するキー


def _ai_model_name(model_key: str) -> str:
    """実際に使われたモデルの名前。画面に出して、どれで生成したかを分かるようにする。"""
    if model_key == _AI_LOCAL:
        return _ai_local_conf()[1]
    return _AI_MODELS.get(model_key, "")


def _ai_local_conf():
    url = (db.get_setting("ai_local_url", "") or "").strip() or _AI_LOCAL_URL_DEFAULT
    model = (db.get_setting("ai_local_model", "") or "").strip() or _AI_LOCAL_MODEL_DEFAULT
    return url, model


def _ai_api_key():
    """APIキーを取得（環境変数 ANTHROPIC_API_KEY を優先、無ければ設定に保存された値）。"""
    return (os.environ.get("ANTHROPIC_API_KEY") or db.get_setting("ai_api_key", "") or "").strip()


def _settings_state():
    model = db.get_setting("ai_model", "off") or "off"
    if model not in _AI_MODEL_KEYS:
        model = "off"
    local_url, local_model = _ai_local_conf()
    return {
        "ai_model": model,
        "ai_available": _HAS_ANTHROPIC,            # anthropic パッケージが入っているか
        "ai_key_set": bool(_ai_api_key()),         # キーが使える状態か（値は返さない）
        "ai_key_from_env": bool(os.environ.get("ANTHROPIC_API_KEY")),
        "ai_local_url": local_url,                 # ローカルLLMの接続先（OpenAI互換）
        "ai_local_model": local_model,
        # AI総合の出しかた。"one"＝1つの助言（従来）／"debate"＝3者で討議してから結論
        "ai_overall_mode": db.get_setting("ai_overall_mode", "one") or "one",
    }


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "POST":
        denied = _deny_remote("設定の変更")
        if denied:
            return denied
        data = request.get_json(force=True, silent=True) or {}
        if "ai_model" in data:
            m = str(data.get("ai_model") or "off")
            db.set_setting("ai_model", m if m in _AI_MODEL_KEYS else "off")
        # APIキーは「値が来たときだけ」更新。空文字クリアも受け付ける。
        if "ai_api_key" in data:
            key = str(data.get("ai_api_key") or "").strip()
            db.set_setting("ai_api_key", key)
        if "ai_local_url" in data:
            db.set_setting("ai_local_url", str(data.get("ai_local_url") or "").strip())
        if "ai_local_model" in data:
            db.set_setting("ai_local_model", str(data.get("ai_local_model") or "").strip())
        if "ai_overall_mode" in data:
            m = str(data.get("ai_overall_mode") or "one")
            db.set_setting("ai_overall_mode", m if m in ("one", "debate") else "one")
    # local=False なら他の端末から見ている。画面側でバックアップ欄に理由を出す。
    return jsonify({"ok": True, "local": _is_local_request(), **_settings_state()})


# --------------------------------------------------------------- AI呼び出しの共通部分
class AiUnavailable(Exception):
    """AIを呼べない状態（未設定など）。利用者向けの日本語をそのまま持つ。"""


def _ai_extract_json(text: str):
    """モデルの出力からJSONを取り出す。

    ローカルLLMは ```json のコードブロックで囲んだり、推論モデルでは <think>…</think> を
    前置きしたりする。素の json.loads だけだと、内容は正しいのに読めない扱いになる。
    """
    t = (text or "").strip()
    if "</think>" in t:                       # 推論モデルの思考部分を捨てる
        t = t.split("</think>", 1)[1].strip()
    if t.startswith("```"):                   # ```json … ``` を剥がす
        t = t.split("\n", 1)[1] if "\n" in t else t
        if t.endswith("```"):
            t = t[:-3]
        t = t.strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    i, j = t.find("{"), t.rfind("}")          # 前後に説明文が付いた場合
    if i >= 0 and j > i:
        try:
            return json.loads(t[i:j + 1])
        except json.JSONDecodeError:
            pass
    # 出力の上限で途中まででも、書けている分だけ拾う。丸ごと捨てると
    # その回の銘柄すべてがコメント無しになってしまう。
    items = _ai_scan_objects(t)
    if items:
        return {"funds": [o for o in items if "advice" in o]} or {}
    raise json.JSONDecodeError("JSONが見つかりません", t, 0)


def _ai_scan_objects(text: str):
    """文字列の中から、完結している { … } を先頭から順に拾う。

    応答が途中で切れていても、そこまでに書けたオブジェクトは使える。
    """
    dec, out, k = json.JSONDecoder(), [], 0
    while True:
        k = text.find("{", k)
        if k < 0:
            return out
        try:
            obj, end = dec.raw_decode(text, k)
        except ValueError:
            k += 1
            continue
        if isinstance(obj, dict):
            out.append(obj)
        k = end


def _ai_schema_hint(schema: dict) -> str:
    """スキーマを指示文に書き足すための文面。

    構造化出力（json_schema）に対応していないサーバーでは指定を外すしかないが、
    外すだけだとモデルは返す形を知らないままになる。形だけは文章で伝える。
    """
    return ("\n\n必ず次のJSONスキーマに従ったJSONだけを返してください"
            "（説明文やコードブロックを付けない）。\n"
            + json.dumps(schema, ensure_ascii=False))


def _ai_local_system(system: str, model: str) -> str:
    """モデルに合わせてシステムプロンプトを調整する。

    gpt-oss は思考の深さを3段階で変えられ、既定(medium)では思考に多くの出力枠を使う。
    このアプリの用途は短いコメントを並べるだけで深い推論は要らないのに、思考で枠を
    使い切ってコメントを書き切れないことがある。低めに指定して本文に枠を回す。
    """
    low = (model or "").lower()
    if "gpt-oss" in low:
        return "Reasoning: low\n\n" + system
    if "qwen3" in low:
        return system + "\n/no_think"      # Qwen3 の思考を省くための指示
    return system


def _ai_local_call(system: str, user: str, schema: dict, max_tokens: int):
    """ローカルLLM（OpenAI互換API）に問い合わせてJSONを返す。"""
    base, model = _ai_local_conf()
    system = _ai_local_system(system, model)
    url = base.rstrip("/") + "/chat/completions"
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "max_tokens": max_tokens,
        "temperature": 0.2,        # 数字を扱うので振れを小さく
        "stream": False,
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "advice", "strict": True, "schema": schema}},
    }
    try:
        r = requests.post(url, json=body, timeout=_AI_LOCAL_TIMEOUT)
        # 構造化出力に対応していないサーバー・モデルなら、ゆるい指定で試し直す。
        # そのときはスキーマを指示文に書き足す。指定を外すだけだと、モデルは
        # どんな形で返せばよいか分からなくなり、中身が空のJSONが返ってしまう。
        if r.status_code >= 400:
            body["messages"][0]["content"] = system + _ai_schema_hint(schema)
            body["response_format"] = {"type": "json_object"}
            r = requests.post(url, json=body, timeout=_AI_LOCAL_TIMEOUT)
        if r.status_code >= 400:
            body.pop("response_format", None)
            r = requests.post(url, json=body, timeout=_AI_LOCAL_TIMEOUT)
    except requests.exceptions.ConnectionError:
        raise AiUnavailable(
            f"ローカルLLM（{base}）に接続できませんでした。"
            "Ollama や LM Studio が起動しているか、設定画面のURLが合っているかご確認ください。"
            "（ターミナルで `ollama serve` を実行すると起動します）")
    except requests.exceptions.Timeout:
        raise AiUnavailable(
            f"ローカルLLMの応答が{_AI_LOCAL_TIMEOUT}秒以内に返りませんでした。"
            "モデルが大きすぎる可能性があります。設定画面でより小さいモデルをお試しください。")
    except requests.RequestException as e:
        raise AiUnavailable(f"ローカルLLMの呼び出しに失敗しました: {e}")

    if r.status_code >= 400:
        detail = (r.text or "")[:200]
        if r.status_code == 404:
            raise AiUnavailable(
                f"ローカルLLMがモデル「{model}」を見つけられませんでした。"
                f"ターミナルで `ollama pull {model}` を実行するか、設定画面のモデル名をご確認ください。")
        raise AiUnavailable(f"ローカルLLMがエラーを返しました（HTTP {r.status_code}）。{detail}")

    try:
        payload = r.json()
        msg = payload["choices"][0]["message"]
    except (ValueError, KeyError, IndexError):
        raise AiUnavailable("ローカルLLMの応答形式を解釈できませんでした"
                            "（OpenAI互換のエンドポイントか確認してください）。")
    # gpt-oss など推論するモデルは、思考を reasoning に分けて返し content が空になることがある。
    # content だけを見ていると「何も返ってこなかった」ことになってしまう。
    text = msg.get("content") or msg.get("reasoning") or msg.get("reasoning_content") or ""
    fin = (payload.get("choices") or [{}])[0].get("finish_reason")
    if not text.strip():
        raise AiUnavailable(
            "ローカルLLMが空の応答を返しました"
            + ("（出力の上限に達しました）。" if fin == "length" else "。")
            + "モデルを変える、または銘柄数を減らしてお試しください。")
    return _ai_extract_json(text)


def _ai_generate(model_key: str, system: str, user: str, schema: dict, max_tokens: int):
    """設定に応じてクラウド（Claude）とローカルLLMを振り分け、JSONを返す。

    どちらも「システムプロンプト＋JSON＋スキーマ」という同じ形なので、
    呼び出し側（各AI画面）は違いを意識しなくてよい。
    """
    if model_key == _AI_LOCAL:
        return _ai_local_call(system, user, schema, max_tokens)

    if not _HAS_ANTHROPIC:
        raise AiUnavailable(
            "anthropic パッケージが未インストールです。`pip install anthropic` を実行してください。")
    key = _ai_api_key()
    if not key:
        raise AiUnavailable(
            "APIキーが未設定です。設定画面で入力するか、環境変数 ANTHROPIC_API_KEY を設定してください。")
    client = anthropic.Anthropic(api_key=key)
    resp = client.messages.create(
        model=_AI_MODELS[model_key],
        max_tokens=max_tokens,
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": user}],
        output_config={"format": {"type": "json_schema", "schema": schema}},
    )
    text = next((b.text for b in resp.content if getattr(b, "type", None) == "text"), "")
    if not text and getattr(resp, "stop_reason", None) == "max_tokens":
        raise AiUnavailable("AIの応答が長すぎて途中で切れました。もう一度お試しください"
                            "（改善しない場合はHaikuモデルでお試しください）。")
    return _ai_extract_json(text)


@app.route("/api/ai-local-check")
def api_ai_local_check():
    """ローカルLLMに接続できるか、設定したモデルが入っているかを確かめる。

    生成を待たずに「いまどれで動くのか」を確認できるようにする（OpenAI互換の /models）。
    """
    base, model = _ai_local_conf()
    url = base.rstrip("/") + "/models"
    try:
        r = requests.get(url, timeout=15)
    except requests.exceptions.ConnectionError:
        return jsonify({"ok": False, "url": base, "model": model,
                        "error": f"{base} に接続できませんでした。"
                                 "Ollama（または LM Studio）が起動しているかご確認ください。"})
    except requests.RequestException as e:
        return jsonify({"ok": False, "url": base, "model": model,
                        "error": f"接続を確認できませんでした: {e}"})
    if r.status_code >= 400:
        return jsonify({"ok": False, "url": base, "model": model,
                        "error": f"サーバーがエラーを返しました（HTTP {r.status_code}）。"
                                 "接続先のURLが正しいかご確認ください。"})
    try:
        names = [m.get("id") for m in (r.json().get("data") or []) if m.get("id")]
    except ValueError:
        return jsonify({"ok": False, "url": base, "model": model,
                        "error": "OpenAI互換のエンドポイントではないようです。URLをご確認ください。"})
    # Ollama は "qwen3:14b" 、タグ無しで "qwen3" と書かれることもあるので緩く照合する
    found = any(n == model or n.split(":")[0] == model.split(":")[0] for n in names)
    return jsonify({"ok": True, "url": base, "model": model,
                    "found": found, "models": names[:50]})


def _ai_error_message(e) -> str:
    """AI呼び出しの失敗を、原因と対処が分かる日本語にする。
    APIの生のエラー文（英語＋JSON）をそのまま出すと何をすればよいか伝わらないため。"""
    text = str(e)
    low = text.lower()
    status = getattr(e, "status_code", None)
    if "credit balance is too low" in low or "insufficient" in low:
        return ("AnthropicのAPIクレジット残高が不足しています。"
                "https://console.anthropic.com/settings/billing で"
                "クレジットを購入するか、プランをご確認ください。"
                "（アプリの設定やAPIキーの問題ではありません。AIをオフにすれば、"
                "AIコメント以外の機能はこれまでどおり使えます）")
    if status == 401 or "authentication" in low or "invalid x-api-key" in low:
        return ("APIキーが正しくないため認証できませんでした。"
                "設定画面でキーを入れ直してください（sk-ant- で始まる文字列です）。")
    if status == 403 or "permission" in low:
        return "このAPIキーには利用権限がありません。キーの発行元・権限をご確認ください。"
    if status == 404 or "not_found" in low or "model" in low and "not" in low and "found" in low:
        return ("指定のAIモデルを利用できませんでした。"
                "設定画面で別のモデル（Haiku など）に切り替えてお試しください。")
    if status == 429 or "rate limit" in low:
        return "呼び出しの回数制限に達しました。少し時間をおいてから再度お試しください。"
    if status in (500, 502, 503, 529) or "overloaded" in low:
        return "Anthropic側が混雑しています。少し時間をおいてから再度お試しください。"
    if "connection" in low or "timeout" in low or "network" in low:
        return ("Anthropicに接続できませんでした。インターネット接続をご確認のうえ、"
                "再度お試しください。")
    return f"AI呼び出しに失敗しました: {text}"


def _short_term_signal(s):
    """短期ホライズンのスコアから buy/sell/neutral を返す（±30が閾値）。"""
    for h in (s.get("hz") or []):
        if h.get("key") == "short" and h.get("ok") and h.get("score") is not None:
            sc = h["score"]
            if sc >= 30:
                return "buy", sc
            if sc <= -30:
                return "sell", sc
            return "neutral", sc
    return "neutral", None


_RANGE_LABELS = {"3m": "3ヶ月", "6m": "6ヶ月", "1y": "1年", "3y": "3年",
                 "5y": "5年", "all": "全期間"}


def _range_label(range_key):
    return _RANGE_LABELS.get(range_key or "1y", "1年")


def _build_ai_context(summaries, allocation, range_key="1y"):
    """AIに渡すコンパクトな保有状況（銘柄・指標・リバランス）を組み立てる。"""
    funds = []
    for s in summaries:
        # 売却済みは渡さない。渡すと「もう持っていないものを売れ」と言われてしまう
        if not s.get("ok") or s.get("sold_out"):
            continue
        st, st_score = _short_term_signal(s)
        funds.append({
            "watch_id": s.get("watch_id"),
            "name": s.get("name"),
            "account": s.get("account") or "",
            "asset_class": s.get("asset_class") or "",
            "verdict": s.get("verdict"),
            "score": s.get("score"),
            "short_term": st,
            "short_score": st_score,
            "value": s.get("value"),
            "invested": s.get("invested"),
            "pl_pct": s.get("pl_pct"),
            "sell_policy": s.get("sell_policy"),
            # 「変化率」は前日比と期間騰落率で桁が全く違う。名前で取り違えられないよう分ける
            "前日比_パーセント": s.get("prev_change_pct"),
            "期間騰落率_パーセント": s.get("change_pct"),
        })
    ctx = {"funds": funds, "騰落率の期間": _range_label(range_key)}
    _plan = db.get_setting("plan", {}) or {}
    _cash, _bonds = _plan.get("cash", 0) or 0, _plan.get("bonds", 0) or 0
    if _cash or _bonds:
        ctx["other_assets"] = {
            "cash": round(_cash), "bonds": round(_bonds),
            "note": "投信以外の保有資産。現金・債券は値上がりを見込まない安定資産として総資産に含めている。",
        }
    if allocation:
        ctx["allocation"] = {
            "classes": [
                {"name": c.get("name"), "current_pct": c.get("share"),
                 "target_pct": c.get("target"), "diff": c.get("diff")}
                for c in (allocation.get("classes") or [])
            ],
            "rebalance_summary": (allocation.get("plan") or {}).get("summary"),
        }
    return ctx


_AI_SYSTEM_PROMPT = (
    "あなたは日本の個人投資家の投資信託ポートフォリオを見て、保有者向けのコメントを書くアシスタントです。"
    "入力はテクニカル指標（スコアや判定）・短期シグナル・損益・前日比・期間騰落率・資産配分・リバランス計算の結果です。"
    "「前日比_パーセント」は直近2営業日の変化率、"
    "「期間騰落率_パーセント」は表示期間（騰落率の期間）ぜんぶの変化率です。"
    "桁が大きく違うので取り違えないこと。前日比として期間騰落率の数字を使ってはいけません。"
    "これらを横断的に解釈し、次のコメントをJSONで返してください。\n"
    "- trade_overall: 「売買」に絞ったポートフォリオ全体の見立て（3〜4文・220字以内）。"
    "いまの相場位置（高値圏か割安圏か・過熱感）、買い増し／利益確定／一部売却／ホールドの方針、"
    "注目すべき銘柄（過熱・割安・損益が大きい等）を具体的に述べる。リバランスや資産配分比率の話は含めない。\n"
    "- funds: 各商品の『売買』コメント（1商品につき2文・90字以内）。watch_id で必ず対応づける。"
    "スコア・判定・短期シグナル・前日比・期間騰落率・損益率・売却方針をふまえ、"
    "『買い増しを検討できる／一部利益確定を検討できる／ホールドが無難／売り時に近い』などの具体的な行動と、"
    "その根拠（価格位置・トレンド・過熱/割安・含み損益）を簡潔に述べる。銘柄ごとに内容を変え、使い回さない。\n"
    "- overall: ポートフォリオ全体の総合コメント（3文以内・150字以内）。偏り・過熱/割安・損益の傾向に触れる。"
    "other_assets（現金・債券）がある場合は、投信とのバランス（現金比率が高すぎ/低すぎ等）にも触れる。\n"
    "- rebalance: リバランスや資産配分の観点での提案（2文以内・120字以内）。現金・債券を含めた安全資産と投信の比率も考慮する。\n"
    "制約: 断定を避け『〜を検討できる水準』等の表現にする。売買を強制しない。"
    "税・手数料・分配金は考慮していない旨は trade_overall か overall で1度触れれば十分。"
    "これは機械的な参考情報であり投資助言ではありません。"
)

_AI_SCHEMA = {
    "type": "object",
    "properties": {
        "trade_overall": {"type": "string"},
        "overall": {"type": "string"},
        "rebalance": {"type": "string"},
        "funds": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "watch_id": {"type": "integer"},
                    "advice": {"type": "string"},
                },
                "required": ["watch_id", "advice"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["trade_overall", "overall", "rebalance", "funds"],
    "additionalProperties": False,
}

# 外部要因（市況メモ）を渡すときは、macro_overall を加えた形で返してもらう
_AI_SCHEMA_MACRO_DEF = json.loads(json.dumps(_AI_SCHEMA))
_AI_SCHEMA_MACRO_DEF["properties"]["macro_overall"] = {"type": "string"}
_AI_SCHEMA_MACRO_DEF["required"] = ["macro_overall"] + _AI_SCHEMA_MACRO_DEF["required"]


# --------------------------------------------- ローカルLLM向けに小分けして頼む
# 全銘柄ぶんを1回で頼むと、ローカルLLMの既定のコンテキスト長（Ollamaは4096トークン）を
# 入力が超えてしまい、超えたぶんは黙って切り捨てられる。モデルは銘柄ごとの数字を
# 見ないままコメントを書くことになり、全銘柄が同じ（多くは「売り」の）内容になる。
# そこで「全体コメント」と「銘柄別コメント数件ずつ」に分けて、1回の入力を小さく保つ。
# 1回に頼む銘柄数。多いほど呼び出しは減るが、出力が長くなって上限で切れやすい。
_AI_LOCAL_CHUNK = 4

# 銘柄の指定は watch_id（3桁になることもある通し番号）ではなく、その回だけの 1〜6 を使う。
# 小さなモデルは長い数字を書き写せず、別の番号を返したり文字列で返したりする。
# 返ってきた番号が使えなくても、並び順で対応づけられるようにしている。
_AI_FUNDS_SCHEMA = {
    "type": "object",
    "properties": {
        "funds": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"no": {"type": "integer"}, "advice": {"type": "string"}},
                "required": ["no", "advice"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["funds"],
    "additionalProperties": False,
}
_AI_SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {"trade_overall": {"type": "string"}, "overall": {"type": "string"},
                   "rebalance": {"type": "string"}},
    "required": ["trade_overall", "overall", "rebalance"],
    "additionalProperties": False,
}

_AI_FUNDS_PROMPT = (
    "あなたは日本の個人投資家の投資信託に、保有者向けの短いコメントを書くアシスタントです。\n"
    "渡すのは数銘柄ぶんの指標です。**1銘柄ずつ、その銘柄の数字だけを見て**コメントしてください。\n"
    "- verdict/score は中期のトレンド判定、short_term は短期の過熱・売られすぎ\n"
    "- pl_pct は含み損益率、前日比_パーセント は直近2営業日、期間騰落率_パーセント は表示期間ぜんぶ\n"
    "  （桁が違うので取り違えないこと）\n"
    "- sell_policy が 'hold' の銘柄は売却しない方針なので、売却を勧めない\n\n"
    "各銘柄について2文・90字以内で、『買い増しを検討できる／一部利益確定を検討できる／"
    "ホールドが無難／売り時に近い』などの行動と、その根拠（価格位置・トレンド・過熱/割安・含み損益）"
    "を述べてください。\n"
    "**重要**: 銘柄ごとに数字は違います。渡した全銘柄に同じ判断を書いてはいけません。"
    "それぞれの verdict・short_term・pl_pct を見て、買い・ホールド・売りを"
    "銘柄ごとに判断してください。\n"
    "no は渡された番号をそのまま使い、**渡された銘柄と同じ順番・同じ件数**で返してください。\n"
    "断定を避け『〜を検討できる水準』等の表現にする。これは参考情報であり投資助言ではありません。"
)
_AI_SUMMARY_PROMPT = (
    "あなたは日本の個人投資家のポートフォリオ全体を見て、コメントを書くアシスタントです。\n"
    "入力は保有の要約（銘柄数・判定の内訳・損益・資産配分・現金/債券）です。JSONで返してください。\n"
    "- trade_overall: 売買に絞った全体の見立て（3〜4文・220字以内）。相場位置・過熱感、"
    "買い増し／利益確定／ホールドの方針、注目すべき銘柄に触れる。資産配分比率の話は含めない。\n"
    "- overall: 全体の総合コメント（3文以内・150字以内）。偏り・過熱/割安・損益の傾向。"
    "現金・債券があれば投信とのバランスにも触れる。\n"
    "- rebalance: 資産配分の観点での提案（2文以内・120字以内）。\n"
    "断定を避け、税・手数料・分配金は未考慮である旨に1度触れる。投資助言ではありません。"
)


def _ai_match_chunk(chunk, answers):
    """モデルの答えを、渡した銘柄に対応づける。

    小さなモデルは番号を落としたり、文字列で返したり、勝手に振り直したりする。
    番号で対応づけられるものは番号で、それ以外は並び順で拾う。番号を厳密に見て
    捨てるだけだと、コメントが1件も出ないことになる。
    """
    out, used = [], set()
    rest = []
    for pos, a in enumerate(answers or []):
        if not isinstance(a, dict):
            continue
        text = str(a.get("advice") or "").strip()
        if not text:
            continue
        no = a.get("no")
        try:                                  # "3" のような文字列でも拾う
            idx = int(str(no).strip()) - 1
        except (TypeError, ValueError):
            idx = -1
        if 0 <= idx < len(chunk) and idx not in used:
            used.add(idx)
            out.append({"watch_id": chunk[idx].get("watch_id"), "advice": text})
        else:
            rest.append((pos, text))          # 番号が使えないものは後で並び順に割り当てる
    if rest:
        free = [i for i in range(len(chunk)) if i not in used]
        for (_, text), idx in zip(rest, free):
            out.append({"watch_id": chunk[idx].get("watch_id"), "advice": text})
    return [o for o in out if o["watch_id"] is not None]


# 直近の例外を覚えておく（全滅したときに、原因の分かる案内をそのまま返すため）
_ai_local_last_exc = [None]


def _ai_local_try(prompt, user, schema, max_tokens=4000):
    """1回分の問い合わせ。失敗は例外にせず、理由の文字列で返す。"""
    try:
        return _ai_generate(_AI_LOCAL, prompt, user, schema, max_tokens=max_tokens), ""
    except AiUnavailable as e:
        _ai_local_last_exc[0] = e
        return None, str(e)
    except json.JSONDecodeError as e:
        _ai_local_last_exc[0] = e
        return None, "モデルの応答がJSONになっていませんでした。"


def _ai_local_ask_funds(chunk):
    """数銘柄ぶんのコメントを頼み、{watch_id: コメント} を返す。"""
    asked = [dict(f, no=n) for n, f in enumerate(chunk, 1)]
    for f in asked:
        f.pop("watch_id", None)
    d, err = _ai_local_try(_AI_FUNDS_PROMPT,
                           "次の銘柄それぞれにコメントしてください。\n"
                           + json.dumps({"funds": asked}, ensure_ascii=False),
                           _AI_FUNDS_SCHEMA)
    if d is None:
        return {}, err
    return {m["watch_id"]: m["advice"] for m in _ai_match_chunk(chunk, d.get("funds"))}, ""


def _ai_local_funds(chunk):
    """銘柄別コメント。足りなければ、足りないぶんだけ頼み直す。

    まとめて頼んだ回が失敗すると、その4銘柄がまるごとコメント無しになる。
    残った銘柄だけで頼み直すと入力も出力も短くなるので、たいてい通る。
    """
    got, err = _ai_local_ask_funds(chunk)
    missing = [f for f in chunk if f.get("watch_id") not in got]
    retried = bool(missing)
    if missing and len(missing) < len(chunk):
        more, e2 = _ai_local_ask_funds(missing)      # 足りないぶんだけ
        got.update(more)
        err = err or e2
    elif missing:
        for f in missing:                            # 全滅なら1件ずつ（最も軽い頼み方）
            more, e2 = _ai_local_ask_funds([f])
            got.update(more)
            err = err or e2
    if len(got) < len(chunk):
        print(f"[ai] ローカルLLM: {len(chunk)}銘柄のうち{len(got)}件しかコメントが返りませんでした"
              + (f"（{err}）" if err else ""))
    return got, ("" if len(got) == len(chunk) else err), retried


def _ai_local_head(summary_ctx):
    """全体コメント。まとめて失敗したら、売買の見立てだけを短く頼み直す。"""
    out = {"trade_overall": "", "overall": "", "rebalance": ""}
    user = ("次の保有状況の全体像にコメントしてください。\n"
            + json.dumps(summary_ctx, ensure_ascii=False))
    d, err = _ai_local_try(_AI_SUMMARY_PROMPT, user, _AI_SUMMARY_SCHEMA)
    if d:
        out.update({k: str(d.get(k) or "") for k in out})
    if out["trade_overall"]:
        return out, ""
    # 3項目まとめては書けなくても、1項目だけなら書けることが多い
    one = {"type": "object", "properties": {"trade_overall": {"type": "string"}},
           "required": ["trade_overall"], "additionalProperties": False}
    d, e2 = _ai_local_try(
        "あなたは日本の個人投資家のポートフォリオ全体を見てコメントするアシスタントです。"
        "trade_overall という項目に、売買の見立てを3文以内・200字以内の日本語で書いてJSONで返してください。"
        "断定を避け『〜を検討できる水準』等の表現にし、投資助言ではない前提で書いてください。",
        user, one, max_tokens=2000)
    if d:
        out["trade_overall"] = str(d.get("trade_overall") or "")
    err = err or e2
    if not out["trade_overall"]:
        print("[ai] ローカルLLM: 全体コメント（売買の見立て）が返りませんでした"
              + (f"（{err}）" if err else ""))
        return out, err or "全体の見立てを書けませんでした。"
    return out, ""


def _ai_advice_local(ctx):
    """ローカルLLM向けに、全体コメントと銘柄別コメントを分けて生成する。"""
    funds = ctx.get("funds") or []
    # 全体コメント用は「1銘柄1行」に圧縮して渡す（銘柄別の細かい数字は要らない）
    summary_ctx = {k: v for k, v in ctx.items() if k != "funds"}
    summary_ctx["保有の要約"] = {
        "銘柄数": len(funds),
        "判定の内訳": {v: sum(1 for f in funds if f.get("verdict") == v)
                       for v in {f.get("verdict") for f in funds if f.get("verdict")}},
        "短期シグナルの内訳": {v: sum(1 for f in funds if f.get("short_term") == v)
                               for v in {f.get("short_term") for f in funds if f.get("short_term")}},
        "評価額合計": round(sum(f.get("value") or 0 for f in funds)),
        "投資額合計": round(sum(f.get("invested") or 0 for f in funds)),
        # 全銘柄を並べると入力が膨らむので、全体の話に効く上位だけに絞る
        "主な銘柄_評価額順": [
            {"name": f.get("name"), "verdict": f.get("verdict"),
             "short_term": f.get("short_term"), "pl_pct": f.get("pl_pct")}
            for f in sorted(funds, key=lambda x: -(x.get("value") or 0))[:8]],
    }
    out = {"trade_overall": "", "overall": "", "rebalance": "", "funds": []}
    errs = []               # 失敗の理由（画面とターミナルに出して原因を追えるようにする）
    _ai_local_last_exc[0] = None        # 前回の失敗を持ち越さない

    head, err = _ai_local_head(summary_ctx)
    out.update(head)
    if err:
        errs.append(err)

    got_all = {}
    size, i = _AI_LOCAL_CHUNK, 0
    while i < len(funds):
        chunk = funds[i:i + size]
        part, err, retried = _ai_local_funds(chunk)
        got_all.update(part)
        if err:
            errs.append(err)
        # まとめて頼むと書き切れないモデルなら、以降は最初から小さく頼む。
        # 毎回「まとめて失敗→取り直し」を繰り返すと、そのぶん時間が倍かかる。
        if retried and size > 1:
            size = max(1, size // 2)
            print(f"[ai] ローカルLLM: 1回に頼む銘柄数を{size}件に減らしました")
        i += len(chunk)
    out["funds"] = [{"watch_id": f.get("watch_id"), "advice": got_all[f.get("watch_id")]}
                    for f in funds if f.get("watch_id") in got_all]

    out["asked_funds"] = len(funds)          # 画面に「何件中何件」を出すため
    if errs and len(out["funds"]) < len(funds):
        out["incomplete_reason"] = errs[0]   # 代表的な理由を1つだけ画面に出す
    if not out["funds"] and not out["trade_overall"]:
        last = _ai_local_last_exc[0]
        if isinstance(last, AiUnavailable):
            raise last                            # 未起動・モデル違いなどの案内を失わない
        raise AiUnavailable(
            "ローカルLLMの応答を解釈できませんでした。"
            + (errs[0].rstrip("。") + "。" if errs else "")
            + "設定画面の「接続を確認」で状態をご確認ください。")
    return out


# --------------------------------------------- 市況メモ（外部要因）
# 銘柄ごとの指標だけでは、金利・為替・景気などの外部要因が見えない。
# そこで先に Claude の Web検索で「今日の市況メモ」を作り、それを売買アドバイスに渡す。
# 検索は1回あたり料金がかかるので、メモは一定時間キャッシュして使い回す。
_MARKET_MEMO_HOURS = 12        # この時間内は作り直さない（「市況を取り直す」で強制）
_MARKET_MEMO_MAX_SEARCHES = 6  # 1回のメモで使う検索の上限

_MARKET_MEMO_SYSTEM = (
    "あなたは日本の個人投資家のために、いまの市況を調べて要約するリサーチャーです。"
    "必ず web_search で最新の情報を確かめてから書いてください。記憶だけで書いてはいけません。\n"
    "次の見出しで、日本語の平文（Markdownの記号なし）で、全体700字以内にまとめてください。\n"
    "【金利・中央銀行】米国の政策金利と直近の決定、米10年債・2年債利回り、日銀の政策金利と日本の10年債利回り\n"
    "【為替】ドル円の水準と最近の動き、介入などの話題\n"
    "【株式市場】米国株（S&P500・NASDAQ）、日本株（日経平均・TOPIX）、半導体株の最近の動き\n"
    "【保有に関係する話題】入力の保有商品・資産クラスに特に関係するニュース（あれば）\n"
    "【主なリスク要因】市場で意識されているリスク\n"
    "守ること：数字には必ず日付（いつ時点か）を添える。確認できなかった項目は「確認できず」と書く。"
    "自分の予測は書かない。市場の見方を紹介するときは「〜との見方がある」と出典の見方として書く。"
    "情報源は、中央銀行・政府の発表、大手通信社や経済紙（ロイター、ブルームバーグ、日経、NHKなど）、"
    "取引所・運用会社の資料を優先し、個人ブログやまとめサイトは使わない。"
    "前置きや「調べます」などの断り書きは書かず、最初の見出しから書き始める。"
)


def _memo_body(text: str) -> str:
    """市況メモの本文だけを取り出す（検索前の前置きなどを落とす）。"""
    text = (text or "").strip()
    i = text.find("【")
    return text[i:] if i > 0 else text


def _market_memo(model_key: str, ctx: dict, force: bool = False) -> dict:
    """Web検索で今日の市況メモを作る（キャッシュあり）。

    戻り値: {"text", "sources": [{"title","url"}], "created", "model", "cached"}
    クラウドのClaudeでだけ動く（ローカルLLMはWeb検索ができない）。
    """
    cached = db.get_setting("market_memo", None) or {}
    if cached.get("text") and not force:
        try:
            age = (dt.datetime.now() - dt.datetime.fromisoformat(cached["created"])).total_seconds()
        except (KeyError, ValueError, TypeError):
            age = None
        if age is not None and age < _MARKET_MEMO_HOURS * 3600:
            return dict(cached, text=_memo_body(cached["text"]), cached=True)

    if not _HAS_ANTHROPIC:
        raise AiUnavailable("anthropic パッケージが未インストールです。")
    key = _ai_api_key()
    if not key:
        raise AiUnavailable("APIキーが未設定です。")
    client = anthropic.Anthropic(api_key=key)
    held = sorted({f.get("asset_class") or "" for f in ctx.get("funds", [])} - {""})
    names = [f.get("name") for f in ctx.get("funds", [])][:30]
    today = dt.datetime.now().strftime("%Y年%m月%d日")
    user = (f"今日は{today}（日本時間）です。次の保有に関係する外部要因を調べてまとめてください。\n"
            f"資産クラス: {'、'.join(held) or '不明'}\n保有商品: {'、'.join(n for n in names if n)}")
    messages = [{"role": "user", "content": user}]
    tools = [{"type": "web_search_20250305", "name": "web_search",
              "max_uses": _MARKET_MEMO_MAX_SEARCHES,
              "user_location": {"type": "approximate", "country": "JP", "timezone": "Asia/Tokyo"}}]
    texts, sources, seen = [], [], set()
    for _ in range(3):              # 検索が長引くと pause_turn で一度返ってくるので続きを頼む
        resp = client.messages.create(model=_AI_MODELS[model_key], max_tokens=3000,
                                      system=_MARKET_MEMO_SYSTEM, messages=messages, tools=tools)
        for b in resp.content:
            if getattr(b, "type", None) in ("server_tool_use", "web_search_tool_result"):
                texts, sources, seen = [], [], set()   # 検索の前に書いた分は捨て、最後の検索のあとの本文と出典だけ残す
                continue
            if getattr(b, "type", None) != "text":
                continue
            texts.append(b.text)
            for c in (getattr(b, "citations", None) or []):
                url = getattr(c, "url", None)
                if url and url not in seen:
                    seen.add(url)
                    sources.append({"title": getattr(c, "title", "") or url, "url": url})
        if getattr(resp, "stop_reason", None) != "pause_turn":
            break
        messages = [{"role": "user", "content": user},
                    {"role": "assistant", "content": resp.content}]
    text = _memo_body("".join(texts))
    if not text:
        raise AiUnavailable("市況メモを作れませんでした（検索結果が空でした）。")
    memo = {"text": text, "sources": sources[:12],
            "created": dt.datetime.now().isoformat(timespec="seconds"), "model": model_key}
    db.set_setting("market_memo", memo)
    return dict(memo, cached=False)


_AI_MACRO_PROMPT = (
    "\n\n入力の market_memo は、Web検索で調べた今日の市況（金利・為替・株式市場・リスク要因）です。"
    "次の点で必ず使ってください。\n"
    "- macro_overall: 外部要因をふまえた、ポートフォリオ全体の売買の見立て（3〜4文・240字以内）。"
    "金利・為替・景気の状況が、この人の保有（資産クラス・為替ヘッジの有無・グロース/高配当/半導体/日本株などの偏り）に"
    "どう効きやすいかを結び付け、テクニカル指標の見立てと一致する点・食い違う点を述べる。\n"
    "- trade_overall と funds でも、関係する銘柄には外部要因をひとこと添える"
    "（例：ヘッジなしの外国資産なら為替、グロース株なら金利、半導体なら半導体市況）。関係が薄い銘柄に無理に書かない。\n"
    "外部要因の数字は market_memo にあるものだけを使い、自分で作らない。将来を断定しない。"
)


@app.route("/api/ai-advice")
def api_ai_advice():
    """保有状況をClaudeに1回で問い合わせ、総合・リバランス・銘柄別コメントを返す。"""
    state = _settings_state()
    model_key = state["ai_model"]
    if model_key == "off":
        return jsonify({"ok": False, "disabled": True,
                        "error": "AIアドバイスはオフです（設定画面で有効化できます）。"})

    range_key = request.args.get("range", "1y")
    summaries = _build_summaries(range_key, force=False)
    allocation = _build_allocation(summaries)
    ctx = _build_ai_context(summaries, allocation, range_key)
    if not ctx["funds"]:
        return jsonify({"ok": False, "error": "分析できる保有商品がありません。"})

    # 外部要因：クラウドのClaudeなら、Web検索で作った市況メモを添える（失敗しても助言は続ける）
    market = None
    if model_key != _AI_LOCAL:
        try:
            memo = _market_memo(model_key, ctx,
                                force=request.args.get("refresh_market") in ("1", "true"))
            market = {"text": memo["text"], "sources": memo.get("sources", []),
                      "created": memo.get("created"), "cached": memo.get("cached", False)}
        except Exception as e:      # 検索できなくても、これまでどおりの助言は出す
            market = {"error": (str(e) if isinstance(e, AiUnavailable) else _ai_error_message(e))}
    try:
        if model_key == _AI_LOCAL:
            data = _ai_advice_local(ctx)     # 小分けにして頼む（入力の切り捨てを避ける）
        elif market and market.get("text"):
            ctx_m = dict(ctx, market_memo={"作成日時": market["created"], "内容": market["text"]})
            data = _ai_generate(
                model_key, _AI_SYSTEM_PROMPT + _AI_MACRO_PROMPT,
                "次の保有状況と今日の市況にコメントしてください。\n" + json.dumps(ctx_m, ensure_ascii=False),
                _AI_SCHEMA_MACRO_DEF,
                max_tokens=12000)
        else:
            data = _ai_generate(
                model_key, _AI_SYSTEM_PROMPT,
                "次の保有状況にコメントしてください。\n" + json.dumps(ctx, ensure_ascii=False),
                _AI_SCHEMA,
                max_tokens=12000)   # 日本語＋多数の銘柄でも途中で切れないよう十分な上限
    except AiUnavailable as e:
        return jsonify({"ok": False, "error": str(e)}), 502
    except json.JSONDecodeError:
        return jsonify({"ok": False, "error":
                        "AIの応答を解釈できませんでした。もう一度お試しください。"}), 502
    except Exception as e:
        return jsonify({"ok": False, "error": _ai_error_message(e)}), 502

    return jsonify({"ok": True, "model": model_key,
                    "model_name": _ai_model_name(model_key), "advice": data,
                    "market": market})


_AI_STRATEGY_PROMPT = (
    "あなたは日本の個人投資家の「退職後の取り崩し計画」を見て、方針を助言するアシスタントです。\n"
    "入力は、その人の前提（年齢・退職・年金・生活費・インフレ・想定年利）と、"
    "アプリが計算した試算結果です。試算は月次のシミュレーションで、"
    "取り崩し方法（定額／定率／ガードレール）ごとの資産寿命と、"
    "値動きのブレを乱数で入れたモンテカルロの結果（100歳まで尽きない確率・"
    "100歳時点の中央値と下位10%）、決め打ちの暴落シナリオを含みます。\n"
    "1銘柄に集中している場合は、その銘柄を売って分散資産に買い替える案も含まれます"
    "（売ると譲渡益に約20.315%課税されるため、ブレの無い計算では必ず持ち続けたほうが有利になります。"
    "差が出るのは値動きのブレを入れたときです）。\n\n"
    "重要：methods と 残す割合ごとの結果 には、選べる案が横並びで入っています。"
    "「いまの設定」「設定中」のフラグは、どれが現在の設定かを示すだけの情報です。"
    "現在の設定だからという理由でそれを勧めてはいけません。"
    "必ず全部の案の数字を見比べ、最も良いと判断した案を選んでください"
    "（結果として現在の設定と同じになるのは構いません）。"
    "利用者が設定を変えても、同じ数字を見ているかぎり結論は同じになるはずです。\n"
    "判断の軸：資産が尽きない確率を最優先し、次に下振れたとき（下位10%）の資産、"
    "次に生活費の下限が落ちないこと。100歳時点の中央値の大きさは最後に見ます"
    "（使い切れずに残す額を増やすことが目的ではないため）。\n\n"
    "次をJSONで返してください。\n"
    "- recommendation: 一番よいと思う方針を、取り崩し方法と集中銘柄の扱いの両方について"
    "言い切る（2〜3文・180字以内）。数字の根拠を1つは入れる。"
    "現在の設定と違う場合は、どこをどう変えるかを明示する。\n"
    "- why: そう考える理由（3〜4項目・各60字以内）。試算の数字を引用する。\n"
    "- tradeoff: 逆の選択をした場合に何を得て何を失うかを説明する（2〜3文・160字以内）。\n"
    "- watch: 見落としやすい注意点（2〜3項目・各60字以内）。"
    "勤務先の株なら給与・退職金も同じ会社に依存する点、"
    "モンテカルロは正規分布なので現実の暴落を過小評価しがちな点など。\n\n"
    "守ること：断定的な将来予測をしない。"
    "特定の銘柄の買い推奨をしない。数字はすべて入力にあるものだけを使い、自分で作らない。"
    "「投資助言ではない」と毎項目に書く必要はない（画面に注記がある）。"
    "日本語で、専門用語には短い言い換えを添える。"
)

_AI_STRATEGY_SCHEMA = {
    "type": "object",
    "properties": {
        "recommendation": {"type": "string"},
        "why": {"type": "array", "items": {"type": "string"}},
        "tradeoff": {"type": "string"},
        "watch": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["recommendation", "why", "tradeoff", "watch"],
    "additionalProperties": False,
}


@app.route("/api/ai-strategy", methods=["POST"])
def api_ai_strategy():
    """画面で計算した取り崩しの試算結果をClaudeに渡し、方針の助言を返す。

    試算そのものはブラウザ側（同じ月次シミュレーション）で行い、ここは要約を渡すだけ。
    サーバで計算し直すと画面の数字とずれるため、あえて受け取る形にしている。
    """
    state = _settings_state()
    model_key = state["ai_model"]
    if model_key == "off":
        return jsonify({"ok": False, "disabled": True,
                        "error": "AIアドバイスはオフです（設定画面で有効化できます）。"})

    ctx = request.get_json(force=True, silent=True) or {}
    if not ctx.get("methods"):
        return jsonify({"ok": False, "error": "試算結果がありません。先に「再計算」を実行してください。"})

    try:
        data = _ai_generate(
            model_key, _AI_STRATEGY_PROMPT,
            "次の取り崩し計画の試算結果をもとに助言してください。\n"
            + json.dumps(ctx, ensure_ascii=False),
            _AI_STRATEGY_SCHEMA, max_tokens=4000)
    except AiUnavailable as e:
        return jsonify({"ok": False, "error": str(e)}), 502
    except json.JSONDecodeError:
        return jsonify({"ok": False, "error":
                        "AIの応答を解釈できませんでした。もう一度お試しください。"}), 502
    except Exception as e:
        return jsonify({"ok": False, "error": _ai_error_message(e)}), 502

    return jsonify({"ok": True, "model": model_key,
                    "model_name": _ai_model_name(model_key), "advice": data})


_AI_OVERALL_PROMPT = (
    "あなたは日本の個人投資家の「これからの行動」を一緒に決めるアシスタントです。\n"
    "入力は、その人の資産のいまの姿（保有・資産配分・口座の内訳・含み益・分配金）と、"
    "ライフプランの前提（年齢・退職・年金・企業年金・退職一時金・生活費・インフレ）、"
    "アプリが計算した取り崩しの試算（方式ごとの資産寿命と成功確率）、"
    "手元に置きたい現金の目安と現状、直近の売買シグナルの要約です。\n"
    "画面に出ている数字をそのまま渡しているので、必ずこの数字だけを使って考えてください"
    "（自分で相場観や新しい数字を作らない）。\n\n"
    "個別のメニューには、それぞれの観点の助言がすでに出ています。"
    "ここで求めているのは、それらを踏まえた\u300c全体としてこれから何をするか\u300d です。"
    "資産形成期なのか取り崩し期なのか、退職まで何年か、資産が尽きない見込みはどうか、"
    "現金は足りているか、配分は理想からどれだけ離れているか、1銘柄への集中はどうか、"
    "税と非課税枠（NISA）をどう使うか——これらを一度に見て、優先順位をつけてください。\n\n"
    "次をJSONで返してください。\n"
    "- headline: いまの状況をひとことで言い切る（1〜2文・120字以内）。"
    "資産が十分か・どの局面にいるかが分かるように。\n"
    "- actions: これからの行動を3〜5件。優先度の高い順。各項目は\n"
    "    when: \u300c今すぐ\u300d\u300c今年中\u300d\u300c退職まで\u300d\u300c退職後\u300d のいずれか\n"
    "    title: 何をするか（30字以内・動詞で終える）\n"
    "    why: なぜそうするか（80字以内・入力の数字を1つ引用する）\n"
    "    how: 具体的な進め方（100字以内・金額や順序を含める。"
    "アプリのどの画面で確認できるかに触れてもよい）\n"
    "- risks: 見落としやすい点を2〜3件（各60字以内）。"
    "勤務先の株なら給与・退職金も同じ会社に依存する点、暴落時の順序リスク、"
    "売却益にかかる税や社会保険料への影響など、その人の状況で効くものを選ぶ。\n"
    "- keep: いま変えなくてよいこと・うまくいっていることを1〜2件（各60字以内）。"
    "何もかも変えさせないために、あえて現状維持でよい部分を挙げる。\n\n"
    "守ること：断定的な将来予測をしない。特定の銘柄の買い推奨をしない"
    "（すでに持っている銘柄の売却・配分調整に触れるのは構わない）。"
    "入力に無い数字を作らない。日本語で、専門用語には短い言い換えを添える。"
    "\u300c投資助言ではない\u300dと毎項目に書かない（画面に注記がある）。"
)

_AI_OVERALL_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "when": {"type": "string"},
                    "title": {"type": "string"},
                    "why": {"type": "string"},
                    "how": {"type": "string"},
                },
                "required": ["when", "title", "why", "how"],
                "additionalProperties": False,
            },
        },
        "risks": {"type": "array", "items": {"type": "string"}},
        "keep": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["headline", "actions", "risks", "keep"],
    "additionalProperties": False,
}


# ------------------------------------------------- 3者で討議してから結論を出すモード
# ねらいは「一面的な助言になりにくくすること」。予測が当たるようになるわけではない。
# 役割は性格づけではなく、最大化するものを変えてある。守りと攻めは必ずぶつかり、
# 税の立場が両方に制約をかける——ここに本当の対立があるので討議に中身が出る。
_AI_ROLES = [
    ("guard", "守りの立場", "資産を枯渇させないこと",
     "資産寿命・成功確率・暴落シナリオ・生活防衛資金・取り崩し率"),
    ("growth", "攻めの立場", "長期の購買力（インフレに負けないこと）",
     "想定利回り・インフレ率・現金比率・理想配分との乖離"),
    ("tax", "税と制度の立場", "手取りを最大にすること",
     "NISA温存の進み具合・特定口座の含み益と税・年金・企業年金・退職一時金"),
]

# 各役の主張。「反対する案」を必須にしてあるのは、空欄を許すと全員が褒め合って
# 終わり、討議の形だけになるため。
_AI_ROLE_SCHEMA = {
    "type": "object",
    "properties": {
        "claim": {"type": "string"},         # 主張（何をすべきか）
        "numbers": {"type": "array", "items": {"type": "string"}},   # 根拠にした数字
        "oppose": {"type": "string"},        # 他の立場の案で認められないもの
        "line": {"type": "string"},          # 譲れない一線
    },
    "required": ["claim", "numbers", "oppose", "line"],
    "additionalProperties": False,
}

# 討議の経過。結論（_AI_OVERALL_SCHEMA）に足す形で返す。
_AI_DEBATE_FIELDS = {
    "debate": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "role": {"type": "string"},
                "claim": {"type": "string"},
                "numbers": {"type": "array", "items": {"type": "string"}},
                "oppose": {"type": "string"},
                "line": {"type": "string"},
            },
            "required": ["role", "claim", "numbers", "oppose", "line"],
            "additionalProperties": False,
        },
    },
    "verdict": {"type": "string"},        # どの主張を採り、どれを退けたか
}
_AI_DEBATE_SCHEMA = {
    "type": "object",
    "properties": dict(_AI_OVERALL_SCHEMA["properties"], **_AI_DEBATE_FIELDS),
    "required": _AI_OVERALL_SCHEMA["required"] + ["debate", "verdict"],
    "additionalProperties": False,
}


def _ai_role_prompt(name, goal, basis):
    return (
        f"あなたは日本の個人投資家の資産運用を検討する会議の出席者で、**{name}**です。\n"
        f"あなたが最大化したいのは「{goal}」だけです。他の立場（守り／攻め／税と制度）の"
        "都合は考えなくてよく、自分の立場から見て最善の案を主張してください。\n"
        f"主に見るべき数字: {basis}\n\n"
        "入力はアプリが計算した事実です。**渡された数字だけを使い、相場観や新しい数字を"
        "作らないでください。**\n"
        "次の4つをJSONで返してください。\n"
        "- claim: あなたの立場からの主張（3文以内・200字以内）。具体的な行動を書く\n"
        "- numbers: 根拠にした数字を2〜4個（例「資産寿命 92歳」「現金比率 28%」）。"
        "入力に無い数字を書かないこと\n"
        "- oppose: 他の立場が言いそうな案のうち、**あなたが認められないもの**と理由"
        "（2文以内）。必ず書くこと。ここが空だと会議の意味がありません\n"
        "- line: 譲れない一線（1文）。「ここを割るなら反対」という条件を数字で書く\n"
        "断定を避け『〜を検討できる水準』等の表現にし、投資助言ではない前提で書いてください。"
    )


_AI_JUDGE_PROMPT = (
    "あなたは日本の個人投資家の資産運用会議の**議長**です。\n"
    "守りの立場・攻めの立場・税と制度の立場から、それぞれの主張・根拠・反対意見・"
    "譲れない一線が出そろいました。これらを突き合わせて、**その人がこれから何をするか**を"
    "優先順位つきで決めてください。\n\n"
    "入力には、もとの事実データと3者の主張が入っています。"
    "**数字は入力にあるものだけを使い、新しい数字を作らないでください。**\n\n"
    "- headline: 結論を1文で（60字以内）\n"
    "- actions: 具体的な行動を3〜5個。when は「今すぐ」「今年中」「退職まで」「退職後」の"
    "いずれか。title（何を）・why（なぜ・どの数字から）・how（どうやって）を書く\n"
    "- risks: 見落としやすいリスクを2〜3個\n"
    "- keep: いまのままでよいことを1〜3個\n"
    "- verdict: **どの立場の主張を採り、どれを退けたか**と、その理由（3文以内・250字以内）。"
    "3者が対立した点に必ず触れ、どちらを優先したかを明示すること\n"
    "- debate: 3者の主張をそのまま写す（role は『守りの立場』『攻めの立場』『税と制度の立場』）\n\n"
    "どの立場にも等しく配慮して無難にまとめるのではなく、**この人の状況ではどれを優先すべきか**"
    "を決めてください。ただし誰かの『譲れない一線』を割る場合は、risks にその旨を書くこと。"
)

# 1回で済ませる版（クラウドの強いモデル向け）。3つの立場を書き分けてから統合させる。
# 呼び出しが1回で済むので、費用も時間も討議版の1/4になる。
_AI_DEBATE_ONE_PROMPT = _AI_OVERALL_PROMPT + (
    "\n\n【この回は3者で討議してから結論を出してください】\n"
    "次の3つの立場になりきって、**先にそれぞれの主張を書いてから**、議長として結論を"
    "出してください。立場どうしは必ず対立します。無難に全員の顔を立てず、"
    "この人の状況でどれを優先するかを決めてください。\n"
    "- 守りの立場: 資産を枯渇させないことだけを考える"
    "（資産寿命・成功確率・暴落シナリオ・生活防衛資金・取り崩し率）\n"
    "- 攻めの立場: 長期の購買力だけを考える"
    "（想定利回り・インフレ率・現金比率・理想配分との乖離）\n"
    "- 税と制度の立場: 手取りを最大にすることだけを考える"
    "（NISA温存・特定口座の含み益と税・年金・企業年金・退職一時金）\n\n"
    "debate には3者ぶんを入れ、それぞれ claim（主張）・numbers（根拠にした数字2〜4個）・"
    "oppose（他の立場の案で認められないものと理由。必ず書く）・line（譲れない一線）を"
    "書いてください。verdict には、どの主張を採ってどれを退けたか、対立点に触れながら"
    "3文以内で書いてください。数字は入力にあるものだけを使ってください。"
)


def _ai_overall_debate(model_key, ctx):
    """3者で討議してから結論を出す。

    クラウドの強いモデルは1回の指示で3つの立場を書き分けられるので1回で済ませる。
    ローカルLLMは1回の出力が長くなると書き切れずに崩れるため、役ごとに分けて頼む。
    （銘柄別コメントを小分けにしたのと同じ理由。）
    """
    facts = json.dumps(ctx, ensure_ascii=False)
    if model_key != _AI_LOCAL:
        return _ai_generate(
            model_key, _AI_DEBATE_ONE_PROMPT,
            "次の状況について、3者で討議してから結論を出してください。\n" + facts,
            _AI_DEBATE_SCHEMA, max_tokens=8000)

    speeches = []
    for _key, name, goal, basis in _AI_ROLES:
        d, err = _ai_local_try(_ai_role_prompt(name, goal, basis),
                               "次の状況について、あなたの立場から主張してください。\n" + facts,
                               _AI_ROLE_SCHEMA, max_tokens=2500)
        if not d:
            print(f"[ai] 討議: {name}の主張が返りませんでした（{err}）")
            continue
        speeches.append({"role": name,
                         "claim": str(d.get("claim") or ""),
                         "numbers": [str(x) for x in (d.get("numbers") or [])],
                         "oppose": str(d.get("oppose") or ""),
                         "line": str(d.get("line") or "")})
    if len(speeches) < 2:
        # 1人しか主張できていないなら討議になっていない。従来の1回の助言に戻す。
        raise AiUnavailable(
            f"討議に必要な主張がそろいませんでした（{len(speeches)}/3）。"
            "モデルを変えるか、設定でAIの出しかたを「1つの助言」に戻してお試しください。")

    out = _ai_generate(
        model_key, _AI_JUDGE_PROMPT,
        "もとの事実:\n" + facts + "\n\n3者の主張:\n"
        + json.dumps({"speeches": speeches}, ensure_ascii=False),
        _AI_DEBATE_SCHEMA, max_tokens=4000)
    out["debate"] = speeches          # 写し間違いを避けて、実際の主張で上書きする
    return out


@app.route("/api/ai-overall", methods=["POST"])
def api_ai_overall():
    """資産・ライフプラン・取り崩しの試算をまとめてClaudeに渡し、これからの行動を返す。

    各メニューのAIコメントは、その画面の観点だけで書かれる。ここは横断して
    「全体としてどうするか」を1つにまとめるための入口。試算はブラウザ側の計算結果を
    そのまま受け取る（サーバで計算し直すと画面の数字とずれるため）。
    """
    state = _settings_state()
    model_key = state["ai_model"]
    if model_key == "off":
        return jsonify({"ok": False, "disabled": True,
                        "error": "AIアドバイスはオフです（設定画面で有効化できます）。"})

    ctx = request.get_json(force=True, silent=True) or {}
    if not ctx.get("資産"):
        return jsonify({"ok": False, "error":
                        "資産の情報がありません。銘柄一覧で口数・投資金額を入力してください。"})

    debate = state.get("ai_overall_mode") == "debate"
    try:
        if debate:
            data = _ai_overall_debate(model_key, ctx)
        else:
            data = _ai_generate(
                model_key, _AI_OVERALL_PROMPT,
                "次の状況をもとに、これからの行動を優先順位つきで助言してください。\n"
                + json.dumps(ctx, ensure_ascii=False),
                _AI_OVERALL_SCHEMA, max_tokens=4000)
    except AiUnavailable as e:
        return jsonify({"ok": False, "error": str(e)}), 502
    except json.JSONDecodeError:
        return jsonify({"ok": False, "error":
                        "AIの応答を解釈できませんでした。もう一度お試しください。"}), 502
    except Exception as e:
        return jsonify({"ok": False, "error": _ai_error_message(e)}), 502

    return jsonify({"ok": True, "model": model_key, "mode": "debate" if debate else "one",
                    "model_name": _ai_model_name(model_key), "advice": data})


# ================================================================== 資産プラン
def _dividend_effective_mode(s, annual):
    """分配金の受け取り方を確定する。手動設定が無ければ自動判定：
    特定口座で分配実績があれば「受取」、それ以外（NISA・無分配）は「再投資」。
    （NISAは自動再投資、無分配インデックスは分配自体が無いため）。"""
    raw = s.get("dividend_mode") or ""
    if raw in ("receive", "reinvest"):
        return raw
    is_taxable = (s.get("account_type") != "nisa")
    return "receive" if (is_taxable and annual > 0) else "reinvest"


def _build_dividends(summaries, base_tax):
    """保有中の分配金/配当（現在保有ベース・年額）を集計する。
    base_tax は利益への税率（小数）。受取分の税引後額と、グラフ用の利回りを返す。"""
    items = []
    total_value = sum((s.get("value") or 0) for s in summaries if s.get("ok"))
    recv_gross = recv_net = reinvest_total = tax_total = 0.0
    recv_value = 0.0     # 「受取」に設定した分配金あり商品の評価額（取り崩さずに維持する）
    for s in summaries:
        # 売却済みはもう受け取らないので、分配金の一覧にも載せない
        if not s.get("ok") or s.get("sold_out"):
            continue
        val = s.get("value") or 0
        dy = s.get("div_yield") or 0
        annual = round(dy * val)
        eff = _dividend_effective_mode(s, annual)
        is_taxable = (s.get("account_type") != "nisa")
        # 分配金への課税：特定口座の普通分配金は税率どおり、NISAは非課税
        after_tax = round(annual * (1 - base_tax)) if is_taxable else annual
        if annual > 0 and eff == "receive":
            recv_gross += annual
            recv_net += after_tax
            tax_total += (annual - after_tax)
            recv_value += val
        elif annual > 0:
            reinvest_total += annual
        items.append({
            "watch_id": s.get("watch_id"), "name": s.get("name"),
            "broker": s.get("broker") or "", "account": s.get("account") or "",
            "kind": s.get("kind") or "fund",
            "account_type": s.get("account_type") or "taxable",
            "value": round(val), "div_ttm": s.get("div_ttm") or 0,
            "div_annual": s.get("div_annual") or 0, "div_basis": s.get("div_basis") or "ttm",
            "latest_price": s.get("latest_price"),
            "yield": round(dy * 100, 2), "annual": annual,
            "after_tax": after_tax if annual > 0 else 0,
            "mode_raw": s.get("dividend_mode") or "",
            "mode": eff, "taxable": is_taxable,
        })
    # 資産推移グラフ用の利回り（運用資産全体に対する年率）。分配金あり/なしを区別せず
    # 全体を取り崩し対象とするため、全体の評価額に対する率で返す。
    gy = (recv_gross / total_value) if total_value > 0 else 0.0
    ny = (recv_net / total_value) if total_value > 0 else 0.0
    return {
        "items": items,
        "receive_gross": round(recv_gross), "receive_net": round(recv_net),
        "reinvest_total": round(reinvest_total), "tax": round(tax_total),
        "receive_value": round(recv_value),   # 分配金を生む商品の評価額（参考）
        "receive_gross_yield": round(gy, 6), "receive_net_yield": round(ny, 6),
        "base_tax": round(base_tax, 5),
    }


@app.route("/api/watchlist/dividend-mode", methods=["POST"])
def api_watchlist_dividend_mode():
    """分配金の受け取り方を設定する（receive=受取 / reinvest=再投資 / 空=自動判定）。"""
    data = request.get_json(silent=True) or {}
    watch_id = data.get("watch_id")
    if watch_id is None:
        return jsonify({"ok": False, "error": "watch_id が必要です。"}), 400
    saved = db.set_dividend_mode(int(watch_id), data.get("mode") or "")
    return jsonify({"ok": True, "mode": saved})


# 積立シミュレーション・分配金・目標(FIRE)進捗のための設定と現況を返す。
@app.route("/api/withdraw-plan", methods=["POST"])
def api_withdraw_plan():
    """「今年の取り崩し指示書」：売る必要のある金額を、どの保有からいくら売るかに割り当てる。

    試算（取り崩し戦略）は資産をひとかたまりで扱うが、実際に売るときは
    「どの口座のどの商品を、いくら」まで決める必要がある。同じ画面の中で
    迷わないよう、リバランスと同じ売却ルールで割り当てる：

      1. NISAは温存し、課税される特定口座から先に売る
      2. 「売却不可」の保有は売らない。「一部売却可」は評価額の50%まで
      3. 同じ口座の中では 売り時（高値圏）→ 中立 → 安値圏 の順に売る
      4. 譲渡益税は「売却額 × 含み益の割合 × 税率」で概算する（特定口座のみ）
    """
    data = request.get_json(silent=True) or {}
    try:
        amount = max(0.0, float(data.get("amount") or 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "金額は数値で指定してください。"}), 400

    plan = db.get_setting("plan", {}) or {}
    t_rate = (plan.get("tax") if plan.get("tax") is not None else 20.315) / 100.0
    summaries = [s for s in _build_summaries("1y", force=False)
                 if s.get("ok") and not s.get("sold_out") and (s.get("value") or 0) > 0]

    excluded, cands = [], []
    for s in summaries:
        policy = s.get("sell_policy") or "full"
        val = float(s.get("value") or 0)
        if policy == "locked":
            excluded.append({"watch_id": s["watch_id"], "name": s.get("name") or "",
                             "broker": s.get("broker") or "", "value": round(val),
                             "reason": "🔒 売却不可に設定されています"})
            continue
        cap = PARTIAL_SELL_RATIO if policy == "partial" else 1.0
        ts = _timing_score(s)
        timing, timing_label = _sell_timing(ts)
        inv = float(s.get("invested") or 0)
        gain_ratio = max(0.0, min(1.0, (val - inv) / val)) if val > 0 else 0.0
        cands.append({
            "watch_id": s["watch_id"], "name": s.get("name") or "",
            "broker": s.get("broker") or "", "account_type": s.get("account_type") or "taxable",
            "kind": s.get("kind") or "fund", "value": val, "invested": inv,
            "sellable": val * cap, "policy": policy,
            "gain_ratio": gain_ratio, "timing": timing, "timing_label": timing_label,
            "ts": ts,
        })

    # NISA温存：特定口座を先に、同じ口座では売り時（tsが小さい＝過熱）から売る
    order = {"good": 0, "neutral": 1, "bad": 2}
    cands.sort(key=lambda c: (0 if c["account_type"] != "nisa" else 1,
                              order.get(c["timing"], 1), -c["value"]))

    left = amount
    rows = []
    for c in cands:
        if left <= 0:
            break
        take = min(c["sellable"], left)
        if take <= 0:
            continue
        left -= take
        gain = take * c["gain_ratio"]
        tax = 0.0 if c["account_type"] == "nisa" else gain * t_rate
        rows.append({
            "watch_id": c["watch_id"], "name": c["name"], "broker": c["broker"],
            "account_type": c["account_type"], "kind": c["kind"],
            "sell": round(take), "value": round(c["value"]), "invested": round(c["invested"]),
            "gain": round(gain), "tax": round(tax), "net": round(take - tax),
            "after": round(c["value"] - take), "policy": c["policy"],
            "timing": c["timing"], "timing_label": c["timing_label"],
            "gain_pct": round(c["gain_ratio"] * 100, 1),
        })

    tax_total = sum(r["tax"] for r in rows)
    return jsonify({"ok": True, "amount": round(amount),
                    "rows": rows, "excluded": excluded,
                    "sell_total": round(sum(r["sell"] for r in rows)),
                    "tax_total": round(tax_total),
                    "net_total": round(sum(r["net"] for r in rows)),
                    "short": round(max(0.0, left)),
                    "tax_rate": round(t_rate * 100, 3),
                    "nisa_used": round(sum(r["sell"] for r in rows
                                           if r["account_type"] == "nisa"))})


@app.route("/api/plan", methods=["GET", "POST"])
def api_plan():
    if request.method == "POST":
        data = request.get_json(force=True, silent=True) or {}
        plan = db.get_setting("plan", {}) or {}
        for k in ("goal", "monthly", "return_rate",
                  "current_age", "retire_age", "pension_age",
                  "pension_monthly", "spend_monthly", "inflation",
                  "cash", "bonds", "tax", "emergency_months", "near_term", "near_term_age",
                  "draw_rate", "conc_keep",
                  # ガードレール運用の記録：基準の引出率(%)と、いま採用している生活費(月額)
                  "guard_base_rate", "guard_spend",
                  # 年金の改定はインフレより抑えられる（マクロ経済スライド）
                  "pension_slide",
                  # 退職一時金（受け取る年齢・金額）と企業年金（開始年齢・月額・受給年数）
                  "lump_age", "lump_amount",
                  "corp_pension_age", "corp_pension_monthly", "corp_pension_years"):
            if k in data:
                try:
                    plan[k] = float(data.get(k) or 0)
                except (TypeError, ValueError):
                    plan[k] = 0
        # 取り崩し方法は数値ではなく種別（定額／定率／ガードレール）
        if "draw_method" in data:
            m = str(data.get("draw_method") or "fixed")
            plan["draw_method"] = m if m in ("fixed", "percent", "guardrail") else "fixed"
        # 前回いつ見直したか（YYYY-MM）。年1回の見直しを促すために持つ
        if "guard_checked" in data:
            plan["guard_checked"] = str(data.get("guard_checked") or "")[:7]
        db.set_setting("plan", plan)
        return jsonify({"ok": True})

    summaries = _build_summaries(request.args.get("range", "1y"), force=False)
    holdings, total_value, total_invested = [], 0, 0
    nisa_value, nisa_invested, taxable_value, taxable_invested = 0, 0, 0, 0
    for s in summaries:
        if not s.get("ok"):
            continue
        val = s.get("value") or 0
        inv = s.get("invested") or 0
        is_nisa = (s.get("account_type") == "nisa")
        holdings.append({
            "watch_id": s["watch_id"], "name": s.get("name"),
            "account": s.get("account") or "", "broker": s.get("broker") or "",
            "value": round(val), "account_type": s.get("account_type") or "taxable",
            # 「今年の取り崩し指示書」で、どれをいくら売るか・概算税を出すために使う
            "invested": round(inv), "sell_policy": s.get("sell_policy") or "full",
            "kind": s.get("kind") or "fund", "score": s.get("score"),
            "verdict": s.get("verdict") or "",
        })
        total_value += val
        total_invested += inv
        if is_nisa:
            nisa_value += val; nisa_invested += inv
        else:
            taxable_value += val; taxable_invested += inv
    plan = db.get_setting("plan", {}) or {}
    base_tax = (plan.get("tax") if plan.get("tax") is not None else 20.315) / 100.0
    dividends = _build_dividends(summaries, base_tax)
    return jsonify({"ok": True, "total_value": round(total_value),
                    "total_invested": round(total_invested),
                    "nisa_value": round(nisa_value), "nisa_invested": round(nisa_invested),
                    "taxable_value": round(taxable_value), "taxable_invested": round(taxable_invested),
                    "holdings": holdings, "plan": plan, "dividends": dividends})


_AI_PLAN_PROMPT = (
    "あなたは投資信託ポートフォリオの資産形成と、リタイア後の取り崩し（資産寿命）を見立てるアシスタントです。"
    "入力の資産配分・保有商品・ライフプラン前提（年齢・退職・年金・生活費・インフレ率・資産寿命の試算結果）を踏まえ、"
    "次をJSONで返してください。\n"
    "- base_return / optimistic_return / pessimistic_return: 長期(10年以上)の現実的な年率リターン%（標準/楽観/悲観、数値）。"
    "過度に楽観的にせず、株式インデックスの長期実績（年率おおむね数%〜7%程度）や分散状況を踏まえる。\n"
    "- comment_growth: 資産形成・目標達成の見通しコメント（日本語2〜3文）。\n"
    "- comment_drawdown: リタイア後の取り崩し戦略のコメント（資産寿命・年金とのバランス・インフレ・注意点や工夫）を日本語2〜3文。"
    "前提が未設定なら、設定を促す一言でよい。\n"
    "現金(cash)・債券(bonds)がある場合は、それらを含めた総資産(current_total)で見立て、"
    "退職〜年金開始までの取り崩しに現金・債券のクッションをどう使うか等にも触れてください。"
    "現金・債券は値上がりを見込まない安定資産である点に留意する。\n"
    "年金は pension_growth_pct（＝インフレ率−マクロ経済スライド）の率でしか増えません。"
    "物価上昇に追いつかず実質的に目減りする点を踏まえてください。\n"
    "dividend_income_after_tax_yearly（受取に設定した分配金・配当の税引後の年間キャッシュ収入）が"
    "ある場合は、取り崩し期にこのインカムが売却額を軽減する点に comment_drawdown で触れてください。\n"
    "これは機械的な参考情報であり、将来を保証する投資助言ではありません。"
)

_AI_PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "base_return": {"type": "number"},
        "optimistic_return": {"type": "number"},
        "pessimistic_return": {"type": "number"},
        "comment_growth": {"type": "string"},
        "comment_drawdown": {"type": "string"},
    },
    "required": ["base_return", "optimistic_return", "pessimistic_return",
                 "comment_growth", "comment_drawdown"],
    "additionalProperties": False,
}


@app.route("/api/ai-plan")
def api_ai_plan():
    """AIにポートフォリオの長期期待リターン（標準/楽観/悲観）を見積もらせる。"""
    state = _settings_state()
    if state["ai_model"] == "off":
        return jsonify({"ok": False, "disabled": True,
                        "error": "AIはオフです（設定画面で有効化できます）。"})
    summaries = _build_summaries(request.args.get("range", "1y"), force=False)
    allocation = _build_allocation(summaries)
    plan = db.get_setting("plan", {}) or {}
    _fund_total = round(sum((s.get("value") or 0) for s in summaries if s.get("ok")))
    _cash, _bonds = round(plan.get("cash", 0) or 0), round(plan.get("bonds", 0) or 0)
    _base_tax = (plan.get("tax") if plan.get("tax") is not None else 20.315) / 100.0
    _div = _build_dividends(summaries, _base_tax)
    ctx = {
        "current_fund_value": _fund_total,
        "cash": _cash,
        "bonds": _bonds,
        "current_total": _fund_total + _cash + _bonds,   # 投信＋現金＋債券
        # 「受取」に設定した分配金・配当の税引後キャッシュ収入（年・現在保有ベース）。
        # 取り崩し期に売却額を軽減する。再投資分は運用資産に留まる想定。
        "dividend_income_after_tax_yearly": _div.get("receive_net", 0),
        "dividend_reinvested_yearly": _div.get("reinvest_total", 0),
        "goal": plan.get("goal", 0),
        "monthly_contribution": plan.get("monthly", 0),
        "life_plan": {
            "current_age": plan.get("current_age", 0),
            "retire_age": plan.get("retire_age", 0),
            "pension_start_age": plan.get("pension_age", 0),
            "pension_monthly": plan.get("pension_monthly", 0),
            "spend_monthly": plan.get("spend_monthly", 0),
            "inflation_pct": plan.get("inflation", 0),
            # 年金はマクロ経済スライドで物価上昇をそのまま反映しない。
            # 渡さないと「年金は物価どおり増える」前提でコメントされてしまう。
            "pension_slide_pct": (plan.get("pension_slide")
                                  if plan.get("pension_slide") is not None else 0.4),
            "pension_growth_pct": round(max(0.0, (plan.get("inflation") or 0)
                                            - (plan.get("pension_slide")
                                               if plan.get("pension_slide") is not None
                                               else 0.4)), 2),
        },
        "allocation": [{"name": c.get("name"), "current_pct": c.get("share")}
                       for c in ((allocation or {}).get("classes") or []) if c.get("share")],
    }
    try:
        data = _ai_generate(
            state["ai_model"], _AI_PLAN_PROMPT,
            "次のポートフォリオの長期期待リターンを見積もってください。\n"
            + json.dumps(ctx, ensure_ascii=False),
            _AI_PLAN_SCHEMA, max_tokens=1500)
    except AiUnavailable as e:
        return jsonify({"ok": False, "error": str(e)}), 502
    except Exception as e:
        return jsonify({"ok": False, "error": _ai_error_message(e)}), 502
    return jsonify({"ok": True, "model": state["ai_model"],
                    "model_name": _ai_model_name(state["ai_model"]), "prediction": data})


# ================================================================== バックアップ
@app.route("/api/export")
def api_export():
    """登録内容（商品・保有・評価額履歴・設定）をJSONファイルとしてダウンロードさせる。
    価格キャッシュは再取得できるので含めない。設定はAPIキーも含めてそのまま復元できる
    ようにしているため、書き出したファイルの取り扱いには注意が必要（画面にも明記）。"""
    denied = _deny_remote("バックアップの書き出し")
    if denied:
        return denied
    data = db.export_data()
    body = json.dumps(data, ensure_ascii=False, indent=1)
    fname = "fund-timing-backup-" + dt.date.today().strftime("%Y%m%d") + ".json"
    return Response(body, mimetype="application/json; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@app.route("/api/import", methods=["POST"])
def api_import():
    """バックアップJSONから復元する（保有・評価額履歴は全置き換え）。"""
    denied = _deny_remote("バックアップの復元")
    if denied:
        return denied
    data = request.get_json(force=True, silent=True)
    if data is None:
        return jsonify({"ok": False, "error": "JSONを読み取れませんでした。"}), 400
    try:
        counts = db.import_data(data)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, "counts": counts,
                    "exported_at": data.get("exported_at", "")})


# ------------------------------------------------------------------ 起動
def _port_is_free(port, host="127.0.0.1"):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _find_free_port(preferred, host="127.0.0.1"):
    """preferred が空いていればそれを、ダメなら別の空きポートを返す。

    macOSでは 5000 を AirPlay 受信機能が使うため、既定は 8765 にしている。
    """
    if _port_is_free(preferred, host):
        return preferred
    # 近くの候補をいくつか試す
    for p in (preferred + 1, preferred + 2, 8000, 8080, 8888, 3000):
        if _port_is_free(p, host):
            return p
    # 最後はOSに空きポートを割り当ててもらう
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


def _lan_ip():
    """このMacのLAN内IPアドレスを推定する（外部へは通信しない）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return None
    finally:
        s.close()


# インターフェイス名から、他の端末がつながる見込みの高さで並べるための重み。
# Wi-Fi・有線（en0/en1…）を優先し、VPN(utun)・仮想マシン(vmnet/vboxnet)・
# ブリッジ(bridge)は後ろに回す。これらのアドレスを案内してしまうと、
# 同じWi-Fiにいる端末からは絶対につながらない。
_IFACE_KIND = [
    ("en", "Wi-Fi・有線", 0),
    ("eth", "有線", 0),
    ("bridge", "ブリッジ・仮想", 3),
    ("utun", "VPN", 4),
    ("ipsec", "VPN", 4),
    ("ppp", "VPN・テザリング", 4),
    ("vmnet", "仮想マシン", 5),
    ("vboxnet", "仮想マシン", 5),
    ("docker", "Docker", 5),
    ("awdl", "AirDrop", 6),
    ("llw", "AirDrop", 6),
]


def _iface_kind(name):
    """インターフェイス名から (説明, 並び順) を返す。"""
    for prefix, label, rank in _IFACE_KIND:
        if name.startswith(prefix):
            return label, rank
    return "", 2


def _lan_ifaces():
    """このMacのLAN内IPv4を、インターフェイス名つきで列挙する。

    [(IP, インターフェイス名, 説明), ...] を「他の端末からつながりやすい順」で返す。
    既定の経路のIP（_lan_ip）だけを案内すると、VPNや仮想マシンのアドレスを
    掴んでいるときに、同じWi-Fiの端末からは決してつながらないURLを表示して
    しまうため、種類が分かる形で全部出す。
    """
    found = []       # (rank, ip, iface, label)
    seen = set()
    try:             # macOS/Linux: ifconfig からインターフェイス名つきで拾う
        import subprocess
        out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=3).stdout
        iface = ""
        for line in out.splitlines():
            m = re.match(r"^([A-Za-z0-9_.:-]+):", line)
            if m:
                iface = m.group(1)
                continue
            m = re.search(r"\binet (\d+\.\d+\.\d+\.\d+)", line)
            if m and not m.group(1).startswith("127."):
                ip = m.group(1)
                if ip in seen:
                    continue
                seen.add(ip)
                label, rank = _iface_kind(iface)
                found.append((rank, ip, iface, label))
    except Exception:
        pass
    if not found:    # ifconfig が使えない環境向けの保険
        for ip in _lan_ips_fallback():
            if ip not in seen:
                seen.add(ip)
                found.append((2, ip, "", ""))
    primary = _lan_ip()
    # 既定の経路のIPは、同じ種類の中では先に出す（多くの場合これで正しい）
    found.sort(key=lambda t: (t[0], t[1] != primary, t[2]))
    return [(ip, iface, label) for _r, ip, iface, label in found]


def _lan_ips_fallback():
    """ifconfig が無い環境で、ホスト名の解決からIPv4を拾う。"""
    ips = []
    primary = _lan_ip()
    if primary:
        ips.append(primary)
    try:
        for res in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = res[4][0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    return ips


def _open_when_ready(url, host, port, timeout=20.0):
    """サーバが接続を受け付けられるようになってからブラウザを開く。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                break
        except OSError:
            time.sleep(0.3)
    try:
        webbrowser.open(url)
    except Exception:
        pass


def _run_check(codes):
    """指定コードで実際にデータ取得を試し、サイトの応答内容を表示する診断ツール。"""
    import requests

    # 個別株ティッカー（例: 6501.JP / 6501.T）なら株価の診断
    m = re.fullmatch(r"(\d{4})\.(JP|T)", codes.strip().upper())
    if m:
        ticker = m.group(1) + ".JP"
        print("=" * 56)
        print(f"診断: 個別株の株価取得テスト（{ticker}）")
        print("=" * 56)
        for label, fetcher in (("Stooq", fund_data._fetch_stock_stooq),
                               ("yfinance", fund_data._fetch_stock_yfinance),
                               ("Yahoo", fund_data._fetch_stock_yahoo)):
            try:
                rows = fetcher(ticker)
                print(f"[{label}] OK: {len(rows)}件（{rows[0][0]} 〜 {rows[-1][0]}） "
                      f"最新終値 {rows[-1][1]}")
            except Exception as e:
                print(f"[{label}] エラー: {e}")
        print("=" * 56)
        print("この出力をそのままコピーして共有してください。")
        return

    isin, assoc = parse_identifier(codes)
    print("=" * 56)
    print("診断: データ取得テスト")
    print(f"  入力: {codes}")
    print(f"  ISIN     : {isin}")
    print(f"  協会コード : {assoc}")
    print("=" * 56)
    params = {}
    if isin:
        params["isinCd"] = isin
    if assoc:
        params["associFundCd"] = assoc

    sess = requests.Session()
    sess.headers.update(fund_data._BROWSER_HEADERS)
    try:
        d = sess.get(fund_data.DETAIL_URL, params=params, timeout=30)
        print(f"[1] 詳細ページ: HTTP {d.status_code}  {d.headers.get('content-type','')}"
              f"  {len(d.content)} bytes")
    except Exception as e:
        print(f"[1] 詳細ページ: 例外 {e}")

    try:
        r = sess.get(fund_data.CSV_URL, params=params, timeout=30,
                     headers={"Referer": fund_data.DETAIL_URL,
                              "Accept": "text/csv,application/csv,text/plain,*/*"})
        print(f"[2] CSV取得  : HTTP {r.status_code}  {r.headers.get('content-type','')}"
              f"  {len(r.content)} bytes")
        r.encoding = "cp932"
        text = r.text or ""
        print("---- 応答の先頭400文字 ----")
        print(text[:400])
        print("---------------------------")
        if "," in text and not text.lstrip()[:1] == "<":
            try:
                series = fund_data.parse_csv(text, isin or "", assoc or "", "")
                print(f"[3] 解析OK: {len(series.dates)}件 "
                      f"（{series.dates[0]} 〜 {series.dates[-1]}）")
            except Exception as e:
                print(f"[3] 解析エラー: {e}")
        else:
            print("[3] CSVらしいデータではありません（上の先頭400文字を確認してください）。")
    except Exception as e:
        print(f"[2] CSV取得: 例外 {e}")
    print("=" * 56)
    print("この出力をそのままコピーして共有してください。")


def main():
    global DEMO_MODE
    parser = argparse.ArgumentParser(description="投資信託 売り時・買い時サイン アプリ")
    parser.add_argument("--demo", action="store_true", help="ダミーデータで起動（ネット不要）")
    parser.add_argument("--port", type=int, default=8765,
                        help="ポート番号（既定: 8765。使用中なら自動で別のポートを探します）")
    parser.add_argument("--no-browser", action="store_true", help="ブラウザを自動で開かない")
    parser.add_argument("--db", default=None, help="内部DBファイルのパス（既定: funds.db）")
    parser.add_argument("--lan", action="store_true",
                        help="同じWi-Fi内の他端末（スマホ等）からもアクセスできるようにする")
    parser.add_argument("--check", metavar="ISIN,協会コード",
                        help="診断: 指定コードで実際の取得を試し、サイトの応答を表示する")
    args = parser.parse_args()

    if args.check:
        _run_check(args.check)
        return

    if args.db:
        db.DB_PATH = args.db
    if args.demo:
        DEMO_MODE = True
        import demo_data
        fund_data.set_fetch_override(demo_data.demo_csv)
        fund_data.set_stock_override(demo_data.demo_stock_csv)
        fund_data.set_stock_dividend_override(demo_data.demo_stock_dividends)
        if not args.db:
            db.DB_PATH = db.os.path.join(db.os.path.dirname(db.DB_PATH), "funds.demo.db")

    db.init_db()

    if args.demo:
        db.clear_cache()  # デモは毎回新しいダミーで（テーブル作成後に実行）
        print(f"[demo] ダミーデータで起動します（DB: {db.DB_PATH}）")
    else:
        print(f"設定・登録の保存先（内部DB）: {db.DB_PATH}")
        print("　※ この場所に保存されるため、アプリのフォルダを入れ替えても引き継がれます。")

    # --lan 指定時は全インターフェイスで待ち受け、他端末からアクセス可能にする
    bind_host = "0.0.0.0" if args.lan else "127.0.0.1"
    port = _find_free_port(args.port, bind_host)
    local_url = f"http://127.0.0.1:{port}"

    if port != args.port:
        print(f"ポート {args.port} は使用中のため、{port} で起動します"
              "（macOSではポート5000はAirPlayが使用します）。")
    # 必要なライブラリが入っていないと、画面を開いてから初めて気づくことになる。
    # 起動時に名前を挙げて、入れ方まで出す。
    missing = []
    for mod, why in (("plotly", "グラフの表示"), ("pandas", "価格データの集計"),
                     ("requests", "基準価額・株価の取得")):
        try:
            __import__(mod)
        except Exception:
            missing.append((mod, why))
    if missing:
        print("\n⚠️ 次のライブラリが入っていないため、一部の機能が使えません：")
        for mod, why in missing:
            print(f"    {mod}（{why}）")
        print("  このフォルダで次を実行し、アプリを起動し直してください：")
        print(f"    ./.venv/bin/pip install {' '.join(m for m, _w in missing)}\n")

    print(f"投資信託サインアプリを起動しました → {local_url}")
    if args.lan:
        ifaces = _lan_ifaces()
        if ifaces:
            def _line(item):
                ip, iface, label = item
                tag = (f"   ← {iface}" + (f"（{label}）" if label else "")) if iface else ""
                return f"    http://{ip}:{port}{tag}"

            print("─" * 48)
            print("📱 他の端末（同じWi-Fi）からは次のURLを開いてください：")
            print(_line(ifaces[0]))
            if len(ifaces) > 1:
                print("  つながらない場合は、こちらのURLも試してください：")
                for it in ifaces[1:5]:
                    print(_line(it))
                print("  ※ VPN・仮想マシン・AirDropのアドレスでは、"
                      "同じWi-Fiの端末からはつながりません。")
            print("─" * 48)
            print("※ IPアドレスは起動のたびに変わることがあります。"
                  "他の端末では、必ずここに表示されているURLを開いてください。")
            print("※ 同じWi-Fi/LANに接続している必要があります"
                  "（スマホの4G/5G回線ではつながりません）。")
            print("※ つながらないときは、システム設定 → ネットワーク → ファイアウォールで"
                  "受信の許可を確認してください。")
            print("※ このURLを知っている同一ネットワーク内の端末は誰でも閲覧できます。")
        else:
            print("LAN内のIPアドレスを取得できませんでした。ネットワーク接続を確認してください。")
    else:
        print("（他の端末からアクセスするには、いったん終了して `--lan` を付けて起動してください）")
    print("ブラウザが自動で開かない場合は、上のURLをブラウザに貼り付けてください。")
    print("終了するには Ctrl+C を押してください。")
    if not args.no_browser:
        threading.Thread(target=_open_when_ready, args=(local_url, "127.0.0.1", port), daemon=True).start()
    # 起動時に最新の基準価額を強制取得し、当日分を表・グラフ・評価額へ反映（非ブロッキング）
    threading.Thread(target=_startup_price_refresh, daemon=True).start()
    # threaded=True: AIアドバイスや価格取得など時間のかかる処理の実行中でも
    # 他の操作（画面遷移・更新）をブロックしないよう複数リクエストを並行処理する
    app.run(host=bind_host, port=port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
