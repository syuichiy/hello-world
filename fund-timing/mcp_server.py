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
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

APP_HOST = "127.0.0.1"
PORT_CANDIDATES = list(range(8765, 8776)) + [5000, 8080]
PROTOCOL_FALLBACK = "2024-11-05"

_state = {"port": None, "read_only": False}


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
    rows = []
    for it in d.get("items", []):
        rows.append([
            it.get("watch_id"),
            (it.get("name") or "")[:34],
            it.get("broker") or "—",
            it.get("label") or it.get("account_type") or "—",
            it.get("verdict") or "—",
            yen(it.get("amount")),
            pct(it.get("ratio")) if it.get("ratio") is not None else "—",
        ])
    pf = d.get("portfolio") or {}
    head = (f"保有 {len(rows)}件 ／ 評価額合計 {yen(pf.get('amount'))}円"
            f"（投資額 {yen(pf.get('invested'))}円）\n\n")
    return head + table(rows, ["ID", "商品名", "証券会社", "口座", "判定",
                               "評価額", "比率"])


def t_get_value_history(range="1y", holding_id=None):
    d = get("/api/actual-history", range=range)
    hs = d.get("holdings", [])
    if holding_id is not None:
        hs = [h for h in hs if h.get("id") == int(holding_id)]
        if not hs:
            raise AppError(f"保有ID {holding_id} は推移に出ていません。")
    out = []
    for h in hs:
        dates, amt = h.get("dates") or [], h.get("amount") or []
        if not dates:
            continue
        # 全日分は多すぎるので、最初・最後と、途中を等間隔で数点だけ
        idx = sorted({0, len(dates) - 1,
                      *[len(dates) * i // 6 for i in range(1, 6)]})
        pts = "、".join(f"{dates[i]} {yen(amt[i])}円" for i in idx if i < len(amt))
        line = f"■ {h.get('name')}（ID {h.get('id')}）\n  {pts}"
        for key, label in (("unit_gap", "記録に無い口数"),
                           ("cost_gap", "取得金額の不足"),
                           ("opening_gap", "開始残高の不足")):
            if h.get(key):
                line += f"\n  ⚠️ {label}: {json.dumps(h[key], ensure_ascii=False)}"
        out.append(line)
    totals = d.get("totals") or {}
    head = f"期間 {range}／保有 {len(out)}件"
    if totals.get("amount"):
        head += f"／直近の合計 {yen(totals['amount'][-1])}円"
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
    d = get("/api/portfolio-risk")
    rows = [[c.get("name"), yen(c.get("amount")), pct(c.get("share")),
             pct(c.get("target")) if c.get("target") is not None else "—"]
            for c in d.get("classes", [])]
    head = (f"想定下落時の目減り {yen(d.get('drawdown_amount'))}円"
            f"（{pct(d.get('drawdown'))}）\n\n")
    return head + table(rows, ["資産クラス", "評価額", "割合", "目標"])


def t_get_plan():
    return json.dumps(get("/api/plan"), ensure_ascii=False, indent=1)


def t_simulate_withdrawal(amount):
    d = post("/api/withdraw-plan", {"amount": float(amount)})
    rows = [[s.get("name"), s.get("account") or "—", yen(s.get("sell")),
             yen(s.get("tax"))] for s in d.get("sells", [])]
    head = (f"必要額 {yen(amount)}円／売却合計 {yen(d.get('total_sell'))}円"
            f"／概算税 {yen(d.get('total_tax'))}円\n\n")
    return head + table(rows, ["商品", "口座", "売却額", "概算税"])


def t_analyze_fund(catalog_id=None, name=None, range="3y"):
    d = get("/api/analyze", catalog_id=catalog_id, name=name, range=range)
    keep = ("name", "verdict", "reason", "score", "latest", "change",
            "rsi", "deviation", "drawdown", "volatility")
    return json.dumps({k: d.get(k) for k in keep if k in d},
                      ensure_ascii=False, indent=1)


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
    d = _request("POST", "/api/trades/import-preview",
                 {"text": csv_text, "broker": broker})
    rows = [[r.get("date"), (r.get("name") or "")[:28],
             "購入" if r.get("side") == "buy" else "売却",
             yen(r.get("units")), yen(r.get("price"))]
            for r in (d.get("rows") or [])[:40]]
    head = ("※ 下見だけです。実際の取り込みは、どの保有に当てるかを画面で確かめて"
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
    ("get_portfolio_risk", "資産クラスごとの配分と、想定下落時の目減りを返す。", False,
     S(), t_portfolio_risk),
    ("get_plan", "資産プランの前提（生活費・退職年齢・年金など）を返す。", False,
     S(), t_get_plan),
    ("simulate_withdrawal", "ある金額を取り崩すとき、どの口座のどの商品をいくら売るかを"
     "割り当てて返す。NISAを温存し、特定口座から先に売る。試算のみで記録は変えない。", False,
     S(amount=P("取り崩したい金額（円）", "number", req=True)), t_simulate_withdrawal),
    ("analyze_fund", "商品1件を分析して、売り時・買い時の判定と根拠を返す。", False,
     S(catalog_id=P("商品ID（search_funds で分かる）", "integer"),
       name=P("商品名でも指定できる"),
       range=P("期間（既定 3y）", enum=["3m", "6m", "1y", "3y", "5y"])),
     t_analyze_fund),
    ("search_funds", "内蔵の一覧から商品を探す。保有に追加するときの商品IDが分かる。", False,
     S(query=P("商品名の一部", req=True)), t_search_funds),
    ("get_ai_advice", "アプリのAI売買アドバイスを取得する。"
     "※クラウドAIを設定している場合は呼ぶたびに料金がかかる。", False,
     S(range=P("期間（既定 1y）", enum=["3m", "6m", "1y", "3y", "5y"])), t_ai_advice),
    ("get_status", "アプリのバージョン・接続先・AIの設定状況を返す。", False,
     S(), t_status),
    ("import_trades_preview", "取引CSVの中身を下見する（取り込みはしない）。", False,
     S(csv_text=P("CSVの中身そのもの", req=True),
       broker=P("証券会社名（任意）")), t_import_trades_preview),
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
            "capabilities": {"tools": {}},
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


def main():
    ap = argparse.ArgumentParser(
        description="投資信託サインアプリをエージェントから操作するMCPサーバー")
    ap.add_argument("--port", type=int, help="アプリのポート（省略すると自動で探す）")
    ap.add_argument("--read-only", action="store_true",
                    help="読み取りだけ許す（記録を変える道具を出さない）")
    args = ap.parse_args()

    _state["read_only"] = args.read_only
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

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        try:
            handle(msg)
        except Exception as e:       # 1件の失敗で接続を切らない
            sys.stderr.write(f"fund-timing MCP: {type(e).__name__}: {e}\n")


if __name__ == "__main__":
    main()
