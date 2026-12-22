"""Local TikTok shuffle service.

Serves the repo over HTTP and turns the logged-in Chrome (see tt/browser.py)
into a video fetcher, so the player can use a plain <video> element:

  GET /sync            re-read the collection in tt/collection.url -> tt/playlist.json
  GET /playlist.json   the playlist (ids + metadata)
  GET /v/<videoId>     the video bytes (cached in RAM, last few videos)

Run: python3 tt/service.py [port]
"""
import base64
import subprocess
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

from cdp import Browser, WS

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PORT = int(os.environ.get("TT_PORT", "8000"))
CDP_PORT = 9333
DATA_DIR = os.environ.get("DATA_DIR") or HERE
PLAYLIST = os.path.join(DATA_DIR, "playlist.json")
COLLECTION_FILE = os.environ.get("COLLECTION_FILE") or os.path.join(DATA_DIR, "collection.url")
COLLECTIONS_FILE = os.path.join(DATA_DIR, "collections.json")
PLAY_LOG = os.path.join(DATA_DIR, "plays.log")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
CACHE_LIMIT = 6


class Stale(Exception):
    """Raised when the signed video URL is no longer accepted (expired or blocked)."""


def connect():
    try:
        info = json.load(urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=3))
    except Exception:
        start_chrome()
        info = json.load(urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=10))
    b = Browser.__new__(Browser)
    b.port = CDP_PORT
    b.next_id = 1
    b.proc = None
    b.events = []
    b.ws = WS(info["webSocketDebuggerUrl"], timeout=120)
    return b


def start_chrome():
    """Launch Chrome ourselves when nothing is listening (the container case)."""
    profile = os.environ.get("PROFILE_DIR") or os.path.join(DATA_DIR, "profile")
    headless = os.environ.get("HEADLESS", "1") != "0"
    os.makedirs(profile, exist_ok=True)
    # A previous container may have died holding the profile lock; clear the leftovers.
    subprocess.run(["pkill", "-f", "chromium"], check=False)
    time.sleep(1)
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        try:
            os.remove(os.path.join(profile, name))
        except OSError:
            pass
    Browser(profile, port=CDP_PORT, headless=headless)
    try:
        SVC.log_event({"kind": "boot", "event": "chrome_started", "headless": headless})
    except Exception:
        pass


class Service:
    def __init__(self):
        self.lock = threading.Lock()
        self.cache = OrderedDict()
        self.playlist = None
        self.sync_state = {"running": False, "error": None, "videos": 0}
        self.tab = None
        self.sess = None
        self.browser = None

    # ---------- chrome plumbing ----------
    def tab_session(self, url=None):
        if not self.browser:
            self.browser = connect()
        if url:
            self.browser.call("Target.navigateToURL" if False else "Page.navigate", {"url": url},
                              session=self.sess or self._new_tab(url))
            return self.sess
        return self.sess

    def _new_tab(self, url="about:blank"):
        if not self.browser:
            self.browser = connect()
        tid, sess = self.browser.new_tab(url)
        self.tab, self.sess = tid, sess
        self.browser.call("Network.enable", {}, session=sess, timeout=20)
        self.browser.call("Page.enable", {}, session=sess, timeout=20)
        try:
            self.browser.call("Emulation.setFocusEmulationEnabled", {"enabled": True}, session=sess, timeout=10)
        except Exception:
            pass
        return sess

    def _pump(self, seconds=0.2):
        self.browser.call("Runtime.evaluate", {"expression": "1"}, session=self.sess, timeout=20)
        time.sleep(seconds)

    def _navigate(self, url, settle=3.0):
        self.browser.call("Page.navigate", {"url": url}, session=self.sess, timeout=30)
        end = time.time() + settle
        while time.time() < end:
            self._pump(0.3)

    # ---------- collection scrape ----------
    def sync(self, delta=False, url_override=None, cache_only=False):
        with self.lock:
            return self._sync_inner(delta=delta, url_override=url_override, cache_only=cache_only)

    # ---------- per-collection cache ----------
    def _cache_path(self, url):
        import hashlib
        os.makedirs(CACHE_DIR, exist_ok=True)
        return os.path.join(CACHE_DIR, hashlib.sha1(url.encode()).hexdigest() + ".json")

    def save_cache(self, playlist):
        try:
            with open(self._cache_path(playlist["collection"]), "w") as fh:
                json.dump(playlist, fh)
        except Exception:
            pass

    def load_cache(self, url, max_age=6 * 3600):
        try:
            with open(self._cache_path(url)) as fh:
                data = json.load(fh)
            if data.get("collection") == url and data.get("items") and time.time() - data.get("updated", 0) < max_age:
                return data
        except Exception:
            pass
        return None

    def select_collection(self, url):
        """Remember the choice. Switch instantly if we have a recent copy; otherwise sync."""
        with open(COLLECTION_FILE, "w") as fh:
            fh.write(url)
        self.log_event({"kind": "select", "url": url})
        cached = self.load_cache(url)
        if cached:
            # serve the cached playlist right away, refresh quietly in the background
            with open(PLAYLIST, "w") as fh:
                json.dump(cached, fh)
            self.playlist = cached
            self.log_event({"kind": "select", "url": url, "cached": True, "videos": len(cached["items"])})
            if time.time() - cached.get("updated", 0) > 1800:
                self._queue_sync(url)
            return {"selected": url, "cached": True, "videos": len(cached["items"])}
        self._queue_sync(url)
        return {"selected": url, "cached": False}

    def start_warmer(self):
        def loop():
            try:
                self.cookies()          # prime cookies before any scraping so playback never waits
            except Exception:
                pass
            time.sleep(30)
            while True:
                try:
                    self._warm_once()
                except Exception as exc:
                    self.log_event({"kind": "warm", "error": str(exc)[:200]})
                time.sleep(1800)

        threading.Thread(target=loop, daemon=True).start()

    def _warm_once(self):
        try:
            known = json.load(open(COLLECTIONS_FILE))
        except Exception:
            return
        for entry in known:
            url = entry.get("url")
            if not url:
                continue
            if self.load_cache(url, max_age=6 * 3600):
                continue
            if self.sync_state["running"]:
                time.sleep(5)
                continue
            self.log_event({"kind": "warm", "event": "start", "url": url})
            self.sync_async(url_override=url, cache_only=True)
            # wait for it to finish before moving on
            for _ in range(240):
                if not self.sync_state["running"]:
                    break
                time.sleep(5)

    def _queue_sync(self, url):
        def run():
            deadline = time.time() + 900
            while self.sync_state["running"] and time.time() < deadline:
                time.sleep(2)
            try:
                if open(COLLECTION_FILE).read().strip() != url:
                    return
            except Exception:
                return
            self.sync_async()

        threading.Thread(target=run, daemon=True).start()

    def sync_async(self, delta=False, url_override=None, cache_only=False):
        if self.sync_state["running"]:
            return {"started": False, **self.sync_state}

        def run():
            try:
                target = url_override or open(COLLECTION_FILE).read().strip()
            except Exception:
                target = url_override or ""
            self.sync_state.update(running=True, error=None, url=target, cache_only=cache_only)
            started = time.time()
            self.log_event({"kind": "sync", "event": "start", "delta": delta, "cache_only": cache_only})
            try:
                res = self.sync(delta=delta, url_override=url_override, cache_only=cache_only)
                if not cache_only:
                    self.sync_state.update(videos=res.get("videos", 0))
                self.log_event({"kind": "sync", "event": "done", "delta": delta,
                                "videos": res.get("videos"), "name": res.get("name"),
                                "ms": int((time.time() - started) * 1000)})
            except Exception as exc:
                self.sync_state.update(error=str(exc)[:300])
                self.log_event({"kind": "sync", "event": "error", "delta": delta,
                                "error": str(exc)[:200], "ms": int((time.time() - started) * 1000)})
            finally:
                self.sync_state["running"] = False

        threading.Thread(target=run, daemon=True).start()
        return {"started": True}

    def _sync_inner(self, delta=False, url_override=None, cache_only=False):
        url = url_override or os.environ.get("COLLECTION_URL", "").strip()
        if not url:
            url = open(COLLECTION_FILE).read().strip()
        if not self.sess:
            self._new_tab("about:blank")
        favorites = url.rstrip("/").endswith("/favorites")

        def click_tab(label):
            box = self.browser.eval(self.sess, """(label => {
              const cands = [...document.querySelectorAll('[role=tab],div,span,button,a')]
                .filter(e => (e.textContent || '').trim() === label)
                .map(e => ({ r: e.getBoundingClientRect() }))
                .filter(x => x.r.width > 0);
              if (!cands.length) return '';
              cands.sort((a, b) => a.r.width * a.r.height - b.r.width * b.r.height);
              const r = cands[0].r;
              return JSON.stringify({ x: r.x + r.width / 2, y: r.y + r.height / 2 });
            })(""" + json.dumps(label) + ")", timeout=20)
            if not box:
                return False
            b2 = json.loads(box)
            for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                self.browser.call("Input.dispatchMouseEvent", {
                    "type": kind, "x": b2["x"], "y": b2["y"], "button": "left", "clickCount": 1,
                }, session=self.sess, timeout=20)
            return True

        self.browser.events.clear()
        # Both kinds of list are read the same way: drive the real page and read each
        # item_list response body. Replaying a rewritten cursor gets rejected, this does not.
        if favorites:
            handle = url.split("/@")[1].split("/")[0] if "/@" in url else "me"
            target = f"https://www.tiktok.com/@{handle}"
        else:
            target = url
        try:
            self.browser.call("Network.setCacheDisabled", {"cacheDisabled": True}, session=self.sess, timeout=10)
        except Exception:
            pass
        self.browser.call("Page.navigate", {"url": target}, session=self.sess, timeout=60)
        for _ in range(10):
            self._pump(1.0)
        if favorites:
            on_favorites = False
            for _ in range(6):
                click_tab("Favorites")
                for _ in range(8):
                    self._pump(0.8)
                    txt = self.browser.eval(self.sess, "document.body.innerText.slice(0, 600)", timeout=20) or ""
                    if re.search(r"Collections\s+\d+", txt) or re.search(r"Posts\s+\d+", txt):
                        on_favorites = True
                        break
                if on_favorites:
                    break
            if not on_favorites:
                raise RuntimeError("could not open the Favorites tab (still on the profile)")

        known = set()
        if delta:
            try:
                known = {i["id"] for i in (self.load_playlist().get("items") or [])}
            except Exception:
                known = set()
        items = {}
        seen = set()
        stale = 0
        for _ in range(800):
            try:
                before = len(items)
                # The feed only loads more when the last row is actually on screen, so walk
                # the cards into view instead of jumping straight to the document bottom.
                self.browser.eval(self.sess, """(() => {
                  const cards = [...document.querySelectorAll('a[href*="/video/"]')];
                  const last = cards[cards.length - 1];
                  if (last) last.scrollIntoView({ block: 'end' });
                  window.scrollBy(0, Math.round(window.innerHeight * 0.9));
                  return cards.length;
                })()""", timeout=30)
                self.browser.call("Input.dispatchMouseEvent", {
                    "type": "mouseWheel", "x": 200, "y": 300, "deltaX": 0, "deltaY": 1200,
                }, session=self.sess, timeout=20)
                self._pump(1.1)
                self.sync_state["videos"] = len(items)
                for ev in list(self.browser.events):
                    if ev.get("method") != "Network.responseReceived":
                        continue
                    u = ev["params"]["response"]["url"]
                    # Only trust the feed we actually opened. Other item_list responses
                    # (profile videos, explore prefetch, related) would contaminate the list.
                    if favorites:
                        if "/api/user/collect/item_list" not in u:
                            continue
                    else:
                        if "/api/collection/item_list" not in u:
                            continue
                    rid = ev["params"]["requestId"]
                    if rid in seen:
                        continue
                    seen.add(rid)
                    try:
                        body = self.browser.call("Network.getResponseBody", {"requestId": rid}, session=self.sess, timeout=30)
                        raw = body["body"]
                        if body.get("base64Encoded"):
                            raw = base64.b64decode(raw).decode("utf-8", "ignore")
                        data = json.loads(raw)
                    except Exception:
                        continue
                    for it in data.get("itemList") or []:
                        vid = it.get("id")
                        play = (it.get("video") or {}).get("playAddr")
                        if vid and play:
                            items[vid] = {"id": vid, "url": play,
                                          "created": it.get("createTime"),
                                          "dur": (it.get("video") or {}).get("duration"),
                                          "author": (it.get("author") or {}).get("uniqueId"),
                                          "desc": (it.get("desc") or "")[:140]}
                if delta and items and all(i["id"] in known for i in items.values()):
                    stale = 99
                    break
                stale = stale + 1 if len(items) == before else 0
                if stale >= 24:
                    break
            except Exception:
                time.sleep(2)
                try:
                    self.browser.events.clear()
                    self.browser.call("Runtime.evaluate", {"expression": "1"}, session=self.sess, timeout=30)
                except Exception:
                    pass
                continue
        cands = []

        if not items:
            raise RuntimeError("no videos found (collection requests seen: %d)" % len(cands))

        if delta and known:
            try:
                prev = self.load_playlist().get("items") or []
            except Exception:
                prev = []
            for it in prev:
                items.setdefault(it["id"], it)

        playlist = {
            "collection": url,
            "name": "All favourites" if favorites else url.rstrip("/").split("/")[-1].rsplit("-", 1)[0],
            "updated": int(time.time()),
            "items": list(items.values()),
        }
        self.save_cache(playlist)
        if cache_only:
            return {"videos": len(playlist["items"]), "name": playlist["name"], "cache_only": True}
        current = ""
        try:
            current = open(COLLECTION_FILE).read().strip()
        except Exception:
            pass
        if current and current != url:
            # the user switched again while we were scraping; keep the result cached but
            # do not clobber the playlist they are actually on
            self.log_event({"kind": "sync", "event": "discarded_stale", "name": playlist["name"]})
            return {"videos": len(playlist["items"]), "name": playlist["name"], "stale": True}
        with open(PLAYLIST, "w") as fh:
            json.dump(playlist, fh)
        self.playlist = playlist
        self._remember_collection(playlist)
        return {"videos": len(playlist["items"]), "name": playlist["name"]}

    def _remember_collection(self, playlist):
        try:
            known = json.load(open(COLLECTIONS_FILE))
        except Exception:
            known = []
        entry = {"name": playlist["name"], "url": playlist["collection"],
                 "videos": len(playlist["items"]), "updated": playlist["updated"]}
        known = [k for k in known if k.get("url") != entry["url"]] + [entry]
        known.sort(key=lambda k: k.get("updated", 0), reverse=True)
        with open(COLLECTIONS_FILE, "w") as fh:
            json.dump(known[:20], fh)

    def load_playlist(self):
        if self.playlist is None:
                with open(PLAYLIST) as fh:
                    self.playlist = json.load(fh)
        return self.playlist

    # ---------- login helpers ----------
    def login_status(self):
        with self.lock:
                if not self.sess:
                    self._new_tab("about:blank")
                res = self.browser.call("Network.getCookies", {"urls": ["https://www.tiktok.com"]}, session=self.sess, timeout=20)
                names = {c["name"] for c in res.get("cookies", [])}
                return {"loggedIn": "sessionid" in names or "sessionid_ss" in names, "cookies": len(names)}

    def import_cookies(self, cookies):
        """Copy a logged-in browser's cookies in, so the server inherits the session."""
        with self.lock:
            if not self.sess:
                self._new_tab("about:blank")
            added = 0
            failed = 0
            for c in cookies:
                params = {
                    "name": c.get("name"),
                    "value": c.get("value"),
                    "domain": c.get("domain") or ".tiktok.com",
                    "path": c.get("path") or "/",
                    "secure": bool(c.get("secure", True)),
                    "httpOnly": bool(c.get("httpOnly", False)),
                }
                if c.get("expires") and c["expires"] > 0:
                    params["expires"] = c["expires"]
                if c.get("sameSite"):
                    params["sameSite"] = c["sameSite"]
                try:
                    res = self.browser.call("Network.setCookie", params, session=self.sess, timeout=20)
                    if res.get("success"):
                        added += 1
                    else:
                        failed += 1
                except Exception:
                    failed += 1
            res = self.browser.call("Network.getCookies", {"urls": ["https://www.tiktok.com"]}, session=self.sess, timeout=20)
            names = {c["name"] for c in res.get("cookies", [])}
            return {"added": added, "failed": failed,
                    "loggedIn": "sessionid" in names or "sessionid_ss" in names,
                    "cookies": len(names)}

    def page_text(self):
        with self.lock:
            if not self.sess:
                self._new_tab("about:blank")
            return {"url": self.browser.eval(self.sess, "location.href", timeout=20),
                    "text": (self.browser.eval(self.sess, "document.body.innerText.slice(0, 1200)", timeout=20) or "")}

    def click_text(self, label):
        with self.lock:
            if not self.sess:
                self._new_tab("about:blank")
            box = self.browser.eval(self.sess, """(label => {
              const cands = [...document.querySelectorAll('div, a, button, span, li')]
                .filter(e => (e.textContent || '').trim() === label)
                .map(e => ({ r: e.getBoundingClientRect() }))
                .filter(x => x.r.width > 0);
              if (!cands.length) return '';
              cands.sort((a, b) => a.r.width * a.r.height - b.r.width * b.r.height);
              const r = cands[0].r;
              return JSON.stringify({ x: r.x + r.width / 2, y: r.y + r.height / 2 });
            })(""" + json.dumps(label) + ")", timeout=20)
            if not box:
                raise RuntimeError("no element with text " + label)
            b = json.loads(box)
            for kind in ("mousePressed", "mouseReleased"):
                self.browser.call("Input.dispatchMouseEvent", {
                    "type": kind, "x": b["x"], "y": b["y"], "button": "left", "clickCount": 1,
                }, session=self.sess, timeout=20)
            self._pump(1.5)
            return {"clicked": label}

    def type_text(self, text, submit=True):
        with self.lock:
            if not self.sess:
                self._new_tab("about:blank")
            self.browser.eval(self.sess, """(t => {
              const el = document.activeElement && /INPUT|TEXTAREA/.test(document.activeElement.tagName)
                ? document.activeElement : document.querySelector('input:not([type=hidden])');
              if (!el) return '';
              el.focus();
              const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
              setter.call(el, t);
              el.dispatchEvent(new Event('input', { bubbles: true }));
              el.dispatchEvent(new Event('change', { bubbles: true }));
              return 'typed';
            })(""" + json.dumps(text) + ")", timeout=20)
            self._pump(0.5)
            if submit:
                for kind in ("keyDown", "keyUp"):
                    self.browser.call("Input.dispatchKeyEvent", {
                        "type": kind, "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13,
                        "nativeVirtualKeyCode": 13, "text": "\r",
                    }, session=self.sess, timeout=20)
                self._pump(1.5)
            return {"typed": True}

    def login_reset(self):
        """Forget any existing session so a fresh login can start clean."""
        with self.lock:
            if not self.sess:
                self._new_tab("about:blank")
            self.browser.call("Network.clearBrowserCookies", {}, session=self.sess, timeout=20)
            self.browser.call("Network.clearBrowserCache", {}, session=self.sess, timeout=20)
            self._navigate("https://www.tiktok.com/login?lang=en", settle=6)
            return {"cleared": True}

    def _qr_box(self):
        return self.browser.eval(self.sess, """(() => {
          const sq = [...document.querySelectorAll('canvas, img, div')]
            .map(e => e.getBoundingClientRect())
            .filter(r => r.width > 120 && r.width < 400 && Math.abs(r.width - r.height) < 6);
          if (!sq.length) return '';
          sq.sort((a, b) => b.width - a.width);
          const r = sq[0];
          return JSON.stringify({ x: r.x, y: r.y, width: r.width, height: r.height });
        })()""", timeout=20)

    def _click_qr_entry(self):
        box = self.browser.eval(self.sess, """(() => {
          const cands = [...document.querySelectorAll('div, a, button, span')]
            .filter(e => /^use qr code$/i.test((e.textContent || '').trim()))
            .map(e => ({ r: e.getBoundingClientRect() }))
            .filter(x => x.r.width > 0);
          if (!cands.length) return '';
          cands.sort((a, b) => a.r.width * a.r.height - b.r.width * b.r.height);
          const r = cands[0].r;
          return JSON.stringify({ x: r.x + r.width / 2, y: r.y + r.height / 2 });
        })()""", timeout=20)
        if not box:
            return False
        b = json.loads(box)
        for kind in ("mousePressed", "mouseReleased"):
            self.browser.call("Input.dispatchMouseEvent", {
                "type": kind, "x": b["x"], "y": b["y"], "button": "left", "clickCount": 1,
            }, session=self.sess, timeout=20)
        return True

    def login_qr(self, fresh=False):
        """Screenshot the QR the fetcher tab is showing, so a page can poll it."""
        with self.lock:
            if not self.sess:
                self._new_tab("about:blank")
            try:
                self.browser.call("Page.bringToFront", {}, session=self.sess, timeout=10)
                self.browser.call("Page.setWebLifecycleState", {"state": "active"}, session=self.sess, timeout=10)
            except Exception:
                pass
            current = str(self.browser.eval(self.sess, "location.pathname", timeout=20) or "")
            if fresh or not current.startswith("/login"):
                self._navigate("https://www.tiktok.com/login?lang=en", settle=5)
            box = self._qr_box()
            for _ in range(6):
                if box:
                    break
                self._click_qr_entry()
                self._pump(1.0)
                box = self._qr_box()
            if not box:
                raise RuntimeError("QR not visible on the login page")
            # Make sure the whole code is on screen before capturing, or the crop cuts it.
            self.browser.eval(self.sess, """(() => {
              const cands = [...document.querySelectorAll('canvas, img, div')]
                .map(e => ({ e, r: e.getBoundingClientRect() }))
                .filter(x => x.r.width > 120 && x.r.width < 400 && Math.abs(x.r.width - x.r.height) < 6);
              if (!cands.length) return '';
              cands.sort((a, b) => b.r.width - a.r.width);
              cands[0].e.scrollIntoView({ block: 'center', inline: 'center' });
              return 'scrolled';
            })()""", timeout=20)
            self._pump(1.0)
            box = self._qr_box() or box
            b = json.loads(box)
            params = {"format": "png", "captureBeyondViewport": True, "clip": {
                "x": max(0, b["x"] - 10), "y": max(0, b["y"] - 10),
                "width": b["width"] + 20, "height": b["height"] + 20, "scale": 3}}
            shot = self.browser.call("Page.captureScreenshot", params, session=self.sess, timeout=30)
            return base64.b64decode(shot["data"])

    def snapshot(self):
        """Screenshot whatever the fetcher tab is showing (debug aid)."""
        with self.lock:
            if not self.sess:
                self._new_tab("about:blank")
            info = self.browser.eval(self.sess, "JSON.stringify({url: location.href, title: document.title})", timeout=20)
            shot = self.browser.call("Page.captureScreenshot", {"format": "png"}, session=self.sess, timeout=30)
            return base64.b64decode(shot["data"]), info

    def cookies(self, force=False):
        """Copy the logged-in browser's cookies so we can talk to the CDN directly.

        Never let this block playback: if a sync is holding the lock, use the cookies we
        already have rather than making the user wait behind a scrape.
        """
        now = time.time()
        if not force and getattr(self, "_cookies", None) and now - self._cookies_at < 1800:
            return self._cookies
        got = False
        try:
            got = self.lock.acquire(timeout=3)
            if got:
                if not self.sess:
                    self._new_tab("about:blank")
                res = self.browser.call("Network.getCookies", {"urls": ["https://www.tiktok.com"]},
                                        session=self.sess, timeout=20)
                cookie = "; ".join(f"{c['name']}={c['value']}" for c in res.get("cookies", []))
                if cookie:
                    self._cookies = cookie
                    self._cookies_at = now
        except Exception:
            pass
        finally:
            if got:
                self.lock.release()
        if self._cookies:
            return self._cookies
        raise RuntimeError("cookies not ready yet")

    def stream_video(self, vid, range_header=None):
        """Proxy the CDN response straight through, honouring Range, so playback starts fast."""
        playlist = self.load_playlist()
        item = next((i for i in playlist["items"] if i["id"] == vid), None)
        if not item:
            raise KeyError(vid)
        last = None
        for attempt in (0, 1):
            cookie = self.cookies(force=attempt > 0)
            headers = {
                "Cookie": cookie,
                "Referer": "https://www.tiktok.com/",
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
                "Accept": "*/*",
            }
            if range_header:
                headers["Range"] = range_header
            try:
                req = urllib.request.Request(item["url"], headers=headers)
                return urllib.request.urlopen(req, timeout=60)
            except urllib.error.HTTPError as exc:
                last = exc
                self.log_event({"kind": "proxy_error", "id": vid, "code": exc.code})
                if exc.code in (401, 403, 410):
                    # Links went stale (e.g. the Mac was asleep): refresh in the background
                    # so the player's retry lands on fresh URLs.
                    self.sync_async()
                if exc.code in (401, 403) and attempt == 0:
                    continue
                raise
        raise last

    def log_event(self, entry):
        entry = dict(entry)
        entry["ts"] = int(time.time())
        try:
            # keep the debug log bounded: rotate at 2 MB, keep one old file
            if os.path.exists(PLAY_LOG) and os.path.getsize(PLAY_LOG) > 2 * 1024 * 1024:
                try:
                    os.replace(PLAY_LOG, PLAY_LOG + ".1")
                except Exception:
                    open(PLAY_LOG, "w").close()
            with open(PLAY_LOG, "a") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def recent_events(self, limit=80):
        try:
            with open(PLAY_LOG) as fh:
                lines = fh.readlines()[-limit:]
        except Exception:
            return []
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except Exception:
                pass
        return out

    # ---------- video bytes ----------
    def video(self, vid):
        started = time.time()
        if vid in self.cache:
            self.cache.move_to_end(vid)
            self.log_event({"kind": "fetch", "id": vid, "cached": True,
                            "ms": int((time.time() - started) * 1000), "bytes": len(self.cache[vid])})
            return self.cache[vid]

        playlist = self.load_playlist()
        item = next((i for i in playlist["items"] if i["id"] == vid), None)
        if not item:
            raise KeyError(vid)

        with self.lock:
            if not self.sess:
                self._new_tab("about:blank")
            try:
                data = self._fetch_media(item["url"])
            except Stale:
                # playAddr signatures expire after a few hours; refresh in the background and
                # tell the player to come back, instead of blocking it for the whole re-sync.
                self._refresh_needed = True
                self.sync_async()
                raise
                playlist = self.load_playlist()
                item = next((i for i in playlist["items"] if i["id"] == vid), None)
                if not item:
                    raise KeyError(vid)
                data = self._fetch_media(item["url"])
        self.log_event({"kind": "fetch", "id": vid, "cached": False,
                        "ms": int((time.time() - started) * 1000), "bytes": len(data)})
        self.cache[vid] = data
        while len(self.cache) > CACHE_LIMIT:
            self.cache.popitem(last=False)
        return data

    def sync_locked(self):
        """sync() without re-taking the lock (caller already holds it)."""
        return self._sync_inner()

    def _fetch_media(self, media_url, timeout=40):
        b = self.browser
        b.events.clear()
        b.call("Fetch.enable", {"patterns": [
            {"urlPattern": "*", "requestStage": "Request"},
            {"urlPattern": "*", "requestStage": "Response"},
        ]}, session=self.sess, timeout=20)
        try:
            b.eval(self.sess, f"""(() => {{
              let v = document.getElementById('__tt_probe');
              if (!v) {{ v = document.createElement('video'); v.id = '__tt_probe'; v.muted = true; v.preload = 'auto'; document.body.appendChild(v); }}
              v.src = {json.dumps(media_url)}; v.load(); return 1;
            }})()""", timeout=30)

            handled = set()
            end = time.time() + timeout
            while time.time() < end:
                self._pump(0.15)
                for ev in list(b.events):
                    if ev.get("method") != "Fetch.requestPaused":
                        continue
                    p = ev["params"]
                    rid = p["requestId"]
                    if p.get("responseStatusCode") is None:
                        if rid in handled:
                            continue
                        handled.add(rid)
                        headers = [{"name": k, "value": v} for k, v in
                                   p.get("request", {}).get("headers", {}).items()
                                   if k.lower() not in ("range", "if-range", "if-none-match")]
                        b.call("Fetch.continueRequest", {"requestId": rid, "headers": headers},
                               session=self.sess, timeout=20)
                    else:
                        if p["responseStatusCode"] >= 400:
                            b.call("Fetch.failRequest", {"requestId": rid, "errorReason": "Aborted"},
                                   session=self.sess, timeout=20)
                            raise Stale(f"media returned {p['responseStatusCode']}")
                        body = b.call("Fetch.getResponseBody", {"requestId": rid}, session=self.sess, timeout=120)
                        raw = base64.b64decode(body["body"]) if body.get("base64Encoded") else body["body"].encode()
                        if len(raw) > 1000:
                            b.call("Fetch.failRequest", {"requestId": rid, "errorReason": "Aborted"},
                                   session=self.sess, timeout=20)
                            return raw
            raise RuntimeError("video fetch timed out")
        finally:
            b.call("Fetch.disable", {}, session=self.sess, timeout=20)


SVC = Service()


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=ROOT, **kw)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def end_headers(self):
        # The player is a home-screen app: never let it run a stale cached page.
        if self.path.split("?")[0].endswith((".html", "/", ".webmanifest", ".png")):
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
        super().end_headers()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/sync":
            return self._json(lambda: SVC.sync_async())
        if path == "/refresh":
            return self._json(lambda: SVC.sync_async(delta=True))
        if path == "/collections":
            def known():
                try:
                    items = json.load(open(COLLECTIONS_FILE))
                except Exception:
                    items = []
                active = ""
                try:
                    active = open(COLLECTION_FILE).read().strip()
                except Exception:
                    pass
                return {"active": active, "collections": items}

            return self._json(known)
        if path == "/sync/status":
            def state():
                st = dict(SVC.sync_state)
                if not st["running"] and SVC.playlist:
                    st["videos"] = len(SVC.playlist.get("items") or [])
                return st

            return self._json(state)
        if path == "/playlist.json":
            def pl():
                data = dict(SVC.load_playlist())
                active = ""
                try:
                    active = open(COLLECTION_FILE).read().strip()
                except Exception:
                    pass
                st = SVC.sync_state
                # Only a sync of the collection the user is actually on should block the player;
                # background cache warming of other collections must not.
                if st.get("running") and not st.get("cache_only") and (not st.get("url") or st.get("url") == active):
                    data["syncing"] = True
                data["active"] = active
                data["outdated"] = bool(active and data.get("collection") != active)
                return data
            return self._json(pl)
        if path.startswith("/v/"):
            return self._video(path[3:])
        if path.startswith("/warm/"):
            vid = path[6:]

            def warm():
                # Pull just the head of the file: warms the CDN edge without a full download.
                try:
                    resp = SVC.stream_video(vid, "bytes=0-524287")
                    resp.read(262144)
                    resp.close()
                except Exception:
                    pass
                return {"ok": True, "id": vid}

            return self._json(warm)
        if path == "/health":
            return self._json(lambda: {"ok": True, "cached": list(SVC.cache)})
        if path == "/login/shot":
            try:
                png, info = SVC.snapshot()
            except Exception as exc:
                return self._json(lambda: {"error": str(exc)[:300]})
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png)))
            self.send_header("X-Page", str(info)[:200])
            self.end_headers()
            self.wfile.write(png)
            return
        if path == "/login/import":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
                return self._json(lambda: SVC.import_cookies(payload.get("cookies") or []))
            except Exception as exc:
                return self._json(lambda: {"error": str(exc)[:300]})
        if path == "/event":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

            def rec():
                entry = {k: (v[0] if isinstance(v, list) else v) for k, v in q.items()}
                if "ms" in entry:
                    try:
                        entry["ms"] = int(entry["ms"])
                    except Exception:
                        pass
                SVC.log_event(dict(entry, kind="player"))
                return {"ok": True}

            return self._json(rec)
        if path == "/events":
            q = urllib.parse.urlparse(self.path).query
            limit = 80
            for part in q.split("&"):
                if part.startswith("n="):
                    limit = min(500, int(part[2:] or 80))
            return self._json(lambda: {"events": SVC.recent_events(limit)})
        if path == "/page":
            return self._json(lambda: SVC.page_text())
        if path == "/login/reset":
            return self._json(lambda: SVC.login_reset())
        if path == "/login/status":
            return self._json(lambda: SVC.login_status())
        if path == "/login":
            page = b'''<!doctype html><meta charset="utf-8"><title>TikTok login</title>
<style>body{margin:0;background:#111;color:#eee;font:14px -apple-system,system-ui,sans-serif;display:grid;place-content:center;gap:10px;text-align:center}
body{padding:16px}
img{width:min(420px,80vw,60vh);height:auto;aspect-ratio:1;object-fit:contain;background:#fff;border-radius:12px}</style>
<p>Scan with the TikTok app (profile \u2192 scan). The code refreshes itself.</p>
<img id="q" src="/login/qr.png">
<script>setInterval(()=>{document.getElementById('q').src='/login/qr.png?t='+Date.now()},4000)</script>'''
            body = page
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/login/qr.png":
            fresh = "fresh=1" in self.path
            try:
                png = SVC.login_qr(fresh=fresh)
            except Exception as exc:
                return self._json(lambda: {"error": str(exc)[:300]})
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(png)
            return
        if path == "/login/qr":
            try:
                png = SVC.login_qr()
            except Exception as exc:
                return self._json(lambda: {"error": str(exc)[:300]})
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(png)
            return
        return super().do_GET()

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/select":
            length = int(self.headers.get("Content-Length") or 0)

            def select():
                payload = json.loads(self.rfile.read(length) or b"{}")
                url = (payload.get("url") or "").strip()
                if "/collection/" not in url and not url.rstrip("/").endswith("/favorites"):
                    raise ValueError("that is not a collection link")
                return SVC.select_collection(url)

            return self._json(select)
        if path == "/event":
            length = int(self.headers.get("Content-Length") or 0)

            def record():
                payload = json.loads(self.rfile.read(length) or b"{}")
                payload.pop("kind", None)
                SVC.log_event(dict(payload, kind="player"))
                return {"ok": True}

            return self._json(record)
        if path == "/click":
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            return self._json(lambda: SVC.click_text(payload.get("text", "")))
        if path == "/type":
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            return self._json(lambda: SVC.type_text(payload.get("text", ""), payload.get("submit", True)))
        if path == "/collections":
            length = int(self.headers.get("Content-Length") or 0)

            def save():
                payload = json.loads(self.rfile.read(length) or b"{}")
                incoming = payload.get("items") or []
                try:
                    known = json.load(open(COLLECTIONS_FILE))
                except Exception:
                    known = []
                by_url = {k["url"]: k for k in known}
                for it in incoming:
                    url = it.get("url")
                    if not url:
                        continue
                    prev = by_url.get(url, {})
                    by_url[url] = {"name": it.get("name") or prev.get("name") or "",
                                   "url": url,
                                   "videos": it.get("videos") or prev.get("videos") or 0,
                                   "updated": prev.get("updated") or 0}
                items = sorted(by_url.values(), key=lambda k: -(k.get("updated") or 0))
                with open(COLLECTIONS_FILE, "w") as fh:
                    json.dump(items, fh)
                return {"saved": len(items)}

            return self._json(save)
        if path == "/playlist":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
                items = payload.get("items") or []
                data = {"collection": payload.get("collection", ""), "name": payload.get("name", "uploaded"),
                        "updated": int(time.time()), "items": items}
                with open(PLAYLIST, "w") as fh:
                    json.dump(data, fh)
                SVC.playlist = data
                return self._json(lambda: {"videos": len(items), "name": data["name"]})
            except Exception as exc:
                return self._json(lambda: {"error": str(exc)[:300]})
        if path == "/login/import":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
                return self._json(lambda: SVC.import_cookies(payload.get("cookies") or []))
            except Exception as exc:
                return self._json(lambda: {"error": str(exc)[:300]})
        self.send_response(404)
        self.end_headers()

    def _json(self, fn):
        try:
            data = fn()
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
        except Exception as exc:
            body = json.dumps({"error": str(exc)[:400]}).encode()
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def _video(self, vid):
        rng = self.headers.get("Range")
        try:
            resp = SVC.stream_video(vid, rng)
        except Exception as exc:
            body = json.dumps({"error": str(exc)[:300]}).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        try:
            status = getattr(resp, "status", 200)
            length = resp.headers.get("Content-Length")
            ctype = resp.headers.get("Content-Type") or "video/mp4"
            crange = resp.headers.get("Content-Range")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            if length:
                self.send_header("Content-Length", length)
            if crange:
                self.send_header("Content-Range", crange)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            started = time.time()
            sent = 0
            first = None
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                if first is None:
                    first = int((time.time() - started) * 1000)
                self.wfile.write(chunk)
                sent += len(chunk)
            SVC.log_event({"kind": "proxy", "id": vid, "status": status, "bytes": sent,
                           "ms": int((time.time() - started) * 1000), "ttfb_ms": first,
                           "range": rng or ""})
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                resp.close()
            except Exception:
                pass


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else PORT
    print(f"serving {ROOT} on http://127.0.0.1:{port} (chrome cdp {CDP_PORT})")
    SVC.log_event({"kind": "boot", "event": "service_start", "port": port, "pid": os.getpid()})
    SVC.start_warmer()
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
