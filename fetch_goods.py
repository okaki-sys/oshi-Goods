"""
推しグッズ・イベント トラッカー：データ取得スクリプト

取得元: PR TIMES の ANYCOLOR(にじさんじ) 公式RSS と、そこからリンクされたプレスリリース記事
  - 1回の実行で記事は最大 MAX_ARTICLES 件、各リクエストの間は REQUEST_INTERVAL 秒あける
  - 一度取得した記事は再取得しない(負荷対策)
  - 保存するのはタイトル・日付・URL・登場ライバー名などの最小限の情報のみ
ライバー名の一覧: Holodex API(環境変数 HOLODEX_API_KEY があれば。7日に1回更新)＋ config.json

使い方:  python fetch_goods.py           (通常実行)
         python fetch_goods.py --refetch  (保存済み記事も取り直す：ライバー名一覧を入れた直後に1回)
"""
import html
import json
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

BASE = Path(__file__).resolve().parent
RSS_URL = "https://prtimes.jp/companyrdf.php?company_id=30865"  # ANYCOLOR株式会社
HOLODEX_URL = "https://holodex.net/api/v2/channels?type=vtuber&org=Nijisanji&limit=50&offset={}"
USER_AGENT = "OshiGoodsTracker/1.1 (personal use; 1 run per day)"
REQUEST_INTERVAL = 3      # 秒
MAX_ARTICLES = 20         # 1回の実行で取得する記事の上限(--refetch 時は 60)
TITLE_KEYWORDS = ["グッズ", "販売", "受注", "発売", "予約", "イベント", "開催", "チケット",
                  "ライブ", "ポップアップ", "コラボ", "フェア", "くじ", "ストア"]

ITEMS_PATH = BASE / "data" / "items.json"
LIVERS_PATH = BASE / "data" / "livers.json"
DATA_JS_PATH = BASE / "data.js"
CONFIG_PATH = BASE / "config.json"


# ---------------------------------------------------------------- 共通
def http_get(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=20) as res:
        raw = res.read()
        charset = res.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def local(tag):
    return tag.rsplit("}", 1)[-1]


# ---------------------------------------------------------------- ライバー名一覧
JP = r"ぁ-んァ-ヶー一-龠々"
NOISE = re.compile(r"にじさんじ|NIJISANJI|Nijisanji|Channel|チャンネル|ちゃんねる|公式|Official|official")


def name_variants(ch):
    parts = re.split(r"\s*[/／|｜]\s*|【[^】]*】|\([^)]*\)|（[^）]*）|\[[^\]]*\]", ch.get("name") or "")
    parts += [ch.get("english_name") or ""]
    out = []
    for p in parts:
        p = NOISE.sub("", p).strip(" 　-_・")
        if len(p) >= 2 and p not in out:
            out.append(p)
    return out


def load_livers(config):
    """[{name: 表示名, aliases: [...]}]。Holodex から取れなければキャッシュ→config のみ。"""
    cache = load_json(LIVERS_PATH, {"updated": "", "livers": []})
    key = os.environ.get("HOLODEX_API_KEY", "").strip()
    stale = cache["updated"] < (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    if key and stale:
        try:
            chans, off = [], 0
            while True:
                page = json.loads(http_get(HOLODEX_URL.format(off), {"X-APIKEY": key}))
                chans += page
                if len(page) < 50 or off > 2000:
                    break
                off += 50
                time.sleep(1)
            livers = []
            for ch in chans:
                v = name_variants(ch)
                if v:
                    jp = next((x for x in v if re.search(f"[{JP}]", x)), v[0])
                    livers.append({"name": jp, "aliases": v})
            cache = {"updated": datetime.now().strftime("%Y-%m-%d"), "livers": livers}
            LIVERS_PATH.parent.mkdir(exist_ok=True)
            LIVERS_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"ライバー名一覧を更新: {len(livers)}人")
        except Exception as e:
            print(f"ライバー名一覧の取得に失敗(キャッシュを使用): {e}")
    livers = list(cache["livers"])
    known = {l["name"] for l in livers}
    for n in config.get("oshi", []) + config.get("extra_names", []):
        if n and n not in known:
            livers.append({"name": n, "aliases": [n]})
    return livers


def name_pattern(alias):
    a = re.escape(alias)
    if re.fullmatch(r"[A-Za-z .'\-]+", alias):
        return re.compile(rf"(?<![A-Za-z]){a}(?![A-Za-z])")
    if len(alias) <= 3:  # 「える」等の短い名前は前後が日本語の文字でないときだけ一致
        return re.compile(rf"(?<![{JP}]){a}(?![{JP}])")
    return re.compile(a)


def find_livers(text, livers):
    hits = []
    for l in livers:
        pos = [m.start() for a in l["aliases"] for m in [name_pattern(a).search(text)] if m]
        if pos:
            hits.append((min(pos), l["name"]))
    return [n for _, n in sorted(hits)]


# ---------------------------------------------------------------- RSS
def parse_rss(xml_text):
    root = ET.fromstring(xml_text)
    items = []
    for el in root.iter():
        if local(el.tag) != "item":
            continue
        d = {local(c.tag): (c.text or "").strip() for c in el}
        if d.get("link"):
            items.append({"title": d.get("title", ""), "url": d["link"],
                          "published": d.get("date", "")[:10]})
    return items


# ---------------------------------------------------------------- HTML→テキスト
class TextExtractor(HTMLParser):
    BLOCK = {"p", "br", "div", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6",
             "section", "article", "dt", "dd", "table", "ul", "ol", "figcaption"}
    SKIP = {"script", "style", "noscript", "header", "footer", "nav"}

    def __init__(self):
        super().__init__()
        self.parts, self.links, self.skip = [], [], 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.SKIP:
            self.skip += 1
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "a" and (a.get("href") or "").startswith("http"):
            self.links.append(a["href"])
        if tag == "img" and a.get("alt") and not self.skip:   # 商品画像の説明に名前が入ることがある
            self.parts.append("\n" + a["alt"] + "\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_to_lines(page):
    p = TextExtractor()
    p.feed(page)
    text = html.unescape("".join(p.parts)).replace("　", " ")
    lines = [re.sub(r"[ \t\r\f\v]+", " ", l).strip() for l in text.split("\n")]
    return [l for l in lines if l], p.links


def body_only(lines, title):
    """本文部分だけを切り出す(「いいね！数を読み込み中です」〜「すべての画像」)。"""
    start = next((i + 1 for i, l in enumerate(lines) if "いいね" in l and "読み込み中" in l), None)
    if start is None:
        start = next((i for i, l in enumerate(lines) if title[:20] and title[:20] in l), 0)
    end = next((i for i, l in enumerate(lines) if i > start and l == "すべての画像"), None)
    if end is None:
        end = next((i for i, l in enumerate(lines) if i > start and l in ("会社概要", "種類")), len(lines))
    return lines[start:end]


# ---------------------------------------------------------------- 日付解析
WEEK = r"(?:\s*[（(][^）)]{1,4}[）)])?"
TIME = r"(?:\s*(\d{1,2})(?:[:：](\d{2})|時(?:\s*(\d{1,2})分)?))?"
DATE_RE = re.compile(
    r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日" + WEEK + TIME
    + r"|(?:(\d{4})/)?(\d{1,2})/(\d{1,2})" + WEEK + r"(?:\s*(\d{1,2})[:：](\d{2}))?"
)


def parse_dates(line, base_year):
    """行に含まれる日付を順に ISO 文字列で返す。年が省略された日付は前の日付の年を引き継ぐ。"""
    out, year, prev = [], base_year, None
    for m in DATE_RE.finditer(line):
        g = m.groups()
        if g[1]:
            y, mo, d = g[0], int(g[1]), int(g[2])
            hh, mm = g[3], (g[4] or g[5])
        else:
            y, mo, d = g[6], int(g[7]), int(g[8])
            hh, mm = g[9], g[10]
        if not (1 <= mo <= 12 and 1 <= d <= 31):
            continue
        yy = int(y) if y else year
        try:
            dt = datetime(yy, mo, d)
        except ValueError:
            continue
        if not y and prev and dt < prev - timedelta(days=1):
            dt = dt.replace(year=dt.year + 1)   # 12月→1月 の年またぎ
        year = dt.year
        if hh is not None:
            dt = dt + timedelta(hours=int(hh), minutes=int(mm or 0))  # 24時 も翌0時として扱える
            out.append(dt.strftime("%Y-%m-%dT%H:%M"))
        else:
            out.append(dt.strftime("%Y-%m-%d"))
        prev = dt
    return out


def label_of(line):
    line = line.lstrip("・●■◆□◇★☆-‐－— 　")
    m = re.match(r"([^：:]{1,20})[：:]", line)
    return m.group(1) if m else line[:20]


SALES_RE = re.compile(r"受注|販売|予約|抽選|申込|申し込み|応募|受付|発売")
SHIP_RE = re.compile(r"発送|お届け|配送")
EVENT_RE = re.compile(r"開催|公演|会期|開場|開演|イベント日|配信日時")
END_HINT_RE = re.compile(r"終了|締切|締め切り|まで")


def extract(lines, links, base_year):
    info = {"start": None, "end": None, "event_start": None, "event_end": None,
            "ship": None, "store_url": None, "date_lines": []}
    for line in lines:
        if len(line) > 200:
            continue
        label = label_of(line)
        dates = parse_dates(line, base_year)

        if SHIP_RE.search(label) and re.search(r"まで[にの]?(ご)?(購入|注文)", line) and dates:
            # 「事前お届け対象：○日までにご購入の方」は発送日ではなく購入期限
            if not info["end"]:
                info["end"] = dates[-1]
            if not info["ship"]:
                info["ship"] = "締切までの購入で事前お届け"
        elif SHIP_RE.search(label) and not info["ship"]:
            val = re.split(r"[：:]", line, 1)[-1].strip()[:40]
            if dates or re.search(r"以降|上旬|中旬|下旬|順次", val):
                info["ship"] = val
        elif EVENT_RE.search(label) and dates and not info["event_start"]:
            info["event_start"] = dates[0]
            info["event_end"] = dates[1] if len(dates) > 1 else None
        elif SALES_RE.search(label) and dates:
            is_end = END_HINT_RE.search(line) and not re.search(r"開始|から|より|[〜~～]\s*$", line)
            if len(dates) >= 2 and not info["start"] and not info["end"]:
                info["start"], info["end"] = dates[0], dates[1]
            elif is_end and not info["end"]:
                info["end"] = dates[-1]
            elif not is_end and not info["start"]:
                info["start"] = dates[0]

        if re.search(r"販売ページ|販売サイト|購入ページ|特設", label) and not info["store_url"]:
            m = re.search(r"https?://[^\s）)」]+", line)
            if m:
                info["store_url"] = m.group(0)
        if dates and len(info["date_lines"]) < 10 and len(line) <= 120 and line not in info["date_lines"]:
            info["date_lines"].append(line)

    # ラベルなしの「日時 〜 日時」行(ボイス等の販売期間)を補完
    if not info["start"] and not info["end"]:
        for line in lines:
            if len(line) <= 80 and re.match(r"^\s*(\d{4}年)?\d{1,2}月\d{1,2}日", line) and re.search(r"[〜~～]", line):
                ds = parse_dates(line, base_year)
                if len(ds) >= 2:
                    info["start"], info["end"] = ds[0], ds[1]
                    break

    if not info["store_url"]:
        info["store_url"] = next((l for l in links if "shop.nijisanji" in l), None)
    return info


GOODS_T = re.compile(r"グッズ|受注|ボイス|くじ|アクリル|ぬいぐるみ|フィギュア|ストア限定|セット|ますこっと|マスコット")
EVENT_T = re.compile(r"開催|公演|ライブ|LIVE|チケット|ポップアップ|POP ?UP|フェア|展示|展覧|上映|ファンミーティング"
                     r"|カフェ|コラボ店|ツアー|フェス|FES|イベント|出展|会場")
OTHER_T = re.compile(r"アルバム|シングル|楽曲|MV|配信リリース|デジタル配信|出演|番組|放送|書籍|コミック|ゲーム"
                     r"|キャンペーン|就任|デビュー|新ライバー")


def kind_of(title, date_lines):
    """タイトル優先で分類する。グッズ > イベント > その他 の順。"""
    order = "受注" in title or any("受注" in l for l in date_lines)
    if GOODS_T.search(title) and not re.search(r"会場限定|会場販売", title):
        return "受注" if order else "販売"
    if EVENT_T.search(title):
        return "イベント"
    if OTHER_T.search(title):
        return "その他"
    if re.search(r"販売|発売|予約", title):
        return "受注" if order else "販売"
    return "その他"


# ---------------------------------------------------------------- メイン
def main():
    refetch = "--refetch" in sys.argv
    config = load_json(CONFIG_PATH, {"oshi": []})
    oshi = [n for n in config.get("oshi", []) if n]
    livers = load_livers(config)
    store = load_json(ITEMS_PATH, {})

    print("RSS を取得中…")
    rss_items = parse_rss(http_get(RSS_URL))
    targets = [r for r in rss_items if any(k in r["title"] for k in TITLE_KEYWORDS)]
    todo = [r for r in targets if refetch or r["url"] not in store][:60 if refetch else MAX_ARTICLES]
    print(f"RSS {len(rss_items)}件 / 対象 {len(targets)}件 / 取得 {len(todo)}件 / ライバー名 {len(livers)}人")

    for i, r in enumerate(todo):
        if i:
            time.sleep(REQUEST_INTERVAL)
        try:
            lines, links = html_to_lines(http_get(r["url"]))
        except Exception as e:  # 1件失敗しても続ける
            print(f"  × 取得失敗 {r['url']}: {e}")
            continue
        body = body_only(lines, r["title"])
        base_year = int(r["published"][:4]) if r["published"][:4].isdigit() else datetime.now().year
        info = extract(body, links, base_year)
        text = r["title"] + "\n" + "\n".join(body)
        store[r["url"]] = {
            "id": r["url"], "title": r["title"], "url": r["url"], "published": r["published"],
            "fetched": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "livers": find_livers(text, livers), **info,
        }
        print(f"  ○ {r['title'][:50]}")

    for it in store.values():   # 保存済み分も毎回分類し直す(再取得不要)
        it["kind"] = kind_of(it["title"], it.get("date_lines") or [])
        if it["kind"] != "イベント":
            it["event_start"] = it["event_end"] = None
        if not isinstance(it.get("livers"), list):   # 旧形式(文章)からの移行
            it["livers"] = find_livers(it["title"] + "\n" + (it.get("livers") or ""), livers)
        it.pop("oshi_hits", None)

    ITEMS_PATH.parent.mkdir(exist_ok=True)
    ITEMS_PATH.write_text(json.dumps(store, ensure_ascii=False, indent=1), encoding="utf-8")
    payload = {"generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"), "oshi": oshi,
               "items": sorted(store.values(), key=lambda x: x["published"], reverse=True)}
    DATA_JS_PATH.write_text("window.GOODS_DATA = " + json.dumps(payload, ensure_ascii=False) + ";\n",
                            encoding="utf-8")
    print(f"完了: 保存 {len(store)}件 → data.js を更新しました")


if __name__ == "__main__":
    main()
