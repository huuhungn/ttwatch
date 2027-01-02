"""UI tests in a real browser; TikTok is never called.

The app runs under uvicorn on a random port with sample DB data and a fake scraper (no background
threads, no browser). Skipped if the machine has no Chrome/Edge/Playwright Chromium.
Screenshots are saved to docs/screens/ for a quick look after each run.
"""
import json
import os
import signal
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from test_core import DATA, ROOT, _fresh_db, _make_scraper

SHOTS = ROOT / "docs" / "screens"
NOW = int(time.time())
DAY = 86400


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _seed(db):
    db.add_channels(["alpha", "beta", "gamma"])
    names = {"alpha": ("Alpha Studio", 12000), "beta": ("Beta Official", 800), "gamma": ("Gamma", 50)}
    with db._conn() as c:
        for key, (nick, followers) in names.items():
            c.execute(
                "UPDATE channels SET nickname=?, followers=?, likes=?, video_count=?, status='done', updated_at=?, "
                "unique_id=?, group_name=? WHERE username=?",
                (nick, followers, followers * 9, 6, NOW - 600, key.capitalize(), "Nhóm A" if key != "gamma" else "", key),
            )
        for i in range(30):
            for key, (_, followers) in names.items():
                grow = followers * (0.7 + 0.3 * i / 29) if key != "gamma" else followers
                c.execute(
                    "INSERT INTO snapshots(username, ts, followers, likes, video_count, total_views) VALUES(?,?,?,?,?,?)",
                    (key, NOW - (29 - i) * DAY, int(grow), int(grow) * 9, 6, int(grow) * 40),
                )
        for i in range(8):
            c.execute(
                "INSERT INTO videos(id, username, description, create_time, duration, cover, play, digg, comment, share,"
                " collect, music, is_ad, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,?)",
                (f"a{i}", "alpha", f"Video số {i} #{'mèo' if i % 2 else 'review'} #vlog", NOW - i * 3 * DAY - 3600 * (i % 5),
                 (8, 20, 45, 90, 200)[i % 5], "", 1000 * (i + 1) ** 2,
                 100 * (i + 1), 10, 5, 3, "nhạc", NOW),
            )
        c.execute("INSERT INTO alerts(username, kind, text, ts) VALUES('alpha','followers','@Alpha tăng 12.0% follow (1.000 → 1.120)',?)", (NOW - 300,))
        c.execute("INSERT INTO alerts(username, kind, text, ts, read) VALUES('beta','new_video','@Beta có 1 video mới: xin chào',?,1)", (NOW - 9000,))
        c.execute("INSERT INTO alerts(username, kind, text, ts) VALUES('alpha','viral','@Alpha có video đang nổi: Video số 7 — 64.000 view, gấp 3.1× trung vị',?)", (NOW - 120,))
    db.set_status("gamma", "error", "Kênh không tồn tại hoặc bị khóa")


class UiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise unittest.SkipTest("playwright is not installed")
        import app as appmod
        import uvicorn

        cls.db = _fresh_db("ui")
        _seed(cls.db)
        appmod.scraper = _make_scraper()
        port = _free_port()
        cls.server = uvicorn.Server(uvicorn.Config(appmod.app, host="127.0.0.1", port=port, log_level="warning"))
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()
        for _ in range(100):
            if cls.server.started:
                break
            time.sleep(0.05)
        cls.base = f"http://127.0.0.1:{port}"
        cls.pw = sync_playwright().start()
        cls.browser = None
        for channel in ("msedge", "chrome", None):
            try:
                cls.browser = cls.pw.chromium.launch(channel=channel)
                break
            except Exception:
                continue
        if cls.browser is None:
            cls.pw.stop()
            cls.server.should_exit = True
            raise unittest.SkipTest("no browser available for Playwright")
        SHOTS.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "browser", None):
            cls.browser.close()
            cls.pw.stop()
        if getattr(cls, "server", None):
            cls.server.should_exit = True
            cls.thread.join(timeout=5)

    def setUp(self):
        self.ctx = self.browser.new_context(viewport={"width": 1360, "height": 820}, locale="vi-VN")
        self.ctx.add_init_script("window.UNDO_MS = 600;")
        self.page = self.ctx.new_page()
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.on("console", lambda m: m.type == "error" and self.errors.append(m.text))

    def tearDown(self):
        self.ctx.close()
        self.assertEqual(self.errors, [])

    def shot(self, name):
        self.page.screenshot(path=str(SHOTS / f"{name}.png"))

    def open_home(self):
        self.page.goto(self.base + "/")
        self.page.wait_for_selector("#table tbody tr")

    def test_channels_table_trend_and_filters(self):
        p = self.page
        self.open_home()
        self.assertEqual(p.locator("#table tbody tr").count(), 3)
        p.wait_for_selector("#table svg.spark")
        self.assertGreaterEqual(p.locator("#table svg.spark").count(), 2)
        self.assertIn("Kênh không tồn tại", p.locator("#table tr.err, #table .badge.err").first.inner_text())
        p.fill("#search", "beta")
        self.assertEqual(p.locator("#table tbody tr").count(), 1)
        p.fill("#search", "")
        p.select_option("#groupFilter", "Nhóm A")
        self.assertEqual(p.locator("#table tbody tr").count(), 2)
        self.shot("channels")

    def test_each_channel_shows_its_state_trend_and_highlight(self):
        p = self.page
        self.open_home()
        p.wait_for_selector("#table svg.spark")
        row = lambda name: p.locator(f'#table tbody tr:has-text("{name}")')
        self.assertIn("Kênh không tồn tại", row("Gamma").locator(".col-username .mark.err").get_attribute("title"))
        self.assertIn("err", row("Gamma").get_attribute("class"))
        self.assertEqual(row("Alpha").locator(".col-username .mark").count(), 0)
        self.assertIn("+42,9%", row("Alpha").locator("td.col-trend").inner_text())
        self.assertIn("3 video trong 7 ngày", row("Alpha").locator("td.col-highlight").inner_text())
        self.assertIn("+240 follow", row("Beta").locator("td.col-highlight").inner_text())

    def test_trend_line_ignores_noise_and_shares_a_lead(self):
        p = self.page
        self.open_home()
        p.wait_for_selector("#table svg.spark")
        for values, cls in (([9100, 9098, 9103, 9097], "flat"), ([8400, 12000], "up"), ([100, 90], "down"), ([0, 0], "flat")):
            self.assertIn(f"spark {cls}", p.evaluate("(v) => Charts.spark(v)", values))
        first, second, third = p.evaluate("""() => {
            window.channelRows = ["one", "two", "three"].map((username) => ({ username, followers: 1000 }));
            sparks = { one: [1000, 1100], two: [2000, 2200], three: [1000, 1020] };
            return channelRows.map(highlight);
        }""")
        self.assertIn("Tăng nhanh nhất · +10%", first)
        self.assertIn("Tăng nhanh nhất · +10%", second)
        self.assertNotIn("Tăng nhanh nhất", third)
        self.assertIn("+20 follow gần đây", third)

    def test_highlight_makes_no_claim_from_old_numbers(self):
        p = self.page
        self.open_home()
        p.wait_for_selector("#table svg.spark")
        silent, unread, private, broken, healthy, slow = p.evaluate("""() => {
            const ago = (days) => Math.floor(Date.now() / 1000) - days * 86400;
            const row = (username, more) => ({ username, followers: 1000, status: "done", added_at: ago(60), updated_at: ago(0), ...more });
            window.channelRows = [
                row("silent", { last_post: ago(20) }),
                row("unread", { last_post: ago(20), updated_at: ago(20) }),
                row("private", { last_post: ago(20), private: 1 }),
                row("broken", { last_post: ago(20), status: "error" }),
                row("healthy"),
                row("slow"),
            ];
            sparks = { broken: [1000, 1400], healthy: [1000, 1120], slow: [1000, 1010] };
            return channelRows.map(highlight);
        }""")
        self.assertIn("20 ngày chưa đăng", silent)
        for html in (unread, private, broken):
            self.assertNotIn("chưa đăng", html)
        self.assertNotIn("Tăng nhanh nhất", broken)
        self.assertIn("+400 follow", broken)
        self.assertIn("Tăng nhanh nhất · +12%", healthy)
        self.assertNotIn("Tăng nhanh nhất", slow)

    def _drawing(self, selector):
        return self.page.evaluate(
            "s => { const c = getComputedStyle(document.querySelector(s), '::before');"
            " return c.content === 'none' ? '' : c.backgroundImage; }", selector)

    def test_empty_states_show_their_drawing_but_a_search_without_a_match_does_not(self):
        p = self.page
        self.open_home()
        p.fill("#search", "zzz")
        empty = p.locator("#table .empty")
        self.assertIn("Thử xóa ô tìm kiếm", empty.inner_text())
        self.assertEqual(self._drawing("#table .empty"), "")

        p.route("**/api/channels", lambda r: r.fulfill(json={"channels": [], "worker": {"queue": 0, "current": None}}))
        p.route("**/api/alerts*", lambda r: r.fulfill(json={"alerts": [], "unread": 0}))
        p.reload()
        p.wait_for_selector("#table .empty", state="visible")
        self.assertIn("Chưa có kênh nào", empty.inner_text())
        self.assertIn("empty-channels.svg", self._drawing("#table .empty"))
        p.click("#tab-alerts")
        p.wait_for_selector("#pane-alerts .none-yet")
        self.assertIn("empty-alerts.svg", self._drawing("#pane-alerts .panel > .none-yet"))
        for name in ("channels", "history", "alerts", "videos"):
            r = p.request.get(f"{self.base}/static/empty-{name}.svg")
            self.assertEqual((r.status, r.headers["content-type"]), (200, "image/svg+xml"))

    def test_a_number_that_changed_since_the_last_poll_glows(self):
        p = self.page
        changes = {}

        def channels(route):
            data = route.fetch().json()
            for c in data["channels"]:
                c.update(changes.get(c["username"], {}))
            route.fulfill(json=data)

        p.route("**/api/channels", channels)
        self.open_home()
        p.wait_for_selector("#table svg.spark")  # the sparklines redraw the rows once
        p.add_style_tag(content=".glow-up, .glow-down { animation-duration: 60s !important; }")  # ends when the test says so
        glowing = "[...document.querySelectorAll('.glow-up, .glow-down')].map(e => e.className.match(/col-\\w+|glow-\\w+/g).join(' ')).sort()"
        self.assertEqual(p.evaluate(glowing), [])
        changes.update({"alpha": {"followers": 12345}, "beta": {"likes": 1}, "gamma": {"followers": None}})
        p.evaluate("load()")
        p.wait_for_selector(".glow-up")
        self.assertEqual(p.evaluate(glowing), ["col-followers glow-up", "col-likes glow-down"])
        self.assertIn("12.345", p.locator(".glow-up").inner_text())
        animation = "getComputedStyle(document.querySelector('.glow-up')).animationName"
        self.assertEqual(p.evaluate(animation), "glow")
        p.emulate_media(reduced_motion="reduce")
        self.assertEqual(p.evaluate(animation), "none")
        p.emulate_media(reduced_motion="no-preference")
        # Once it has played, the same row must not glow again when the tab is hidden and shown.
        p.evaluate("window.glowRow = document.querySelector('.glow-up').closest('tr');"
                   " document.querySelectorAll('.glow-up, .glow-down').forEach(e => e.getAnimations().forEach(a => a.finish()))")
        p.wait_for_function("!document.querySelector('.glow-up, .glow-down')")
        self.assertTrue(p.evaluate("glowRow.isConnected"))
        changes["gamma"] = {"followers": 60}  # unknown before, so there is no change to show
        p.evaluate("load()")
        self.assertEqual(p.evaluate(glowing), [])
        p.click("#table th[data-key=followers]")
        self.assertEqual(p.evaluate(glowing), [])

    def test_overview_and_alerts_tabs(self):
        p = self.page
        self.open_home()
        p.click('.tab[data-tab="overview"]')
        p.wait_for_selector("#ovFollowers svg path.ln")
        self.assertIn("Kênh", p.locator("#pane-overview .cards").inner_text())
        self.assertIn("@Alpha", p.locator("#pane-overview").inner_text())
        self.assertTrue(p.url.endswith("#overview"))
        self.shot("overview")
        self.assertEqual(p.locator("#alertCount").inner_text(), "2")
        p.click('.tab[data-tab="alerts"]')
        p.wait_for_selector(".alert-item.unread")
        self.assertEqual(p.locator(".alert-item").count(), 3)
        self.assertEqual(p.locator(".alert-item").first.locator(".alert-ico").inner_text(), "★")
        self.assertEqual(p.locator(".alert-day").first.inner_text().strip().lower(), "hôm nay")
        self.shot("alerts")
        p.click('.alert-chips [data-kind="viral"]')
        self.assertEqual(p.locator(".alert-item").count(), 1)
        p.click('.alert-chips [data-kind=""]')
        self.assertEqual(p.locator(".alert-item").count(), 3)
        p.click("#alertsRead")
        p.wait_for_selector("#alertCount", state="hidden")
        p.keyboard.press("1")
        self.assertTrue(p.locator("#pane-channels").is_visible())

    def test_drawer_and_keyboard(self):
        p = self.page
        self.open_home()
        p.click('#table tbody tr:has-text("Alpha")')
        p.keyboard.press("Space")
        p.wait_for_selector("#drChart svg path.ln")
        p.wait_for_timeout(350)  # wait for the drawer to finish sliding in before taking the screenshot
        self.assertTrue(p.locator("#drawer.on").count())
        self.assertIn("View trung vị", p.locator("#drawer").inner_text())
        self.assertIn("#mèo", p.locator("#drawer").inner_text())
        self.assertIn("View trung vị theo thời lượng", p.locator("#drawer").inner_text())
        p.locator('#drawer h4:has-text("Hashtag hay dùng")').scroll_into_view_if_needed()
        self.shot("drawer-tags")
        p.evaluate("document.querySelector('#drawer').scrollTop = 0")
        self.assertGreater(p.locator("#drawer .heat-c").count(), 100)
        self.shot("drawer")
        p.click('#drawer [data-ddays="7"]')
        p.wait_for_selector("#drChart svg path.ln")
        p.keyboard.press("Escape")
        p.wait_for_function("!document.querySelector('#drawer').classList.contains('on')")

    def test_drawer_and_overview_compare_with_the_previous_period(self):
        p = self.page
        self.open_home()
        p.click('#table tbody tr:has-text("Alpha")')
        p.keyboard.press("Space")
        p.wait_for_selector("#drChart svg path.ln")
        p.click('#drawer [data-ddays="7"]')
        p.wait_for_selector('#drawer [data-ddays="7"].on')
        text = p.locator("#drawer .period").inner_text()
        for part in ("+869", "7 ngày trước đó", "Ngang kỳ trước"):
            self.assertIn(part, text)
        self.assertEqual(p.locator("#drawer .period .bar-row").count(), 2)
        self.assertEqual(p.evaluate("document.activeElement.dataset.ddays"), "7")   # the keyboard keeps its place
        p.keyboard.press("Escape")
        p.wait_for_function("!document.querySelector('#drawer').classList.contains('on')")
        p.click('.tab[data-tab="overview"]')
        p.wait_for_selector("#pane-overview .cards")
        self.assertIn("7 ngày trước", p.locator("#pane-overview .cards").inner_text())

        def gap(route):   # no scan around day 30: the older total is the start
            body = route.fetch().json()
            body["series"] = [{"ts": body["generated_at"] - d * 86400, "followers": f, "total_views": f}
                              for d, f in ((31, 1000), (10, 5000), (0, 5200))]
            route.fulfill(json=body)

        p.route("**/api/overview", gap)
        p.evaluate("renderOverview()")
        p.wait_for_function("document.querySelector('#pane-overview .chart-sum').textContent.includes('+4.200')")
        p.unroute("**/api/overview")

        def no_channels(route):
            body = route.fetch().json()
            body["totals"]["channels"] = 0
            route.fulfill(json=body)

        p.route("**/api/overview", no_channels)
        p.evaluate("renderOverview()")
        p.wait_for_selector("#pane-overview .overview-empty")
        self.assertEqual(p.locator("#pane-overview .cards").count(), 0)

    def test_delete_has_undo_and_really_deletes_otherwise(self):
        p = self.page
        self.open_home()
        p.click('#table tbody tr:has-text("Gamma")')
        p.keyboard.press("Delete")
        p.wait_for_function("document.querySelectorAll('#table tbody tr').length === 2")
        p.click(".toast .act")
        p.wait_for_function("document.querySelectorAll('#table tbody tr').length === 3")
        time.sleep(1.2)
        self.assertTrue(self.db.channel_exists("gamma"))
        p.click('#table tbody tr:has-text("Gamma")')
        p.keyboard.press("Delete")
        p.wait_for_function("document.querySelectorAll('#table tbody tr').length === 2")
        time.sleep(1.6)
        self.assertFalse(self.db.channel_exists("gamma"))
        self.db.add_channels(["gamma"])  # restore the data for the other tests
        self.db.set_status("gamma", "error", "Kênh không tồn tại hoặc bị khóa")

    def test_adding_a_channel_again_right_after_deleting_it_starts_over(self):
        p = self.page

        def slow(route):   # longer than what is left of the undo time
            time.sleep(0.9)
            route.continue_()

        p.route("**/api/channels/delete", slow)
        for way in ("add", "import"):
            with self.subTest(way):
                self.db.update_meta(["gamma"], note="before")
                self.open_home()
                p.click('#table tbody tr:has-text("Gamma")')
                p.keyboard.press("Delete")
                p.wait_for_function("document.querySelectorAll('#table tbody tr').length === 2")
                if way == "add":
                    p.fill("#input", "Gamma")
                    p.click("#btnAdd")
                else:
                    p.click("#btnImport")
                    p.fill("#importText", "username,group\n@Gamma,Again\n")
                    p.click("#importOk")
                p.wait_for_selector('.toast:has-text("Đã thêm 1 kênh")')
                time.sleep(1.2)   # the delayed delete must not take the new channel away
                channel = self.db.get_channel("gamma")
                self.assertTrue(channel)
                self.assertFalse(channel["note"])
                self.assertEqual(channel["group_name"] or "", "Again" if way == "import" else "")
        self.db.update_meta(["gamma"], group_name="")
        self.db.set_status("gamma", "error", "Kênh không tồn tại hoặc bị khóa")   # as the other tests expect it

    def test_palette_and_theme(self):
        p = self.page
        self.open_home()
        p.keyboard.press("Control+k")
        p.fill(".palette input", "beta")
        self.assertIn("Beta", p.locator(".palette li").first.inner_text())
        p.keyboard.press("Enter")
        p.wait_for_selector("#drChart svg")
        self.assertIn("@Beta", p.locator("#drawer .drawer-head").inner_text())
        p.keyboard.press("Escape")
        p.click("#btnSettings")
        p.select_option("#setTheme", "dark")
        p.check("#setDense")
        p.click("#setSave")
        self.assertEqual(p.evaluate("document.documentElement.dataset.theme"), "dark")
        self.assertTrue(p.evaluate("document.body.classList.contains('dense')"))
        p.reload()
        self.assertEqual(p.evaluate("document.documentElement.dataset.theme"), "dark")
        p.keyboard.press("?")
        self.assertTrue(p.locator("#dlgHelp").is_visible())
        self.shot("dark")

    def test_compare_dialog(self):
        p = self.page
        self.open_home()
        p.click('#table tbody tr:has-text("Alpha")')
        p.click('#table tbody tr:has-text("Beta")', modifiers=["Control"])
        p.click('#table tbody tr:has-text("Beta")', button="right", modifiers=["Control"])
        p.click('.ctx-item:has-text("So sánh")')
        p.wait_for_selector("#cmpChart svg path.ln")
        self.assertEqual(p.locator("#cmpChart path.ln").count(), 2)
        p.click('[data-cm="total_views"]')
        p.wait_for_function("document.querySelector('#cmpMetric .on').dataset.cm === 'total_views'")
        p.click('[data-cp="1"]')
        # in % mode every channel starts at 0%, so the lines share a starting point regardless of scale
        p.wait_for_function("""() => {
            const ys = [...document.querySelectorAll('#cmpChart path.ln')].map(x => x.getAttribute('d').match(/^M[\d.]+,([\d.]+)/)[1]);
            return ys.length === 2 && ys[0] === ys[1];
        }""")
        self.assertTrue(p.locator("#cmpChart text.axis", has_text="%").count())
        self.shot("compare")
        p.click("#cmpClose")

    def test_chart_axis_labels_are_unique_and_never_negative(self):
        p = self.page
        self.open_home()
        for lo, hi in ([5, 6], [6, 6], [0, 0], [2449100, 2450000], [318400, 319836], [9090, 9110], [31440000, 31505000]):
            with self.subTest(lo=lo, hi=hi):
                labels = p.evaluate("([lo, hi]) => Charts.ticks(lo, hi)", [lo, hi])
                self.assertEqual(len(labels), len(set(labels)), labels)
                self.assertFalse([x for x in labels if x.startswith("-")], labels)
                self.assertLessEqual(len(labels), 7)
        self.assertEqual(p.evaluate("Charts.ticks(8400, 12000)"), ["8K", "9K", "10K", "11K", "12K"])
        self.assertLessEqual(max(map(len, p.evaluate("Charts.ticks(0, 0.8, true)"))), 5)
        # the time axis: over years in a narrow panel, over several days, within a day, and two scans a few seconds apart
        for span, width in ((1094 * DAY, 350), (3 * DAY, 900), (20 * 3600, 900), (5, 900)):
            with self.subTest(span=span):
                labels = p.evaluate("""([to, span, width]) => {
                    const el = document.body.appendChild(document.createElement('div'));
                    el.style.width = width + 'px';
                    Charts.line(el, [{ name: 'x', points: [[to - span, 1], [to, 2]] }], { height: 220 })();
                    const out = [...el.querySelectorAll('text.axis')].filter((t) => t.getAttribute('y') === '213').map((t) => t.textContent);
                    el.remove();
                    return out;
                }""", [NOW, span, width])
                self.assertTrue(labels)
                self.assertFalse([a for a, b in zip(labels, labels[1:]) if a == b], labels)

    def test_compare_opens_on_the_percent_scale_for_channels_of_different_size(self):
        p = self.page
        self.open_home()
        p.click('#table tbody tr:has-text("Alpha")')
        p.click('#table tbody tr:has-text("Beta")', modifiers=["Control"])
        p.click('#table tbody tr:has-text("Beta")', button="right", modifiers=["Control"])
        p.click('.ctx-item:has-text("So sánh")')
        p.wait_for_selector("#cmpChart svg path.ln")
        self.assertEqual(p.locator("#cmpMode .on").inner_text(), "% thay đổi")
        self.assertTrue(p.locator("#cmpChart text.axis", has_text="%").count())
        p.click("[data-cp='0']")
        p.wait_for_function("![...document.querySelectorAll('#cmpChart text.axis')].some((t) => t.textContent.includes('%'))")
        self.assertEqual(p.locator("#cmpMode .on").inner_text(), "Giá trị")
        p.click("#cmpClose")

    def test_chart_switches_fit_a_narrow_window(self):
        p = self.page
        p.set_viewport_size({"width": 390, "height": 844})
        self.open_home()
        p.evaluate("openDrawer('alpha')")
        p.wait_for_selector("#drChart svg path.ln")
        p.wait_for_timeout(350)  # the drawer slides in
        for button in ("[data-ddays='0']", "[data-dmetric='video_count']"):
            box = p.locator(f"#drawer {button}").bounding_box()
            self.assertLessEqual(box["x"] + box["width"], 390, button)

    def test_import_dialog_and_views(self):
        p = self.page
        self.open_home()
        p.click("#btnImport")
        p.fill("#importText", "username;group;note\n@newone;Nhóm Z;\n")
        self.assertIn("CSV: 1", p.locator("#importInfo").inner_text())
        p.fill("#importText", "username,group,note\n@newone,Nhóm Z,thử nhập\n")
        self.assertIn("CSV", p.locator("#importInfo").inner_text())
        p.select_option('#importScan [data-k="type"]', "limit")
        p.click("#importOk")
        p.wait_for_function("document.querySelectorAll('#table tbody tr').length === 4")
        ch = self.db.get_channel("newone")
        self.assertEqual((ch["group_name"], ch["note"]), ("Nhóm Z", "thử nhập"))
        with self.db._conn() as c:
            c.execute("DELETE FROM channels WHERE username='newone'")
        # saved views
        p.fill("#search", "alpha")
        p.click("#btnViews")
        p.click('.ctx-item:has-text("Lưu bộ lọc")')
        p.fill("#promptInput", "Chỉ Alpha")
        p.click("#promptOk")
        p.wait_for_function("true")
        p.fill("#search", "")
        p.click("#btnViews")
        p.click('.ctx-item:has-text("Chỉ Alpha")')
        p.wait_for_function("document.querySelector('#search').value === 'alpha'")

    def test_group_chips_filter_rename_and_clear(self):
        p = self.page
        self.open_home()
        p.wait_for_selector("#groupChips .chip")
        names = p.locator("#groupChips .chip").all_inner_texts()
        self.assertTrue(any("Nhóm A" in n for n in names))
        self.assertTrue(any("Chưa gắn nhóm" in n for n in names))
        p.click('#groupChips .chip:has-text("Chưa gắn nhóm")')
        p.wait_for_function("document.querySelectorAll('#table tbody tr').length === 1")
        p.click('#groupChips .chip:has-text("Tất cả")')
        p.wait_for_function("document.querySelectorAll('#table tbody tr').length === 3")
        p.click('#groupChips .chip:has-text("Nhóm A")', button="right")
        p.click('.ctx-item:has-text("Đổi tên nhóm")')
        p.fill("#promptInput", "Nhóm B")
        p.click("#promptOk")
        p.wait_for_selector('#groupChips .chip:has-text("Nhóm B")')
        self.assertEqual(self.db.get_channel("alpha")["group_name"], "Nhóm B")
        p.click('#groupChips .chip:has-text("Nhóm B")', button="right")
        p.click('.ctx-item:has-text("Bỏ nhóm này")')
        p.wait_for_function("document.querySelectorAll('#groupChips .chip').length === 0 || document.querySelector('#groupChips').hidden")
        self.assertEqual(self.db.get_channel("alpha")["group_name"], "")
        # restore the data for the other tests
        self.db.update_meta(["alpha", "beta"], "Nhóm A")

    def test_keyboard_only_navigation(self):
        p = self.page
        self.open_home()
        p.focus("#tab-channels")
        p.keyboard.press("ArrowRight")
        p.wait_for_selector("#pane-overview.on")
        self.assertEqual(p.evaluate("document.activeElement.id"), "tab-overview")
        self.assertEqual(p.evaluate("document.querySelector('#tab-channels').tabIndex"), -1)
        p.keyboard.press("Home")
        p.wait_for_selector("#pane-channels.on")
        p.focus("body")
        p.keyboard.press("ArrowDown")
        p.keyboard.press("ArrowDown")
        self.assertEqual(p.locator("#table tbody tr.sel").count(), 1)
        self.assertIn("Beta", p.locator("#table tbody tr.sel").inner_text())
        p.keyboard.press("Shift+ArrowDown")
        self.assertEqual(p.locator("#table tbody tr.sel").count(), 2)
        p.keyboard.press("Space")
        p.wait_for_selector("#drawer.on")
        # focus must be inside the drawer, and returned when it closes
        self.assertTrue(p.evaluate("document.querySelector('#drawer').contains(document.activeElement)"))
        p.keyboard.press("Escape")
        p.wait_for_function("!document.querySelector('#drawer').classList.contains('on')")

    def test_name_and_username_columns_stay_while_scrolling(self):
        p = self.page
        p.set_viewport_size({"width": 700, "height": 700})
        self.open_home()
        p.evaluate("document.querySelector('#table').scrollLeft = 400")
        a = p.evaluate("document.querySelector('td.col-stt').getBoundingClientRect().left")
        b = p.evaluate("document.querySelector('td.col-username').getBoundingClientRect().left")
        wrap = p.evaluate("document.querySelector('#table').getBoundingClientRect().left")
        self.assertAlmostEqual(a, wrap, delta=3)
        self.assertAlmostEqual(b, wrap + 44, delta=4)
        self.shot("narrow")

    def test_text_contrast_meets_aa_in_both_themes(self):
        p = self.page
        self.open_home()
        p.click('.tab[data-tab="alerts"]')
        p.wait_for_selector(".alert-item")
        p.click('.tab[data-tab="channels"]')
        script = """
        () => {
          const lum = (c) => { const f = (v) => { v/=255; return v <= 0.03928 ? v/12.92 : Math.pow((v+0.055)/1.055, 2.4); };
            return 0.2126*f(c[0]) + 0.7152*f(c[1]) + 0.0722*f(c[2]); };
          const parse = (s) => { const m = s.match(/rgba?\\(([^)]+)\\)/); if (!m) return null;
            const a = m[1].split(',').map(x => parseFloat(x)); return [a[0], a[1], a[2], a.length > 3 ? a[3] : 1]; };
          const bgOf = (el) => { for (let e = el; e; e = e.parentElement) {
              const c = parse(getComputedStyle(e).backgroundColor); if (c && c[3] > 0.5) return c; }
            return parse(getComputedStyle(document.body).backgroundColor); };
          const bad = [];
          const seen = new Set();
          const sel = 'th, td, .muted, .badge, .btn, .tab, .delta, .statusbar, .toolbar, .chip, .detect, .add-scan, label, small, h3, .logo';
          for (const el of document.querySelectorAll(sel)) {
            if (!el.offsetParent && el.tagName !== 'BODY') continue;
            const text = [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim());
            if (!text) continue;
            const fg = parse(getComputedStyle(el).color), bg = bgOf(el);
            if (!fg || !bg) continue;
            const L1 = lum(fg), L2 = lum(bg);
            const r = (Math.max(L1, L2) + 0.05) / (Math.min(L1, L2) + 0.05);
            const key = el.className + '|' + getComputedStyle(el).color + '|' + getComputedStyle(el).backgroundColor;
            if (r < 4.5 && !seen.has(key)) { seen.add(key); bad.push([el.tagName + '.' + el.className, el.textContent.trim().slice(0, 24), r.toFixed(2)]); }
          }
          return bad;
        }
        """
        for theme in ("light", "dark"):
            p.evaluate(f"document.documentElement.dataset.theme = '{theme}'")
            p.wait_for_timeout(50)
            bad = p.evaluate(script)
            self.assertEqual(bad, [], f"contrast below 4.5:1 in the {theme} theme")

    def test_copied_statistics_hold_no_formulas_and_keep_their_columns(self):
        p = self.page
        catch = "navigator.clipboard.writeText = async (t) => { window.copied = t; }"
        self.open_home()
        p.evaluate(catch)
        p.evaluate("""() => copyStats(["=1+1", "+a", "-b", "@c", " \\t=2", "a\\tb\\nc", "x=1", null, '"=1+1"', 'say "hi"'].map(
            (nickname) => ({ username: "demo", nickname, followers: -5, likes: 0, total_views: 7, er: 1.5 })))""")
        p.wait_for_function("window.copied")
        rows = [line.split("\t") for line in p.evaluate("window.copied").split("\n")]
        self.assertEqual([r[1] for r in rows[1:]], ["'=1+1", "'+a", "'-b", "'@c", "'=2", "a b c", "x=1", "",
                                                   '"""=1+1"""', '"say ""hi"""'])
        self.assertEqual({tuple(r[:1] + r[2:]) for r in rows[1:]}, {("demo", "-5", "0", "7", "", "", "1.5")})
        self.assertEqual({len(r) for r in rows}, {8})

        p.goto(self.base + "/videos?u=alpha")
        p.wait_for_selector("#table tbody tr")
        p.evaluate(catch)
        p.evaluate("""() => copyStats([{ id: "1", description: "=1+1\\nx", create_time: 1, play: 3, digg: 0, comment: 0, share: 0, collect: 0 }])""")
        p.wait_for_function("window.copied")
        rows = [line.split("\t") for line in p.evaluate("window.copied").split("\n")]
        self.assertEqual((len(rows), rows[1][1], rows[1][3:]), (2, "'=1+1 x", ["3", "0", "0", "0", "0"]))

    def test_videos_page_summary_and_star(self):
        p = self.page
        p.goto(self.base + "/videos?u=alpha")
        p.wait_for_selector("#table tbody tr")
        self.assertEqual(p.locator("#table tbody tr").count(), 8)
        p.wait_for_selector("#summary .card")
        self.assertIn("Tổng view", p.locator("#summary").inner_text())
        p.click("#analysis summary")
        p.wait_for_selector("#anTimeline svg path.ln")
        self.assertGreater(p.locator("#anHeat .heat-c").count(), 100)
        self.assertGreaterEqual(p.locator("#table tr.row-star").count(), 1)
        self.shot("videos")
        p.fill("#search", "Video số 7")
        p.wait_for_function("document.querySelectorAll('#table tbody tr').length === 1")

    def test_hashtag_link_opens_the_filtered_video_list(self):
        p = self.page
        p.goto(self.base + "/videos?u=alpha&q=%23m%C3%A8o")
        p.wait_for_selector("#table tbody tr")
        self.assertEqual(p.locator("#search").input_value(), "#mèo")
        self.assertEqual(p.locator("#table tbody tr").count(), 4)

    # ------------------------------------------------------------ self-update bar (the server's answer is faked)

    def _fake_update(self, **over):
        state = {"current": "0.1.2", "latest": "0.2.0", "available": True, "status": "available", "progress": 0,
                 "check_error": None, "install_error": None, "checked_at": NOW, "skipped": False,
                 "page": "https://github.com/huuhungn/ttwatch/releases/tag/v0.2.0", "size": 104857600,
                 "can_install": True, "block_reason": None, "last_result": None}
        state.update(over)
        installs = []

        def get_state(route):
            route.fulfill(json=state)

        def install(route):
            installs.append(route.request.post_data_json)
            state.update(status="downloading", progress=0.4)
            route.fulfill(json=state)

        self.page.route("**/api/update", get_state)
        self.page.route("**/api/update/install", install)
        return state, installs

    def test_update_bar_offers_installs_and_can_be_dismissed(self):
        p = self.page
        state, installs = self._fake_update()
        self.open_home()
        p.wait_for_selector("#updateBar:not([hidden])")
        text = p.locator("#updateText").inner_text()
        self.assertIn("0.2.0", text)
        self.assertIn("100 MB", text)
        self.assertEqual(p.locator("#updateNotes").get_attribute("href"), state["page"])
        p.click("#updateLater")
        self.assertTrue(p.locator("#updateBar").is_hidden())
        p.reload()
        p.wait_for_selector("#updateBar:not([hidden])")  # "later" only lasts until the page is reloaded
        p.click("#updateNow")
        p.wait_for_function("document.querySelector('#updateText').textContent.includes('Đang tải')")
        self.assertEqual(installs, [{"force": False}])
        self.assertTrue(p.locator("#updateProgress").is_visible())
        self.assertTrue(p.locator("#updateNow").is_hidden())

    def test_update_bar_without_install_support_points_to_the_download(self):
        p = self.page
        self._fake_update(can_install=False, block_reason="Bạn đang chạy từ mã nguồn; chỉ bản exe mới tự cập nhật.")
        self.open_home()
        p.wait_for_selector("#updateBar:not([hidden])")
        self.assertIn("chạy từ mã nguồn", p.locator("#updateText").inner_text())
        self.assertTrue(p.locator("#updateNow").is_hidden())
        self.assertTrue(p.locator("#updateNotes").is_visible())

    def test_update_bar_hidden_when_up_to_date_or_skipped(self):
        p = self.page
        state, _ = self._fake_update(available=False, status="uptodate", latest="0.1.2")
        self.open_home()
        p.wait_for_function("document.querySelector('#aboutVersion').textContent === '0.1.2'")
        self.assertTrue(p.locator("#updateBar").is_hidden())
        state.update(available=True, latest="0.2.0", status="available", skipped=True)
        p.wait_for_timeout(3300)
        self.assertTrue(p.locator("#updateBar").is_hidden())

    def test_update_settings_are_saved(self):
        p = self.page
        self._fake_update(available=False, status="uptodate", latest="0.1.2")
        self.open_home()
        p.click("#btnSettings")
        p.wait_for_selector("#dlgSettings[open]")
        self.assertTrue(p.locator("#setUpdCheck").is_checked())
        self.assertTrue(p.locator("#setUpdAuto").is_checked())
        p.uncheck("#setUpdAuto")
        try:
            p.click("#setSave")
            p.wait_for_function("!document.querySelector('#dlgSettings').open")
            self.assertEqual(self.db.get_setting("update_auto"), "0")
            self.assertEqual(self.db.get_setting("update_check"), "1")
        finally:
            self.db.set_settings({"update_auto": "1"})

    # ------------------------------------------------------------ scan pacing

    def test_worker_bar_shows_the_pause_and_can_skip_it(self):
        p = self.page
        paused = {"seconds": 95, "reason": "captcha", "streak": 2}
        resumed = []

        def channels(route):
            response = route.fetch()
            data = response.json()
            data["worker"] = {"queue": 3, "current": None, "pause": paused}
            route.fulfill(json=data)

        def resume(route):
            resumed.append(True)
            paused.clear()
            route.fulfill(json={"worker": {"queue": 3, "current": None, "pause": None}})

        p.route("**/api/channels", channels)
        p.route("**/api/worker/resume", resume)
        self.open_home()
        p.wait_for_selector("#btnResume")
        text = p.locator("#worker").inner_text()
        self.assertIn("captcha", text)
        self.assertIn("1 phút 35 giây", text)
        self.assertIn("còn 3 kênh chờ", text)
        p.click("#btnResume")
        p.wait_for_function("!document.querySelector('#btnResume')")
        self.assertEqual(resumed, [True])

    def test_worker_bar_shows_progress_a_stall_warning_and_the_finished_run(self):
        p = self.page
        running = {"username": "demo", "label": "Quét toàn bộ video", "videos": 120, "total": 0, "started": 1,
                   "elapsed": 75, "idle": 3, "stalled": False, "step": "Đang cuộn trang để lấy thêm video"}
        state = {"queue": 5, "current": running, "pause": None, "last": None,
                 "batch": {"total": 5, "done": 1, "errors": 1, "eta": 240}}

        def channels(route):
            data = route.fetch().json()
            data["worker"] = state
            route.fulfill(json=data)

        p.route("**/api/channels", channels)
        self.open_home()
        p.wait_for_function("document.querySelector('#worker').innerText.includes('@demo')")
        text = p.locator("#worker").inner_text()
        for part in ("120 video", "Đang cuộn trang để lấy thêm video", "1 phút 15 giây", "còn 4 kênh chờ",
                     "đã xong 1/5", "còn khoảng 4 phút", "1 lỗi"):
            self.assertIn(part, text)
        self.assertEqual(p.locator("#worker .spin").count(), 1)

        # No sign of life for too long: the spinner turns into a warning with advice.
        state["current"] = {**running, "idle": 190, "stalled": True}
        p.wait_for_function("document.querySelector('#worker').innerText.includes('có thể đang bị treo')")
        self.assertIn("3 phút 10 giây", p.locator("#worker").inner_text())
        self.assertEqual(p.locator("#worker .spin").count(), 0)

        # The queue drained: a summary stays until it is dismissed.
        state.update(queue=0, current=None, batch=None, last={"done": 3, "errors": 1, "seconds": 200, "ago": 5, "ended": 111})
        p.wait_for_selector("#btnDismissRun")
        text = p.locator("#worker").inner_text()
        self.assertIn("Quét xong 3 kênh trong 3 phút 20 giây", text)
        self.assertIn("1 kênh lỗi", text)
        p.click("#btnDismissRun")
        p.wait_for_function("document.querySelector('#worker').innerText.trim() === ''")
        # Still hidden after the next poll.
        p.wait_for_timeout(2500)
        self.assertEqual(p.locator("#btnDismissRun").count(), 0)

    def test_tables_keep_a_usable_height_in_a_small_window(self):
        p = self.page
        for width, height in ((390, 844), (1000, 420)):
            p.set_viewport_size({"width": width, "height": height})
            for path in ("/", "/videos?u=alpha"):
                with self.subTest(path=path, width=width):
                    p.goto(self.base + path)
                    p.wait_for_selector("#table tbody tr")
                    self.assertGreaterEqual(p.locator("#table").bounding_box()["height"], 250)
                    # the page scrolls far enough to show the whole table
                    p.evaluate("document.querySelector('#table').scrollIntoView({block: 'end'})")
                    box = p.locator("#table").bounding_box()
                    self.assertLessEqual(box["y"] + box["height"], height + 1)

    def test_scan_pace_setting_is_saved(self):
        p = self.page
        self.open_home()
        p.click("#btnSettings")
        p.wait_for_selector("#dlgSettings[open]")
        self.assertEqual(p.locator("#setPace").input_value(), "normal")
        p.select_option("#setPace", "slow")
        try:
            p.click("#setSave")
            p.wait_for_function("!document.querySelector('#dlgSettings').open")
            self.assertEqual(self.db.get_setting("scan_pace"), "slow")
        finally:
            self.db.set_settings({"scan_pace": "normal"})

    def test_opening_an_alert_marks_it_read(self):
        import insights

        insights.add_alert("beta", "followers", "@Beta tăng 9.0% follow")
        p = self.page
        try:
            self.open_home()
            p.click('.tab[data-tab="alerts"]')
            p.click('.alert-item.unread a:has-text("@Beta tăng 9,0%")')
            p.wait_for_selector("#drawer.on")
            p.wait_for_function("!document.querySelector('.alert-item.unread a[data-open=\"beta\"]')")
            self.assertFalse(any(not a["read"] for a in insights.list_alerts()["alerts"] if a["username"] == "beta"))
        finally:
            with self.db._conn() as c:  # leave the seeded alerts as the other tests expect them
                c.execute("DELETE FROM alerts WHERE text=?", ("@Beta tăng 9.0% follow",))

    def test_alerts_say_direction_context_and_lead_to_the_video(self):
        p = self.page
        answer = {"alerts": [], "unread": 0}
        p.route("**/api/alerts?limit=100", lambda route: route.fulfill(json=answer))
        self.open_home()
        p.wait_for_selector("#table svg.spark")
        p.wait_for_function("alertState.seen")
        texts = [("viral", "@Alpha có video đang nổi: 🔥 Video số 7 — 64.000 view, gấp 3.1× trung vị"),
                 ("followers", "@Alpha giảm 6.5% follow (1.000 → 935)"),
                 ("followers", "@Alpha tăng 12.0% follow (1.000 → 1.120)")]
        answer["alerts"] = [{"id": 900 - i, "username": "alpha", "kind": kind, "text": text, "ts": NOW - i, "read": 0}
                            for i, (kind, text) in enumerate(texts)]
        answer["unread"] = 3
        p.evaluate("pollAlerts()")
        toast = p.locator(".toast").inner_text()
        self.assertIn("🔥 Video số 7 — 64.000 view, gấp 3,1× trung vị", toast)
        self.assertIn("và 2 cảnh báo khác", toast)
        p.click('.tab[data-tab="alerts"]')
        down = p.locator(".alert-item", has=p.locator(".alert-ico.down"))
        self.assertEqual(down.locator(".alert-ico").inner_text(), "▼")
        self.assertIn("6,5%", down.inner_text())
        sub = p.locator(".alert-item", has=p.locator(".alert-ico.up")).locator(".alert-sub").inner_text()
        self.assertIn("Hiện 12.000 follow", sub)
        self.assertIn("+42,9%", sub)
        # A scan newer than the sparkline: both parts of the line use the current count.
        sub = p.evaluate("""() => {
          Object.assign(rowOf("alpha"), { followers: 6000, added_at: 1 });
          return alertContext({ id: 1, username: "alpha", kind: "followers", text: "" });
        }""")
        self.assertEqual(sub, "Hiện 6.000 follow · từ lần quét đầu trong 30 ngày qua −28,6%")
        go = p.locator("a.alert-go")
        self.assertIn("/videos?u=alpha&q=%F0%9F%94%A5", go.get_attribute("href"))
        # The link opens the video list in its own tab and marks only its alert as read.
        with p.expect_request("**/api/alerts/read") as req, self.ctx.expect_page() as opened:
            go.click()
        self.assertEqual(req.value.post_data_json, {"ids": [900]})
        self.assertIn("/videos?u=alpha", opened.value.url)
        self.assertFalse(p.locator("#drawer.on").count())

    def test_viral_alert_setting_is_saved(self):
        p = self.page
        self.open_home()
        p.click("#btnSettings")
        p.wait_for_selector("#dlgSettings[open]")
        self.assertEqual(p.locator("#setAlertViral").input_value(), "3")
        self.shot("settings")
        p.fill("#setAlertViral", "0")
        try:
            p.click("#setSave")
            p.wait_for_function("!document.querySelector('#dlgSettings').open")
            self.assertEqual(self.db.get_setting("alert_viral_x"), "0")
        finally:
            self.db.set_settings({"alert_viral_x": "3"})

    # ------------------------------------------------------------ start with Windows

    def test_autostart_is_disabled_with_a_reason_when_running_from_source(self):
        p = self.page
        self.open_home()
        p.click("#btnSettings")
        p.wait_for_selector("#dlgSettings[open]")
        p.wait_for_function("document.querySelector('#autostartInfo').textContent !== ''")
        self.assertTrue(p.locator("#setAutostart").is_disabled())
        self.assertFalse(p.locator("#setAutostart").is_checked())
        self.assertIn("mã nguồn", p.locator("#autostartInfo").inner_text())

    def _fake_autostart(self, **state):
        base = {"supported": True, "reason": None, "enabled": False, "stale": False, "blocked": False}
        base.update(state)
        posts = []

        def handle(route):
            if route.request.method == "POST":
                posts.append(route.request.post_data_json)
                base["enabled"] = posts[-1]["enabled"]
                base["blocked"] = False
            route.fulfill(json=base)

        self.page.route("**/api/autostart", handle)
        return posts

    def test_autostart_checkbox_is_saved_through_its_own_endpoint(self):
        p = self.page
        posts = self._fake_autostart()
        self.open_home()
        p.click("#btnSettings")
        p.wait_for_selector("#dlgSettings[open]")
        p.wait_for_function("!document.querySelector('#setAutostart').disabled")
        self.assertFalse(p.locator("#setAutostart").is_checked())
        p.click("#setSave")   # nothing changed: no request
        p.wait_for_function("!document.querySelector('#dlgSettings').open")
        self.assertEqual(posts, [])
        p.click("#btnSettings")
        p.wait_for_selector("#dlgSettings[open]")
        p.wait_for_function("!document.querySelector('#setAutostart').disabled")
        p.check("#setAutostart")
        p.click("#setSave")
        p.wait_for_function("!document.querySelector('#dlgSettings').open")
        self.assertEqual(posts, [{"enabled": True}])

    def test_autostart_blocked_in_task_manager_is_explained_and_can_be_switched_back_on(self):
        p = self.page
        posts = self._fake_autostart(enabled=True, blocked=True)
        self.open_home()
        p.click("#btnSettings")
        p.wait_for_selector("#dlgSettings[open]")
        p.wait_for_function("document.querySelector('#autostartInfo').textContent !== ''")
        self.assertIn("Task Manager", p.locator("#autostartInfo").inner_text())
        self.assertFalse(p.locator("#setAutostart").is_checked())
        p.check("#setAutostart")
        p.click("#setSave")
        p.wait_for_function("!document.querySelector('#dlgSettings').open")
        self.assertEqual(posts, [{"enabled": True}])


def _channel_html(videos, script, body=""):
    """A TikTok channel page for @demo that states `videos` as its video count and runs `script`."""
    data = {"__DEFAULT_SCOPE__": {"webapp.user-detail": {"userInfo": {
        "user": {"uniqueId": "demo", "nickname": "Demo", "secUid": "s", "createTime": 1}, "stats": {"videoCount": videos}}}}}
    return (f'<body style="height:9000px">{body}<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
            f"{json.dumps(data)}</script><script>{script}</script>")


def _list_page(*ids, more=False):
    return {"hasMore": more, "itemList": [
        {"id": str(i), "desc": "", "createTime": i, "stats": {"playCount": 5}, "video": {}} for i in ids]}


@unittest.skipUnless(sys.platform == "win32", "the tool ends its browser through PowerShell")
class StuckPageTest(unittest.TestCase):
    """A channel page that stops answering while it is scrolled must not hold the scan queue."""

    def _scan(self, name, stuck):
        """Scan @demo in a real browser; the first time the page scrolls it runs the script `stuck`."""
        import scraper as mod
        from playwright.sync_api import sync_playwright

        db = _fresh_db(name)
        db.add_channels(["demo"])
        scraper = _make_scraper()
        scraper.RETRY_DELAYS = (0, 0)
        scraper.current = {"username": "demo", "videos": 0, "started": time.time(), "beat": time.monotonic()}
        profile = Path(tempfile.mkdtemp(prefix="stuck-profile-", dir=DATA))
        opened = []

        def serve(route):
            url = route.request.url
            if "/never" in url:
                return   # never answered
            if "item_list" in url:
                route.fulfill(json=_list_page(2, more=True) if "cursor=0" in url else _list_page(1))
                return
            script = stuck if len(opened) == 1 else "fetch('/api/post/item_list?cursor=1')"
            route.fulfill(content_type="text/html", body=_channel_html(2, (
                "fetch('/api/post/item_list?cursor=0');"
                f"addEventListener('scroll', () => setTimeout(() => {{ {script} }}, 0), {{once: true}})")))

        def browser():
            if scraper._ctx is None:
                scraper._pw = sync_playwright().start()
                for channel in ("msedge", "chrome", None):
                    try:
                        scraper._ctx = scraper._pw.chromium.launch_persistent_context(str(profile), channel=channel)
                        break
                    except Exception:
                        continue
                else:
                    scraper._close_browser()
                    raise unittest.SkipTest("no browser available for Playwright")
                opened.append(channel)
                scraper._ctx.route("**/*", serve)
                scraper._beat()
            return scraper._ctx

        def watch():
            while not over.wait(0.5) and len(opened) == 1:   # a slow start of the second browser is not what is tested
                scraper._free_stuck_scan()

        def scan():
            try:
                browser()   # here, because the scan would report a skip as an error
                threading.Thread(target=watch, daemon=True).start()
                ended.append(scraper._execute("demo", {"mode": "scan", "limit": 0, "days": 0, "since": 0, "until": 0}))
            except BaseException as exc:
                ended.append(exc)
            finally:
                over.set()
                scraper._close_browser()

        scraper._browser = browser
        over, ended = threading.Event(), []
        # In a thread of its own: a scan that is never freed then fails this test instead of holding the whole run.
        worker = threading.Thread(target=scan, daemon=True)
        with mock.patch.object(mod, "STALL_AFTER", 10), mock.patch.object(mod, "PROFILE_DIR", profile), \
                mock.patch("traceback.print_exc"):
            worker.start()
            worker.join(240)   # generous: an overloaded PC needs a minute to list its processes
            over.set()
        if worker.is_alive():
            with mock.patch.object(mod, "PROFILE_DIR", profile):
                for pid in mod._own_browsers():
                    os.kill(pid, signal.SIGTERM)
            self.fail("the scan is still stuck")
        if isinstance(ended[0], BaseException):
            raise ended[0]
        return db, ended[0], len(opened)

    def _check(self, name, stuck):
        import pacing

        db, outcome, browsers = self._scan(name, stuck)
        self.assertEqual(browsers, 2)
        self.assertEqual(db.get_channel("demo")["status"], "done")
        self.assertEqual([v["id"] for v in db.list_videos("demo")], ["2", "1"])
        self.assertEqual(outcome, pacing.OK)

    def test_page_that_is_busy_forever(self):
        self._check("stuck-busy", "while (true) {}")

    def test_page_leaving_for_one_that_never_loads(self):
        self._check("stuck-leaving", "location.href = '/never'")


class CaptchaOnPageTest(unittest.TestCase):
    """Only a captcha the user can see asks for help; whether an element is shown takes a real browser."""

    HIDDEN = '<div class="captcha-verify-container" style="display:none">left over</div>'
    PUZZLE = '<div class="captcha-verify-container" style="position:fixed;top:0;width:380px;height:374px">puzzle</div>'

    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright

        cls.pw = sync_playwright().start()
        for channel in ("msedge", "chrome", None):
            try:
                cls.browser = cls.pw.chromium.launch(channel=channel)
                return
            except Exception:
                continue
        cls.pw.stop()
        raise unittest.SkipTest("no browser available for Playwright")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.ctx = self.browser.new_context()
        self.addCleanup(self.ctx.close)

    def _seen(self, html, **kwargs):
        from scraper import Scraper

        page = self.ctx.new_page()
        try:
            page.set_content(html)
            return Scraper._has_captcha(page, **kwargs)
        finally:
            page.close()

    def test_element_nobody_can_see_is_not_a_captcha(self):
        cases = {
            "empty container": '<div id="captcha-container"></div>',
            "display none": self.HIDDEN,
            "visibility hidden": '<div class="captcha_verify_container" style="visibility:hidden">x</div>',
            "hidden parent": f'<div style="display:none">{self.PUZZLE}</div>',
            "hidden child": '<div id="captcha-container"><div style="display:none">x</div></div>',
            "style sheet": '<style class="captcha-style">p {}</style>',
            "class on the page itself": '<p>videos</p><script>document.documentElement.className = '
                                        'document.body.className = "captcha-disable-scroll"</script>',
        }
        for name, html in cases.items():
            with self.subTest(name):
                self.assertFalse(self._seen(html))
                self.assertTrue(self._seen(html, unsure=True))   # still a reason not to delete anything
        self.assertFalse(self._seen("<p>captcha</p>", unsure=True))

    def test_captcha_on_screen_is_seen(self):
        cases = {
            "puzzle": self.PUZZLE,
            "still loading": '<div class="TUXModal captcha-verify-container" style="width:380px;height:310px"></div>',
            "container without a size": '<div id="captcha-container" style="height:0">'
                                        '<div style="position:fixed;top:0;width:300px;height:300px">x</div></div>',
            "class on the page itself": f'{self.PUZZLE}<script>document.body.className = "captcha-disable-scroll"</script>',
        }
        for name, html in cases.items():
            with self.subTest(name):
                self.assertTrue(self._seen(html))

    def _scan(self, name, html, lists, setup=None, solve=None):
        """Scan @demo; `html(load)` is the page for the n-th load, `lists` the list pages by cursor.

        Returns the db, the outcome and how often the window was shown; showing it runs the script `solve`.
        """
        import pacing
        from scraper import normalize_job

        db = _fresh_db(name)
        db.add_channels(["demo"])
        if setup:
            setup(db)
        scraper = _make_scraper()
        scraper.RETRY_DELAYS = (0, 0)
        scraper.CAPTCHA_WAIT_STEPS = 2
        scraper.pacer = pacing.Pacer(pace=lambda: "off")
        shown, loads = [], []

        def serve(route):
            url = route.request.url
            if "item_list" in url:
                route.fulfill(json=lists[int(url.rsplit("=", 1)[1])])
            else:
                loads.append(url)
                route.fulfill(content_type="text/html", body=html(len(loads)))

        def window_to(page, onscreen):
            if onscreen:
                shown.append(page)
                if solve:
                    page.evaluate(solve)
            return True

        self.ctx.route("**/*", serve)
        self.addCleanup(self.ctx.unroute_all)
        scraper._browser = lambda: self.ctx
        scraper._window_to = window_to
        with mock.patch("scraper._notify_tray_text"):
            outcome = scraper._execute("demo", normalize_job({"mode": "scan"}))
        return db, outcome, len(shown)

    LISTS = [_list_page(3, more=True), _list_page(2, more=True), _list_page(1)]
    # The next list page every 700 ms, so the scan has to scroll for the rest.
    LOAD = "let n = 0; const next = () => n < 3 && fetch('/api/post/item_list?cursor=' + n++); next(); setInterval(next, 700);"
    HIDE = "() => { document.querySelector('.captcha-verify-container').style.display = 'none' }"

    def test_hidden_element_does_not_disturb_a_scan(self):
        import pacing

        late = f"addEventListener('scroll', () => document.body.insertAdjacentHTML('beforeend', `{self.HIDDEN}`), {{once: true}});"
        for name, html in (("from-start", _channel_html(3, self.LOAD, self.HIDDEN)), ("late", _channel_html(3, self.LOAD + late))):
            with self.subTest(name):
                db, outcome, shown = self._scan(f"captcha-hidden-{name}", lambda _: html, self.LISTS)
                self.assertEqual(shown, 0)
                self.assertEqual(outcome, pacing.OK)
                self.assertEqual(len(db.list_videos("demo")), 3)

    def test_scan_goes_on_when_the_solved_captcha_stays_hidden_in_the_page(self):
        import pacing

        late = f"addEventListener('scroll', () => document.body.insertAdjacentHTML('beforeend', `{self.PUZZLE}`), {{once: true}});"
        before = {1: _channel_html(3, "fetch('/api/post/item_list?cursor=3')", self.PUZZLE),
                  2: _channel_html(3, self.LOAD, self.HIDDEN)}
        for name, html in (("scrolling", lambda _: _channel_html(3, self.LOAD + late)), ("before-the-list", before.get)):
            with self.subTest(name):
                db, outcome, shown = self._scan(f"captcha-solved-{name}", html, [*self.LISTS, _list_page()], solve=self.HIDE)
                self.assertEqual(shown, 1)
                self.assertEqual(outcome, pacing.OK)
                self.assertEqual(len(db.list_videos("demo")), 3)

    def test_hidden_element_keeps_the_videos_of_a_channel_that_looks_empty(self):
        def stored(db):
            db.finish_scan("demo", [{"id": "9", "description": "", "create_time": 1, "duration": 1, "cover": "", "play": 7,
                                     "digg": 0, "comment": 0, "share": 0, "collect": 0, "music": "", "is_ad": 0}], full=True)

        for name, body, left in (("hidden", self.HIDDEN, 1), ("none", "", 0)):
            with self.subTest(name):
                html = _channel_html(0, "fetch('/api/post/item_list?cursor=0')", body)
                db, _, shown = self._scan(f"captcha-empty-{name}", lambda _: html, [_list_page()], setup=stored)
                self.assertEqual(shown, 0)
                self.assertEqual(len(db.list_videos("demo")), left)


if __name__ == "__main__":
    unittest.main()
