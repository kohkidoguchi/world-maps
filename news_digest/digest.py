#!/usr/bin/env python3
"""
Daily News Digest
Fetches RSS feeds twice daily, selects and writes up key articles with OpenAI,
sends HTML email. All judgement (dashboard summary, article pick, prose, replies)
runs on OpenAI; this script only gathers data, builds the HTML and sends the mail.

Usage:
  python digest.py           # Start scheduler (07:00 and 21:00 JST)
  python digest.py --now     # Send immediately (for testing)
  python digest.py --morning # Force morning edition
  python digest.py --evening # Force evening edition
"""

import feedparser
import smtplib
import imaplib
import email as emaillib
import html as htmllib
import json
import os
import re
import sys
import schedule
import time
import hashlib
from datetime import datetime, timezone, timedelta, date
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email.mime.image import MIMEImage
from email import encoders
from email.header import decode_header, make_header
from email.utils import parseaddr
from pathlib import Path
from urllib.parse import urlparse, urlunparse
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env", override=True)

# Fix console encoding on Windows
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    import truststore
    truststore.inject_into_ssl()

# ── Configuration ──────────────────────────────────────────────────────────────

SENDER_EMAIL     = os.environ.get("GMAIL_ADDRESS", "")
GMAIL_APP_PASS   = os.environ.get("GMAIL_APP_PASSWORD", "")
OPENAI_API_KEY   = os.environ.get("OPENAI_API_KEY", "")  # 考察・判断・文章はすべてこちら（OpenAI）で行う
# GitHub Actions の ${{ vars.OPENAI_MODEL }} は未設定でも空文字で渡ってくるため、
# os.environ.get の既定値では拾えない。空なら既定モデルに落とす。
OPENAI_MODEL     = (os.environ.get("OPENAI_MODEL") or "").strip() or "gpt-6.3-astra"

# 配信は「自己完結アカウント」方式：各アドレスが自分自身へ配信し、返信も自分で受ける。
# 英語日記アプリと同じ設計。2人目（dunsri）はアプリパスワードが設定されている時だけ有効。
_DUNSRI_ADDRESS = os.environ.get("DUNSRI_ADDRESS", "")
DELIVERY_ACCOUNTS = [(SENDER_EMAIL, GMAIL_APP_PASS)]           # (アドレス, アプリパスワード)
if os.environ.get("DUNSRI_GMAIL_APP_PASSWORD"):
    DELIVERY_ACCOUNTS.append((_DUNSRI_ADDRESS, os.environ["DUNSRI_GMAIL_APP_PASSWORD"]))

RECIPIENT_EMAILS = [addr for addr, _ in DELIVERY_ACCOUNTS]     # 表示・フィルタ用アドレス一覧
SEND_ACCOUNTS    = {addr: pw for addr, pw in DELIVERY_ACCOUNTS}  # 返信チェック対象アカウント

CACHE_FILE           = Path(__file__).parent / "seen_articles.json"
RECENT_TOPICS_FILE   = Path(__file__).parent / "recent_topics.json"
RECENT_TOPICS_KEEP   = 6   # 直近何号分のテーマを記憶するか（連日の焼き直しを防ぐ）
REPLY_LOG_FILE       = Path(__file__).parent / "reply_log.json"  # 返信で回答済みのMessage-ID
SENT_LOG_FILE        = Path(__file__).parent / "sent_log.json"   # 配信済みの日付（cron取りこぼし対策）
JST                  = timezone(timedelta(hours=9))
DIGEST_HOUR_JST      = 7    # この時刻以降、当日分が未配信なら返信チェック時に配信する
FRONTIER_HOUR_JST    = 7    # 日曜はクラウド routine の 07:00 起動で朝刊に続けて FRONTIER も送る
REPLY_LOG_KEEP       = 500 # 処理済みID保持数（古いものから破棄）
MAX_REPLIES_PER_RUN  = 5   # 1回の実行で回答する返信の上限（ジョブ時間の暴走防止）
DRY_RUN = "--dry-run" in sys.argv   # 送信せずHTMLをファイルに書き出す（検証用）
MAX_PER_FEED         = 8    # articles fetched per feed（更新の速いフィードから新着を多めに拾う）
FRESH_DAYS           = 3    # この日数より古い記事は候補から外す（毎日配信：新着中心、週末明けも拾える幅）
MAX_TO_MODEL         = 120  # 生成モデル（OpenAI）に渡す記事数の上限（全カテゴリを含める）
ARTICLES_IN_DIGEST   = 10   # 取り上げるニュース件数（★の影響度つき）

# ── RSS Feeds ──────────────────────────────────────────────────────────────────

RSS_FEEDS = {
    "国際政治・地政学": [
        ("Foreign Affairs",     "https://www.foreignaffairs.com/rss.xml"),
        ("The Diplomat",        "https://thediplomat.com/feed/"),
        ("Foreign Policy",      "https://foreignpolicy.com/feed/"),
        ("CFR",                 "https://www.cfr.org/rss/region/all"),
        ("Politico",            "https://www.politico.com/rss/politicopicks.xml"),
        ("Reuters World",       "https://feeds.reuters.com/reuters/worldNews"),
    ],
    "マクロ経済・金融": [
        ("The Economist",       "https://www.economist.com/finance-and-economics/rss.xml"),
        ("Reuters Business",    "https://feeds.reuters.com/reuters/businessNews"),
        ("IMF Blog",            "https://www.imf.org/en/News/rss?language=eng"),
        ("Project Syndicate",   "https://www.project-syndicate.org/rss"),
        ("Nikkei Asia",         "https://asia.nikkei.com/rss/feed/nar"),
    ],
    "ビジネス・経済（世界）": [
        ("Harvard Business Review", "https://feeds.hbr.org/harvardbusiness"),
        ("MIT Tech Review",     "https://www.technologyreview.com/feed/"),
        ("Axios",               "https://api.axios.com/feed/"),
        ("The Atlantic",        "https://www.theatlantic.com/feed/all/"),
    ],
    "ビジネス・経済（国内）": [
        ("NHK経済",             "https://www3.nhk.or.jp/rss/news/cat6.xml"),
        ("東洋経済オンライン",  "https://toyokeizai.net/list/feed/rss"),
        ("日経ビジネス",        "https://business.nikkei.com/rss/sns/nb.rdf"),
        ("ITmedia",             "https://rss.itmedia.co.jp/rss/2.0/news_bursts.xml"),
        ("朝日新聞経済",        "https://www.asahi.com/rss/asahi/business.rdf"),
    ],
    "芸術・哲学・科学・宗教": [
        ("Aeon",                "https://aeon.co/feed.rss"),
        ("The Marginalian",     "https://www.themarginalian.org/feed/"),
        ("Arts & Letters Daily","https://aldaily.com/feed/"),
        ("Lion's Roar",         "https://www.lionsroar.com/feed/"),
        ("Tricycle",            "https://tricycle.org/feed/"),
        ("The New Yorker",      "https://www.newyorker.com/feed/everything"),
    ],
}

# 朝刊・夜刊の配分
# ワクワク系週次メール用 RSS
FUTURE_FEEDS = {
    "テクノロジー・発見": [
        ("Wired",               "https://www.wired.com/feed/rss"),
        ("MIT Tech Review",     "https://www.technologyreview.com/feed/"),
        ("Singularity Hub",     "https://singularityhub.com/feed/"),
        ("Nature News",         "https://www.nature.com/nature.rss"),
        ("Science Daily",       "https://www.sciencedaily.com/rss/all.xml"),
    ],
    "スタートアップ・事業": [
        ("a16z",                "https://a16z.com/feed/"),
        ("First Round Review",  "https://review.firstround.com/rss"),
        ("Y Combinator Blog",   "https://www.ycombinator.com/blog/rss"),
        ("Fast Company",        "https://www.fastcompany.com/latest/rss"),
        ("TED Blog",            "https://blog.ted.com/feed/"),
    ],
    "思想・未来予測": [
        ("Aeon",                "https://aeon.co/feed.rss"),
        ("The Long Now",        "https://longnow.org/seminars/rss/"),
        ("Edge",                "https://www.edge.org/rss"),
        ("Benedict Evans",      "https://www.ben-evans.com/benedictevans/rss.xml"),
    ],
}

FUTURE_DIGEST_COUNT = 5  # 週次メールの記事数

MORNING_SLOTS = [
    ("国際政治・地政学",      1),
    ("マクロ経済・金融",      2),
    ("ビジネス・経済（世界）", 4),
    ("ビジネス・経済（国内）", 3),
]

EVENING_SLOTS = [
    ("国際政治・地政学",      1),
    ("マクロ経済・金融",      2),
    ("ビジネス・経済（世界）", 3),
    ("ビジネス・経済（国内）", 3),
    ("芸術・哲学・科学・宗教", 1),
]

# 読者プロフィール。公開リポジトリで動かす際は USER_PROFILE 環境変数（GitHub Secret）から読む。
_DEFAULT_PROFILE = ""   # 公開用：プロフィールは USER_PROFILE 環境変数（Secret）で渡す
USER_PROFILE = os.environ.get("USER_PROFILE") or _DEFAULT_PROFILE

# ── Cache (deduplication across AM/PM editions) ────────────────────────────────

def _load_cache() -> dict:
    if CACHE_FILE.exists():
        try:
            return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}

def _save_cache(data: dict):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    fresh = {k: v for k, v in data.items() if v > cutoff}
    CACHE_FILE.write_text(json.dumps(fresh, ensure_ascii=False, indent=2), encoding="utf-8")

def _load_recent_topics() -> list:
    """直近の号で取り上げたテーマ（タイトル・見出し語）の履歴を読む。"""
    if RECENT_TOPICS_FILE.exists():
        try:
            return json.loads(RECENT_TOPICS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []

def _save_recent_topics(entries: list):
    trimmed = entries[-RECENT_TOPICS_KEEP:]
    RECENT_TOPICS_FILE.write_text(json.dumps(trimmed, ensure_ascii=False, indent=2), encoding="utf-8")

def _load_reply_log() -> list:
    """既に回答した返信メールのMessage-ID一覧（重複回答を防ぐ）。"""
    if REPLY_LOG_FILE.exists():
        try:
            return json.loads(REPLY_LOG_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []

def _save_reply_log(ids: list):
    trimmed = ids[-REPLY_LOG_KEEP:]
    REPLY_LOG_FILE.write_text(json.dumps(trimmed, ensure_ascii=False, indent=2), encoding="utf-8")

def _load_sent() -> dict:
    """{"digest": "YYYY-MM-DD", "frontier": "YYYY-MM-DD"} — 最後に配信した日（JST）。
    sent_log.seed.json（リポジトリに置く手動マーカー）があれば日付の新しい方を採用する。
    ローカルから手動配信した日に Actions が同じ号を二重送信するのを防ぐ用途。"""
    sent = {}
    for p in (SENT_LOG_FILE.with_name("sent_log.seed.json"), SENT_LOG_FILE):
        if p.exists():
            try:
                for k, v in json.loads(p.read_text(encoding="utf-8")).items():
                    if isinstance(v, str) and v > sent.get(k, ""):
                        sent[k] = v
            except Exception:
                pass
    return sent

def _mark_sent(kind: str):
    sent = _load_sent()
    sent[kind] = datetime.now(JST).date().isoformat()
    SENT_LOG_FILE.write_text(json.dumps(sent, ensure_ascii=False, indent=2), encoding="utf-8")

def _already_sent_today(kind: str) -> bool:
    return _load_sent().get(kind) == datetime.now(JST).date().isoformat()

def _normalize_url(url: str) -> str:
    """クエリパラメータ・フラグメント・末尾スラッシュを除去して正規化"""
    try:
        p = urlparse(url)
        normalized = urlunparse((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), "", "", ""))
        return normalized
    except Exception:
        return url

def _normalize_title(title: str) -> str:
    """タイトルを正規化してハッシュキーを生成"""
    normalized = re.sub(r"[^\w\s]", "", title.lower().strip())[:80]
    return normalized

def _article_id(url: str) -> str:
    return hashlib.sha256(_normalize_url(url).encode()).hexdigest()[:16]

def _title_id(title: str) -> str:
    return "t:" + hashlib.sha256(_normalize_title(title).encode()).hexdigest()[:16]

# ── RSS Fetching ───────────────────────────────────────────────────────────────

def fetch_articles() -> list[dict]:
    articles = []
    seen_urls: set[str] = set()  # deduplicate within the same batch
    for category, feeds in RSS_FEEDS.items():
        for source_name, url in feeds:
            try:
                feed = feedparser.parse(url, request_headers={"User-Agent": "NewsDigest/1.0"})
                for entry in feed.entries[:MAX_PER_FEED]:
                    entry_url = entry.get("link", "")
                    norm_url = _normalize_url(entry_url)
                    if not entry_url or norm_url in seen_urls:
                        continue
                    seen_urls.add(norm_url)
                    raw_summary = entry.get("summary", entry.get("description", ""))
                    # 全文をRSSに載せる媒体があるので、長い版も持っておく（選別には短い版、
                    # 執筆には長い版を渡す。本文が取れなかった記事の「原文」はこれになる）。
                    clean_full = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw_summary)).strip()
                    clean_summary = clean_full[:600]
                    # 公開日時（UTC）。フィードによって published / updated のどちらかにある
                    ts = entry.get("published_parsed") or entry.get("updated_parsed")
                    published_at = datetime(*ts[:6], tzinfo=timezone.utc) if ts else None
                    articles.append({
                        "category": category,
                        "source":   source_name,
                        "title":    entry.get("title", "").strip(),
                        "url":      entry_url,
                        "summary":  clean_summary.strip(),
                        "summary_full": clean_full[:BODY_CHARS_MAX],
                        "published": entry.get("published", ""),
                        "published_at": published_at,
                    })
            except Exception as e:
                print(f"  [WARN] {source_name}: {e}")
    return articles

# ── Market Data (定点観測) ──────────────────────────────────────────────────────

# (ticker, display_name, unit, category, change_mode)
# change_mode "pp": show raw point change (for yields/rates)
# change_mode "pct": show % change
MARKET_SPECS = [
    # 2026-12-20：項目を絞った。1つの数字が1つの「世界の軸」を代表するものだけを残す。
    # 金利（世界の基準・日本の転換）／株（世界・日本）／通貨／資源／安全資産／リスク。
    ("^TNX",     "米10年債利回り",  "%",     "金利",   "pp"),
    ("JP10Y",    "日本10年債利回り", "%",     "金利",   "pp"),   # MOF（公式CSV）
    ("^GSPC",    "S&P 500",         "pt",    "株式",   "pct"),
    ("^N225",    "日経225",          "pt",    "株式",   "pct"),
    ("JPY=X",    "ドル円",           "¥",     "通貨",   "pct"),
    ("BZ=F",     "原油 (Brent)",    "$/bbl", "資源",   "pct"),
    ("GC=F",     "金",               "$/oz",  "資源",   "pct"),
    ("^VIX",     "VIX (株式の不安)", "pt",    "リスク", "pct"),
]

# ── 構造統計（人口など年次更新の参照値）─────────────────────────────────────────
# 公式統計の年次リリース時に手動更新する。ライブ取得しない（年1回しか動かないため）。
# 各要素: {"category", "name", "value", "prev", "asof", "source"}
STRUCTURAL_STATS = [
    {"category": "人口・動態", "name": "世界人口", "value": "81.6億人", "prev": "80.9億人",
     "asof": "2024", "source": "国連"},
    {"category": "人口・動態", "name": "日本 合計特殊出生率", "value": "1.20", "prev": "1.26",
     "asof": "2023", "source": "厚労省"},
    {"category": "人口・動態", "name": "米 純国際移民", "value": "+280万人", "prev": "+230万人",
     "asof": "FY2024", "source": "Census(推計)"},
]

# ── 国債利回り（Yahoo は米国債しか持たないので、各国の公式ソースから取る）──────────
# それぞれ [(YYYY-MM-DD, 利回り%)] の昇順リストを返す。取れなければ空リスト。
# 公表は1〜2営業日遅れることがあるので、表には各行の基準日を出す。

def _jgb_10y() -> list[tuple[str, float]]:
    """財務省の金利情報。過去分（履歴CSV）＋当月分（更新が速い方）をつなぐ。"""
    import requests as _req
    import csv as _csv, io as _io, re as _re
    ua = {"User-Agent": "Mozilla/5.0"}
    ser: dict[str, float] = {}
    for url, is_hist in (
        ("https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/historical/jgbcme_all.csv", True),
        ("https://www.mof.go.jp/jgbs/reference/interest_rate/jgbcm.csv", False),
    ):
        try:
            r = _req.get(url, timeout=40, headers=ua)
            r.raise_for_status()
            rows = list(_csv.reader(_io.StringIO(r.content.decode("cp932", "replace"))))
            hdr = next(i for i, x in enumerate(rows) if x and x[0].strip() in ("Date", "基準日"))
            c10 = next(i for i, c in enumerate(rows[hdr]) if c.strip() in ("10Y", "10年"))
            era = {"R": 2018, "H": 1988, "S": 1925}   # 和暦（R8.9.1 = 2026-09-01）
            for x in rows[hdr + 1:]:
                if not x or len(x) <= c10:
                    continue
                s = x[0].strip()
                try:
                    m = _re.fullmatch(r"([RHS])(\d+)\.(\d+)\.(\d+)", s)
                    if m:
                        d = date(era[m.group(1)] + int(m.group(2)), int(m.group(3)), int(m.group(4)))
                    else:
                        y, mo, dd = map(int, s.split("/"))
                        d = date(y, mo, dd)
                    ser[d.isoformat()] = float(x[c10])
                except (ValueError, KeyError):
                    continue
            if is_hist and not ser:
                print("  [WARN] JGB history: no rows parsed")
        except Exception as e:
            print(f"  [WARN] JGB {'history' if is_hist else 'current'}: {e}")
    return sorted(ser.items())

def _bund_10y() -> list[tuple[str, float]]:
    """ドイツ連邦銀行 BBSIS の日次10年国債利回り（ユーロ圏のベンチマーク）。"""
    import requests as _req
    import csv as _csv, io as _io
    url = ("https://api.statistiken.bundesbank.de/rest/download/BBSIS/"
           "D.I.ZAR.ZI.EUR.S1311.B.A604.R10XX.R.A.A._Z._Z.A?format=csv&lang=en")
    try:
        r = _req.get(url, timeout=40, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        ser = []
        for x in _csv.reader(_io.StringIO(r.text)):
            # 先頭のメタ行（category 等）を飛ばし、日付で始まる行だけ拾う
            if len(x) >= 2 and len(x[0]) == 10 and x[0][4] == "-":
                try:
                    ser.append((x[0], float(x[1])))
                except ValueError:
                    continue
        return sorted(ser)
    except Exception as e:
        print(f"  [WARN] Bund 10y: {e}")
        return []

BOND_SOURCES = {"JP10Y": _jgb_10y, "DE10Y": _bund_10y}

def _bond_entry(sym: str, name: str, unit: str, category: str) -> dict | None:
    """利回り系列を market_data と同じ形（現在値・前日比・1ヶ月・1年、単位pp）に整える。"""
    ser = BOND_SOURCES[sym]()
    if len(ser) < 5:
        return None
    today = date.today()
    def at(days: int) -> float:
        past = (today - timedelta(days=days)).isoformat()
        older = [v for d, v in ser if d <= past]
        return older[-1] if older else ser[0][1]
    (d1, current), (d0, prev) = ser[-1], ser[-2]
    def _md(iso: str) -> str:
        y, m, dd = map(int, iso.split("-"))
        return f"{m}/{dd}"
    return {
        "name": name, "unit": unit, "category": category,
        "current": current, "current_fmt": f"{current:.2f}%",
        "ch_1d": round(current - prev, 2) or 0.0,
        "ch_1m": round(current - at(30), 2) or 0.0,
        "ch_1y": round(current - at(365), 2) or 0.0,
        "ch_unit": "pp", "asof": _md(d1), "asof_prev": _md(d0),
    }

def fetch_market_data() -> dict:
    """Fetch live market data from Yahoo Finance API using requests."""
    import requests as _req
    from urllib.parse import quote as _q

    def _get_closes(ticker: str) -> tuple[list[float], list[int]]:
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{_q(ticker, safe='')}"
            f"?interval=1d&range=13mo"
        )
        r = _req.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        res = r.json()["chart"]["result"][0]
        closes = res["indicators"]["quote"][0]["close"]
        stamps = res.get("timestamp") or [0] * len(closes)
        pairs = [(c, t) for c, t in zip(closes, stamps) if c is not None]
        closes = [c for c, _ in pairs]
        stamps = [t for _, t in pairs]
        # 当日のバーがまだ形成中で、しかも直前の営業日のバーがまだ配信されていないことがある
        # （2026-10-01 朝のブレント：9/30 の確定値が未配信で 9/29 と 10/1 が並び、
        #   「10/1 の値 × 9/29 比」という、表示値と％が噛み合わない行になっていた）。
        # その場合は形成中のバーを捨て、確定したバーだけで計算する。
        if len(closes) >= 3:
            d_last = datetime.fromtimestamp(stamps[-1], JST).date()
            d_prev = datetime.fromtimestamp(stamps[-2], JST).date()
            skipped = any((d_prev + timedelta(days=i)).weekday() < 5
                          for i in range(1, (d_last - d_prev).days))
            if d_last >= datetime.now(JST).date() and skipped:
                print(f"  [info] {ticker}: {d_prev}→{d_last} に平日の欠けがあるため、形成中の{d_last}を除外")
                closes, stamps = closes[:-1], stamps[:-1]
        return closes, stamps

    data = {}
    for sym, name, unit, category, change_mode in MARKET_SPECS:
        if sym in BOND_SOURCES:                     # Yahoo 以外の公式ソース
            try:
                entry = _bond_entry(sym, name, unit, category)
                if entry:
                    data[sym] = entry
            except Exception as e:
                print(f"  [WARN] Bond {sym}: {e}")
            continue
        try:
            closes, stamps = _get_closes(sym)
            if len(closes) < 5:
                continue

            current = closes[-1]
            prev = closes[-2]                                   # 前営業日
            # 直近値の日付（各市場の最新営業日。米国は日本時間の早朝に引けるので前日付）
            def _md(ts):
                d = datetime.fromtimestamp(ts, JST)
                return f"{d.month}/{d.day}" if ts else ""
            asof, asof_prev = _md(stamps[-1]), _md(stamps[-2])
            # 1ヶ月前・1年前は「本数」ではなく「日付」で選ぶ。本数で数えると、取引日数が
            # 市場ごとに違うため期間がずれる（24時間取引のビットコインは252本前＝約8ヶ月前、
            # 休日の多い日本株は252本前＝約13ヶ月前になっていた）。
            def _back(days: int) -> float:
                cutoff = datetime.fromtimestamp(stamps[-1], JST) - timedelta(days=days)
                older = [c for c, t in zip(closes, stamps) if datetime.fromtimestamp(t, JST) <= cutoff]
                return older[-1] if older else closes[0]
            m1, y1 = _back(30), _back(365)

            if change_mode == "pp":
                ch_1d = round(current - prev, 2)
                ch_1m = round(current - m1, 2)
                ch_1y = round(current - y1, 2)
                ch_unit = "pp"
            else:
                ch_1d = round((current - prev) / abs(prev) * 100, 1) if prev else 0.0
                ch_1m = round((current - m1) / abs(m1) * 100, 1) if m1 else 0.0
                ch_1y = round((current - y1) / abs(y1) * 100, 1) if y1 else 0.0
                ch_unit = "%"

            # 負のゼロ(-0.0)を正規化して "+-0.0" のような表示を防ぐ
            ch_1d = ch_1d if ch_1d != 0 else 0.0
            ch_1m = ch_1m if ch_1m != 0 else 0.0
            ch_1y = ch_1y if ch_1y != 0 else 0.0

            if sym == "^TNX":
                cur_fmt = f"{current:.2f}%"
            elif sym in ("^GSPC", "^N225", "^SOX", "^IXIC", "^STOXX", "^HSI"):
                cur_fmt = f"{current:,.0f}"
            elif sym == "JPY=X":
                cur_fmt = f"¥{current:.2f}"
            elif sym in ("CL=F", "BZ=F"):
                cur_fmt = f"${current:.1f}"
            elif sym in ("NG=F", "HG=F"):
                cur_fmt = f"${current:.2f}"
            elif sym in ("GC=F", "BTC-USD"):
                cur_fmt = f"${current:,.0f}"
            elif sym in ("VNQ", "HYG", "EEM"):
                cur_fmt = f"${current:,.2f}"
            elif sym == "1343.T":
                cur_fmt = f"¥{current:,.0f}"
            elif sym in ("^VIX", "^MOVE"):
                cur_fmt = f"{current:.1f}"
            else:
                cur_fmt = f"{current:.2f}"

            data[sym] = {
                "name": name,
                "unit": unit,
                "category": category,
                "current": current,
                "current_fmt": cur_fmt,
                "ch_1d": ch_1d,
                "ch_1m": ch_1m,
                "ch_1y": ch_1y,
                "ch_unit": ch_unit,
                "asof": asof,             # 直近値の日付
                "asof_prev": asof_prev,   # 前日比の比較対象の日付
            }
        except Exception as e:
            print(f"  [WARN] Market {sym}: {e}")

    return data


def _format_market_for_prompt(market_data: dict) -> str:
    lines = []
    current_cat = None
    if market_data:
        for sym, d in market_data.items():
            if d["category"] != current_cat:
                current_cat = d["category"]
                lines.append(f"\n{current_cat}:")
            s1d = "+" if d["ch_1d"] >= 0 else ""
            s1m = "+" if d["ch_1m"] >= 0 else ""
            s1y = "+" if d["ch_1y"] >= 0 else ""
            when = f"{d['asof']}終値" if d.get("asof") else ""
            lines.append(
                f"  {d['name']}: {d['current_fmt']}{'（' + when + '）' if when else ''} "
                f"(前日比 {s1d}{d['ch_1d']}{d['ch_unit']}"
                f"{'［' + d['asof_prev'] + '→' + d['asof'] + '］' if d.get('asof_prev') else ''}, "
                f"1ヶ月 {s1m}{d['ch_1m']}{d['ch_unit']}, "
                f"1年 {s1y}{d['ch_1y']}{d['ch_unit']})"
            )
    else:
        lines.append("(市場データ取得不可)")

    # 構造統計（年次）
    current_cat = None
    for s in STRUCTURAL_STATS:
        if s["category"] != current_cat:
            current_cat = s["category"]
            lines.append(f"\n{current_cat}（年次統計）:")
        lines.append(
            f"  {s['name']}: {s['value']} "
            f"(前年 {s['prev']}, {s['asof']}, {s['source']})"
        )
    return "\n".join(lines)


def _build_indicators_html(market_data: dict, indicators_analysis: str) -> str:
    """Build the 定点観測 panel with live data table + the model's analysis."""
    has_table = bool(market_data) or bool(STRUCTURAL_STATS)
    if not has_table and not indicators_analysis:
        return ""

    # Fixed-width badge so the 前日 / 1ヶ月 / 1年 columns align across every row
    def badge(val: float, unit: str) -> str:
        positive = val >= 0
        color  = "#16a34a" if positive else "#dc2626"
        bg     = "#dcfce7" if positive else "#fee2e2"
        # 桁数を揃える（利回りは 0.20pp、％は 1.2% のように）
        num = f"{val:+.2f}" if unit == "pp" else f"{val:+.1f}"
        return (
            f'<span style="display:inline-block;min-width:48px;text-align:center;'
            f'background:{bg};color:{color};font-size:10px;'
            f'padding:2px 0;border-radius:3px;font-weight:700;'
            f'white-space:nowrap;">{num}{unit}</span>'
        )

    def cat_header(cat: str) -> str:
        return f"""
        <tr>
          <td colspan="5"
              style="padding:8px 14px 4px;font-size:10px;font-weight:700;
                     color:#7c86b5;letter-spacing:2px;text-transform:uppercase;
                     background:#1a1a2e;border-bottom:1px solid #2d2d4e;">
            {cat}
          </td>
        </tr>"""

    name_td = 'padding:8px 6px 8px 14px;font-size:13px;color:#374151;'
    val_td  = 'padding:8px 6px;font-size:14px;font-weight:700;color:#1a1a2e;text-align:right;white-space:nowrap;'
    chg_td  = 'padding:8px 3px;text-align:center;white-space:nowrap;'

    # ── Tier A: market data, grouped by category ──
    categories: dict[str, list] = {}
    for sym, d in market_data.items():
        categories.setdefault(d["category"], []).append(d)

    rows_html = ""
    for cat, items in categories.items():
        rows_html += cat_header(cat)
        for d in items:
            asof = f'<span style="font-size:10px;color:#9ca3af;white-space:nowrap;">（{d["asof"]}）</span>' if d.get("asof") else ""
            rows_html += f"""
        <tr style="border-bottom:1px solid #f1f5f9;">
          <td style="{name_td}">{d['name']} {asof}</td>
          <td style="{val_td}">{d['current_fmt']}</td>
          <td style="{chg_td}">{badge(d['ch_1d'], d['ch_unit'])}</td>
          <td style="{chg_td}">{badge(d['ch_1m'], d['ch_unit'])}</td>
          <td style="{chg_td}padding-right:14px;">{badge(d['ch_1y'], d['ch_unit'])}</td>
        </tr>"""

    # ── Tier B: structural (annual) stats ──
    struct_cats: dict[str, list] = {}
    for s in STRUCTURAL_STATS:
        struct_cats.setdefault(s["category"], []).append(s)

    for cat, items in struct_cats.items():
        rows_html += cat_header(cat)
        for s in items:
            rows_html += f"""
        <tr style="border-bottom:1px solid #f1f5f9;">
          <td style="{name_td}">
            {s['name']}
            <span style="font-size:10px;color:#9ca3af;">（{s['asof']}・{s['source']}）</span>
          </td>
          <td style="{val_td}">{s['value']}</td>
          <td colspan="3" style="padding:8px 14px 8px 4px;text-align:right;
                     white-space:nowrap;font-size:11px;color:#9ca3af;">
            前年 {s['prev']}
          </td>
        </tr>"""

    legend_text = ("前日比＝直近の終値（括弧内の日付）とその前営業日の比較。株価・為替・商品は％、金利はポイント。"
                   "人口・動態は年次統計（前年比）。" if market_data else "年次統計（前年比）。出典・年度は各行に表示。")
    legend_html = f"""
    <tr>
      <td colspan="5"
          style="padding:4px 14px 6px;font-size:10px;color:#9ca3af;text-align:right;line-height:1.5;">
        {legend_text}
      </td>
    </tr>""" if has_table else ""

    analysis_html = ""
    if indicators_analysis:
        analysis_html = f"""
  <div style="background:#eef2ff;border-left:4px solid #4361ee;
              padding:16px 20px;border-radius:0 0 8px 8px;margin-bottom:4px;">
    <div style="font-size:10px;font-weight:700;color:#4361ee;
                letter-spacing:2px;text-transform:uppercase;margin-bottom:8px;">
      なぜ動いたか
    </div>
    <p style="margin:0;font-size:13px;color:#333;line-height:1.9;white-space:pre-line;">
      {indicators_analysis}
    </p>
  </div>"""

    th = 'padding:10px 3px;font-size:9px;font-weight:600;color:#7c86b5;text-align:center;'
    if market_data:
        title = "定点観測 ── きょうの変化"
        col_heads = (f'<th style="{th}">前日比</th><th style="{th}">1ヶ月</th>'
                     f'<th style="{th}padding-right:14px;">1年</th>')
    else:
        title = "定点観測 ── 人口・動態"
        col_heads = f'<th colspan="3" style="{th}text-align:right;padding-right:14px;">前年</th>'

    table_html = ""
    if has_table:
        table_html = f"""
    <table style="width:100%;border-collapse:collapse;table-layout:fixed;
                  box-shadow:0 1px 5px rgba(0,0,0,0.1);border-radius:8px 8px 0 0;
                  overflow:hidden;">
      <colgroup>
        <col style="width:32%;">
        <col style="width:20%;">
        <col style="width:16%;">
        <col style="width:16%;">
        <col style="width:16%;">
      </colgroup>
      <thead>
        <tr style="background:#0f0f23;">
          <th colspan="2"
              style="padding:10px 14px;font-size:10px;font-weight:700;
                     color:#4361ee;letter-spacing:3px;text-transform:uppercase;
                     text-align:left;">
            {title}
          </th>
          {col_heads}
        </tr>
      </thead>
      <tbody style="background:white;">
        {rows_html}
        {legend_html}
      </tbody>
    </table>"""

    return f"""
  <div style="margin-bottom:28px;">
    {table_html}
    {analysis_html}
  </div>"""

# ── Nowcast（資産クラス別の評価額変動）と重要論文（world-maps / GitHub Pages）────────

# ── 考察・構造化（OpenAI）─────────────────────────────────────────────────────

WRITING_FIELDS = """
      "surface": "【kind=event のときのみ・essay では空文字列】**何が起きたか**を、記事に書いてある事実だけで具体的に書く。記事の冒頭に置かれるので、これだけ読んでも出来事が分かること。原文にある範囲で、誰が・いつ・どこで・何を決めた／行ったか、金額・数量・期間・比率などの数字、当事者と相手方、決定の中身と発効時期、直前の経緯を拾う。原文の固有名詞と数字は省略しない。原文にない事実は足さない。評価や見通しは書かない。**260字以内**（原文が短ければ短くてよい。字数のために情報を補わない）。",
      "structure": "【kind=event のときのみ・essay では空文字列】**記事が述べているその出来事の背景**を書く。あなたの分析ではなく、原文が挙げている事情・原因・文脈・経緯の報告にする。原文がそれらを述べている範囲で『①以前からこういう事情があった→②それが今ここまで来ている→③だからこの出来事になった』とつなぐが、原文が②③に触れていなければ①だけで止める——足りない段を一般知識で補うことはしない。原文が背景にまったく触れていない記事では、記事が示す直前の経緯だけを一文で書く。出来事の事実をここで繰り返さない。**200字以内**（短くてよい）。",
      "reading": "【kind=essay のときのみ・event では空文字列】その論考の中身を一本で書く。何を論じ、どんな論拠で、どこが新しいのか（または見落とされがちな点は何か）。今日の出来事群を俯瞰した解釈として読めるようにする。『権力は腐敗する』式の何にでも当てはまる抽象論は禁止。これも論考が述べていることの報告であって、あなたの評価や賛否を足さない。280字以内。"
"""

WRITING_NOTES = """
※【記事の組み立て・厳守】kind=event は **surface（表出した出来事）→ structure（その背景にある構造）** の順で読まれる。reading は空文字列にする。surface はそれだけで出来事が分かるように書き、structure は「この出来事の下で以前から働いていた力」を受けて書く——2つ並べて「こういうことが起き、その下にはこういう構造がある」と一本の線になること。structure に出来事の事実を繰り返さない／surface に評価・見通しを書かない。**structure は、原文が背景を述べている範囲で「だからこの出来事が起きた」へ着地させる**こと。仕組みの一般論（「〜すれば〜になる場合がある」）を並べただけで終わるのは不可。ただし着地させたいがために、原文にない事情や因果を推測で足すのはもっと不可——その場合は原文が言っている分だけを短く書く。書き上げたら、surface と structure の一文一文が、渡された Title と Summary のどこに根拠があるかを言えるか確認する。言えない文は削る。
※【kind=essay】structure と surface を空文字列にし、reading に一本で書く——essay は全体が解釈なので、事実と解釈に割る意味がない。essay は「個々の出来事を俯瞰して解釈したもの」として置かれる。科学の発見を報じた記事は event（構造＝その分野で積み上がっていた問い／表出＝今回示された結果）、哲学・批評・思想の論考は essay。
"""

RULES = """━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
【文体ルール（全ての日本語テキストに適用・最優先）】
『一度読んだだけで、頭に残る』ことを最優先にする（声に出して読んでも自然な文であること）。
- 一文を短く。目安40〜60字で区切り、一文に情報を詰め込みすぎない。
- 硬い漢語調・書き言葉ではなく、日常の話し言葉に近い自然な言い回しを選ぶ（例：「〜を余儀なくされた」→「〜せざるを得なくなった」、「示唆している」→「という見方が出ている／〜かもしれない」）。
- 専門用語やカタカナ語を使うときは、その直後に一言でやさしく言い換える（例：「利回り、つまりお金を貸したときの利息の割合が…」）。
- 目で見て初めて分かる書き方（記号の羅列、括弧の入れ子、「A/B」のスラッシュ）は避け、前から順に読める語順にする。
- ただし、やさしくしても内容の深さ・分析の鋭さ・事実の正確さは一切落とさない。難しいことを、易しい言葉で、正確に伝える。
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
【論理ルール（全ての日本語テキストに適用・文体ルールと同格）】
端的であることと、論理が緩むことは別。短くてよいが、厳密に読んでも筋の通る文章にする。
- 文を並べただけで済ませない。隣り合う文は「だから」「そのため」「その結果」「一方で」のいずれかの関係でつながっていること。関係を言えない文は削る。
- 前提は「実際にいまそうなっている事実」として書く。一般論の条件文（「〜すれば〜になる場合がある」）を並べ、それが今あてはまるのかを言わないまま終わらせない。方向（上がった／下回った）を明示し、程度が言えるなら書く。
- 結論まで到達させる。最後の一文は、条件や可能性の提示ではなく、説明しようとしている対象（その出来事・数字・論点）そのものに着地する。「〜の場合がある」「〜の可能性もある」で論証を締めない。
- 段を飛ばさない。AからCを言うのにBが要るなら、Bを一文で書く。読者が補って初めてつながる文章にしない。
- その対象の個別性に答える。規模・時期・当事者・なぜ今か・なぜこの形なのか——他と区別している特徴を説明せず、一般論で終わらせない。
- 書き終えたら一文ずつ「消すと筋が切れるか」を確かめる。切れない文は情報であって論理ではないので削る。
- ただし下の【原文準拠ルール】が優先する。筋を通すために、原文にない段を推測で足さない。材料が足りないときは、埋めずに短く止める。
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
【原文準拠ルール（surface と structure に適用・全ルール中で最優先）】
この2つは「記事に書いてあることの報告」であって、あなたの分析ではない。解釈は最小限にする。
- 渡された原文（Body があればその本文、無ければ Summary）に書いてあることだけで書く。そこに無い数字・固有名詞・経緯・因果を、一般知識や推測で補わない。
- 表現も原文に寄せる。日本語として自然に訳すのはよいが、言い換えで意味を足したり強めたりしない（原文の「減少」を「崩壊」にしない）。数字・単位・期間・固有名詞は原文のまま写す。
- 評価・見通し・含意は書かない。原文がそう述べている場合に限り、「〜は…とみている」のように、誰の見解かが分かる形で書く。地の文で事実にしない。
- 原文が背景に触れていなければ、背景を作らない。記事が述べている範囲（当事者の説明、関係者の発言、記事が挙げる前提や経緯）だけを書き、足りなければ一文で止めてよい。
- 字数はすべて上限であって、ノルマではない。字数を満たすために原文にない情報を足すのは、最も避けるべき誤り。
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""


def _build_prompt(articles: list[dict], session_label: str, edition: str, market_data: dict,
                  recent_topics: list | None = None, *, write: bool = True,
                  ) -> str:
    """write=False なら「10件を選ぶところまで」。本文を取ってから別便で書かせる二段構えで使う。"""
    slots = MORNING_SLOTS if edition == "morning" else EVENING_SLOTS
    edition_role = (
        "【朝刊の役割】今日何が動くかを掴み、仕事・判断の材料を提供する。ビジネス・政治寄りの視点で。"
        if edition == "morning" else
        "【夕刊の役割】一日の終わりに世界の深層を読む。思索・知的探求寄りの視点で。"
    )

    market_block = _format_market_for_prompt(market_data)

    if edition == "morning":
        indicators_instruction = (
            "①定点観測の数値が動いた理由を、3つの時間軸を意識して読む：前日比（昨日〜今日の値動き）は"
            "今回の個別ニュースで起きた出来事に対応するはずなので、記事群と結びつけて『何がこの動きを生んだか』を説明する。"
            "1ヶ月・1年の変化は、その背後にある構造的な力（金融政策の方向感、地政学、需給など）として読む。"
            "②数値表だけでは見えない『国家：主要政策・外交動向』の質的な動きと、人口（出生率・移民）の長期トレンドが"
            "いま何を意味するかを、今回の記事群と統計から読み取る。"
            "③これらが束になって指し示す、社会・世界の深層レイヤーのトレンドや構造変化を締め括りとして。"
            "全体5〜8文・1〜2段落。物語を読むように自然に頭に入ってくる平易な言葉で。"
        )
    else:
        indicators_instruction = (
            "本日の定点観測の数値変化について、なぜそう動いたかを3〜5文で端的に分析する。"
            "特に前日比（昨日〜今日の値動き）は本日の個別ニュースで起きた出来事に対応するはずなので、記事群と結びつけて説明する。"
            "1ヶ月・1年の変化は構造的な力（金融政策の方向感、地政学的緊張、需給バランス、技術への資金流入、"
            "政策・外交の不確実性など）として読む。平易な言葉で。"
        )

    writing_fields = (",\n      " + WRITING_FIELDS.strip()) if write else ""
    writing_notes = WRITING_NOTES.strip() if write else (
        "※【この便では本文を書かない】surface・structure・reading は返さない。"
        "10件の選定（index・category・title_ja・impact・unique_point・kind）と brief だけを返すこと。")
    category_sections = ""
    cat_notes = {
        "ビジネス・経済（国内）": "※必ず日本国内の企業・産業・政策・経済に関する記事を選ぶこと（海外の話題は不可）"
    }
    for cat, count in slots:
        cat_articles = [a for a in articles if a["category"] == cat]
        if not cat_articles:
            continue
        note = cat_notes.get(cat, "")
        category_sections += f"\n\n### {cat}（この中から{count}件選ぶこと）{' ' + note if note else ''}\n"
        for a in cat_articles:
            category_sections += (
                f"\n[{articles.index(a)+1}] {a['source']}\n"
                f"Title: {a['title']}\n"
                f"Summary: {a['summary']}\n"
            )

    slot_summary = "、".join(f"{c}{n}件" for c, n in slots)

    recent_block = ""
    if recent_topics:
        lines = []
        for t in recent_topics:
            titles = " / ".join(t.get("titles", []))
            lines.append(f"- {t.get('date','')} {t.get('edition','')}：{titles}")
        recent_block = (
            "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "【直近の号で既に取り上げたテーマ（連日の焼き直しを避けるため）】\n"
            + "\n".join(lines)
            + "\n※【厳守】上記と同じ主題（例：同じ紛争、同じ市場現象、同じ企業・同じ論争）の記事は、"
              "10件のうち最大2件まで。その2件も、前回とは明確に違う新事実・新展開（新しい決定、数字、当事者）がある場合に限る。"
              "『前回の続報を別ソースで』は選ばない。残り8件以上は、上記に無い新しい主題から選ぶこと。"
              "読者は既に「毎回同じ顔ぶれだ」と感じている。\n"
              "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        )

    return f"""
{USER_PROFILE}
{edition_role}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
【定点観測 — 最新値（取得日時: {session_label}）】
{market_block}

※ 上記は実データ。前日比は直近の終値とその前営業日の比較（各市場の最新営業日。米国市場は日本時間の早朝に引けた分）。1ヶ月・1年は1ヶ月前・1年前との比較。
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
{recent_block}
以下は{session_label}に取得した記事一覧です。カテゴリ別に整理しています。

{category_sections}

---

{RULES}
各カテゴリから指定件数を必ず選び、合計10件を以下のJSON形式のみで返してください（前後の説明文は不要）：

{{
  "indicators_analysis": "{indicators_instruction}",
  "articles": [
    {{
      "index": <元の番号（整数）>,
      "category": "国際政治・地政学 / マクロ経済・金融 / ビジネス（世界）/ ビジネス（国内）/ 芸術・哲学・科学・宗教 のいずれか",
      "title_ja": "記事タイトルの日本語訳（意訳可・簡潔に）",
      "impact": <影響度を5段階の整数（1〜5）で。5=世界や社会を大きく動かす重大ニュース、4=重要、3=中程度、2=やや小さい、1=限定的。その出来事が経済・政治・社会に与えるインパクトの大きさで判断する>,
      "unique_point": "この記事のユニークな点・最大のポイントを1文で端的に（要約の前に読者の関心を引く導入）",
      "kind": "event または essay。event＝実際に起きた出来事・発表・決定を報じた記事（大半はこちら）。essay＝特定の日付の出来事ではなく、論考・分析・トレンド解説そのものが中身の記事。"
{writing_fields}
    }}
  ],
  "brief": [
    {{"index": <元の番号（整数）>, "title_ja": "一行で分かる日本語の見出し（30字以内。出来事が分かる具体的な書き方で、『〜について』のような曖昧な見出しにしない）"}}
  ],
  "headline_word": "今日の主要ニュース10件が束になって示す『世界の今の状態』を、コンセプチュアルに15文字以内で表現する。具体的な固有名詞や出来事を列挙するのではなく、それらを貫く本質的なテーマやダイナミクスを一言で捉えること。抽象的すぎず、具体的すぎず、読んだ人が『なるほど、そういう時代か』と感じられる表現。例：「秩序の再編と問い直し」「加速する断絶と模索」「実利主義が席巻する世界」など"
}}

配分（厳守）：{slot_summary}
件種の配分（厳守）：kind=event を8件以上、kind=essay は最大2件。essay の候補が多くても、3件目以降は必ず event の記事に差し替えること。
※「国内」は日本国内を指す。
※【重複の禁止・厳守】同じ出来事・発表は、10件の中に1件だけ。複数のソースが報じていれば最も詳細な1件を選ぶ。別角度・別側面でも同じ出来事なら2件にしない（例：首脳会談の合意そのものと、同じ会談を扱う別記事）。選び終えたら10件を見直し、同じ出来事を指しているものが無いか必ず確認すること。
※【時事ニュース優先・重要】取り上げる10件は、原則として最近実際に起きた出来事・発表・動き（＝時事ニュース）を選ぶこと。トレンド解説記事は、選んだ時事ニュースの背景・構造を説明する材料として reading に活用するのが基本。それ自体が際立って優れた論考で単体で取り上げる価値がある場合に限り essay として選んでよい。**kind=essay は10件中2件まで（厳守）。残り8件以上は必ず event にする。**速報の羅列ではなく、構造的な意味を持つ出来事を優先する。もしあるカテゴリのプールに時事性のある記事が乏しい場合は、その中で最も『出来事性』の高いものを選ぶ。
{writing_notes}
※【そのほかの動き】本編10件に選ばなかった記事のうち、知っておく価値のあるものを8件、brief に index と title_ja だけ返す（解説は書かない）。本編10件と同じ出来事は入れない。分野が偏らないよう散らす。
※【テーマ分散・厳守】10件は互いに異なる主題で構成すること。同一号の中で同じ主題の記事を偏って選ばない（例：AI・生成AIばかり、同じ紛争ばかり、にしない）。同種の候補しかない場合のみ重複を許容する。
※「投資家として」「コンサルタントとして」「政治家として」のような、特定の立場に立った示唆・アドバイスは書かないこと。あくまで事象そのものの構造と含意を描くこと。
"""

# 本紙の「考察・構造化」は OpenAI に任せる（2026-12-20 の指示）。
# 記事の収集・選別の材料づくり・配信はこれまでどおりこちら側の仕組み。
DIGEST_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["indicators_analysis", "articles", "brief", "headline_word"],
    "properties": {
        "indicators_analysis": {"type": "string"},
        "headline_word": {"type": "string"},
        "brief": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["index", "title_ja"],
                "properties": {"index": {"type": "integer"}, "title_ja": {"type": "string"}},
            },
        },
        "articles": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["index", "category", "title_ja", "impact", "unique_point",
                             "kind", "structure", "surface", "reading"],
                "properties": {
                    "index": {"type": "integer"},
                    "category": {"type": "string"},
                    "title_ja": {"type": "string"},
                    "impact": {"type": "integer"},
                    "unique_point": {"type": "string"},
                    "kind": {"type": "string", "enum": ["event", "essay"]},
                    "structure": {"type": "string"},
                    "surface": {"type": "string"},
                    "reading": {"type": "string"},
                },
            },
        },
    },
}

def _openai_json(prompt: str, schema: dict, name: str) -> dict:
    """OpenAI に考察・構造化を任せ、JSON で受け取る。失敗は握りつぶさず例外にする。"""
    import requests as _req
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY が未設定です（本紙の考察・構造化は OpenAI で行います）")
    r = _req.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"},
        json={
            "model": OPENAI_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": name, "strict": True, "schema": schema}},
        },
        timeout=900,
    )
    if r.status_code != 200:
        raise RuntimeError(f"OpenAI {r.status_code}: {r.text[:300]}")
    body = r.json()
    u = body.get("usage") or {}
    print(f"  OpenAI {OPENAI_MODEL}: in={u.get('prompt_tokens')} out={u.get('completion_tokens')}")
    raw = body["choices"][0]["message"]["content"]
    try:
        return json.loads(raw)
    except json.JSONDecodeError:                      # strict でも念のため
        m = re.search(r"\{[\s\S]+\}", raw)
        if not m:
            raise ValueError(f"No JSON found in OpenAI response:\n{raw[:300]}")
        return json.loads(m.group())


def _responses_text(body: dict) -> str:
    """Responses API の返りから、本文テキストだけを拾う（検索結果や推論ブロックは捨てる）。"""
    direct = body.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    chunks = []
    for item in body.get("output") or []:
        for c in (item.get("content") or []):
            if c.get("type") in ("output_text", "text") and c.get("text"):
                chunks.append(c["text"])
    return "\n".join(chunks).strip()


def _openai_search_text(prompt: str, max_output_tokens: int = 8000) -> str:
    """web検索つきで文章を書かせる（Responses API）。使えない環境では呼び出し側が下にフォールバックする。"""
    import requests as _req
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY が未設定です（考察・文章生成は OpenAI で行います）")
    r = _req.post(
        "https://api.openai.com/v1/responses",
        headers={"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"},
        json={"model": OPENAI_MODEL, "input": prompt,
              "tools": [{"type": "web_search"}],
              "max_output_tokens": max_output_tokens},
        timeout=900,
    )
    if r.status_code != 200:
        raise RuntimeError(f"OpenAI {r.status_code}: {r.text[:300]}")
    body = r.json()
    u = body.get("usage") or {}
    print(f"  OpenAI {OPENAI_MODEL} +web検索: in={u.get('input_tokens')} "
          f"out={u.get('output_tokens')} status={body.get('status')}")
    return _responses_text(body)


def _openai_text(prompt: str) -> str:
    """検索なしで文章を書かせる（本紙の生成と同じ chat/completions を使う、確実な経路）。"""
    import requests as _req
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY が未設定です（考察・文章生成は OpenAI で行います）")
    r = _req.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"},
        json={"model": OPENAI_MODEL,
              "messages": [{"role": "user", "content": prompt}]},
        timeout=900,
    )
    if r.status_code != 200:
        raise RuntimeError(f"OpenAI {r.status_code}: {r.text[:300]}")
    body = r.json()
    u = body.get("usage") or {}
    print(f"  OpenAI {OPENAI_MODEL}: in={u.get('prompt_tokens')} out={u.get('completion_tokens')}")
    return (body["choices"][0]["message"].get("content") or "").strip()


FUTURE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["articles", "future_snapshot", "headline_word"],
    "properties": {
        "future_snapshot": {"type": "string"},
        "headline_word": {"type": "string"},
        "articles": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["index", "title_ja", "spark", "summary_ja", "implication"],
                "properties": {
                    "index": {"type": "integer"},
                    "title_ja": {"type": "string"},
                    "spark": {"type": "string"},
                    "summary_ja": {"type": "string"},
                    "implication": {"type": "string"},
                },
            },
        },
    },
}

# ── 記事本文の取得 ──────────────────────────────────────────────────────────────
# RSS の要約は媒体によっては一行しかない。原文に忠実に書かせるには本文が要るので、
# 選ばれた10件だけ本文を取りに行く（全件取ると通信も入力トークンも無駄が大きい）。
BODY_CHARS_MAX = 6000          # 1記事あたり、生成モデルに渡す本文の上限
BODY_BYTES_MAX = 2_000_000     # 読み込むHTMLの上限
BODY_TIMEOUT   = 20
BODY_UA        = "NewsDigest/1.0 (personal reading digest)"
BODY_WORKERS   = 6

PAYWALL_HINTS = (
    "subscribe to continue", "subscribers only", "for subscribers", "sign in to read",
    "create an account to read", "register to continue", "subscription required",
    "会員限定", "有料会員", "続きを読むには", "この記事は有料", "ログインしてください",
    "購読者限定", "無料会員登録",
)

_TAG_STRIP = re.compile(
    r"<(script|style|noscript|svg|form|nav|header|footer|aside|figure|iframe|template)\b[^>]*>.*?</\1>",
    re.I | re.S)


def _html_to_text(html: str) -> str:
    """記事ページのHTMLから本文らしいテキストだけを取り出す（段落タグを拾う素朴な方式）。"""
    html = _TAG_STRIP.sub(" ", html)
    paras = re.findall(r"<p\b[^>]*>(.*?)</p>", html, re.I | re.S)
    out, seen = [], set()
    for raw in paras:
        t = htmllib.unescape(re.sub(r"<[^>]+>", " ", raw))
        t = re.sub(r"\s+", " ", t).strip()
        if len(t) >= 40 and t not in seen:     # ナビ・キャプション・定型文を落とす
            seen.add(t)
            out.append(t)
    return "\n".join(out).strip()


def fetch_article_body(url: str) -> tuple[str, str]:
    """記事本文を取りに行く。返り値は (本文, 状態)。状態は ok / paywall / short / error:…。"""
    import requests as _req
    try:
        r = _req.get(url, timeout=BODY_TIMEOUT, allow_redirects=True,
                     headers={"User-Agent": BODY_UA,
                              "Accept": "text/html,application/xhtml+xml"})
        if r.status_code != 200:
            return "", f"error:HTTP {r.status_code}"
        if "html" not in (r.headers.get("content-type") or "").lower():
            return "", "error:not html"
        text = _html_to_text(r.text[:BODY_BYTES_MAX])
    except Exception as e:
        return "", f"error:{type(e).__name__}"
    if len(text) < 400:
        low = text.lower()
        return text, ("paywall" if any(h in low for h in PAYWALL_HINTS) else "short")
    return text[:BODY_CHARS_MAX], "ok"


def fetch_bodies(articles: list[tuple[int, dict]]) -> dict[int, tuple[str, str]]:
    """選ばれた記事の本文をまとめて取る。キーはプロンプト上の通し番号（1始まり）。"""
    from concurrent.futures import ThreadPoolExecutor
    out: dict[int, tuple[str, str]] = {}
    with ThreadPoolExecutor(max_workers=BODY_WORKERS) as ex:
        futures = {ex.submit(fetch_article_body, a["url"]): idx for idx, a in articles}
        for f in futures:
            idx = futures[f]
            try:
                out[idx] = f.result()
            except Exception as e:
                out[idx] = ("", f"error:{type(e).__name__}")
    ok = sum(1 for b, st in out.values() if st == "ok")
    host_of = {idx: urlparse(a["url"]).netloc for idx, a in articles}
    blocked = sorted(f"{host_of.get(idx, '?')}（{st}）"
                     for idx, (_, st) in out.items() if st != "ok")
    print(f"  Article bodies: {ok}/{len(out)} fetched"
          + (f" — 本文が読めず要約で書くもの: {', '.join(blocked)}" if blocked else ""))
    return out


WRITEUP_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["writeups"],
    "properties": {
        "writeups": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False,
                "required": ["index", "surface", "structure", "reading"],
                "properties": {
                    "index": {"type": "integer"},
                    "surface": {"type": "string"},
                    "structure": {"type": "string"},
                    "reading": {"type": "string"},
                },
            },
        },
    },
}


def _build_writeup_prompt(picked: list[tuple[int, dict, dict, str, str]]) -> str:
    """選ばれた記事の原文（本文が取れたものは本文）を渡して、出来事と構造だけを書かせる。"""
    blocks = ""
    for idx, art, _sel, body, status in picked:
        text = body if status == "ok" else (art.get("summary_full") or art.get("summary", ""))
        if status == "ok":
            origin = "Body（記事本文・これが原文）"
        elif len(text) >= 1200:
            origin = "Feed text（記事ページは読めなかったが、配信元が長文を配信している。これが原文）"
        else:
            origin = f"Summary（本文は取得できず：{status}。ここに書かれている範囲だけで書くこと）"
        blocks += (f"\n\n### [{idx}] {art['source']}\n"
                   f"Title: {art['title']}\n"
                   f"Kind: {_sel.get('kind', 'event')}\n"
                   f"{origin}:\n{text}\n")
    return f"""{USER_PROFILE}

あなたはこのニュースダイジェストの筆者です。すでに本日取り上げる記事は決まっています。
以下の各記事について、本文（Body）に書かれていることだけを使って、出来事と背景を書いてください。
{RULES}

{blocks}

---

以下のJSON形式のみで返してください（前後の説明文は不要）：

{{
  "writeups": [
    {{
      "index": <上の通し番号（整数）>,
      {WRITING_FIELDS.strip()}
    }}
  ]
}}

※ 上に挙げた記事すべてについて、漏れなく1件ずつ返すこと。index は上の番号をそのまま使う。
※ Kind が event の記事は surface と structure を書き、reading は空文字列。Kind が essay の記事は
   reading だけを書き、surface と structure は空文字列にする。
※ Body がある記事は、その本文が原文。Summary しかない記事は、その要約が原文。いずれの場合も、
   原文に書かれていないことは書かない。原文が長くても、拾うのは出来事の骨格と、原文が述べている背景だけ。
"""


SELECT_SCHEMA = json.loads(json.dumps(DIGEST_SCHEMA))      # 深いコピー
for _k in ("structure", "surface", "reading"):
    SELECT_SCHEMA["properties"]["articles"]["items"]["properties"].pop(_k)
    SELECT_SCHEMA["properties"]["articles"]["items"]["required"].remove(_k)


def select_and_summarize(articles: list[dict], session_label: str, edition: str, market_data: dict,
                         recent_topics: list | None = None,
                         ) -> dict:
    """二段構え：①要約で10件を選ばせる → ②選ばれた記事の本文を取り、その原文だけで書かせる。
    本文が取れなかった記事は、これまでどおり要約の範囲で書かせる。"""
    pool = articles[:MAX_TO_MODEL]

    # ① 選別（本文はまだ渡さない）
    digest = _openai_json(
        _build_prompt(pool, session_label, edition, market_data, recent_topics, write=False),
        SELECT_SCHEMA, "digest-select")
    selected = digest.get("articles") or []
    if not selected:
        raise RuntimeError("OpenAI が記事を1件も選びませんでした")

    # ② 選ばれた記事の本文を取得
    wanted = [(it.get("index", 0), pool[it["index"] - 1])
              for it in selected
              if isinstance(it.get("index"), int) and 1 <= it["index"] <= len(pool)]
    bodies = fetch_bodies(wanted)

    picked = []
    by_index = {it.get("index"): it for it in selected}
    for idx, art in wanted:
        body, status = bodies.get(idx, ("", "error:missing"))
        picked.append((idx, art, by_index.get(idx, {}), body, status))

    # ③ 原文から書かせる
    print(f"  Writing {len(picked)} articles from their sources...")
    written = _openai_json(_build_writeup_prompt(picked), WRITEUP_SCHEMA, "digest-writeup")
    texts = {w.get("index"): w for w in (written.get("writeups") or [])}
    missing = []
    for it in selected:
        w = texts.get(it.get("index"))
        if not w:
            missing.append(it.get("index"))
            w = {}
        it["surface"]   = w.get("surface", "")
        it["structure"] = w.get("structure", "")
        it["reading"]   = w.get("reading", "")
    if missing:
        print(f"  [WARN] 本文が返らなかった記事: {missing}")
    return digest

# ── HTML Email Builder ─────────────────────────────────────────────────────────

def build_html(digest: dict, articles: list[dict], session_label: str, market_data: dict,
               ) -> str:
    now_str = datetime.now().strftime("%Y年%m月%d日 %H:%M")
    article_map = {i + 1: a for i, a in enumerate(articles)}

    # 冒頭＝定点観測（その日の変化＋なぜ動いたか）。統計期末からの累積 Nowcast は 2026-09-29 に廃止。
    indicators_panel = _build_indicators_html(market_data, digest.get("indicators_analysis", ""))

    def stars(n) -> str:
        try:
            n = max(0, min(5, int(n)))
        except (TypeError, ValueError):
            return ""
        return "★" * n + "☆" * (5 - n)

    # 出来事のニュースは地図の下に、俯瞰の解説記事はその後ろに置く
    all_items = digest.get("articles", [])
    events = [x for x in all_items if (x.get("surface") or x.get("what_happened"))]
    essays = [x for x in all_items if x not in events]
    event_cards = essay_cards = ""
    for i, item in enumerate(events + essays, 1):
        idx = item.get("index", 0)
        orig = article_map.get(idx, {})

        star_str = stars(item.get("impact"))
        star_html = ""
        if star_str:
            star_html = f"""
            <span style="font-size:12px;color:#f59e0b;letter-spacing:1px;white-space:nowrap;"
                  title="影響度">{star_str}</span>"""

        def block(label: str, text: str, color: str) -> str:
            if not text:
                return ""
            head = (f'<div style="font-size:10px;font-weight:700;color:{color};letter-spacing:2px;'
                    f'margin-bottom:4px;">{label}</div>') if label else ""
            return f"""
          <div style="margin-top:12px;">
            {head}
            <p style="margin:0;font-size:13px;color:#444;line-height:1.85;white-space:pre-line;">{text}</p>
          </div>"""

        # 出来事の記事は「構造 → その表出としての出来事」の順。論考（essay）は全体が解釈なので
        # 見出しを付けず一本で出す。旧形式（what_happened / summary_ja）も壊さない。
        structure = item.get("structure", "")
        surface = item.get("surface") or item.get("what_happened", "")
        reading = item.get("reading", "")
        if surface:
            body_html = (block("表出した出来事", surface, "#1a1a2e")
                         + block("背景にある構造", structure or reading, "#4361ee"))
        else:
            body_html = block("", reading or item.get("summary_ja", ""), "#1a1a2e")

        card = f"""
        <div style="background:white;margin:0 0 20px;border-radius:10px;
                    padding:20px 24px;box-shadow:0 1px 5px rgba(0,0,0,0.07);">
          <div style="margin-bottom:8px;display:flex;justify-content:space-between;
                      align-items:center;">
            <span style="font-size:11px;color:#888;">
              {i}. {orig.get('category','')} &nbsp;·&nbsp; {orig.get('source','')}
            </span>
            {star_html}
          </div>
          <h2 style="margin:6px 0 10px;font-size:16px;font-weight:600;line-height:1.45;">
            <a href="{orig.get('url','#')}"
               style="color:#1a1a2e;text-decoration:none;">{item.get('title_ja', orig.get('title',''))}</a>
          </h2>
          <div style="background:#fffbeb;border-left:3px solid #f59e0b;
                      padding:10px 14px;margin-bottom:12px;border-radius:4px;">
            <p style="margin:0;font-size:13px;color:#78350f;font-weight:500;line-height:1.6;">
              🔑 {item.get('unique_point','')}
            </p>
          </div>
          {body_html}
        </div>"""
        if surface:
            event_cards += card
        else:
            essay_cards += card

    if essay_cards:
        essay_cards = ("""
  <div style="font-size:10px;font-weight:700;color:#6b4fa0;letter-spacing:2px;
              text-transform:uppercase;margin:4px 0 10px;padding-left:4px;">
    俯瞰して読む ── 解説
  </div>""" + essay_cards)

    # そのほかの動き：本編に入らなかったニュースを見出しだけ並べる
    brief_rows = ""
    for b in digest.get("brief", []):
        title = str(b.get("title_ja") or "").strip()
        if not title:
            continue
        src = article_map.get(b.get("index", 0), {})
        url = src.get("url", "#")
        brief_rows += (f'<li style="margin:5px 0;line-height:1.55;">'
                       f'<a href="{url}" style="color:#334155;text-decoration:none;">{htmllib.escape(title)}</a>'
                       f'<span style="color:#9ca3af;font-size:10px;"> · {htmllib.escape(str(src.get("source","")))}</span></li>')
    brief_panel = f"""
  <div style="background:white;margin:0 0 20px;border-radius:10px;padding:16px 24px;
              box-shadow:0 1px 5px rgba(0,0,0,0.07);">
    <div style="font-size:10px;font-weight:700;color:#64748b;letter-spacing:2px;
                text-transform:uppercase;margin-bottom:8px;">そのほかの動き</div>
    <ul style="margin:0;padding-left:18px;font-size:12px;color:#334155;">{brief_rows}</ul>
  </div>""" if brief_rows else ""

    return f"""<!DOCTYPE html>
<html lang="ja">
<head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
  /* スマホでは世界地図の全景をやめ、西半分・東半分を縦に積んで大きく見せる */
  @media only screen and (max-width:520px) {{
    .wide {{ display:none !important; max-height:0 !important; overflow:hidden !important; }}
    .narrow {{ display:block !important; max-height:none !important; overflow:visible !important; }}
  }}
</style>
</head>
<body style="margin:0;padding:0;background:#f5f5f3;font-family:'Helvetica Neue',Arial,sans-serif;">
<div style="max-width:660px;margin:0 auto;padding:24px 16px;">

  <!-- Header -->
  <div style="background:#1a1a2e;color:white;padding:24px 28px;border-radius:10px 10px 0 0;margin-bottom:0;">
    <div style="font-size:12px;letter-spacing:3px;color:#7c86b5;text-transform:uppercase;">
      Daily Digest — {session_label}
    </div>
    <div style="font-size:22px;font-weight:300;margin-top:6px;letter-spacing:1px;">
      {now_str}
    </div>
  </div>

  <!-- 定点観測（きょうの変化・なぜ動いたか・人口動態） -->
  {indicators_panel}

  <!-- 出来事のニュース（構造 → その表出） -->
  {event_cards}

  <!-- 俯瞰して読む：出来事を持たない解説記事 -->
  {essay_cards}

  <!-- そのほかの動き（見出しだけ） -->
  {brief_panel}

  <!-- Reply invitation -->
  <div style="background:#1a1a2e;color:#e2e6f3;padding:18px 24px;border-radius:10px;margin:4px 0 20px;">
    <div style="font-size:12px;font-weight:700;letter-spacing:1px;margin-bottom:6px;color:#7c86b5;">
      💬 このメールに返信して、対話を始めましょう
    </div>
    <p style="margin:0;font-size:13px;line-height:1.8;">
      気になった点・疑問・違う見方など、なんでも返信してください。追加で調べたうえでお返事し、
      一緒に深掘りしていきます。配信後の数日は、何度でもやり取りできます。
    </p>
  </div>

  <!-- Footer -->
  <div style="text-align:center;padding:20px;font-size:11px;color:#aaa;">
    Generated by OpenAI
  </div>

</div>
</body>
</html>"""

# ── Email Sender ───────────────────────────────────────────────────────────────

def send_email(subject: str, html_body: str, attachments: list | None = None,
               to_addrs: list | None = None, extra_headers: dict | None = None,
               sender: str | None = None, sender_pw: str | None = None,
               inline_images: list | None = None):
    """attachments: list of (filename, bytes, audio_subtype) tuples.
    to_addrs: 宛先（省略時は全配信先）。extra_headers: In-Reply-To/References等。
    sender/sender_pw: 送信元アカウントを差し替える（省略時は既定のGMAIL_ADDRESS）。"""
    from_addr = sender or SENDER_EMAIL
    from_pw   = sender_pw if sender is not None else GMAIL_APP_PASS
    to_addrs  = to_addrs or RECIPIENT_EMAILS
    root = MIMEMultipart("mixed")
    root["Subject"] = subject
    root["From"]    = from_addr
    root["To"]      = ", ".join(to_addrs)
    root["X-News-Bot"] = "1"   # 自分の送信メールを受信処理で除外するための目印
    for k, v in (extra_headers or {}).items():
        if v:
            root[k] = v

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(html_body, "html", "utf-8"))
    if inline_images:                      # 本文中の <img src="cid:.."> 用
        rel = MIMEMultipart("related")
        rel.attach(alt)
        for cid, data in inline_images:
            img = MIMEImage(data, _subtype="png")
            img.add_header("Content-ID", f"<{cid}>")
            img.add_header("Content-Disposition", "inline", filename=f"{cid}.png")
            rel.attach(img)
        root.attach(rel)
    else:
        root.attach(alt)

    for fname, data, subtype in (attachments or []):
        part = MIMEBase("audio", subtype)
        part.set_payload(data)
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=fname)
        root.attach(part)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(from_addr, from_pw)
        server.sendmail(from_addr, to_addrs, root.as_string())

# ── Main Digest Flow ───────────────────────────────────────────────────────────

def run_digest(edition: str, force: bool = False):
    """edition: 'morning' | 'evening'（毎日配信。ラベルは曜日ベース）
    force=False のとき、当日分を既に配信済みなら二重送信を避けてスキップする（cron遅延・自己修復との併用対策）。"""
    now_jst = datetime.now(JST)
    weekday_ja = ["月", "火", "水", "木", "金", "土", "日"][now_jst.weekday()]
    label = f"{weekday_ja}曜号"
    already = _already_sent_today("digest")
    if not force and not DRY_RUN and already:
        print(f"  {now_jst.date()} の配信は済んでいます — スキップ（--force で強制）")
        return
    # 配信済みの日を --force で送り直すのは「同じ号の出し直し」なので、既出フィルタを外して
    # 朝と同じ記事プールから選ばせる（外さないと、朝に既出印がついた分だけプールが痩せる）。
    resend = bool(force and already and not DRY_RUN)
    print(f"\n[{now_jst.strftime('%H:%M:%S')} JST] Starting {label}...")

    # 1. Fetch live market data — 冒頭は「その日の変化」（前日比・1ヶ月・1年）。
    #    統計期末からの累積 Nowcast は末尾の参考欄に回す（2026-09-21 の要望）。
    market_data = fetch_market_data()
    print(f"  Market data: {len(market_data)} indicators")

    # 1b. Fetch world-map summaries + screenshots from GitHub Pages (optional)

    # 2. Load seen-article cache
    cache = _load_cache()
    seen  = set(cache.keys())

    # 3. Fetch all articles
    all_articles = fetch_articles()
    print(f"  Fetched {len(all_articles)} articles from {sum(len(v) for v in RSS_FEEDS.values())} feeds")

    # 4. Keep only fresh articles (published within FRESH_DAYS), then drop ones already
    #    fetched for an earlier edition. Slow feeds return the same items for weeks, so
    #    without the date filter old evergreen pieces keep coming back.
    now_utc = datetime.now(timezone.utc)
    def _age_days(a):
        return (now_utc - a["published_at"]).days if a.get("published_at") else None
    fresh = [a for a in all_articles if (_age_days(a) is None) or (_age_days(a) <= FRESH_DAYS)]
    fresh.sort(key=lambda a: a.get("published_at") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    print(f"  Fresh (<= {FRESH_DAYS}d): {len(fresh)} / {len(all_articles)}")
    if resend:
        print("  [resend] 既出フィルタを外し、今朝と同じ記事プールから選び直します")
        new_articles = list(fresh)
    else:
        new_articles = [
            a for a in fresh
            if _article_id(a["url"]) not in seen and _title_id(a["title"]) not in seen
        ]
    if len(new_articles) < 15:
        # 新着が少ない時も、古い記事へ全量フォールバックはしない：新しい順に補充する
        extra = [a for a in fresh if a not in new_articles]
        print(f"  Only {len(new_articles)} unseen fresh articles — topping up with {min(len(extra), 30)} most recent")
        new_articles = new_articles + extra[:30]

    # 5. Update cache (register both URL and title) — dry-run と出し直しでは触らない
    if not DRY_RUN and not resend:
        now_iso = now_utc.isoformat()
        for a in new_articles:
            cache[_article_id(a["url"])]   = now_iso
            cache[_title_id(a["title"])]   = now_iso
        _save_cache(cache)

    # 6. 選別と考察・構造化は OpenAI に任せる（直近号の焼き直しは避けさせる）
    recent_topics = _load_recent_topics()
    session_label = f"{datetime.now().strftime('%Y-%m-%d')} {label}"
    print(f"  Sending {min(len(new_articles), MAX_TO_MODEL)} articles to OpenAI...")
    digest = select_and_summarize(new_articles, session_label, edition, market_data, recent_topics)

    # 7. Build HTML
    html = build_html(digest, new_articles, label, market_data)
    inline_images = []
    if DRY_RUN:
        out = Path(os.environ.get("DIGEST_PREVIEW", "digest_preview.html"))
        out.write_text(html, encoding="utf-8")
        print(f"  [dry-run] wrote {out} - not sent")
        return

    # 8. Send email（音声の読み上げ添付は 2026-12-20 に廃止）
    headline = digest.get("headline_word", "")
    attachments = None                 # 各アカウントへ「自分から自分へ」配信
    subject = f"[Digest {label}] {datetime.now().strftime('%m/%d')} — {headline}"
    only = os.environ.get("DIGEST_ONLY", "").lower()   # テスト用：特定アカウントだけに送る
    sent_any = False
    for acct, pw in DELIVERY_ACCOUNTS:
        if only and acct.lower() != only:
            print(f"  (skip {acct}: DIGEST_ONLY={only})")
            continue
        try:
            send_email(subject, html, attachments,
                       to_addrs=[acct], sender=acct, sender_pw=pw,
                       inline_images=inline_images)
            print(f"  Sent to {acct}{' (+audio)' if attachments else ''}")
            sent_any = True
        except smtplib.SMTPAuthenticationError as e:
            print(f"::error::{acct} への送信に失敗（認証）: {_diagnose_gmail_auth(e, pw)}")
        except Exception as e:
            print(f"  [WARN] {acct} への送信に失敗: {e}")
    if sent_any and not only:
        _mark_sent("digest")          # 当日分は配信済み（テスト送信 DIGEST_ONLY は記録しない）
    if not sent_any:
        # 黙って「成功」にしない：呼び出し側で終了コードを非0にして GitHub の失敗通知を出す
        raise RuntimeError("どのアカウントにも配信できませんでした（上の認証エラーを確認してください）")

    # 10. Record this edition's themes so upcoming editions don't rehash them
    selected_titles = [it.get("title_ja", "") for it in digest.get("articles", []) if it.get("title_ja")]
    recent_topics.append({
        "date": datetime.now().strftime("%Y-%m-%d"),
        "edition": label,
        "headline": headline,
        "titles": selected_titles,
    })
    _save_recent_topics(recent_topics)

# ── FRONTIER Digest (daily) ────────────────────────────────────────────────────

def fetch_future_articles() -> list[dict]:
    articles = []
    seen_urls: set[str] = set()  # deduplicate within the same batch
    for category, feeds in FUTURE_FEEDS.items():
        for source_name, url in feeds:
            try:
                feed = feedparser.parse(url, request_headers={"User-Agent": "NewsDigest/1.0"})
                for entry in feed.entries[:MAX_PER_FEED]:
                    entry_url = entry.get("link", "")
                    norm_url = _normalize_url(entry_url)
                    if not entry_url or norm_url in seen_urls:
                        continue
                    seen_urls.add(norm_url)
                    raw_summary = entry.get("summary", entry.get("description", ""))
                    clean_summary = re.sub(r"<[^>]+>", "", raw_summary)[:600]
                    articles.append({
                        "category": category,
                        "source":   source_name,
                        "title":    entry.get("title", "").strip(),
                        "url":      entry_url,
                        "summary":  clean_summary.strip(),
                    })
            except Exception as e:
                print(f"  [WARN] {source_name}: {e}")
    return articles

def _build_future_prompt(articles: list[dict]) -> str:
    article_blocks = "\n\n".join(
        f"[{i+1}] ({a['category']} / {a['source']})\n"
        f"Title: {a['title']}\n"
        f"Summary: {a['summary']}"
        for i, a in enumerate(articles)
    )
    return f"""
{USER_PROFILE}

あなたは今週の「ワクワクする未来の情報」をキュレーションします。
以下の記事の中から、読んだ人が思わず前のめりになるような、
テクノロジーの発見・革新的な事業・世界を変えうる理論・驚くべき科学的知見など、
未来への期待や好奇心を刺激する記事を{FUTURE_DIGEST_COUNT}件選んでください。

{article_blocks}

---

以下のJSON形式のみで返してください（前後の説明文は不要）：

{{
  "articles": [
    {{
      "index": <元の番号（整数）>,
      "title_ja": "記事タイトルの日本語訳（意訳可・簡潔に）",
      "spark": "なぜこれがワクワクするのか、何が革新的なのかを1〜2文で。読んだ人が『すごい、もっと知りたい』と感じるような書き方で",
      "summary_ja": "内容を平易な言葉で生き生きと説明する。専門知識がなくても理解できるよう、身近な比喩や具体例を使いながら、この発見・技術・事業が何を変えうるかを描く。物語風に、読んでいて楽しくなるように書く（5〜7文）",
      "implication": "これが実現したら・普及したら、世界や私たちの生活・仕事はどう変わるかを1〜2文で。『投資家として』『コンサルタントとして』のような特定の立場からの示唆は書かない。"
    }}
  ],
  "future_snapshot": "今週の5件を俯瞰して、『いま世界はどんな未来に向かっているか』を3〜4文でワクワクするように描写する",
  "headline_word": "今週の5件が束になって示す未来の方向性を、コンセプチュアルに15文字以内で表現する"
}}

選定の指針：
- テクノロジー・科学・事業・思想からバランスよく選ぶ
- すでに広く知られた話題より、まだ多くの人が知らない新鮮な発見・動向を優先
- 難解な専門的成果より、「社会・生活・思考を変えうる」インパクトを重視
"""

def build_future_html(digest: dict, articles: list[dict]) -> str:
    now_str  = datetime.now().strftime("%Y年%m月%d日")
    article_map = {i + 1: a for i, a in enumerate(articles)}

    cards_html = ""
    for item in digest.get("articles", []):
        idx  = item.get("index", 0)
        orig = article_map.get(idx, {})
        cards_html += f"""
        <div style="background:white;margin:0 0 20px;border-radius:10px;
                    padding:20px 24px;box-shadow:0 1px 5px rgba(0,0,0,0.07);">
          <div style="margin-bottom:8px;">
            <span style="font-size:11px;color:#888;">
              {orig.get('category','')} &nbsp;·&nbsp; {orig.get('source','')}
            </span>
          </div>
          <h2 style="margin:6px 0 10px;font-size:16px;font-weight:600;line-height:1.45;">
            <a href="{orig.get('url','#')}"
               style="color:#0f172a;text-decoration:none;">{item.get('title_ja', orig.get('title',''))}</a>
          </h2>
          <div style="background:#f0fdf4;border-left:3px solid #16a34a;
                      padding:10px 14px;margin-bottom:12px;border-radius:4px;">
            <p style="margin:0;font-size:13px;color:#14532d;font-weight:500;line-height:1.6;">
              ✨ {item.get('spark','')}
            </p>
          </div>
          <p style="margin:0 0 10px;font-size:13px;color:#444;line-height:1.85;white-space:pre-line;">
            {item.get('summary_ja','')}
          </p>
          <div style="border-top:1px solid #eee;padding-top:10px;margin-top:4px;">
            <p style="margin:0;font-size:12px;color:#666;">
              🔭 {item.get('implication','')}
            </p>
          </div>
        </div>"""

    return f"""<!DOCTYPE html>
<html lang="ja">
<head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
</head>
<body style="margin:0;padding:0;background:#f0fdf4;font-family:'Helvetica Neue',Arial,sans-serif;">
<div style="max-width:660px;margin:0 auto;padding:24px 16px;">

  <!-- Header -->
  <div style="background:#064e3b;color:white;padding:24px 28px;border-radius:10px 10px 0 0;">
    <div style="font-size:12px;letter-spacing:3px;color:#6ee7b7;text-transform:uppercase;">
      FRONTIER
    </div>
    <div style="font-size:22px;font-weight:300;margin-top:6px;letter-spacing:1px;">
      {now_str}
    </div>
  </div>

  <!-- Future Snapshot -->
  <div style="background:#dcfce7;border-left:4px solid #16a34a;
              padding:16px 20px;margin-bottom:20px;border-radius:0 0 4px 4px;">
    <div style="font-size:11px;font-weight:700;color:#16a34a;
                letter-spacing:1px;margin-bottom:6px;">🚀 今週の未来</div>
    <p style="margin:0;font-size:13px;color:#333;line-height:1.85;white-space:pre-line;">
      {digest.get('future_snapshot','')}
    </p>
  </div>

  <!-- Article Cards -->
  {cards_html}

  <!-- Footer -->
  <div style="text-align:center;padding:20px;font-size:11px;color:#aaa;">
    Generated by OpenAI
  </div>

</div>
</body>
</html>"""

def run_future_digest(force: bool = False):
    if not force and _already_sent_today("frontier"):
        print("  今日の FRONTIER は配信済み — スキップ（--force で強制）")
        return
    print(f"\n[{datetime.now(JST).strftime('%H:%M:%S')} JST] Starting FRONTIER (weekly)...")

    # 1. Load shared seen-article cache (deduplicate across days & with daily digest)
    cache = _load_cache()
    seen  = set(cache.keys())

    # 2. Fetch all future articles
    all_articles = fetch_future_articles()
    print(f"  Fetched {len(all_articles)} articles")

    # 3. Filter to new articles (by URL and title); fall back to all if too few
    new_articles = [
        a for a in all_articles
        if _article_id(a["url"]) not in seen and _title_id(a["title"]) not in seen
    ]
    if len(new_articles) < 8:
        print(f"  Only {len(new_articles)} new articles — using full set")
        new_articles = all_articles

    # 4. Register selected pool in cache so tomorrow's edition won't repeat them
    now_iso = datetime.now(timezone.utc).isoformat()
    for a in new_articles:
        cache[_article_id(a["url"])] = now_iso
        cache[_title_id(a["title"])] = now_iso
    _save_cache(cache)

    # 5. 選別と読み解きは OpenAI に任せる（本紙と同じ方針）
    digest = _openai_json(_build_future_prompt(new_articles[:MAX_TO_MODEL]), FUTURE_SCHEMA, "frontier")

    html     = build_future_html(digest, new_articles)
    headline = digest.get("headline_word", "")
    subject  = f"[FRONTIER] {datetime.now().strftime('%m/%d')} — {headline}"
    sent_any = False
    for acct, pw in DELIVERY_ACCOUNTS:
        try:
            send_email(subject, html, to_addrs=[acct], sender=acct, sender_pw=pw)
            print(f"  Sent to {acct}")
            sent_any = True
        except Exception as e:
            print(f"  [WARN] {acct} への送信に失敗: {e}")
    if sent_any:
        _mark_sent("frontier")

# ── 対話ラリー（返信への調査・回答）─────────────────────────────────────────────

# 返信として処理する対象を、Botが送った件名の目印で判定する
REPLY_SUBJECT_MARKERS = ("[Digest", "[FRONTIER", "[Q&A")

def _decode_header(value: str) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value

def _extract_plain_text(msg) -> str:
    """メールから本文プレーンテキストを取り出す（text/plain優先、無ければHTMLを除タグ）。"""
    def _decode_part(part):
        try:
            payload = part.get_payload(decode=True)
            if payload is None:
                return ""
            return payload.decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:
            return ""

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                txt = _decode_part(part)
                if txt.strip():
                    return txt
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                return re.sub(r"<[^>]+>", "", _decode_part(part))
        return ""
    txt = _decode_part(msg)
    if msg.get_content_type() == "text/html":
        txt = re.sub(r"<[^>]+>", "", txt)
    return txt

def _latest_message(body: str) -> str:
    """返信本文から、引用（前回メールの引用部分）を除いた『今回書かれた分』を抜く。"""
    lines = body.splitlines()
    out = []
    for ln in lines:
        s = ln.strip()
        if (s.startswith(">") or s.startswith("-----")
                or re.match(r"^On .*wrote:$", s)
                or re.match(r"^\d{4}年.*(書きました|wrote)", s)
                or s.startswith("From:") or s.startswith("差出人:")
                or "@gmail.com" in s and "wrote" in s):
            break
        out.append(ln)
    latest = "\n".join(out).strip()
    return latest or body.strip()

def _md_to_html(text: str) -> str:
    """回答テキスト（軽いMarkdown）を簡易HTMLに変換。"""
    esc = htmllib.escape(text)
    esc = re.sub(r"^\s*#{1,6}\s*(.+)$", r"<strong>\1</strong>", esc, flags=re.M)
    esc = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", esc)
    esc = re.sub(r"^\s*[-*・]\s+", "・", esc, flags=re.M)
    return esc.replace("\n", "<br>")

def answer_reply(subject: str, body: str) -> str:
    """読者の返信に対し、必要ならweb検索して回答本文（プレーン）を作る。考察は OpenAI に任せる。"""
    prompt = f"""{USER_PROFILE}

あなたはこのニュースダイジェストの筆者です。いま読者から返信メールが届きました。
読者はダイジェストを読んで浮かんだ疑問・感想・追加で知りたいことを書いています。
以下がそのメールです（本文の下部に前回までのやり取りが引用されていることがあります。
それは会話の文脈として使い、"今回の最新の問い"に答えてください）。

━━━ 件名 ━━━
{subject}
━━━ 本文 ━━━
{body[:6000]}
━━━━━━━━━━

これは配信後の数日にわたって続く"深掘りの対話"の一部です。単発のQ&Aで完結させるのではなく、
やり取りを重ねるごとに理解が一段ずつ深まっていくことを目指してください。

この読者の疑問・関心に、必要に応じてweb検索で最新の事実やデータを調べたうえで、
本質を押さえた分かりやすい回答をまとめてください。

- 文体：一文を短く、話し言葉に近い平易な日本語で。専門用語は直後にやさしく言い換える。ただし内容の深さ・分析の鋭さ・事実の正確さは落とさない。
- 論理：端的でよいが、厳密に読んで筋が通ること。文を並べただけにせず、隣り合う文を「だから」「そのため」「一方で」の関係でつなぐ。前提は今あてはまる事実として方向まで書き、「〜の場合がある」式の条件文で結論を締めない。AからCを言うのにBが要るならBを一文で書く。
- 引用された過去のやり取りがあれば、それを踏まえて『前回の続き』として一段深める。同じ説明の繰り返しは避け、新しい角度・より深い層を足す。
- 「投資家として」「コンサルタントとして」等、特定の立場に立った助言は書かない。事実と、その背後の構造・含意を示す。
- 調べて分かった事実には、出典（媒体名など）を軽く添える。
- 読者の意見・仮説には、賛否だけでなく『それはこういう前提に立っている』『こういう反例もある』と対話的に応答し、思考を前に進める。
- 会話が続くよう、最後に『さらに掘り下げるなら』という問い・論点を1〜2行、具体的に投げかけて締める。
- 冗長な前置き・定型の挨拶は不要。回答の中身から始める。

回答本文のみを、プレーンな文章（必要なら箇条書き可）で返してください。JSON形式にはしないこと。"""

    text = ""
    try:
        text = _openai_search_text(prompt)
    except Exception as e:
        print(f"  [WARN] web検索つきの回答に失敗（{e}）— 検索なしで書きます")
    if not text:                      # 検索が使えない／出力が空だったとき
        text = _openai_text(prompt + "\n\n※【重要・今回のみ】web検索が使えません。確実に知っている"
                                     "ことだけで答え、裏取りが要る点は『ここは確認が必要』と明示して"
                                     "ください。調べていない数字や出典を、調べたかのように書かないこと。")
    return _strip_preamble(text)

def _strip_preamble(text: str) -> str:
    """『情報が揃いました。回答をまとめます。---』のような前置き・区切りを除去。"""
    meta = ("まとめます", "情報が揃", "回答します", "承知", "調べました",
            "以下にまとめ", "回答をまとめ", "整理します")
    lines = text.lstrip().splitlines()
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if s == "" or set(s) <= {"-", "—", "―", "="} or (len(s) < 40 and any(m in s for m in meta)):
            i += 1
            continue
        break
    return "\n".join(lines[i:]).strip()

def _build_reply_html(question: str, answer: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f5f5f3;font-family:'Helvetica Neue',Arial,sans-serif;">
<div style="max-width:660px;margin:0 auto;padding:24px 16px;">
  <div style="background:#1a1a2e;color:white;padding:18px 24px;border-radius:10px 10px 0 0;">
    <div style="font-size:11px;letter-spacing:3px;color:#7c86b5;text-transform:uppercase;">
      ご質問への回答
    </div>
  </div>
  <div style="background:#eef2ff;border-left:4px solid #4361ee;padding:12px 18px;">
    <div style="font-size:10px;font-weight:700;color:#4361ee;letter-spacing:1px;margin-bottom:4px;">
      いただいた問い
    </div>
    <p style="margin:0;font-size:12px;color:#555;line-height:1.7;white-space:pre-line;">{htmllib.escape(question[:500])}</p>
  </div>
  <div style="background:white;padding:20px 24px;border-radius:0 0 10px 10px;box-shadow:0 1px 5px rgba(0,0,0,0.07);">
    <p style="margin:0;font-size:14px;color:#333;line-height:1.9;">{_md_to_html(answer)}</p>
  </div>
  <div style="text-align:center;padding:16px;font-size:11px;color:#aaa;">
    このメールにそのまま返信すれば、続けて質問できます · Generated by OpenAI
  </div>
</div></body></html>"""

def _find_all_mail_folder(imap) -> str:
    """Gmailの「すべてのメール」フォルダ名（UI言語で変わる）を \\All フラグで特定。"""
    try:
        status, folders = imap.list()
        if status == "OK":
            for f in folders:
                decoded = f.decode(errors="replace") if isinstance(f, bytes) else f
                if "\\All" in decoded:
                    m = re.search(r'"([^"]*)"$', decoded)
                    if m:
                        return m.group(1)
    except Exception:
        pass
    return "INBOX"

def _check_account_replies(addr: str, pw: str, processed_ids: set) -> int:
    """1アカウントの「すべてのメール」を調べ、ユーザーの返信に回答する。返した件数を返す。"""
    recipients_lc = [a.lower() for a in RECIPIENT_EMAILS] + [addr.lower()]
    answered = 0
    imap = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=30)
    with imap:
        imap.login(addr, pw)
        all_mail = _find_all_mail_folder(imap)
        imap.select(f'"{all_mail}"')
        # 件名にダイジェスト/FRONTIERの目印を含むものを収集（UNSEENに頼らない：
        # 自分宛の返信はGmailが既読で届くことがあり、INBOXにも入らないため）
        ids = []
        for term in ("Digest", "FRONTIER"):
            status, data = imap.search(None, "SUBJECT", f'"{term}"')
            if status == "OK" and data and data[0]:
                ids += data[0].split()
        print(f"  [{addr}] matched {len(set(ids))} message(s) in All Mail")
        # まず全件のヘッダだけ軽く確認し、本物の返信候補にだけ本文を取得する。
        # （全文取得は重いのでヘッダで絞る＝メールの位置に依存せず確実に拾える）
        unique_ids = list(dict.fromkeys(reversed(ids)))   # 新しい順・重複除去
        cand_count = 0
        for num in unique_ids[:250]:
            if answered >= MAX_REPLIES_PER_RUN:
                break
            try:
                typ, hd = imap.fetch(
                    num,
                    "(FLAGS BODY.PEEK[HEADER.FIELDS "
                    "(SUBJECT FROM MESSAGE-ID IN-REPLY-TO REFERENCES X-NEWS-BOT)])",
                )
                if typ != "OK" or not hd or not hd[0]:
                    continue
                flags = hd[0][0]
                flags = flags.decode(errors="replace") if isinstance(flags, bytes) else str(flags)
                is_draft = "\\Draft" in flags
                head = emaillib.message_from_bytes(hd[0][1])

                mid       = head.get("Message-ID", "")
                subject   = _decode_header(head.get("Subject", ""))
                from_addr = parseaddr(head.get("From", ""))[1].lower()
                is_bot    = bool(head.get("X-News-Bot"))
                is_reply  = bool(head.get("In-Reply-To") or head.get("References"))
                is_re     = subject.lstrip().lower().startswith("re:")
                has_mark  = any(m in subject for m in REPLY_SUBJECT_MARKERS)

                if not (is_re and has_mark):
                    continue    # 返信候補でなければ即スキップ（本文は取得しない）

                cand_count += 1
                print(f"    CAND subj='{subject[:42]}' from={from_addr} bot={is_bot} "
                      f"reply={is_reply} draft={is_draft} processed={mid in processed_ids}")

                if is_draft:
                    print("      -> skip: 下書き"); continue
                if not mid or mid in processed_ids:
                    print("      -> skip: 処理済み/ID無し"); continue
                if is_bot:
                    processed_ids.add(mid); print("      -> skip: 自分のBotメール"); continue
                if not is_reply:
                    print("      -> skip: In-Reply-To/References なし"); continue
                if from_addr not in recipients_lc:
                    print(f"      -> skip: from {from_addr} が配信先でない"); continue

                # 本物の返信 → 本文を取得して回答
                typ, full = imap.fetch(num, "(BODY.PEEK[])")
                if typ != "OK" or not full or not full[0]:
                    continue
                msg = emaillib.message_from_bytes(full[0][1])
                body = _extract_plain_text(msg)
                if not body.strip():
                    print("      -> skip: 本文が空"); processed_ids.add(mid); continue

                question = _latest_message(body)
                print(f"      -> Answering reply from {from_addr} ...")
                answer = answer_reply(subject, body)
                if not answer:
                    print("      -> WARN: empty answer"); continue

                refs = (msg.get("References", "") + " " + mid).strip()
                reply_subject = subject if subject.lower().startswith("re:") else "Re: " + subject
                send_email(
                    reply_subject,
                    _build_reply_html(question, answer),
                    to_addrs=[from_addr],
                    extra_headers={"In-Reply-To": mid, "References": refs},
                    sender=addr, sender_pw=pw,   # 届いたアカウントから返信（スレッド維持）
                )
                processed_ids.add(mid)
                answered += 1
                print(f"      -> Answered → {from_addr}")
            except Exception as e:
                print(f"  [WARN] 返信処理に失敗、スキップ: {e}")
                continue
        print(f"  [{addr}] reply candidates seen: {cand_count}")
    return answered

def run_reply_handler():
    """各アカウントのメールを調べ、ユーザーの返信にweb検索つきで回答する（メールのラリー）。"""
    print(f"\n[{datetime.now().strftime('%H:%M:%S')}] Checking replies...")
    processed_ids = set(_load_reply_log())
    total = 0
    for addr, pw in SEND_ACCOUNTS.items():
        if not addr or not pw:
            continue
        # 1アカウントの失敗で全体を止めない（Actionsの失敗通知連発を防ぐ）
        try:
            total += _check_account_replies(addr, pw, processed_ids)
        except Exception as e:
            print(f"  [WARN] {addr} の返信チェックに失敗、スキップ: {e}")
            continue
    _save_reply_log(list(processed_ids))
    print(f"  Done. Answered {total} reply(ies).")

def ensure_scheduled_sends() -> list:
    """GitHub の cron は遅延・欠落するので、返信チェックのついでに当日分の配信を自己修復する。
    06:00 JST 以降で今日のダイジェストが未配信なら送る。日曜 07:00 以降で FRONTIER 未配信なら送る。
    失敗はここで握りつぶさず、返信処理を済ませた後に呼び出し側が終了コードで報告する。"""
    failures = []
    now = datetime.now(JST)
    if now.hour >= DIGEST_HOUR_JST and not _already_sent_today("digest"):
        print(f"  [catch-up] {now.date()} のダイジェストが未配信 — 今から配信します")
        try:
            run_digest("morning")
        except Exception as e:
            print(f"::error::catch-up digest failed: {e}")
            failures.append(f"digest: {e}")
    if now.weekday() == 6 and now.hour >= FRONTIER_HOUR_JST and not _already_sent_today("frontier"):
        print("  [catch-up] 今週の FRONTIER が未配信 — 今から配信します")
        try:
            run_future_digest()
        except Exception as e:
            print(f"::error::catch-up FRONTIER failed: {e}")
            failures.append(f"frontier: {e}")
    return failures

# ── Scheduler ─────────────────────────────────────────────────────────────────

def _validate_env():
    # 考察・選別・文章（冒頭の要約、記事の選定、返信への回答）はすべて OpenAI。
    # こちら側は記事・相場データの取得、HTML の組み立て、メールの送受信だけを担う。
    missing = [k for k in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "OPENAI_API_KEY")
               if not os.environ.get(k)]
    if missing:
        print(f"ERROR: Missing environment variables: {', '.join(missing)}")
        print("See .env.example for setup instructions.")
        sys.exit(1)

def _diagnose_gmail_auth(e: Exception, pw: str) -> str:
    """Gmail の認証エラーを、直すべき設定が分かる日本語にする（値そのものは出さない）。"""
    msg = str(e)
    compact = pw.replace(" ", "")
    shape = f"長さ{len(compact)}{'・英字のみ' if compact.isalpha() else '・英字以外を含む'}"
    if "5.7.9" in msg or "Application-specific password" in msg:
        return (f"設定されている値はアプリパスワードではありません（{shape}）。"
                "Google アカウント > セキュリティ > 2段階認証 > アプリパスワード で発行した16文字を設定してください")
    if "5.7.8" in msg or "AUTHENTICATIONFAILED" in msg or "Username and Password not accepted" in msg:
        return (f"アドレスとアプリパスワードの組み合わせが一致しません（{shape}）。"
                "アドレスの綴りと、そのアカウントで発行したアプリパスワードかを確認してください")
    return msg

def check_mail_credentials() -> bool:
    """配信前に各アカウントの Gmail ログインだけ試す（数秒）。
    認証が壊れていると、記事収集と OpenAI の生成（＝費用）を済ませた後に送信だけ失敗して
    「成功」に見えてしまうので、先に落として原因を出す。全滅なら False。"""
    ok = 0
    for acct, pw in DELIVERY_ACCOUNTS:
        if not acct or not pw:
            continue
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
                s.login(acct, pw)
            print(f"  [auth] {acct}: OK")
            ok += 1
        except smtplib.SMTPAuthenticationError as e:
            print(f"::error::[auth] {acct}: {_diagnose_gmail_auth(e, pw)}")
        except Exception as e:
            print(f"  [auth] {acct}: 接続できません（一時的な可能性）: {e}")
            ok += 1   # ネットワーク要因は送信側の再試行に任せる
    return ok > 0

def main():
    _validate_env()

    args = sys.argv[1:]
    force = "--force" in args   # 当日分が配信済みでも送る（手動送信・テスト用）

    # 送信・返信の前に Gmail ログインだけ確かめる。壊れていれば生成費用をかける前に落とす。
    if not DRY_RUN and any(a in args for a in ("--now", "--morning", "--evening", "--future", "--replies")):
        if not check_mail_credentials():
            print("::error::どのアカウントも Gmail にログインできません。Secrets の GMAIL_APP_PASSWORD / "
                  "DUNSRI_GMAIL_APP_PASSWORD（ローカル .env と同じ値）を設定し直してください")
            sys.exit(2)

    if "--audit-feeds" in args:
        # 媒体ごとに「RSS要約の長さ」と「本文が取れるか」を測る。購読の効きどころを見るための診断。
        import statistics
        from concurrent.futures import ThreadPoolExecutor
        per_feed = 3
        rows = []
        all_arts = fetch_articles()
        by_source: dict[str, list[dict]] = {}
        for a in all_arts:
            by_source.setdefault(a["source"], []).append(a)
        for source, arts in sorted(by_source.items()):
            sample = arts[:per_feed]
            with ThreadPoolExecutor(max_workers=BODY_WORKERS) as ex:
                results = list(ex.map(lambda a: fetch_article_body(a["url"]), sample))
            summ = [len(a.get("summary") or "") for a in sample]
            okl  = [len(b) for b, st in results if st == "ok"]
            sts  = [st for _, st in results]
            rows.append((source, len(arts), int(statistics.mean(summ)) if summ else 0,
                         f"{sum(1 for st in sts if st == 'ok')}/{len(sts)}",
                         int(statistics.mean(okl)) if okl else 0,
                         ",".join(sorted(set(st for st in sts if st != "ok"))) or "-"))
        print(f"\n{'媒体':26} {'記事':>4} {'要約字':>6} {'本文取得':>8} {'本文字':>7}  失敗理由")
        for r in rows:
            print(f"{r[0]:26} {r[1]:>4} {r[2]:>6} {r[3]:>8} {r[4]:>7}  {r[5]}")
        return

    if "--test-body" in args:
        # 本文取得・抽出だけを確かめる（メールは送らない）。URL は複数渡せる。
        i = args.index("--test-body")
        urls = [a for a in args[i + 1:] if not a.startswith("--")]
        if not urls:
            urls = [a["url"] for a in fetch_articles()[:5]]
        for u in urls:
            body, status = fetch_article_body(u)
            print(f"\n=== {status} | {len(body)}字 | {u}")
            print(body[:600])
        return

    if "--test-reply" in args:
        # 返信への回答（web検索つき）の経路だけを、メールを送らずに確かめる
        i = args.index("--test-reply")
        question = args[i + 1] if len(args) > i + 1 and not args[i + 1].startswith("--") else (
            "今朝の号で触れていた長期金利の話ですが、いまの日本の10年債利回りは何%で、"
            "この1年でどう動きましたか。出典もつけてください。")
        print(f"[test-reply] 問い: {question}\n")
        print(answer_reply("[Digest] テスト", question))
        return

    if "--now" in args or "--morning" in args:
        run_digest("morning", force=force or "--now" in args)
        return
    if "--evening" in args:
        run_digest("evening", force=force)
        return
    if "--future" in args:
        run_future_digest(force=force)
        return
    if "--replies" in args:
        # 定時実行の取りこぼしを自己修復してから、返信を処理する
        failures = ensure_scheduled_sends() if not DRY_RUN else []
        run_reply_handler()
        if failures:
            print(f"ERROR: 配信に失敗しました: {'; '.join(failures)}")
            sys.exit(3)
        return

    # Default: start scheduler
    schedule.every().day.at("07:00").do(run_digest, edition="morning")
    schedule.every().day.at("21:00").do(run_digest, edition="evening")

    print("News Digest Scheduler running.")
    print("  Morning edition : 07:00")
    print("  Evening edition : 21:00")
    print("Press Ctrl+C to stop.\n")

    while True:
        schedule.run_pending()
        time.sleep(30)

if __name__ == "__main__":
    main()
