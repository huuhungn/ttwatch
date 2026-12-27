"""Fetch TikTok data with a real browser (Playwright sync API, run in a dedicated thread).

TikTok blocks headless mode when loading the video list, so the browser always runs with a window;
the "hidden" mode just moves the window off screen.
"""
import json
import os
import queue
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request

from playwright.sync_api import sync_playwright

import db
import insights
import pacing
import updater
from paths import APP_NAME, PROFILE_DIR

USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{2,24}$")
URL_USER_RE = re.compile(r"tiktok\.com/@([A-Za-z0-9._]{2,24})", re.I)
SHORT_URL_RE = re.compile(r"(?:vt|vm)\.tiktok\.com/\w+|tiktok\.com/t/\w+", re.I)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"





# --- Input tolerant of pasted text, retries for transient errors, reads that survive navigation ---
ZERO_WIDTH_RE = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")
WRAP_OPEN = "([{<\"'\u201c\u2018\u00ab"
WRAP_CLOSE = ")]}>\"'\u201d\u2019\u00bb"
TRAILING_PUNCT = "!?:\u2026"
CAPTCHA_UNSOLVED = ("Bị captcha – chưa giải được. Quét lại để tool hiện cửa sổ trình duyệt cho bạn giải "
                    "(hoặc bật 'Hiện cửa sổ trình duyệt' trong Cài đặt)")
CAPTCHA_ANY = "#captcha-container, .captcha_verify_container, [class*='captcha']"
# What the user can see of it. TikTok marks <body> with a captcha class too, and a container without a size can hold a
# puzzle that has one, so the page itself does not count and the contents do.
_CAPTCHA_BOX = f":is({CAPTCHA_ANY}):not(html, body)"
CAPTCHA_VISIBLE = f"{_CAPTCHA_BOX}, {_CAPTCHA_BOX} * >> visible=true"
# Transient errors (slow network, TikTok navigating away, browser closed) are retried after
# the delays in Scraper.RETRY_DELAYS; permanent errors are reported immediately.
BROWSER_GONE = ("target page, context or browser has been closed", "target crashed")
TRANSIENT_MARKERS = (
    "timeout",
    "timed out",
    "execution context was destroyed",
    "net::err_",
    *BROWSER_GONE,
)
# No sign of life from the running job for this long (seconds) and the page warns that the scan may be stuck;
# soon after, _free_stuck_scan closes the browser.
# Every wait inside a job is shorter (browser start 90 s, page load 60 s, captcha steps 2 s, retry pauses 15 s) or reports in as it goes.
STALL_AFTER = 120


def duration_text(seconds):
    """'45 giây', '3 phút 20 giây', '12 phút'; the page formats the same way."""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} giây"
    minutes, rest = divmod(seconds, 60)
    return f"{minutes} phút {rest} giây" if minutes < 10 and rest else f"{minutes} phút"


DB_ERRORS = (sqlite3.Error, OSError)   # OSError: the data folder is gone, e.g. an unplugged drive


class CaptchaSolved(Exception):
    """The user just solved a captcha mid-scan: rescan the channel from the start with the verified session."""


class ProfileBusyError(RuntimeError):
    """The browser profile is held by another process: retrying right away would not help."""


def _first_line(exc):
    lines = str(exc).strip().splitlines()
    return lines[0] if lines else type(exc).__name__


def _notify_tray_text(text, title="Cảnh báo kênh TikTok"):
    """Show a tray balloon if the tray is running (tray is not imported here, to avoid pulling in pystray)."""
    tray = sys.modules.get("tray")
    if text and tray is not None:
        tray.notify(text, title)


def _notify_tray(alerts):
    _notify_tray_text("\n".join(a["text"] for a in alerts[:3]) if alerts else "")


def _is_transient(exc):
    if isinstance(exc, ProfileBusyError):
        return False
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in text for marker in TRANSIENT_MARKERS)


def _own_browsers():
    """Process ids of the browser that uses the tool's own profile, and of no other."""
    if sys.platform != "win32":
        return []
    # The path must end where the profile's does: another folder's name may start the same ("browser_data - Copy").
    script = ("$own = '--user-data-dir=\"?' + [regex]::Escape($env:TTWATCH_PROFILE) + '[\\\\/]?(\"|\\s+--|\\s*$)'; "
              "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' or Name='chrome.exe' or Name='chrome-headless-shell.exe'\" | "
              "Where-Object { $_.CommandLine -match $own } | ForEach-Object { $_.ProcessId }")
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}   # PowerShell 7's modules break Windows PowerShell
    # On an overloaded PC the list of processes alone has taken most of a minute.
    done = subprocess.run([updater._powershell() or "powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          timeout=180, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                          env={**env, "TTWATCH_PROFILE": str(PROFILE_DIR)}, creationflags=subprocess.CREATE_NO_WINDOW)
    pids = [int(line) for line in done.stdout.split()]
    if not pids:
        print(f"Không tìm thấy trình duyệt của tool để đóng. {done.stderr.strip()}")
    return pids


def _evaluate_after_navigation(page, script):
    """Run JS; if TikTok navigates away midway, wait for the new page and return None.

    Calling page.evaluate directly would turn "Execution context was destroyed" into a channel error;
    returning None lets the outer loop retry on its own.
    """
    try:
        return page.evaluate(script)
    except Exception as exc:
        text = str(exc)
        if "Execution context was destroyed" not in text and "navigat" not in text.lower():
            raise
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    return None


def _clean_token(tok):
    """Strip paste noise: zero-width characters, full-width @, surrounding brackets/quotes, trailing punctuation."""
    tok = ZERO_WIDTH_RE.sub("", tok).replace("\uff20", "@")
    tok = tok.lstrip(WRAP_OPEN)
    if tok.startswith("@") or "tiktok.com" in tok.lower():
        return tok.rstrip(WRAP_CLOSE + TRAILING_PUNCT)
    return tok.rstrip(WRAP_CLOSE)


def resolve_short_url(url):
    if not url.startswith("http"):
        url = "https://" + url
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            final = r.geturl()
    except Exception:
        return None
    m = URL_USER_RE.search(final)
    return m.group(1) if m else None


def parse_input(text):
    """Split text into a list of usernames. Returns (usernames, invalid_tokens)."""
    tokens = re.split(r"[\s,;]+", (text or "").strip())
    found, invalid = [], []
    seen = set()
    for raw in tokens:
        if not raw:
            continue
        tok = _clean_token(raw)
        m = URL_USER_RE.search(tok)
        if m:
            username = m.group(1).lower()
        elif SHORT_URL_RE.search(tok) or "tiktok.com" in tok.lower():
            username = resolve_short_url(tok)
            if not username:
                invalid.append(raw)
                continue
            username = username.lower()
        else:
            username = tok.lstrip("@").lower()
            if not USERNAME_RE.match(username):
                invalid.append(raw)
                continue
        if username not in seen:
            seen.add(username)
            found.append(username)
    return found, invalid


class Scraper:
    RETRY_DELAYS = (5, 15)
    CAPTCHA_WAIT_STEPS = 90        # x 2 s = wait up to 3 minutes for the user to solve the captcha
    CAPTCHA_COOLDOWN = 600         # after giving up, do not pop the window up again for 10 minutes
    _freed_at = float("-inf")        # when _free_stuck_scan last ended the browser (monotonic)
    batch: dict | None = None        # the run of queued jobs in progress: {"total", "done", "errors", "started"}
    last_batch: dict | None = None   # summary of the run that just ended, for the page: {"done", "errors", "seconds", "ended"}

    def __init__(self):
        self.jobs = queue.Queue()
        self.pending = {}
        self.current = None
        self.lock = threading.Lock()
        self._pw = None
        self._ctx = None
        self._ctx_visible = None
        self._captcha_gave_up = 0.0
        self.pacer = pacing.Pacer(pace=self._pace)
        self._unsaved = {}   # channel -> error message the database refused; written later by _save_errors
        self._flags = set()   # what TikTok did during the current job: pacing.CAPTCHA / pacing.BLOCKED
        threading.Thread(target=self._run, daemon=True).start()
        threading.Thread(target=self._auto_refresh_loop, daemon=True).start()

    @staticmethod
    def _pace():
        try:
            return db.get_setting("scan_pace", "normal")
        except DB_ERRORS:
            return "normal"   # the worker still has to pause between jobs

    def enqueue(self, usernames, job=None):
        """job: {"mode": "quick"} = channel info + latest videos,
        {"mode": "scan", "limit": N, "since": ts, "until": ts} = scroll the channel to collect videos
        (limit/since/until = 0 means unlimited; all three 0 = full scan),
        {"mode": "videos", "ids": [...]} = refresh the stats of specific videos."""
        job = normalize_job(job)
        added = 0
        with self.lock:
            running = self.current["username"] if self.current else None
            for u in usernames:
                key = u.lower()
                # Video jobs have their own queue slot (key#videos) so they do not overwrite a channel scan job.
                qkey = f"{key}#videos" if job["mode"] == "videos" else key
                prev = self.pending.get(qkey)
                new = job
                if job["mode"] == "videos" and prev:
                    new = {"mode": "videos", "ids": list(dict.fromkeys(prev["ids"] + job["ids"]))}
                # Identical job, or a quick job while one is already pending: do not queue another.
                elif prev == job or (prev is not None and job["mode"] == "quick"):
                    continue
                if prev is None:
                    if key != running:
                        db.set_status(key, "queued")   # first: when the database refuses, nothing is queued
                    self.jobs.put(qkey)
                    if self.batch is None:
                        self.batch = {"total": 0, "done": 0, "errors": 0, "started": time.time()}
                        self.last_batch = None
                    self.batch["total"] += 1
                self.pending[qkey] = new
                added += 1
        return added

    def status(self):
        with self.lock:
            now = time.time()
            current = dict(self.current) if self.current else None
            if current:
                mono = time.monotonic()
                idle = mono - current.get("beat", mono)
                current.update(elapsed=int(now - current["started"]), idle=int(idle), stalled=idle > STALL_AFTER)
            batch = None
            if self.batch:
                b = self.batch
                left = b["total"] - b["done"]
                # Wall-clock average of the jobs so far, pauses included; no guess from a single job.
                eta = int((now - b["started"]) / b["done"] * left) if b["done"] >= 2 and left > 0 else None
                batch = {"total": b["total"], "done": b["done"], "errors": b["errors"], "eta": eta}
            last = dict(self.last_batch, ago=int(now - self.last_batch["ended"])) if self.last_batch else None
            return {
                "queue": len(self.pending) + (1 if self.current else 0),
                "current": current,
                "pause": self.pacer.backing_off(),
                "batch": batch,
                "last": last}

    def _beat(self, step=None):
        """Report progress on the running job, so the page can tell a slow scan from a stuck one."""
        with self.lock:
            if self.current:
                self.current["beat"] = time.monotonic()   # not the clock, which can be set
                if step:
                    self.current["step"] = step

    def _free_stuck_scan(self):
        """End the browser of a job that has stopped reporting in.

        Playwright's evaluate, count and mouse calls have no timeout: on a page that is busy, or leaving for one that
        never loads, they wait forever, and the queue with them. Without its browser the call fails with a transient
        error, so the job is tried again in a new one.
        """
        with self.lock:
            job = self.current
            beat = job and job["beat"]
            if not job or time.monotonic() - beat <= STALL_AFTER:
                return
        print("Trang TikTok không phản hồi, đóng trình duyệt của tool để thử lại.")
        pids = _own_browsers()
        with self.lock:
            if self.current is not job or job["beat"] != beat:
                return   # it went on by itself while the processes were listed
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGTERM)
                    self._freed_at = job["beat"] = time.monotonic()   # the retry gets its own full wait; if nothing ends, the page keeps warning
                except OSError:
                    pass   # already gone

    def _batch_job_done(self, failed):
        """Count a finished job (failed None: skipped, e.g. the channel was deleted); keep a summary when the queue drains."""
        summary = None
        with self.lock:
            b = self.batch
            if b is None:
                return
            if failed is None:
                b["total"] -= 1
            else:
                b["done"] += 1
                b["errors"] += int(failed)
            if self.pending or self.current:
                return
            self.batch = None
            if b["done"]:
                now = time.time()
                summary = self.last_batch = {"done": b["done"], "errors": b["errors"],
                                             "seconds": int(now - b["started"]), "ended": int(now)}
        # A lone clean job needs no ping: the person who started it is watching the page.
        if summary and (summary["done"] > 1 or summary["errors"]):
            self._announce(summary)

    @staticmethod
    def _announce(summary):
        try:
            cfg = db.get_settings()
            if insights.in_quiet_hours(time.localtime().tm_hour, cfg.get("quiet_start"), cfg.get("quiet_end")):
                return
            text = f"Quét xong {summary['done']} kênh"
            if summary["errors"]:
                text += f", {summary['errors']} kênh lỗi"
            _notify_tray_text(f"{text} (mất {duration_text(summary['seconds'])}).", APP_NAME)
        except Exception:
            traceback.print_exc()  # a failing notice must not stop the worker

    def skip_pause(self):
        """Let the queue go on right now instead of waiting out a pause."""
        self.pacer.skip()

    def _wait_turn(self):
        """Wait out the pacing gap or the trouble pause; the countdown ends early when the user skips it."""
        left = self.pacer.remaining()
        while left > 0:
            time.sleep(min(1.0, left))
            left -= 1.0
            if self.pacer.remaining() <= 0:
                break


    def _run(self):
        while True:
            qkey = self.jobs.get()
            self._wait_turn()
            key = qkey.split("#")[0]
            with self.lock:
                job = self.pending.pop(qkey, None)
                self._unsaved.pop(key, None)   # this job writes the status anew
            outcome = pacing.NEUTRAL
            failed = None   # skipped, e.g. the channel was deleted
            try:
                if job is not None and db.channel_exists(key):
                    with self.lock:
                        now = time.time()
                        self.current = {"username": key, "label": describe_job(job), "videos": 0,
                                        "total": len(job.get("ids", [])), "started": now, "beat": time.monotonic(),
                                        "step": "Đang mở trình duyệt"}
                    db.set_status(key, "running")
                    outcome = self._execute(key, job)
                    failed = outcome != pacing.OK
                    try:
                        # Read how it ended before the re-queue below overwrites the status.
                        failed = (db.get_channel(key) or {}).get("status") == "error"
                    except DB_ERRORS:
                        traceback.print_exc()   # the status itself is saved: only the count of the run is a guess
            except Exception as exc:
                # _execute reports scan errors itself; this is the database (disk full, locked). The queue must go on.
                failed = True
                with self.lock:
                    self._unsaved[key] = f"Lỗi: {exc}"
                traceback.print_exc()
            with self.lock:
                self.current = None
            self._save_errors()
            if failed is not None:
                self._requeued(key)
                self.pacer.after_job(job["mode"], outcome)
            self._batch_job_done(failed)

    def _waiting(self, key):
        return key in self.pending or f"{key}#videos" in self.pending

    def _requeued(self, key):
        """A new job was queued for this channel while it was running: put it back in the queued state."""
        with self.lock:
            if self._waiting(key):
                try:
                    db.set_status(key, "queued")
                except DB_ERRORS:
                    traceback.print_exc()   # only the label is stale; the job still runs

    def _save_errors(self):
        """Write the error messages the database refused; those it refuses again wait for the auto-refresh loop."""
        with self.lock:
            for key, message in list(self._unsaved.items()):
                if self._waiting(key):
                    continue   # shown as queued; that job drops the message
                try:
                    db.set_status(key, "error", message)
                except DB_ERRORS:
                    return
                del self._unsaved[key]

    def _execute(self, key, job):
        """Run one job; transient errors are retried, other errors are reported immediately.

        Returns how it went for the pacer: OK, CAPTCHA / BLOCKED when TikTok pushed back, NEUTRAL for an
        error that says nothing about TikTok's mood (channel gone, browser profile busy).
        """
        self._flags = set()
        attempts = len(self.RETRY_DELAYS) + 1
        for attempt in range(1, attempts + 1):
            try:
                if job["mode"] == "videos":
                    self._update_videos(key, job["ids"])
                else:
                    self._scrape(key, job)
                ch = db.get_channel(key)
                if ch and ch["status"] == "done":
                    db.record_scan(key, describe_job(job))
                    try:
                        _notify_tray(insights.check_alerts(key))
                    except Exception:
                        traceback.print_exc()  # a failing alert must not fail the scan
                return self._outcome(ch)
            except CaptchaSolved:
                if attempt < attempts:
                    db.set_status(key, "running", "Đã giải captcha, đang quét lại kênh")
                    continue
                db.set_status(key, "error", "Đã giải captcha nhưng chưa quét xong – hãy quét lại kênh")
                return pacing.CAPTCHA
            except Exception as e:
                traceback.print_exc()
                self._close_browser()
                # A browser the tool has just ended can hold its profile for half a minute more on a busy PC.
                leaving = isinstance(e, ProfileBusyError) and time.monotonic() - self._freed_at < STALL_AFTER
                if attempt < attempts and (leaving or _is_transient(e)):
                    self._beat(f"Lỗi tạm thời, thử lại lần {attempt + 1}/{attempts}")
                    db.set_status(
                        key, "running",
                        f"Lỗi tạm thời, sẽ thử lại lần {attempt + 1}/{attempts}: {_first_line(e)}")
                    time.sleep(self.RETRY_DELAYS[attempt - 1])
                    continue
                suffix = f" (đã thử {attempt} lần)" if attempt > 1 else ""
                db.set_status(key, "error", f"Lỗi: {e}{suffix}")
                return pacing.BLOCKED if _is_transient(e) else pacing.NEUTRAL
        return pacing.NEUTRAL

    def _outcome(self, channel):
        if pacing.CAPTCHA in self._flags:
            return pacing.CAPTCHA
        if pacing.BLOCKED in self._flags:
            return pacing.BLOCKED
        return pacing.OK if channel and channel["status"] == "done" else pacing.NEUTRAL

    def _auto_refresh_loop(self):
        last = time.time()
        backup_check = time.monotonic() + 3600   # start-up has just checked; hourly, so a full disk is not hammered
        while True:
            slept = time.monotonic()
            time.sleep(30)
            try:
                if time.monotonic() - slept < 60:   # longer: the PC was asleep, so a running job had no chance to report in
                    self._free_stuck_scan()
                else:
                    self._beat()
                self._save_errors()
                if time.monotonic() >= backup_check:
                    backup_check = time.monotonic() + 3600
                    db.backup_if_due()
                minutes = int(db.get_setting("auto_refresh_minutes", "0") or 0)
                if minutes <= 0:
                    last = time.time()
                    continue
                if time.time() - last >= minutes * 60:
                    cfg = db.get_settings()
                    if insights.in_quiet_hours(time.localtime().tm_hour, cfg.get("quiet_start"), cfg.get("quiet_end")):
                        continue  # keep the timestamp: once quiet hours end it runs on the next check
                    names = db.all_usernames()
                    before, last = last, time.time()
                    try:
                        self.enqueue(names, insights.auto_job(cfg.get("auto_refresh_mode")))
                    except DB_ERRORS:
                        if not self.pending:
                            last = before   # nothing queued: try again in 30 seconds, otherwise at the next interval
                        raise
            except Exception:
                traceback.print_exc()  # e.g. a full disk: try again at the next check


    def _browser(self):
        visible = db.get_setting("show_browser", "0") == "1"
        if self._ctx is not None and self._ctx_visible == visible:
            return self._ctx
        self._beat("Đang mở trình duyệt")
        self._close_browser()
        self._pw = sync_playwright().start()
        args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling",
            "--disable-features=CalculateNativeWinOcclusion",
        ]
        if not visible:
            args.append("--window-position=-32000,-32000")

        errors = []
        profile_busy = False
        for channel in ("msedge", "chrome", None):
            self._beat()   # every launch attempt can take its own while; the stall warning must not count them as one
            try:
                self._ctx = self._pw.chromium.launch_persistent_context(
                    str(PROFILE_DIR), channel=channel, headless=False, args=args, locale="vi-VN", timeout=90000,
                    viewport={"width": 1280, "height": 900})
                break
            except Exception as e:
                profile_busy = profile_busy or "existing browser session" in str(e) or "already in use" in str(e)
                errors.append(f"{channel or 'chromium'}: {str(e).splitlines()[0]}")
        else:
            self._close_browser()
            print("\n".join(errors))
            if any("timeout" in e.lower() for e in errors) and not profile_busy:
                raise RuntimeError("Trình duyệt mở quá lâu (timeout)")   # a busy PC, not a missing browser: tried again
            if profile_busy:
                raise ProfileBusyError(
                    f"Hồ sơ trình duyệt của tool đang bị một cửa sổ trình duyệt khác giữ ({PROFILE_DIR}). "
                    "Hãy tắt tool hoặc trình duyệt còn chạy với thư mục dữ liệu này rồi thử lại.")
            raise RuntimeError("Không mở được trình duyệt – hãy cài Microsoft Edge hoặc Google Chrome")
        self._ctx_visible = visible
        return self._ctx

    def _close_browser(self):
        try:
            if self._ctx:
                self._ctx.close()
        except Exception:
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._ctx = self._pw = None


    def _scrape(self, key, job):
        ctx = self._browser()
        page = ctx.new_page()
        responses = []
        page.on("response", lambda r: responses.append(r) if "/api/post/item_list" in r.url else None)
        try:
            self._beat("Đang mở trang kênh")
            page.goto(f"https://www.tiktok.com/@{key}", wait_until="domcontentloaded", timeout=60000)
            raw = None
            for _ in range(20):
                self._beat()
                raw = _evaluate_after_navigation(
                    page, "() => document.getElementById('__UNIVERSAL_DATA_FOR_REHYDRATION__')?.textContent")
                if raw:
                    break
                page.wait_for_timeout(500)
            if not raw:
                if self._has_captcha(page):
                    if self._wait_captcha_solved(page, key):
                        raise CaptchaSolved()
                    db.set_status(key, "error", CAPTCHA_UNSOLVED)
                else:
                    self._flags.add(pacing.BLOCKED)
                    db.set_status(key, "error", "Không đọc được trang kênh")
                return

            self._beat("Đang đọc thông tin kênh")
            scope = json.loads(raw).get("__DEFAULT_SCOPE__", {})
            detail = scope.get("webapp.user-detail", {})
            info = detail.get("userInfo") or {}
            user = info.get("user") or {}
            if not user.get("uniqueId"):
                code = detail.get("statusCode")
                msg = "Kênh không tồn tại hoặc bị khóa" if code in (10221, 10202) else f"Không lấy được kênh (mã {code})"
                db.set_status(key, "error", msg)
                return

            # The username now belongs to another account: its videos and numbers must not replace those of the first one.
            known = (db.get_channel(key) or {}).get("sec_uid")
            if known and user.get("secUid") and user["secUid"] != known:
                db.set_status(key, "error", "Tên này nay thuộc tài khoản TikTok khác – dữ liệu cũ được giữ nguyên. Nếu kênh cũ đã đổi tên: "
                                            "thêm tên mới và quét toàn bộ video trước khi xóa tên này. Muốn theo dõi chủ mới: xóa kênh này "
                                            "(mất cả lịch sử) rồi thêm lại")
                return

            stats = {**(info.get("stats") or {}), **{k: v for k, v in (info.get("statsV2") or {}).items() if v not in (None, "")}}
            bio_link = (user.get("bioLink") or {}).get("link") or ""
            db.save_channel_info(key, {
                "unique_id": user.get("uniqueId"),
                "nickname": user.get("nickname"),
                "avatar": user.get("avatarMedium") or user.get("avatarThumb"),
                "verified": 1 if user.get("verified") else 0,
                "private": 1 if user.get("privateAccount") else 0,
                "sec_uid": user.get("secUid") or known,
                "followers": _int(stats.get("followerCount")),
                "following": _int(stats.get("followingCount")),
                "likes": _int(stats.get("heartCount") or stats.get("heart")),
                "video_count": _int(stats.get("videoCount")),
                "bio": user.get("signature") or "",
                "bio_link": bio_link,
                "created_at": _int(user.get("createTime")) or None,
            })

            if user.get("privateAccount"):
                db.finish_scan(key, [], full=False)
                db.set_status(key, "done", "Tài khoản riêng tư – không xem được video")
                return

            limit, since, until = job.get("limit", 0), job.get("since", 0), job.get("until", 0)
            video_count = _int(stats.get("videoCount"))
            items, seen = [], set()
            done_responses = 0
            idle = 0
            has_more = True
            tail_time = None
            read, unread = set(), set()   # list pages (by cursor) received, and answered without a usable list
            last_empty = listed = False   # the last page had no videos; some page had

            def collect():
                nonlocal done_responses, has_more, tail_time, last_empty, listed
                new = 0
                while done_responses < len(responses):
                    r = responses[done_responses]
                    done_responses += 1
                    cursor = urllib.parse.parse_qs(urllib.parse.urlsplit(r.url).query).get("cursor", [""])[0]
                    try:
                        data = r.json()
                    except Exception:
                        data = None
                    # Only an answer without an error code and with an explicit hasMore says where the list ends.
                    if not isinstance(data, dict) or data.get("statusCode") or data.get("status_code") or "hasMore" not in data:
                        unread.add(cursor)
                        continue
                    read.add(cursor)
                    batch = data.get("itemList") or []
                    for it in batch:
                        if it.get("id") and it["id"] not in seen:
                            seen.add(it["id"])
                            items.append(it)
                            new += 1
                    if batch:
                        tail_time = _int(batch[-1].get("createTime"))
                    last_empty = not batch
                    listed = listed or bool(batch)
                    has_more = bool(data["hasMore"])
                with self.lock:
                    if self.current:
                        self.current["videos"] = len(items)
                        self.current["beat"] = time.monotonic()
                return new

            def enough():
                if limit and len(items) >= limit + MAX_PINNED:
                    return True
                return bool(since and tail_time and tail_time < since)

            def captcha_unsolved():
                if items or not self._has_captcha(page):
                    return False
                if self._wait_captcha_solved(page, key):
                    raise CaptchaSolved()
                db.set_status(key, "error", CAPTCHA_UNSOLVED)
                return True

            # Wait for the channel page to call the video-list API itself (up to 30 x 500 ms).
            self._beat("Đang chờ danh sách video")
            for _ in range(30):
                page.wait_for_timeout(500)
                collect()
                if items or (responses and not has_more):
                    break
            if captcha_unsolved():
                return
            if not items and video_count:
                self._flags.add(pacing.BLOCKED)   # TikTok answered with an empty list for a channel that has videos

            if job["mode"] == "scan":
                self._beat("Đang cuộn trang để lấy thêm video")
                while has_more and idle < 10 and not enough():
                    _evaluate_after_navigation(page, "() => window.scrollTo(0, document.body.scrollHeight)")
                    page.mouse.wheel(0, 3000)
                    page.wait_for_timeout(self.pacer.scroll_ms())
                    idle = 0 if collect() else idle + 1
                    if self._has_captcha(page) and not self._wait_captcha_solved(page, key):
                        page.wait_for_timeout(3000)
                if captcha_unsolved():   # it can also show up late
                    return

            videos = sorted((_video_row(it, key) for it in items), key=lambda v: v["create_time"], reverse=True)
            if job["mode"] == "scan":
                if since:
                    videos = [v for v in videos if v["create_time"] >= since]
                if until:
                    videos = [v for v in videos if v["create_time"] <= until]
                if limit:
                    videos = videos[:limit]
            is_full = job["mode"] == "scan" and not (limit or since or until)
            complete = not has_more and not unread - read and bool(items or not video_count)
            # An empty last page with videos still missing is a list cut short or a channel with hidden videos. Nothing tells
            # them apart, so vanished videos are only deleted when neither is possible: the count is known and reached.
            # No video at all deletes everything, so then every count TikTok sent must be 0 and the page must be free of captchas.
            if items:
                whole = not last_empty or bool(video_count) and len(items) >= video_count
            else:
                counts = {_int((info.get(k) or {}).get("videoCount"), None) for k in ("stats", "statsV2")} - {None}
                whole = last_empty and not listed and counts == {0} and not self._has_captcha(page, unsure=True)
            # Without the account id nobody knows whose list this is.
            full = is_full and complete and whole and bool(user.get("secUid") or not known)
            db.finish_scan(key, videos, full=full)

            if job["mode"] == "quick":
                note = ""
            elif not complete and not enough():
                self._flags.add(pacing.BLOCKED)
                note = f"{describe_job(job)}: mới lấy được {len(videos)} video – TikTok ngừng trả thêm, thử quét lại sau"
            elif full:
                note = ""
            else:
                note = f"{describe_job(job)}: {len(videos)} video"
            db.set_status(key, "done", note)
        finally:
            try:
                page.close()
            except Exception:
                pass


    def _update_videos(self, key, ids):
        ch = db.get_channel(key) or {}
        uid = ch.get("unique_id") or key

        page = self._browser().new_page()
        rows, missing = [], 0
        try:
            for n, vid in enumerate(ids, 1):
                self._beat(f"Đang mở video {n}/{len(ids)}")
                item = None
                try:
                    page.goto(f"https://www.tiktok.com/@{uid}/video/{vid}", wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    pass
                for _ in range(24):
                    self._beat()
                    try:
                        raw = page.evaluate(
                            "() => document.getElementById('__UNIVERSAL_DATA_FOR_REHYDRATION__')?.textContent")
                    except Exception:
                        raw = None
                    if raw:
                        item, status = _video_detail(raw)
                        if item or status:
                            break
                    page.wait_for_timeout(500)
                if item:
                    rows.append(_video_row(item, key))
                else:
                    missing += 1
                with self.lock:
                    if self.current:
                        self.current["videos"] = n
                if n < len(ids):
                    page.wait_for_timeout(self.pacer.page_ms())
        finally:
            try:
                page.close()
            except Exception:
                pass
        if len(ids) >= 3 and not rows:
            self._flags.add(pacing.BLOCKED)
        db.finish_scan(key, rows, full=False)
        note = f"Cập nhật view {len(rows)} video"
        if missing:
            note += f" – {missing} video không lấy được (đã xóa, bị ẩn hoặc bị chặn)"
        db.set_status(key, "done", note)

    def _window_to(self, page, onscreen):
        """Move the browser window on screen or park it off screen; False if the browser refuses."""
        try:
            cdp = page.context.new_cdp_session(page)
            try:
                win = cdp.send("Browser.getWindowForTarget")["windowId"]
                pos = {"left": 80, "top": 60} if onscreen else {"left": -32000, "top": -32000}
                cdp.send("Browser.setWindowBounds", {"windowId": win, "bounds": {**pos, "windowState": "normal"}})
            finally:
                cdp.detach()
            return True
        except Exception:
            return False

    def _wait_captcha_solved(self, page, key):
        """Show the window (if hidden), notify via the tray and wait for the user to solve the captcha. True if the captcha is gone.

        The verified session is kept in the browser profile, so it does not have to be solved again later.
        After giving up, wait CAPTCHA_COOLDOWN seconds before showing the window again (overnight
        auto-refresh must not keep popping the window up).
        """
        solved = self._ask_user_to_solve_captcha(page, key)
        if not solved:
            # A captcha the user solved says TikTok trusts the session again, so the rest of the scan is not
            # held back; only one left standing makes the pacer back off.
            self._flags.add(pacing.CAPTCHA)
        return solved

    def _ask_user_to_solve_captcha(self, page, key):
        if time.time() - self._captcha_gave_up < self.CAPTCHA_COOLDOWN:
            return False
        was_visible = bool(self._ctx_visible)
        if not was_visible and not self._window_to(page, True):
            return False
        try:
            page.bring_to_front()
        except Exception:
            pass
        msg = "TikTok yêu cầu xác minh: cửa sổ trình duyệt đã hiện, hãy giải captcha trong 3 phút (tool sẽ tự chạy tiếp)"
        db.set_status(key, "running", msg)
        _notify_tray_text(msg, "Cần giải captcha")
        self._beat("Đang chờ bạn giải captcha (tối đa 3 phút)")
        solved = False
        try:
            for _ in range(self.CAPTCHA_WAIT_STEPS):
                page.wait_for_timeout(2000)
                self._beat()
                if not self._has_captcha(page):
                    solved = True
                    break
        finally:
            if not was_visible:
                self._window_to(page, False)
        if not solved:
            self._captcha_gave_up = time.time()
        return solved

    @staticmethod
    def _has_captcha(page, unsure=False):
        """Is a captcha on screen? With `unsure`, also yes for a hidden one and for a page that cannot be asked."""
        try:
            return page.locator(CAPTCHA_ANY if unsure else CAPTCHA_VISIBLE).count() > 0
        except Exception as exc:
            if not unsure and any(m in str(exc).lower() for m in BROWSER_GONE):
                raise   # no answer at all: let the job be tried again
            return unsure


MAX_PINNED = 3


def normalize_job(job):
    job = job or {}
    if job.get("mode") == "quick":
        return {"mode": "quick"}
    if job.get("mode") == "videos":
        ids = [str(i) for i in (job.get("ids") or []) if str(i).isdigit()]
        return {"mode": "videos", "ids": list(dict.fromkeys(ids))}
    days = max(0, _int(job.get("days")))
    since, until = max(0, _int(job.get("since"))), max(0, _int(job.get("until")))
    if days:
        since, until = int(time.time()) - days * 86400, 0
    if since and until and since > until:
        since, until = until, since
    return {"mode": "scan", "limit": max(0, _int(job.get("limit"))), "days": days, "since": since, "until": until}


def describe_job(job):
    if job["mode"] == "quick":
        return "Cập nhật nhanh"
    if job["mode"] == "videos":
        return f"Cập nhật view {len(job['ids'])} video"
    fmt = lambda ts: time.strftime("%d/%m/%Y", time.localtime(ts))
    parts = []
    if job["limit"]:
        parts.append(f"{job['limit']} video gần nhất")
    if job["days"]:
        parts.append(f"{job['days']} ngày qua")
    elif job["since"] and job["until"]:
        parts.append(f"từ {fmt(job['since'])} đến {fmt(job['until'])}")
    elif job["since"]:
        parts.append(f"từ {fmt(job['since'])}")
    elif job["until"]:
        parts.append(f"đến {fmt(job['until'])}")
    return "Quét " + (", ".join(parts) if parts else "toàn bộ video")


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _video_detail(raw):
    try:
        detail = json.loads(raw).get("__DEFAULT_SCOPE__", {}).get("webapp.video-detail", {})
    except ValueError:
        return None, None
    item = (detail.get("itemInfo") or {}).get("itemStruct")
    return (item if item and item.get("id") else None), detail.get("statusCode")


def _video_row(it, username):
    st = {**(it.get("stats") or {}), **{k: v for k, v in (it.get("statsV2") or {}).items() if v not in (None, "")}}
    video = it.get("video") or {}
    return {
        "id": it["id"],
        "username": username,
        "author": (it.get("author") or {}).get("uniqueId") or "",
        "description": it.get("desc") or "",
        "create_time": _int(it.get("createTime")),
        "duration": _int(video.get("duration")),
        "cover": video.get("cover") or video.get("originCover") or "",
        "play": _int(st.get("playCount")),
        "digg": _int(st.get("diggCount")),
        "comment": _int(st.get("commentCount")),
        "share": _int(st.get("shareCount")),
        "collect": _int(st.get("collectCount")),
        "music": (it.get("music") or {}).get("title") or "",
        "is_ad": 1 if it.get("isAd") else 0,
    }
