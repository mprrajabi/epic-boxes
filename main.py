"""Epic Gift Boxes - Android app (Kivy).

Log in your Telegram accounts inside the app (once), then tap
"Open all boxes" whenever you want. Everything is stored privately inside the app.
"""
import asyncio
import base64
import csv
import json
import os
import random
import re
import shutil
import sys
import threading
import time
from datetime import datetime
from urllib.parse import parse_qs, unquote, urlparse

import requests
import socks
from telethon import TelegramClient, connection
from telethon.errors import (ApiIdInvalidError, FloodWaitError, PhoneCodeExpiredError,
                             PhoneCodeInvalidError, PhoneNumberBannedError,
                             PhoneNumberFloodError, PhoneNumberInvalidError,
                             SessionPasswordNeededError)
from telethon.sessions import StringSession
from telethon.tl.functions.auth import ResendCodeRequest
from telethon.tl.functions.messages import RequestWebViewRequest

from kivy.app import App
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.metrics import dp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.label import Label
from kivy.uix.popup import Popup
from kivy.uix.scrollview import ScrollView
from kivy.uix.textinput import TextInput
from kivy.uix.togglebutton import ToggleButton

BOT = "epic_gift_bot"
APP_URL = "https://epicgift.app/"
API = "https://epicgift.app/api/giftbox/232"
UA = ("Mozilla/5.0 (Linux; Android 16; Pixel 10) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Mobile Safari/537.36")
WEB_ROUTES = (None,)  # None = direct connection to the website
GOOD_MS = 4000        # a proxy slower than this is called "slow"
DELAY = (20, 60)      # random wait (seconds) between accounts

# private folder of the app on Android (no storage permission needed)
BASE = os.environ.get("ANDROID_PRIVATE") or os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(BASE, "config.json")
SESSIONS = os.path.join(BASE, "sessions")
LOG = os.path.join(BASE, "results.csv")
os.makedirs(SESSIONS, exist_ok=True)


def load_cfg():
    c = {}
    if os.path.exists(CONFIG):
        try:
            with open(CONFIG, encoding="utf-8") as f:
                c = json.load(f)
        except (OSError, ValueError):
            os.replace(CONFIG, CONFIG + ".broken")
    c.setdefault("api_id", "")
    c.setdefault("api_hash", "")
    c.setdefault("accounts", [])
    c.setdefault("proxies", [])
    c.setdefault("proxy_stats", {})
    return c


cfg_lock = threading.Lock()


def save_cfg():
    with cfg_lock:
        with open(CONFIG + ".tmp", "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(CONFIG + ".tmp", CONFIG)


cfg = load_cfg()
row_status = {}  # account name -> text shown in the list
busy = {"on": False}
UI = {"root": None}


class NotLoggedIn(RuntimeError):
    pass


# ---------- tiny helpers shared by the logic below ----------
def log(msg):
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    print(line, flush=True)
    Clock.schedule_once(lambda dt: UI["root"] and UI["root"].add_log(line), 0)


def show():
    Clock.schedule_once(lambda dt: UI["root"] and UI["root"].refresh(), 0)


def refresh_proxy_win():  # the proxy test updates the list through show()
    show()


loop = asyncio.new_event_loop()
threading.Thread(target=loop.run_forever, daemon=True).start()


def ask(title, prompt, secret=False):
    """Ask the user from the background thread. Blocks until answered."""
    ev, box = threading.Event(), {}

    def build(dt):
        ti = TextInput(multiline=False, password=secret, size_hint_y=None, height=dp(44))
        lbl = Label(text=prompt, size_hint_y=None, height=dp(190))
        lbl.bind(size=lambda i, s: setattr(i, "text_size", s))
        ok = Button(text="OK")
        cancel = Button(text="Cancel")
        row = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(8))
        row.add_widget(cancel)
        row.add_widget(ok)
        content = BoxLayout(orientation="vertical", spacing=dp(8), padding=dp(8))
        for w in (lbl, ti, row):
            content.add_widget(w)
        pop = Popup(title=title, content=content, size_hint=(.94, None),
                    height=dp(390), auto_dismiss=False)

        def done(v):
            box["v"] = v
            pop.dismiss()
            ev.set()
        ok.bind(on_release=lambda *_: done(ti.text.strip()))
        cancel.bind(on_release=lambda *_: done(""))
        pop.open()
        ti.focus = True
    Clock.schedule_once(build, 0)
    ev.wait()
    return box.get("v", "")


def start(job):
    """Run one task at a time (two at once would lock the session files)."""
    if busy["on"]:
        log("Please wait, another task is running")
        return False
    busy["on"] = True

    async def wrapper():
        try:
            await job()
        except Exception as e:
            log(f"error: {e!r}")
        finally:
            busy["on"] = False
            show()
    asyncio.run_coroutine_threadsafe(wrapper(), loop)
    return True


def proxies_for(acc):
    """Proxies to try for this account, best first.

    Tested proxies with good ping come first (accounts are spread across them),
    then untested ones, then slow ones. Failed proxies are used only if nothing
    else is left.
    """
    own = (acc.get("proxy") or "").strip()
    if own:
        return [own]
    pool = [p.strip() for p in cfg["proxies"] if p.strip()]
    if not pool:
        return [""]
    stats = cfg.get("proxy_stats", {})

    def ms(p):
        return stats[p]["ms"]
    good = sorted((p for p in pool if p in stats and stats[p]["ok"] and ms(p) <= GOOD_MS), key=ms)
    slow = sorted((p for p in pool if p in stats and stats[p]["ok"] and ms(p) > GOOD_MS), key=ms)
    untested = [p for p in pool if p not in stats]
    failed = [p for p in pool if p in stats and not stats[p]["ok"]]
    try:
        i = cfg["accounts"].index(acc)
    except ValueError:
        i = 0

    def rotate(lst):
        k = i % len(lst) if lst else 0
        return lst[k:] + lst[:k]
    order = rotate(good) + rotate(untested) + slow
    return order or failed


def find_account(name):
    return next((a for a in cfg["accounts"] if a["name"] == name), None)



# ---------- proxies ----------
def tele_proxy(p):
    """Return (proxy, connection_class) for Telethon."""
    p = (p or "").strip()
    if not p:
        return None, connection.ConnectionTcpFull
    low = p.lower()
    if low.startswith(("https://t.me/proxy", "http://t.me/proxy", "tg://proxy")):
        q = parse_qs(urlparse(p).query)
        try:
            host, port, secret = q["server"][0], int(q["port"][0]), q["secret"][0]
        except (KeyError, IndexError, ValueError):
            raise ValueError("The Telegram proxy link is incomplete.")
        secret = unquote(secret)
        try:
            bytes.fromhex(secret)
        except ValueError:  # base64 form
            secret = base64.urlsafe_b64decode(secret + "=" * (-len(secret) % 4)).hex()
        if secret.lower().startswith("ee"):
            raise ValueError("FakeTLS proxy (ee...) is not supported. Use another proxy.")
        if secret.lower().startswith("dd") and len(secret) == 34:
            secret = secret[2:]
        return (host, port, secret), connection.ConnectionTcpMTProxyRandomizedIntermediate
    u = urlparse(p)
    kind = {"socks5": socks.SOCKS5, "socks4": socks.SOCKS4, "http": socks.HTTP}.get(u.scheme)
    if kind is None or not u.hostname or not u.port:
        raise ValueError("Unknown proxy format.")
    return ((kind, u.hostname, u.port, True, u.username, u.password),
            connection.ConnectionTcpFull)


def web_routes(p):
    p = (p or "").strip()
    # a Telegram (MTProto) link can never be used for the website
    if p.startswith(("socks5://", "socks4://", "http://")) and "t.me/" not in p:
        return (p.replace("socks5://", "socks5h://"),)
    return WEB_ROUTES


# ---------- telegram ----------
def make_client(acc, proxy):
    px, conn = tele_proxy(proxy)
    return TelegramClient(os.path.join(SESSIONS, acc["name"]), int(cfg["api_id"]),
                          cfg["api_hash"], proxy=px, connection=conn,
                          connection_retries=2, retry_delay=2, timeout=20)


def normalize_phone(p):
    """+964 0770 123 4567 / 00964... / Persian digits -> +9647701234567"""
    p = (p or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    p = re.sub(r"[\s\-().]", "", p)
    if p.startswith("00"):
        p = "+" + p[2:]
    for cc in ("964", "98"):  # a 0 right after the country code is wrong
        if p.startswith("+" + cc + "0"):
            p = "+" + cc + p[len(cc) + 2:]
    return p


def code_way(t):
    """Plain words for the way Telegram delivers the login code."""
    name = type(t).__name__ if t is not None else ""
    ways = {
        "SentCodeTypeApp": "the Telegram APP: open the chat named 'Telegram' on another phone "
                           "or computer where this account is already logged in",
        "CodeTypeApp": "the Telegram app",
        "SentCodeTypeSms": "an SMS text message to the phone number",
        "CodeTypeSms": "an SMS text message",
        "SentCodeTypeCall": "a phone call (a voice reads the code)",
        "CodeTypeCall": "a phone call",
        "SentCodeTypeFlashCall": "a flash call (the code is the last digits of the caller's number)",
        "CodeTypeFlashCall": "a flash call",
        "SentCodeTypeMissedCall": "a missed call (the code is the last digits of the caller's number)",
        "CodeTypeMissedCall": "a missed call",
        "SentCodeTypeEmailCode": "an e-mail",
    }
    return ways.get(name, name or "unknown way")


async def login(acc):
    last = None
    phone = normalize_phone(acc["phone"])
    if phone != acc["phone"]:
        log(f"[{acc['name']}] phone fixed: {acc['phone']} -> {phone}")
        acc["phone"] = phone
        save_cfg()
    for px in proxies_for(acc):
        client = make_client(acc, px)
        try:
            await client.connect()
        except Exception as e:
            last = e
            log(f"[{acc['name']}] could not connect through one proxy: {e}")
            try:
                await client.disconnect()
            except Exception:
                pass
            continue
        try:
            if await client.is_user_authorized():
                return
            try:
                sent = await client.send_code_request(phone)
            except PhoneNumberInvalidError:
                raise RuntimeError(f"Telegram says {phone} is not a valid number. Check the country "
                                   "code, e.g. +964 7701234567 (no 0 after the country code).")
            except PhoneNumberBannedError:
                raise RuntimeError("Telegram has banned this phone number.")
            except PhoneNumberFloodError:
                raise RuntimeError("Too many code requests for this number. Wait a few hours.")
            except ApiIdInvalidError:
                raise RuntimeError("The api_id / api_hash are wrong. Use the API keys button.")
            log(f"[{acc['name']}] code requested; Telegram sent it by: {code_way(sent.type)}")
            resends = wrong = 0
            while True:
                more = ""
                if getattr(sent, "next_type", None) is not None and resends < 3:
                    more = (f"\nNothing arrived? Type  r  to get it another way "
                            f"({code_way(sent.next_type)}). Telegram may make you wait a minute or two.")
                code = await asyncio.to_thread(
                    ask, "Login", f"{acc['name']} ({phone})\nThe code was sent by:\n{code_way(sent.type)}"
                                  f"{more}\n\nType the code:")
                if not code:
                    raise RuntimeError("login cancelled")
                if code.lower() in ("r", "resend", "sms") and more:
                    try:
                        sent = await client(ResendCodeRequest(phone, sent.phone_code_hash))
                        resends += 1
                        log(f"[{acc['name']}] code sent again, now by: {code_way(sent.type)}")
                    except Exception as e:
                        log(f"[{acc['name']}] could not send the code another way yet: {e}")
                    continue
                try:
                    await client.sign_in(phone, code, phone_code_hash=sent.phone_code_hash)
                    break
                except SessionPasswordNeededError:
                    pw = await asyncio.to_thread(ask, "Login", f"2-step password for {acc['name']}:", True)
                    if not pw:
                        raise RuntimeError("login cancelled")
                    await client.sign_in(password=pw)
                    break
                except PhoneCodeInvalidError:
                    wrong += 1
                    log(f"[{acc['name']}] wrong code ({wrong}/3)")
                    if wrong >= 3:
                        raise RuntimeError("The code was wrong 3 times. Press Login to start again.")
                except PhoneCodeExpiredError:
                    raise RuntimeError("The code expired. Press Login to get a new one.")
            return
        finally:
            await client.disconnect()
    raise last or RuntimeError("No proxy is available")


async def get_init_data(acc, proxy):
    client = make_client(acc, proxy)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise NotLoggedIn("not logged in - press Login")
        bot = await client.get_input_entity(BOT)
        wv = await client(RequestWebViewRequest(
            peer=bot, bot=bot, platform="android", from_bot_menu=False, url=APP_URL))
        data = parse_qs(urlparse(wv.url).fragment).get("tgWebAppData")
        if not data:
            raise RuntimeError("Telegram did not return a mini-app token")
        return data[0]
    finally:
        await client.disconnect()


# ---------- epic gift api ----------
def _json(r):
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    try:
        return r.json()
    except ValueError:
        raise RuntimeError("The site did not return data (maybe a block page)")


def spin(init_data, proxy):
    headers = {
        "accept": "application/json, text/plain, */*",
        "authorization": "tma " + init_data,
        "origin": "https://epicgift.app",
        "referer": "https://epicgift.app/",
        "user-agent": UA,
        "x-user-language": "en",
        "x-client-info": json.dumps({"platform": "web", "platformVersion": "9.6",
                                     "appVersion": "1.0", "deviceType": "unknown"}),
    }
    for route in web_routes(proxy):
        s = requests.Session()
        s.headers.update(headers)
        if route:
            s.proxies = {"http": route, "https": route}
        try:
            r = s.get(API + "/daily-availability", timeout=20)
        except requests.RequestException as e:
            log(f"site route [{route or 'direct'}] failed: {type(e).__name__}")
            continue
        st = _json(r)
        if not st.get("available"):
            return None, st.get("nextAvailableAt")
        # never repeated automatically: the box may already be open on the server
        return _json(s.post(API + "/unbox-daily", timeout=30)), None
    raise RuntimeError("Cannot reach epicgift.app. A socks5:// or http:// proxy is needed.")


# ---------- shared proxy pool ----------
PROXY_RE = re.compile(
    r"(?:https?://t\.me/proxy\?|tg://proxy\?|socks5://|socks4://|http://)[^\s<>\"']+", re.I)
MT_CONN = connection.ConnectionTcpMTProxyRandomizedIntermediate
proxy_win = {"win": None, "refresh": None}


def pool_list():
    return [p.strip() for p in cfg["proxies"] if p.strip()]


def proxy_key(p):
    """Same proxy written in different ways gives the same key."""
    try:
        px, conn = tele_proxy(p)
        return repr((px, conn.__name__))
    except Exception:
        return p.strip()


def proxy_info(p):
    """(type, host:port) for display. Never shows the secret."""
    try:
        px, conn = tele_proxy(p)
    except Exception:
        return "invalid", p.strip()[:30]
    if conn is MT_CONN:
        return "MTProto", f"{px[0]}:{px[1]}"
    kinds = {socks.SOCKS5: "socks5", socks.SOCKS4: "socks4", socks.HTTP: "http"}
    return kinds.get(px[0], "?"), f"{px[1]}:{px[2]}"


def migrate_proxies():
    """Old versions kept one proxy per account. Move them into the shared list."""
    keys = {proxy_key(p) for p in cfg["proxies"]}
    changed = False
    for a in cfg["accounts"]:
        p = (a.get("proxy") or "").strip()
        if not p:
            continue
        if not changed:
            try:
                shutil.copy(CONFIG, CONFIG + ".bak")
            except OSError:
                pass
        if proxy_key(p) not in keys:
            cfg["proxies"].append(p)
            keys.add(proxy_key(p))
        a["proxy"] = ""
        changed = True
    if changed:
        save_cfg()


def sort_pool():
    st = cfg["proxy_stats"]

    def key(p):
        s = st.get(p.strip())
        if not s:
            return (1, 0)
        return (0, s["ms"]) if s["ok"] else (2, 0)
    cfg["proxies"] = sorted(cfg["proxies"], key=key)


async def test_proxy(p, timeout=12):
    """Connect to Telegram through proxy p. Returns (ok, ping_ms, error)."""
    client = None
    try:
        px, conn = tele_proxy(p)
        client = TelegramClient(StringSession(), int(cfg["api_id"]), cfg["api_hash"],
                                proxy=px, connection=conn, connection_retries=0,
                                timeout=timeout)
        t0 = time.perf_counter()
        await asyncio.wait_for(client.connect(), timeout + 3)
        return True, int((time.perf_counter() - t0) * 1000), ""
    except Exception as e:
        return False, None, (str(e) or type(e).__name__)[:80]
    finally:
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), 5)
            except Exception:
                pass


async def test_pool(only=None):
    """Test the given proxies (default: all) and remember the results."""
    pool = [p.strip() for p in (only if only is not None else pool_list())]
    if not pool:
        return
    if not (cfg["api_id"] and cfg["api_hash"]):
        log("Enter the API keys first, then test the proxies")
        return
    log(f"Testing {len(pool)} prox{'y' if len(pool) == 1 else 'ies'}...")
    sem = asyncio.Semaphore(3)

    async def one(p):
        async with sem:
            ok, ms, err = await test_proxy(p)
        cfg["proxy_stats"][p] = {"ok": ok, "ms": ms, "err": err,
                                 "at": datetime.now().strftime("%H:%M"), "ts": time.time()}
        where = proxy_info(p)[1]
        log(f"proxy {where}: " + (f"OK, {ms} ms" if ok else f"failed ({err})"))
        refresh_proxy_win()
    await asyncio.gather(*(one(p) for p in pool))
    stats = cfg["proxy_stats"]
    good = sum(1 for p in pool if stats[p]["ok"] and stats[p]["ms"] <= GOOD_MS)
    slow = sum(1 for p in pool if stats[p]["ok"] and stats[p]["ms"] > GOOD_MS)
    log(f"Proxy test finished: {good} good, {slow} slow, {len(pool) - good - slow} failed")
    if only is None:
        sort_pool()
    save_cfg()
    refresh_proxy_win()


async def ensure_tested(max_age=1800):
    """Test proxies that were never tested or whose test is old."""
    now = time.time()
    st = cfg["proxy_stats"]
    stale = [p for p in pool_list() if p not in st or now - st[p].get("ts", 0) > max_age]
    if stale:
        await test_pool(stale)


migrate_proxies()



async def run_one(a):
    last_err = None
    for n, px in enumerate(proxies_for(a), 1):
        tag = f"proxy {proxy_info(px)[1]}" if px else "no proxy"
        try:
            log(f"[{a['name']}] 1/2 getting token ({tag})...")
            init = await get_init_data(a, px)
            log(f"[{a['name']}] token OK. 2/2 checking box...")
            res, nxt = await asyncio.to_thread(spin, init, px)
            break
        except (FloodWaitError, NotLoggedIn):
            raise
        except Exception as e:
            last_err = e
            log(f"[{a['name']}] {tag} failed: {e}")
    else:
        raise last_err
    if res is None:
        log(f"[{a['name']}] box not available, next: {nxt}")
        return f"not available (next: {nxt})"
    g = res.get("gift") or {}
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    a["last"] = {"gift": g.get("name") or res.get("message", "?"),
                 "price": g.get("price", ""),
                 "balance": res.get("newBalance", ""), "time": now}
    save_cfg()
    log(f"[{a['name']}] result: {a['last']['gift']}, balance {a['last']['balance']}")
    try:
        with open(LOG, "a", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow([now, a["name"], *list(a["last"].values())[:3]])
    except OSError:
        log("results.csv is open in another program; not saved there")
    return "done"



# ---------- tasks ----------
async def run_job(accs):
    if not (cfg["api_id"] and cfg["api_hash"]):
        log("Add an account first (the API keys are missing)")
        return
    log(f"Start: {len(accs)} account(s)")
    if pool_list():
        await test_pool()
    for i, a in enumerate(accs):
        n = a["name"]
        row_status[n] = "working..."
        show()
        try:
            row_status[n] = await run_one(a)
        except FloodWaitError as e:
            row_status[n] = f"Telegram says: wait {e.seconds} seconds"
            log(f"[{n}] {row_status[n]}")
        except Exception as e:  # one bad account must not stop the others
            row_status[n] = f"error: {e}"
            log(f"[{n}] error: {e!r}")
        show()
        if i < len(accs) - 1:
            wait = int(random.uniform(*DELAY))
            log(f"waiting {wait}s before the next account...")
            await asyncio.sleep(wait)
    log("Finished.")


async def login_job(acc):
    n = acc["name"]
    row_status[n] = "logging in..."
    show()
    try:
        await login(acc)
        acc["logged_in"] = True
        save_cfg()
        row_status[n] = "logged in"
        log(f"[{n}] logged in")
    except FloodWaitError as e:
        row_status[n] = f"Telegram says: wait {e.seconds} seconds"
        log(f"[{n}] {row_status[n]}")
    except Exception as e:
        row_status[n] = f"login error: {e}"
        log(f"[{n}] login error: {e!r}")


# ---------- screen ----------
try:  # keep the screen on while the app is open (Android only)
    from android.runnable import run_on_ui_thread
    from jnius import autoclass

    @run_on_ui_thread
    def keep_awake():
        act = autoclass("org.kivy.android.PythonActivity").mActivity
        lp = autoclass("android.view.WindowManager$LayoutParams")
        act.getWindow().addFlags(lp.FLAG_KEEP_SCREEN_ON)
except Exception:
    def keep_awake():
        pass


def left_label(text, height=dp(26)):
    lbl = Label(text=text, size_hint_y=None, height=height, halign="left", valign="middle")
    lbl.bind(size=lambda i, s: setattr(i, "text_size", s))
    return lbl


def notify(title, text):
    content = BoxLayout(orientation="vertical", spacing=dp(8), padding=dp(8))
    lbl = Label(text=text)
    lbl.bind(size=lambda i, s: setattr(i, "text_size", (s[0], None)))
    ok = Button(text="OK", size_hint_y=None, height=dp(48))
    content.add_widget(lbl)
    content.add_widget(ok)
    pop = Popup(title=title, content=content, size_hint=(.94, .5))
    ok.bind(on_release=lambda *_: pop.dismiss())
    pop.open()


def confirm(text, on_yes):
    content = BoxLayout(orientation="vertical", spacing=dp(8), padding=dp(8))
    lbl = Label(text=text)
    lbl.bind(size=lambda i, s: setattr(i, "text_size", (s[0], None)))
    row = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(8))
    no, yes = Button(text="No"), Button(text="Yes")
    row.add_widget(no)
    row.add_widget(yes)
    content.add_widget(lbl)
    content.add_widget(row)
    pop = Popup(title="Please confirm", content=content, size_hint=(.94, .4))
    no.bind(on_release=lambda *_: pop.dismiss())
    yes.bind(on_release=lambda *_: (pop.dismiss(), on_yes()))
    pop.open()


def form_popup(title, fields, on_ok):
    """fields: [(key, label, is_password)]. on_ok(values) returns an error text or None."""
    box = BoxLayout(orientation="vertical", spacing=dp(4), padding=dp(8))
    inputs = {}
    for key, label, pw in fields:
        box.add_widget(left_label(label))
        ti = TextInput(multiline=False, password=pw, size_hint_y=None, height=dp(44))
        inputs[key] = ti
        box.add_widget(ti)
    err = Label(text="", color=(1, .3, .3, 1), size_hint_y=None, height=dp(40))
    err.bind(size=lambda i, s: setattr(i, "text_size", (s[0], None)))
    box.add_widget(err)
    row = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(8))
    cancel, ok = Button(text="Cancel"), Button(text="OK")
    row.add_widget(cancel)
    row.add_widget(ok)
    box.add_widget(row)
    pop = Popup(title=title, content=box, size_hint=(.94, None),
                height=dp(190 + 76 * len(fields)), auto_dismiss=False)
    cancel.bind(on_release=lambda *_: pop.dismiss())

    def go(*_):
        e = on_ok({k: t.text.strip() for k, t in inputs.items()})
        if e:
            err.text = e
        else:
            pop.dismiss()
    ok.bind(on_release=go)
    pop.open()


class Main(BoxLayout):
    def __init__(self, **kw):
        super().__init__(orientation="vertical", padding=dp(8), spacing=dp(6), **kw)
        self.rows = []
        self.add_widget(Label(text="Epic Gift Boxes", size_hint_y=None, height=dp(36),
                              font_size="20sp", bold=True))
        big = Button(text="Open all boxes", size_hint_y=None, height=dp(64),
                     font_size="20sp", background_color=(.2, .65, .3, 1))
        big.bind(on_release=lambda *_: self.run(False))
        self.add_widget(big)
        row = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(6))
        for text, fn in (("Open selected", lambda: self.run(True)),
                         ("Add account", self.add_account),
                         ("Proxies", self.proxies),
                         ("Delete", self.delete)):
            b = Button(text=text, font_size="13sp")
            b.bind(on_release=lambda *_, f=fn: f())
            row.add_widget(b)
        self.add_widget(row)
        self.add_widget(left_label("Accounts (tap to select):"))
        sv = ScrollView(size_hint_y=.45)
        self.list = BoxLayout(orientation="vertical", size_hint_y=None, spacing=dp(4))
        self.list.bind(minimum_height=self.list.setter("height"))
        sv.add_widget(self.list)
        self.add_widget(sv)
        self.add_widget(left_label("Log:"))
        self.log_sv = ScrollView(size_hint_y=.35)
        self.log_lbl = Label(text="", size_hint_y=None, halign="left", valign="top")
        self.log_lbl.bind(width=lambda i, w: setattr(i, "text_size", (w, None)))
        self.log_lbl.bind(texture_size=lambda i, s: setattr(i, "height", s[1]))
        self.log_sv.add_widget(self.log_lbl)
        self.add_widget(self.log_sv)
        self.lines = []

    def add_log(self, line):
        self.lines = (self.lines + [line])[-150:]
        self.log_lbl.text = "\n".join(self.lines)
        Clock.schedule_once(lambda dt: setattr(self.log_sv, "scroll_y", 0), 0.05)

    def refresh(self):
        keep = {b.acc_name for b in self.rows if b.state == "down"}
        self.list.clear_widgets()
        self.rows = []
        for a in cfg["accounts"]:
            last = a.get("last", {})
            st = row_status.get(a["name"]) or ("logged in" if a.get("logged_in") else "not logged in")
            text = f"{a['name']}   -   {st}"
            if last.get("gift"):
                text += f"\nLast: {last['gift']} | {last.get('balance', '')} | {last.get('time', '')}"
            b = ToggleButton(text=text, size_hint_y=None, height=dp(66), halign="left",
                             valign="middle", font_size="14sp")
            b.bind(size=lambda i, s: setattr(i, "text_size", (s[0] - dp(16), None)))
            b.acc_name = a["name"]
            b.state = "down" if a["name"] in keep else "normal"
            self.list.add_widget(b)
            self.rows.append(b)

    def selected(self):
        names = {b.acc_name for b in self.rows if b.state == "down"}
        return [a for a in cfg["accounts"] if a["name"] in names]

    def run(self, selected_only):
        accs = self.selected() if selected_only else list(cfg["accounts"])
        if not accs:
            notify("Nothing to run", "Tap an account first." if selected_only
                   else "Add an account first.")
            return
        start(lambda: run_job(accs))

    def add_account(self):
        fields = []
        if not (cfg["api_id"] and cfg["api_hash"]):
            fields += [("api_id", "api_id (numbers, from my.telegram.org)", False),
                       ("api_hash", "api_hash", False)]
        fields += [("name", "Name (English letters or numbers)", False),
                   ("phone", "Phone with country code, e.g. +98912...", False)]

        def ok(v):
            if "api_id" in v:
                if not v["api_id"].isdigit() or not v["api_hash"]:
                    return "api_id must be numbers and api_hash must not be empty"
            name, phone = v["name"], normalize_phone(v["phone"])
            if not re.fullmatch(r"[\w\-]+", name):
                return "Name: use English letters, numbers, - or _"
            if any(a["name"].lower() == name.lower() for a in cfg["accounts"]):
                return "Another account already has this name"
            if not re.fullmatch(r"\+\d{8,15}", phone):
                return "Phone must look like +9647701234567 (+ and the country code)"
            if busy["on"]:
                return "Please wait, another task is running"
            if "api_id" in v:
                cfg["api_id"], cfg["api_hash"] = v["api_id"], v["api_hash"]
            acc = {"name": name, "phone": phone, "proxy": "", "logged_in": False}
            cfg["accounts"].append(acc)
            save_cfg()
            show()
            start(lambda: login_job(acc))
            return None
        form_popup("Add account", fields, ok)

    def delete(self):
        accs = self.selected()
        if not accs:
            notify("Delete", "Tap an account first.")
            return
        if busy["on"]:
            log("Please wait, another task is running")
            return

        def yes():
            for a in accs:
                cfg["accounts"].remove(a)
                row_status.pop(a["name"], None)
                for ext in (".session", ".session-journal"):
                    try:
                        os.remove(os.path.join(SESSIONS, a["name"] + ext))
                    except OSError:
                        pass
            save_cfg()
            show()
            log("Deleted: " + ", ".join(a["name"] for a in accs))
        confirm(f"Delete {len(accs)} account(s) and their saved login?", yes)

    def proxies(self):
        box = BoxLayout(orientation="vertical", spacing=dp(6), padding=dp(8))
        box.add_widget(left_label("Paste Telegram proxy links, one per line:", dp(28)))
        ti = TextInput(text="\n".join(cfg["proxies"]), multiline=True)
        box.add_widget(ti)
        info = Label(text="Proxies are shared by all accounts. 'Save + test' measures the "
                          "ping of each one; the best ones are used first.",
                     size_hint_y=None, height=dp(56), font_size="12sp")
        info.bind(size=lambda i, s: setattr(i, "text_size", (s[0], None)))
        box.add_widget(info)
        row = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(6))
        cancel, save, test = Button(text="Cancel"), Button(text="Save"), Button(text="Save + test")
        for b in (cancel, save, test):
            row.add_widget(b)
        box.add_widget(row)
        pop = Popup(title="Proxies", content=box, size_hint=(.96, .85))

        def do_save():
            found = PROXY_RE.findall(ti.text.replace("&amp;", "&"))
            good, seen, bad = [], set(), 0
            for p in found:
                p = p.strip().rstrip(".,;)")
                try:
                    tele_proxy(p)
                except Exception:
                    bad += 1
                    continue
                k = proxy_key(p)
                if k not in seen:
                    seen.add(k)
                    good.append(p)
            cfg["proxies"] = good
            save_cfg()
            log(f"{len(good)} prox{'y' if len(good) == 1 else 'ies'} saved"
                + (f", {bad} not usable" if bad else ""))
            return good

        def go_save(*_):
            do_save()
            pop.dismiss()

        def go_test(*_):
            good = do_save()
            pop.dismiss()
            if good:
                async def job():
                    await test_pool()
                start(job)
        cancel.bind(on_release=lambda *_: pop.dismiss())
        save.bind(on_release=go_save)
        test.bind(on_release=go_test)
        pop.open()


class EpicApp(App):
    title = "Epic Gift Boxes"

    def build(self):
        Window.softinput_mode = "below_target"
        root = Main()
        UI["root"] = root
        root.refresh()
        log("Ready. Add your accounts, then tap 'Open all boxes'.")
        keep_awake()
        return root

    def on_pause(self):
        return True  # keep running if the phone is locked for a moment


if __name__ == "__main__":
    EpicApp().run()
