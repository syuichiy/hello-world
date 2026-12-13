#!/usr/bin/env python3
"""投資信託サインアプリを、Claude などのエージェントから操作するための MCP サーバー。

画面でできることは全部 JSON API を通っているので、それを MCP の「道具」として
包み直すだけで、日本語のまま操作できるようになる。

  例）「いま売り時の銘柄は？」「日立を100株、4,200円で買ったと記録して」
      「85歳まで資産がもつか試算して」

つなぎ方は README の「エージェントから操作する」を参照。

■ 公開しないもの（意図的に外している）
  - /api/export      ... APIキーを平文で返す。会話の記録に残ると漏れる。
  - /api/import      ... データベース全体を一発で置き換える。取り返しがつかない。
  - /api/settings の更新 ... APIキーを書き換えられる。
  - /api/trades/import ... CSVの取り込み。どの保有に当てるかを人が見ないと、
                           別口座のデータを上書きしてしまう（実際に起きている）。
                           下見（import_trades_preview）までは読み取りとして出す。

依存ライブラリはなし（Python標準だけで動く）。
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

APP_HOST = "127.0.0.1"
PORT_CANDIDATES = list(range(8765, 8776)) + [5000, 8080]
PROTOCOL_FALLBACK = "2024-11-05"

# 更新の取得元。公開リポジトリなので、認証は要らない。
REPO_URL = "https://github.com/syuichiy/hello-world"
REPO_BRANCH = "claude/cats-human-society-article-ka88yv"
REPO_SUBDIR = "fund-timing"              # リポジトリ内のアプリ本体の位置
APP_DIR = os.path.dirname(os.path.abspath(__file__))
WORK_DIR = os.path.join(os.path.expanduser("~"), ".fund-timing")
REPO_DIR = os.path.join(WORK_DIR, "repo")
LOG_PATH = os.path.join(WORK_DIR, "app.log")
# 更新で触らないもの（利用者の環境と記録）
KEEP = (".venv", "__pycache__", ".git")
KEEP_EXT = (".db", ".zip", ".log")

_state = {"port": None, "read_only": False, "branch": REPO_BRANCH}


# ----------------------------------------------------------------- アプリへの接続
class AppError(Exception):
    """アプリ側が返したエラー。利用者向けの日本語をそのまま持つ。"""


def _request(method, path, body=None, timeout=120):
    url = f"http://{APP_HOST}:{_state['port']}{path}"
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read()
    except (urllib.error.URLError, OSError) as e:
        raise AppError(
            f"アプリにつながりません（{url}）。\n"
            "アプリを起動してから、もう一度お試しください。") from e
    try:
        out = json.loads(raw)
    except ValueError:
        raise AppError(f"アプリの応答を読めませんでした（{path}）。")
    if isinstance(out, dict) and out.get("ok") is False:
        raise AppError(out.get("error") or f"アプリがエラーを返しました（{path}）。")
    return out


def get(path, **params):
    q = {k: v for k, v in params.items() if v is not None}
    if q:
        path += ("&" if "?" in path else "?") + urllib.parse.urlencode(q)
    return _request("GET", path)


def post(path, body):
    _require_write()
    return _request("POST", path, body)


def delete(path, body):
    _require_write()
    return _request("DELETE", path, body)


def _require_write():
    if _state["read_only"]:
        raise AppError("読み取り専用で起動しているため、変更はできません。"
                       "（--read-only を外して起動し直してください）")


def find_app(port=None):
    """アプリが待ち受けているポートを探す。見つからなければ None。

    アプリは既定の8765が使用中だと別のポートへずれるので、順に当たる。
    """
    for p in ([port] if port else PORT_CANDIDATES):
        try:
            with urllib.request.urlopen(
                    f"http://{APP_HOST}:{p}/api/version", timeout=2) as r:
                if json.loads(r.read()).get("ok"):
                    return p
        except Exception:
            continue
    return None


# ----------------------------------------------------------------- 出力を小さくする
# 生のAPI応答は日次データの配列などで非常に長い。そのまま渡すとエージェントの
# 読める量を食いつぶすので、道具ごとに必要な形へ削る。
def yen(v):
    try:
        return f"{round(float(v)):,}"
    except (TypeError, ValueError):
        return "—"


def pct(v, digits=1):
    try:
        return f"{float(v):.{digits}f}%"
    except (TypeError, ValueError):
        return "—"


def table(rows, headers):
    """読みやすい表にする（エージェントも人も読める）。"""
    if not rows:
        return "（該当なし）"
    cols = [[str(h)] + [str(r[i]) for r in rows] for i, h in enumerate(headers)]
    w = [max(len(x) for x in c) for c in cols]
    out = ["  ".join(h.ljust(w[i]) for i, h in enumerate(headers)),
           "  ".join("-" * x for x in w)]
    for r in rows:
        out.append("  ".join(str(c).ljust(w[i]) for i, c in enumerate(r)))
    return "\n".join(out)


# ----------------------------------------------------------------- 道具（読み取り）
def t_list_holdings(range="1y"):
    d = get("/api/watchlist/analyze", range=range)
    all_items = d.get("items", [])
    # 画面（app.js）と同じく、全額売却済みのものは売り時／買い時の判定に出さない
    items = [it for it in all_items if not it.get("sold_out")]
    sold = [it for it in all_items if it.get("sold_out")]
    # アプリは評価額を value、投資額を invested、損益を pl / pl_pct で返す
    total = sum(float(it.get("value") or 0) for it in items)
    invested = sum(float(it.get("invested") or 0) for it in items
                   if it.get("value") is not None)
    rows = []
    for it in items:
        v = it.get("value")
        rows.append([
            it.get("watch_id"),
            (it.get("name") or "")[:34],
            it.get("broker") or "—",
            it.get("account_type") or it.get("account") or "—",
            it.get("verdict") or "—",
            yen(v),
            yen(it.get("pl")),
            pct(it.get("pl_pct")),
            pct(float(v) / total * 100) if v and total else "—",
        ])
    pl_total = total - invested if invested else None
    out = (f"保有 {len(rows)}件 ／ 評価額合計 {yen(total or None)}円"
           f"（投資額 {yen(invested or None)}円・損益 {yen(pl_total)}円）\n\n")
    out += table(rows, ["ID", "商品名", "証券会社", "口座", "判定",
                        "評価額", "損益", "損益率", "比率"])
    if sold:
        srows = [[it.get("watch_id"), (it.get("name") or "")[:34],
                  it.get("broker") or "—",
                  it.get("account_type") or it.get("account") or "—",
                  yen(it.get("realized"))] for it in sold]
        out += (f"\n\n全額売却済み {len(srows)}件（判定の対象外）\n\n"
                + table(srows, ["ID", "商品名", "証券会社", "口座", "実現損益"]))
    return out


def t_get_value_history(range="1y", holding_id=None):
    d = get("/api/actual-history", range=range)
    hs = d.get("holdings", [])
    if holding_id is not None:
        hs = [h for h in hs if h.get("id") == int(holding_id)]
        if not hs:
            raise AppError(f"保有ID {holding_id} は推移に出ていません。")
    # アプリは range を価格の計算にだけ使い、評価額の推移は記録全体を返す。
    # ここで指定期間に切り出す（最新日から数えて）。
    months = {"3m": 3, "6m": 6, "1y": 12, "3y": 36, "5y": 60}.get(range, 12)
    last_day = max((h["dates"][-1] for h in hs if h.get("dates")), default=None)
    cutoff = None
    if last_day:
        y, m, dd = (int(x) for x in last_day[:10].split("-"))
        m -= months
        while m <= 0:
            m += 12
            y -= 1
        cutoff = f"{y:04d}-{m:02d}-{min(dd, 28):02d}"
    out = []
    for h in hs:
        dates, amt = h.get("dates") or [], h.get("amount") or []
        if cutoff:
            keep = [i for i, dt in enumerate(dates) if dt >= cutoff]
            dates = [dates[i] for i in keep]
            amt = [amt[i] for i in keep if i < len(amt)]
        if not dates:
            continue
        # 全日分は多すぎるので、最初・最後と、途中を等間隔で数点だけ
        # 引数名 range が組み込みの range() を隠すので、ここでは使わない
        idx = sorted({0, len(dates) - 1,
                      *[len(dates) * i // 6 for i in (1, 2, 3, 4, 5)]})
        pts = "、".join(f"{dates[i]} {yen(amt[i])}円" for i in idx if i < len(amt))
        line = f"■ {h.get('name')}（ID {h.get('id')}）\n  {pts}"
        for key, label in (("unit_gap", "記録に無い口数"),
                           ("cost_gap", "取得金額の不足"),
                           ("opening_gap", "開始残高の不足")):
            if h.get(key):
                line += f"\n  ⚠️ {label}: {json.dumps(h[key], ensure_ascii=False)}"
        out.append(line)
    totals = d.get("totals") or []      # [{date, amount, invested}, ...]
    head = f"期間 {range}（{cutoff or '—'}〜）／保有 {len(out)}件"
    if totals and isinstance(totals, list) and totals[-1].get("amount") is not None:
        head += f"／直近の合計 {yen(totals[-1]['amount'])}円（{totals[-1].get('date')}）"
    return head + "\n\n" + "\n\n".join(out)


def t_get_trades(holding_id):
    d = get("/api/trades", watch_id=int(holding_id))
    rows = [[t.get("id"), t.get("date"),
             "購入" if t.get("side") == "buy" else "売却",
             yen(t.get("units")), yen(t.get("price")), t.get("note") or ""]
            for t in d.get("trades", [])]
    p = d.get("position") or {}
    head = (f"口数 {yen(p.get('units'))}／取得原価 {yen(p.get('cost'))}円"
            f"／平均取得単価 {yen(p.get('avg_price'))}"
            f"／実現損益 {yen(p.get('realized'))}円\n\n")
    return head + table(rows, ["記録ID", "日付", "売買", "口数", "単価", "メモ"])


def t_get_recorded_amounts(holding_id):
    d = get("/api/amounts", watch_id=int(holding_id))
    rows = [[r["date"], yen(r["recorded"]),
             yen(r["calculated"]) if r.get("calculated") is not None else "—",
             "⚠️ずれ" if r.get("bad") else ""]
            for r in d.get("rows", [])]
    head = (f"{d.get('name')}／記録 {len(rows)}日"
            f"（比較できた {d.get('compared', 0)}日・合わない {d.get('odd', 0)}日）\n\n")
    return head + table(rows[-60:], ["日付", "記録された評価額", "基準価額×口数", ""])


def t_portfolio_risk():
    # 資産クラスの配分は /api/watchlist/analyze の allocation に入っている
    alloc = (get("/api/watchlist/analyze", range="1y").get("allocation") or {})
    rows = [[c.get("name"), yen(c.get("value")), pct(c.get("share")),
             pct(c.get("target")) if c.get("target") is not None else "—",
             c.get("action_label") or "—",
             yen(c.get("amount")) if c.get("amount") else "—"]
            for c in alloc.get("classes", [])]
    out = (f"資産クラスごとの配分（評価額合計 {yen(alloc.get('total_value'))}円）\n\n"
           + table(rows, ["資産クラス", "評価額", "割合", "目標", "リバランス", "目安額"]))
    # 変動率は /api/portfolio-risk（保有商品の実際の値動きから推定）
    try:
        r = get("/api/portfolio-risk")
    except AppError as e:
        return out + f"\n\n変動率は出せませんでした: {e}"
    out += (f"\n\n値動きから推定したポートフォリオ全体（直近{r.get('months')}か月）\n"
            f"  年率リターン {pct(r.get('annual_return'), 2)} ／ 年率変動率 {pct(r.get('annual_vol'), 2)}\n"
            f"  年率変動率1つ分の値動き ≒ ±{yen((r.get('total_value') or 0) * (r.get('annual_vol') or 0) / 100)}円"
            f"（評価額 {yen(r.get('total_value'))}円 に対して）")
    c = r.get("concentration")
    if c:
        out += (f"\n\n最大の保有: {c.get('name')} が {pct(c.get('share'))}"
                f"（年率変動率 {pct(c.get('vol'), 2)}、それ以外 {pct(c.get('rest_vol'), 2)}、相関 {c.get('corr')}）")
    return out


def t_get_plan():
    return json.dumps(get("/api/plan"), ensure_ascii=False, indent=1)


def t_simulate_withdrawal(amount):
    d = post("/api/withdraw-plan", {"amount": float(amount)})
    # アプリは rows / sell_total / tax_total / net_total / short / excluded で返す
    rows = [[(r.get("name") or "")[:30], r.get("broker") or "—",
             r.get("account_type") or "—", yen(r.get("sell")), yen(r.get("tax")),
             yen(r.get("net")), r.get("timing_label") or ""]
            for r in d.get("rows", [])]
    out = (f"必要額 {yen(d.get('amount', amount))}円／売却合計 {yen(d.get('sell_total'))}円"
           f"／概算税 {yen(d.get('tax_total'))}円／手取り {yen(d.get('net_total'))}円"
           f"（税率 {pct(d.get('tax_rate'), 3)}）\n")
    if d.get("short"):
        out += f"⚠️ 売れる分では {yen(d['short'])}円 足りません\n"
    out += "\n" + table(rows, ["商品", "証券会社", "口座", "売却額", "概算税", "手取り", "判定"])
    ex = d.get("excluded") or []
    if ex:
        out += "\n\n対象外: " + "、".join(
            f"{(e.get('name') or '')[:20]}（{e.get('reason') or ''}）" for e in ex)
    return out


def _catalog_id_from_name(name):
    """商品名からカタログの商品IDを引く。アプリの /api/analyze は名前では探せない。"""
    res = get("/api/search", q=name).get("results", [])
    if not res:
        raise AppError(f"「{name}」に当たる商品が見つかりません。search_funds で確かめてください。")
    held = [r for r in res if r.get("watched")]
    pick = held if len(held) == 1 else res if len(res) == 1 else None
    if not pick:
        cands = "、".join(f"{r.get('id')}:{(r.get('name') or '')[:24]}" for r in res[:6])
        raise AppError(f"「{name}」に当たる商品が複数あります。商品IDで指定してください（{cands}）。")
    return pick[0].get("id")


def t_analyze_fund(catalog_id=None, name=None, range="3y"):
    if catalog_id is None:
        if not name:
            raise AppError("catalog_id か name を指定してください。")
        catalog_id = _catalog_id_from_name(name)
    d = get("/api/analyze", catalog_id=catalog_id, range=range)
    # アプリは根拠を reasons、数値を stats、時間軸別の見立てを horizons で返す
    out = {
        "name": (d.get("fund") or {}).get("name"),
        "verdict": d.get("verdict"), "verdict_label": d.get("verdict_label"),
        "score": d.get("score"),
        "reasons": [{"text": r.get("text"), "points": r.get("points")}
                    for r in d.get("reasons") or []],
        "stats": d.get("stats"),
        "horizons": [{"label": h.get("label"), "score": h.get("score"),
                      "stance": h.get("stance_label") or h.get("stance"),
                      "comment": h.get("comment")}
                     for h in d.get("horizons") or []],
        "note": "テクニカル指標による目安（過去の値動きから計算）。将来の値動きの予測ではない。",
    }
    return json.dumps(out, ensure_ascii=False, indent=1)


def t_get_lightning():
    d = get("/api/lightning")
    t = d.get("thresholds") or {}
    out = (f"{d.get('as_of')}時点／保有全体 {yen(d.get('total_value'))}円\n"
           + ("⛈️ 荒れ相場: " + "／".join(d.get("reasons") or []) if d.get("storm")
              else f"☀️ 落ち着いている（1年の高値から {pct(d.get('drawdown_pct'))}）"))
    if d.get("recent_moves"):
        out += "\n  大きく動いた日: " + "、".join(
            f"{m['date']} {m['pct']:+.2f}%" for m in d["recent_moves"])
    days = d.get("lightning_days") or []
    out += (f"\n\n過去1年の稲妻の日（保有全体で +{t.get('lightning_up_pct')}%以上）: {len(days)}日"
            f"／1年のリターン {pct(d.get('year_return_pct'), 2)}、その日がなかったら "
            f"{pct(d.get('year_return_without_pct'), 2)}\n\n")
    out += table([[x["date"], f"{x['pct']:+.2f}%", yen(x["yen"])] for x in days],
                 ["日付", "保有全体の上昇", "今の保有額に換算"])
    return out + "\n\n※ " + (d.get("note") or "")


def t_search_funds(query):
    d = get("/api/search", q=query)
    rows = [[r.get("id"), (r.get("name") or "")[:42],
             "保有中" if r.get("watched") else ""]
            for r in d.get("results", [])]
    return table(rows, ["商品ID", "商品名", ""])


def t_ai_advice(range="1y"):
    d = get("/api/ai-advice", range=range)
    return json.dumps(d, ensure_ascii=False, indent=1)


def t_status():
    v, s = get("/api/version"), get("/api/settings")
    return json.dumps({
        "version": v.get("version"), "built": v.get("built"),
        "port": _state["port"], "read_only": _state["read_only"],
        "ai_model": s.get("ai_model"), "ai_key_set": s.get("ai_key_set"),
    }, ensure_ascii=False, indent=1)


def t_import_trades_preview(csv_text, broker=""):
    # 証券会社はアプリが CSV から自動で判定する（broker は受け取るが送らない）
    d = _request("POST", "/api/trades/import-preview", {"text": csv_text})
    rows = [[r.get("date"), (r.get("name") or "")[:28],
             "購入" if r.get("side") == "buy" else "売却",
             yen(r.get("units")), yen(r.get("price"))]
            for r in (d.get("rows") or [])[:40]]
    head = (f"判定された証券会社: {d.get('broker') or '不明'}／{len(d.get('rows') or [])}行"
            f"（読み飛ばし {len(d.get('skipped') or [])}行）\n"
            "※ 下見だけです。実際の取り込みは、どの保有に当てるかを画面で確かめて"
            "から行ってください（別口座のデータを上書きした例があります）。\n\n")
    return head + table(rows, ["日付", "商品名", "売買", "口数", "単価"])


# ----------------------------------------------------------------- 道具（書き込み）
def t_add_holding(catalog_id, broker="", force=False):
    post("/api/watchlist", {"catalog_id": int(catalog_id),
                            "broker": broker, "force": bool(force)})
    return f"商品ID {catalog_id} を保有に追加しました。"


def t_remove_holding(holding_id):
    delete("/api/watchlist", {"watch_id": int(holding_id)})
    return f"保有ID {holding_id} を削除しました。"


def t_set_position(holding_id, units=None, invested=None):
    done = []
    if units is not None:
        post("/api/watchlist/units", {"watch_id": int(holding_id),
                                      "units": float(units)})
        done.append(f"口数 {yen(units)}")
    if invested is not None:
        r = post("/api/watchlist/invested", {"watch_id": int(holding_id),
                                             "invested": float(invested)})
        done.append(f"投資金額 {yen(invested)}円")
        if r.get("cost_adjust"):
            done.append(f"（売買の記録より {yen(r['cost_adjust'])}円 少ない額として記憶）")
    if not done:
        raise AppError("units か invested のどちらかを指定してください。")
    return f"保有ID {holding_id}：" + "／".join(done) + " に更新しました。"


def t_record_trade(holding_id, date, side, units, price, fee=0, note=""):
    if side not in ("buy", "sell"):
        raise AppError("side は buy か sell を指定してください。")
    post("/api/trades", {"watch_id": int(holding_id), "date": date, "side": side,
                         "units": float(units), "price": float(price),
                         "fee": float(fee or 0), "note": note})
    word = "購入" if side == "buy" else "売却"
    return (f"保有ID {holding_id} に {date} の{word}"
            f"（{yen(units)}口 @{yen(price)}）を記録しました。")


def t_delete_trade(holding_id, trade_id):
    delete("/api/trades", {"watch_id": int(holding_id), "trade_id": int(trade_id)})
    return f"記録ID {trade_id} を削除しました。"


def t_set_opening_balance(holding_id, units, price):
    post("/api/trades/opening", {"watch_id": int(holding_id),
                                 "units": float(units), "price": float(price)})
    return (f"保有ID {holding_id} の開始残高を {yen(units)}口 @{yen(price)} "
            "で設定しました。")


def t_delete_recorded_amounts(holding_id, date_from, date_to):
    d = delete("/api/amounts", {"watch_id": int(holding_id),
                                "from": date_from, "to": date_to})
    return (f"{date_from}〜{date_to} の評価額の記録を {d.get('deleted')}日分"
            "消しました（基準価額×口数で計算し直されます）。")


# ----------------------------------------------------------------- 更新と再起動
def _run(cmd, cwd=None, timeout=180):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise AppError(f"{' '.join(cmd[:2])} に失敗しました：\n"
                       f"{(p.stderr or p.stdout).strip()[:400]}")
    return p.stdout.strip()


def _git_ready():
    """更新用の作業コピーを用意する（初回は取得、以降は最新に追いつかせる）。"""
    if not shutil.which("git"):
        raise AppError("git が見つかりません。更新には git が必要です。"
                       "（ターミナルで `xcode-select --install` を実行すると入ります）")
    os.makedirs(WORK_DIR, exist_ok=True)
    if not os.path.isdir(os.path.join(REPO_DIR, ".git")):
        _run(["git", "clone", "--depth", "50", "--branch", _state["branch"],
              REPO_URL, REPO_DIR], timeout=300)
    else:
        _run(["git", "fetch", "--depth", "50", "origin", _state["branch"]],
             cwd=REPO_DIR, timeout=300)
        _run(["git", "checkout", "-B", _state["branch"],
              f"origin/{_state['branch']}"], cwd=REPO_DIR)
    src = os.path.join(REPO_DIR, REPO_SUBDIR)
    if not os.path.isdir(src):
        raise AppError(f"取得先に {REPO_SUBDIR} が見当たりません。")
    return src


def _digest(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def _skip(rel):
    parts = rel.split(os.sep)
    return (any(p in KEEP for p in parts)
            or rel.endswith(KEEP_EXT))


def _diff_files(src):
    """取得先と手元を見比べて、(更新されるもの, 新しく入るもの) を返す。"""
    changed, added = [], []
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in KEEP]
        for fn in files:
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, src)
            if _skip(rel):
                continue
            mine = os.path.join(APP_DIR, rel)
            if not os.path.exists(mine):
                added.append(rel)
            elif _digest(full) != _digest(mine):
                changed.append(rel)
    return sorted(changed), sorted(added)


def _app_python():
    """アプリを動かす Python。フォルダの .venv があればそれを使う。"""
    v = os.path.join(APP_DIR, ".venv", "bin", "python")
    return v if os.path.exists(v) else sys.executable


def _stop_app():
    """いま待ち受けているアプリを止める。止めた数を返す。"""
    port = _state["port"]
    if not port:
        return 0
    try:
        pids = _run(["lsof", "-ti", f"tcp:{port}"]).split()
    except Exception:
        return 0
    n = 0
    for pid in pids:
        try:
            os.kill(int(pid), 15)        # SIGTERM（片付けてから終わる）
            n += 1
        except (ProcessLookupError, ValueError, PermissionError):
            pass
    for _ in range(40):                  # 最大20秒待つ
        if find_app(port) is None:
            break
        time.sleep(0.5)
    return n


def _start_app(port=None):
    """アプリを立ち上げ直す。出力は ~/.fund-timing/app.log に残す。"""
    os.makedirs(WORK_DIR, exist_ok=True)
    cmd = [_app_python(), os.path.join(APP_DIR, "app.py"), "--no-browser"]
    if port:
        cmd += ["--port", str(port)]
    with open(LOG_PATH, "a") as log:
        log.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} 再起動 =====\n")
        log.flush()
        subprocess.Popen(cmd, cwd=APP_DIR, stdout=log, stderr=log,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    for _ in range(60):                  # 最大30秒待つ
        found = find_app(port)
        if found:
            _state["port"] = found
            return found
        time.sleep(0.5)
    raise AppError("アプリが立ち上がりませんでした。"
                   "get_app_log で記録を確かめてください。")


def t_check_for_update():
    src = _git_ready()
    changed, added = _diff_files(src)
    commit = _run(["git", "log", "-1", "--format=%h %ad %s", "--date=short"],
                  cwd=REPO_DIR)
    now = get("/api/version").get("version")
    if not changed and not added:
        return f"いまの版 {now} が最新です。\n取得元の最新: {commit}"
    lines = [f"いまの版: {now}", f"取得元の最新: {commit}", ""]
    if changed:
        lines.append(f"更新されるファイル {len(changed)}件:")
        lines += [f"  {f}" for f in changed[:25]]
        if len(changed) > 25:
            lines.append(f"  ほか{len(changed) - 25}件")
    if added:
        lines.append(f"新しく入るファイル {len(added)}件:")
        lines += [f"  {f}" for f in added[:25]]
    lines.append("\nupdate_app で反映できます（記録とデータベースは触りません）。")
    return "\n".join(lines)


def t_update_app(restart=True):
    _require_write()
    src = _git_ready()
    changed, added = _diff_files(src)
    if not changed and not added:
        return f"すでに最新です（版 {get('/api/version').get('version')}）。"
    for rel in changed + added:
        dst = os.path.join(APP_DIR, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(os.path.join(src, rel), dst)
    msg = [f"{len(changed) + len(added)}個のファイルを更新しました。"]
    if not restart:
        msg.append("反映には再起動が必要です（restart_app）。")
        return "\n".join(msg)
    before = get("/api/version").get("version")
    port = _state["port"]
    _stop_app()
    _start_app(port)
    after = get("/api/version").get("version")
    msg.append(f"再起動しました：版 {before} → {after}"
               f"（http://{APP_HOST}:{_state['port']}）")
    if any(f == "mcp_server.py" for f in changed + added):
        msg.append("※ この道具自身も更新されました。"
                   "Claude Desktop を再起動すると新しいほうが使われます。")
    msg.append("※ ブラウザの画面は再読み込みしてください。")
    return "\n".join(msg)


def t_restart_app():
    _require_write()
    port = _state["port"]
    stopped = _stop_app()
    _start_app(port)
    v = get("/api/version")
    return (f"再起動しました（{stopped}個の処理を止めて起動し直し）。\n"
            f"版 {v.get('version')} ／ http://{APP_HOST}:{_state['port']}\n"
            "※ ブラウザの画面は再読み込みしてください。")


def t_get_app_log(lines=60):
    if not os.path.exists(LOG_PATH):
        return ("記録はまだありません。"
                "この道具で再起動したときの出力から残り始めます。")
    with open(LOG_PATH, errors="replace") as f:
        tail = f.readlines()[-int(lines):]
    return f"（{LOG_PATH} の末尾 {len(tail)}行）\n" + "".join(tail)


# ----------------------------------------------------------------- 道具の一覧
def S(**props):
    return {"type": "object", "properties": props,
            "required": [k for k, v in props.items() if v.pop("_req", False)]}


def P(desc, type="string", req=False, **extra):
    return {"type": type, "description": desc, "_req": req, **extra}


TOOLS = [
    # ---- 読み取り
    ("list_holdings", "保有している商品の一覧と、いまの売り時・買い時の判定を返す。"
     "まずこれを呼ぶと、以降の道具で使う保有ID（holding_id）が分かる。", False,
     S(range=P("期間。3m/6m/1y/3y/5y のいずれか（既定 1y）", enum=["3m", "6m", "1y", "3y", "5y"])),
     t_list_holdings),
    ("get_value_history", "評価額の推移を返す。記録の不足（開始残高が無いなど）があれば"
     "それも知らせる。", False,
     S(range=P("期間（既定 1y）", enum=["3m", "6m", "1y", "3y", "5y"]),
       holding_id=P("1件だけ見たい場合の保有ID", "integer")),
     t_get_value_history),
    ("get_trades", "ある保有の売買の記録と、平均取得単価・実現損益を返す。", False,
     S(holding_id=P("保有ID", "integer", req=True)), t_get_trades),
    ("get_recorded_amounts", "ある保有について、取り込んだ評価額と"
     "「基準価額×その日の口数」を並べて返す。食い違う日が分かる。", False,
     S(holding_id=P("保有ID", "integer", req=True)), t_get_recorded_amounts),
    ("get_portfolio_risk", "資産クラスごとの配分・リバランスの目安と、値動きから推定した変動率を返す。", False,
     S(), t_portfolio_risk),
    ("get_plan", "資産プランの前提（生活費・退職年齢・年金など）を返す。", False,
     S(), t_get_plan),
    ("simulate_withdrawal", "ある金額を取り崩すとき、どの口座のどの商品をいくら売るかを"
     "割り当てて返す。NISAを温存し、特定口座から先に売る。試算のみで記録は変えない。", False,
     S(amount=P("取り崩したい金額（円）", "number", req=True)), t_simulate_withdrawal),
    ("analyze_fund", "商品1件を分析して、売り時・買い時の判定と根拠を返す。", False,
     S(catalog_id=P("商品ID（search_funds で分かる）", "integer"),
       name=P("商品名の一部でも指定できる（複数当たるときは商品IDで指定）"),
       range=P("期間（既定 3y）", enum=["3m", "6m", "1y", "3y", "5y"])),
     t_analyze_fund),
    ("get_lightning", "相場の稲妻：保有全体の値動きから、いま荒れ相場かどうかと、"
     "過去1年に大きく上がった日（稲妻の日）を返す。将来の予測はしない。", False,
     S(), t_get_lightning),
    ("search_funds", "内蔵の一覧から商品を探す。保有に追加するときの商品IDが分かる。", False,
     S(query=P("商品名の一部", req=True)), t_search_funds),
    ("get_ai_advice", "アプリのAI売買アドバイスを取得する。"
     "※クラウドAIを設定している場合は呼ぶたびに料金がかかる。", False,
     S(range=P("期間（既定 1y）", enum=["3m", "6m", "1y", "3y", "5y"])), t_ai_advice),
    ("get_status", "アプリのバージョン・接続先・AIの設定状況を返す。", False,
     S(), t_status),
    ("import_trades_preview", "取引CSVの中身を下見する（取り込みはしない）。", False,
     S(csv_text=P("CSVの中身そのもの", req=True)), t_import_trades_preview),
    # ---- 書き込み
    ("add_holding", "商品を保有に追加する。", True,
     S(catalog_id=P("商品ID", "integer", req=True),
       broker=P("証券会社名（任意）"),
       force=P("同じ商品・同じ証券会社でも追加する（口座を分けている場合）", "boolean")),
     t_add_holding),
    ("remove_holding", "保有を削除する。売買の記録も一緒に消える。", True,
     S(holding_id=P("保有ID", "integer", req=True)), t_remove_holding),
    ("set_position", "保有の口数・投資金額を更新する。", True,
     S(holding_id=P("保有ID", "integer", req=True),
       units=P("口数（株なら株数）", "number"),
       invested=P("投資金額＝取得金額（円）", "number")), t_set_position),
    ("record_trade", "売買を1件記録する。", True,
     S(holding_id=P("保有ID", "integer", req=True),
       date=P("日付 YYYY-MM-DD", req=True),
       side=P("buy（購入）か sell（売却）", req=True, enum=["buy", "sell"]),
       units=P("口数（株なら株数）", "number", req=True),
       price=P("基準価額（株なら株価）", "number", req=True),
       fee=P("手数料（円・既定0）", "number"),
       note=P("メモ（任意）")), t_record_trade),
    ("delete_trade", "売買の記録を1件消す。", True,
     S(holding_id=P("保有ID", "integer", req=True),
       trade_id=P("記録ID（get_trades で分かる）", "integer", req=True)),
     t_delete_trade),
    ("set_opening_balance", "記録を付け始める前から持っていた分を「開始残高」として"
     "入れる。1件だけ保持され、入れ直すと置き換わる。", True,
     S(holding_id=P("保有ID", "integer", req=True),
       units=P("当時の口数", "number", req=True),
       price=P("当時の1口あたり単価", "number", req=True)), t_set_opening_balance),
    ("delete_recorded_amounts", "口数と合わない評価額の記録を、期間を指定して消す。"
     "消した日は基準価額×口数で計算し直される。", True,
     S(holding_id=P("保有ID", "integer", req=True),
       date_from=P("開始日 YYYY-MM-DD", req=True),
       date_to=P("終了日 YYYY-MM-DD", req=True)), t_delete_recorded_amounts),
    # ---- 更新と再起動
    ("check_for_update", "アプリに新しい版が出ていないか調べ、変わるファイルを並べる。"
     "何も変更しない。", False, S(), t_check_for_update),
    ("update_app", "アプリを最新版にして、再起動する。"
     "保有・売買の記録・設定（データベース）はそのまま残る。", True,
     S(restart=P("更新後に再起動する（既定 true）", "boolean")), t_update_app),
    ("restart_app", "アプリを再起動する（更新はしない）。", True,
     S(), t_restart_app),
    ("get_app_log", "アプリの出力（起動時のメッセージやエラー）の末尾を返す。"
     "うまく動かないときの原因調べに使う。", False,
     S(lines=P("何行返すか（既定60）", "integer")), t_get_app_log),
]


def tool_specs():
    out = []
    for name, desc, writes, schema, _fn in TOOLS:
        if writes and _state["read_only"]:
            continue
        d = desc + ("（データを変更します）" if writes else "")
        out.append({"name": name, "description": d, "inputSchema": schema})
    return out


def call_tool(name, args):
    for n, _d, _w, schema, fn in TOOLS:
        if n != name:
            continue
        args = args or {}
        # 足りない・知らない項目は、関数の中身が見えない言い方で返す
        missing = [k for k in schema.get("required", []) if args.get(k) is None]
        if missing:
            raise AppError(f"{name}: {'、'.join(missing)} を指定してください。")
        unknown = [k for k in args if k not in schema.get("properties", {})]
        if unknown:
            raise AppError(
                f"{name}: {'、'.join(unknown)} は使えません。"
                f"使えるのは {'、'.join(schema.get('properties', {}))} です。")
        return fn(**args)
    raise AppError(f"{name} という道具はありません。")


# ----------------------------------------------------------------- MCP（stdio）
def reply(msg_id, result=None, error=None):
    out = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(msg):
    method, msg_id = msg.get("method"), msg.get("id")
    if msg_id is None:               # 通知。返事はしない
        return
    if method == "initialize":
        ver = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL_FALLBACK
        reply(msg_id, {
            "protocolVersion": ver,
            "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": {"name": "fund-timing", "version": "1.0.0"},
        })
    elif method == "tools/list":
        reply(msg_id, {"tools": tool_specs()})
    elif method == "tools/call":
        p = msg.get("params") or {}
        try:
            text = call_tool(p.get("name"), p.get("arguments"))
            reply(msg_id, {"content": [{"type": "text", "text": str(text)}]})
        except AppError as e:
            reply(msg_id, {"content": [{"type": "text", "text": f"エラー: {e}"}],
                           "isError": True})
        except Exception as e:       # 道具の不具合でサーバーごと落とさない
            reply(msg_id, {"content": [{"type": "text",
                                        "text": f"エラー: {type(e).__name__}: {e}"}],
                           "isError": True})
    elif method == "ping":
        reply(msg_id, {})
    else:
        reply(msg_id, error={"code": -32601, "message": f"未対応のメソッド: {method}"})


# ----------------------------------------------------------------- 自動の読み込み直し
# このファイルを書き換えたとき、Claude を再起動しなくても次の要求から新しいコードで
# 動くようにする。プロセスは同じまま、新しいコードを別モジュールとして読み込み、
# 以降の要求をそちらへ渡す（標準入出力の接続はそのまま）。
# 読み込みに失敗したら（書きかけ・文法の誤りなど）古いコードのまま動き続ける。
_live = {"mod": None, "mtime": None}


def _live_module():
    import importlib.util
    path = os.path.abspath(__file__)
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return _live["mod"]
    if _live["mtime"] is None:
        _live["mtime"] = mt
        return None
    if mt == _live["mtime"]:
        return _live["mod"]
    _live["mtime"] = mt          # 失敗しても、次に書き換わるまで再試行しない
    try:
        spec = importlib.util.spec_from_file_location("fund_timing_mcp_live", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._state.update(_state)    # 接続先ポート・読み取り専用・枝を引き継ぐ
        _live["mod"] = mod
        sys.stderr.write("fund-timing MCP: mcp_server.py の変更を読み込み直しました\n")
        # 道具の一覧が変わったかもしれないことを Claude に知らせる
        sys.stdout.write(json.dumps({"jsonrpc": "2.0",
                                     "method": "notifications/tools/list_changed"}) + "\n")
        sys.stdout.flush()
    except Exception as e:
        sys.stderr.write(f"fund-timing MCP: 読み込み直しに失敗（古いコードのまま）: "
                         f"{type(e).__name__}: {e}\n")
    return _live["mod"]


def main():
    ap = argparse.ArgumentParser(
        description="投資信託サインアプリをエージェントから操作するMCPサーバー")
    ap.add_argument("--port", type=int, help="アプリのポート（省略すると自動で探す）")
    ap.add_argument("--read-only", action="store_true",
                    help="読み取りだけ許す（記録を変える道具・更新を出さない）")
    ap.add_argument("--branch", default=REPO_BRANCH,
                    help=f"更新を取ってくる枝（既定 {REPO_BRANCH}）")
    args = ap.parse_args()

    _state["read_only"] = args.read_only
    _state["branch"] = args.branch
    _state["port"] = find_app(args.port)
    if _state["port"] is None:
        where = f"ポート {args.port}" if args.port else "ポート 8765 前後"
        sys.stderr.write(
            f"アプリが見つかりません（{APP_HOST} の {where} を調べました）。\n"
            "先に `python app.py` でアプリを起動してください。\n")
        sys.exit(1)
    sys.stderr.write(
        f"fund-timing MCP: {APP_HOST}:{_state['port']} に接続"
        f"{'（読み取り専用）' if args.read_only else ''}\n")

    _live_module()                   # 起動時のファイルの日付を覚える
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        try:
            mod = _live_module()
            (mod.handle if mod else handle)(msg)
        except Exception as e:       # 1件の失敗で接続を切らない
            sys.stderr.write(f"fund-timing MCP: {type(e).__name__}: {e}\n")


if __name__ == "__main__":
    main()
