#!/usr/bin/env python3
"""サイト死活監視 + 事業者のメンテナンス/障害RSS を Slack に通知する。

設定はすべて環境変数で渡す（サーバーを乗り換えてもこのファイルは変更不要）。
  SLACK_WEBHOOK_URL  : Slack Incoming Webhook URL（必須）
  MONITOR_URLS       : 監視するURL。改行またはカンマ区切りで複数可
  FEED_URLS          : 事業者のお知らせRSS。改行またはカンマ区切り（空なら無効）
  FEED_KEYWORDS      : RSSのタイトルに含まれていたら通知するキーワード（空なら全件）
  FAIL_THRESHOLD     : 何回連続で失敗したら「ダウン」と判定するか（既定 2）
  REMIND_HOURS       : 停止が続くとき、何時間おきに「まだ接続できません」を送るか（既定 3、0で送らない）
  STATE_FILE         : 状態ファイルの保存先（既定 state/state.json）
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

JST = timezone(timedelta(hours=9))
UA = "Mozilla/5.0 (compatible; server-monitor/1.0; +GitHub Actions)"


def env_list(name):
    raw = os.environ.get(name, "")
    return [s.strip() for s in raw.replace(",", "\n").splitlines() if s.strip()]


def now():
    return datetime.now(JST)


def fmt(dt):
    return dt.strftime("%Y/%m/%d %H:%M")


# ---------- Slack ----------
def slack(text):
    url = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    if not url:
        print("[slack] SLACK_WEBHOOK_URL 未設定のため送信しません:\n" + text)
        return
    data = json.dumps({"text": text}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    for i in range(3):
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                r.read()
            return
        except Exception as e:  # noqa: BLE001
            print(f"[slack] 送信失敗({i + 1}/3): {e}")
            time.sleep(3)
    # Slackに送れないこと自体を GitHub 側の失敗として残す（失敗メールが届く）
    raise RuntimeError("Slack への通知に失敗しました")


# ---------- 状態 ----------
def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(path, state):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


# ---------- サイト監視 ----------
def probe(url):
    """(ok, 詳細) を返す。2回まで試す。"""
    detail = ""
    for attempt in range(2):
        start = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                code = r.status
                r.read(1024)
            ms = int((time.time() - start) * 1000)
            if code < 400:
                return True, f"HTTP {code} / {ms}ms"
            detail = f"HTTP {code}"
        except urllib.error.HTTPError as e:
            detail = f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001  タイムアウト・DNS・SSLエラーなど
            detail = f"{type(e).__name__}: {e}"
        if attempt == 0:
            time.sleep(10)
    return False, detail


def check_sites(state):
    urls = env_list("MONITOR_URLS")
    threshold = int(os.environ.get("FAIL_THRESHOLD", "2"))
    remind_hours = float(os.environ.get("REMIND_HOURS") or "3")
    sites = state.setdefault("sites", {})
    for url in list(sites):
        if url not in urls:
            del sites[url]  # 監視対象から外したURLは状態も消す

    for url in urls:
        s = sites.setdefault(url, {"status": "up", "fails": 0, "since": now().isoformat()})
        ok, detail = probe(url)
        print(f"[site] {url}: {'OK' if ok else 'NG'} ({detail})")
        if ok:
            if s["status"] == "down":
                down_since = datetime.fromisoformat(s["since"])
                mins = int((now() - down_since).total_seconds() // 60)
                dur = f"約{mins // 60}時間{mins % 60}分" if mins >= 60 else f"約{mins}分"
                slack(f":large_green_circle: *復旧しました*\n{url}\n停止時間: {dur}（{fmt(down_since)} 〜 {fmt(now())}）\n{detail}")
                s.update(status="up", since=now().isoformat())
            s["fails"] = 0
        else:
            s["fails"] += 1
            if s["status"] == "up" and s["fails"] >= threshold:
                s.update(status="down", since=now().isoformat(), notified=now().isoformat())
                slack(f":red_circle: *サイトに接続できません*\n{url}\n原因: {detail}\n検知: {fmt(now())}（{s['fails']}回連続で失敗）")
            elif s["status"] == "down" and remind_hours > 0:
                last = datetime.fromisoformat(s.get("notified") or s["since"])
                if now() - last >= timedelta(hours=remind_hours):
                    down_since = datetime.fromisoformat(s["since"])
                    hours = (now() - down_since).total_seconds() / 3600
                    s["notified"] = now().isoformat()
                    slack(f":warning: *まだ接続できません*\n{url}\n停止から約{hours:.1f}時間（{fmt(down_since)} 〜）\n原因: {detail}")


# ---------- RSS（RSS 1.0 / 2.0 / Atom 対応） ----------
def local(tag):
    return tag.rsplit("}", 1)[-1]


def parse_date(text):
    if not text:
        return None
    text = text.strip()
    try:
        return parsedate_to_datetime(text)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_feed(xml_bytes):
    root = ET.fromstring(xml_bytes)
    items = []
    for el in root.iter():
        if local(el.tag) not in ("item", "entry"):
            continue
        it = {"title": "", "link": "", "date": None}
        for c in el:
            name = local(c.tag)
            if name == "title":
                it["title"] = (c.text or "").strip()
            elif name == "link":
                it["link"] = (c.text or c.get("href") or "").strip()
            elif name in ("date", "pubDate", "updated", "published") and it["date"] is None:
                it["date"] = parse_date(c.text)
        if not it["link"]:
            it["link"] = el.get("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about", "")
        if it["link"]:
            items.append(it)
    return items


def check_feeds(state):
    feeds = env_list("FEED_URLS")
    if not feeds:
        return
    keywords = env_list("FEED_KEYWORDS")
    first_run = "seen" not in state
    seen = state.setdefault("seen", [])
    seen_set = set(seen)
    today = now().replace(hour=0, minute=0, second=0, microsecond=0)

    for feed in feeds:
        try:
            req = urllib.request.Request(feed, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                items = parse_feed(r.read())
        except Exception as e:  # noqa: BLE001  RSS側の不調では通知しない
            print(f"[feed] 取得失敗 {feed}: {e}")
            continue
        print(f"[feed] {feed}: {len(items)}件")

        for it in reversed(items):  # 古い順に通知
            if it["link"] in seen_set:
                continue
            seen_set.add(it["link"])
            seen.append(it["link"])
            if keywords and not any(k in it["title"] for k in keywords):
                continue
            # 初回は過去のお知らせを大量に流さず、今日以降の予定だけ通知
            if first_run and (it["date"] is None or it["date"] < today):
                continue
            icon = ":rotating_light:" if ("障害" in it["title"] or "緊急" in it["title"]) else ":wrench:"
            when = f"\n日時: {fmt(it['date'].astimezone(JST))}〜" if it["date"] else ""
            slack(f"{icon} *事業者からのお知らせ*\n<{it['link']}|{it['title']}>{when}")

    state["seen"] = seen[-1000:]


def main():
    path = os.environ.get("STATE_FILE", "state/state.json")
    state = load_state(path)
    try:
        check_sites(state)
        check_feeds(state)
    finally:
        state["last_run"] = now().isoformat()
        save_state(path, state)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print(f"エラー: {e}", file=sys.stderr)
        sys.exit(1)
