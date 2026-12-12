import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from bahamut_auto_bump import (
    AntiBotChallenge,
    CannotConfirm,
    NOTIFICATION_LABELS,
    NOTIFICATION_ORDER,
    PostInfo,
    RateLimited,
    TelegramNotifier,
    _account_credentials,
    _totp_code,
    _thread_page_urls,
    deletion_candidates,
    finish_pending_bump,
    is_bump_text,
    load_config,
    notification_kind,
    parse_post_time,
    read_state,
    write_state,
)


class TimestampTests(unittest.TestCase):
    def setUp(self):
        self.tz = ZoneInfo("Asia/Taipei")

    def test_iso_utc_is_converted_to_taipei(self):
        value = parse_post_time("2026-09-11T16:00:00Z", self.tz)
        self.assertEqual(value, datetime(2026, 9, 12, 0, 0, tzinfo=self.tz))

    def test_text_timestamp_uses_configured_timezone(self):
        value = parse_post_time("2026/09/12 08:30", self.tz)
        self.assertEqual(value, datetime(2026, 9, 12, 8, 30, tzinfo=self.tz))

    def test_relative_yesterday_timestamp_uses_reference_date(self):
        now = datetime(2026, 9, 12, 4, 9, tzinfo=self.tz)
        value = parse_post_time("昨天 06:31", self.tz, now)
        self.assertEqual(value, datetime(2026, 9, 11, 6, 31, tzinfo=self.tz))

    def test_relative_today_timestamp_with_edit_suffix(self):
        now = datetime(2026, 9, 12, 12, 0, tzinfo=self.tz)
        value = parse_post_time("今天 11:59 編輯", self.tz, now)
        self.assertEqual(value, datetime(2026, 9, 12, 11, 59, tzinfo=self.tz))

    def test_bad_timestamp_is_rejected(self):
        with self.assertRaises(Exception):
            parse_post_time("not-a-time", self.tz)


class AuthenticationConfigTests(unittest.TestCase):
    def test_account_credentials_are_required_for_fallback_login(self):
        config = {"account": {}, "browser": {}, "selectors": {}}
        with self.assertRaises(CannotConfirm):
            _account_credentials(config)

    def test_account_credentials_allow_optional_totp(self):
        config = {
            "account": {"username": "user", "password": "pass", "totp_secret": " ABC123 "},
            "browser": {},
            "selectors": {},
        }
        self.assertEqual(_account_credentials(config), ("user", "pass", "ABC123"))


class TotpTests(unittest.TestCase):
    def test_rfc6238_vector(self):
        # RFC 6238 appendix B, SHA-1, T = 59 s: 94287082 -> last 6 digits
        self.assertEqual(_totp_code("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", now=59), "287082")

    def test_short_bahamut_style_secret(self):
        # 16 base32 characters (80 bits), lower case and spaces allowed
        code = _totp_code("jbsw y3dp ehpk 3pxp", now=1_700_000_000)
        self.assertRegex(code, r"^[0-9]{6}$")
        self.assertEqual(code, _totp_code("JBSWY3DPEHPK3PXP", now=1_700_000_000))

    def test_invalid_secret(self):
        with self.assertRaises(CannotConfirm):
            _totp_code("not-base32!")


class ConfigLoadingTests(unittest.TestCase):
    MINIMAL = """
[thread]
url = "https://forum.gamer.com.tw/C.php?bsn=1&snA=2"
[selectors]
[browser]
[schedule]
timezone = "Asia/Taipei"
time = "09:00"
retry_interval_seconds = 900
[telegram]
bot_token = "t"
target_chat_id = "-100"
admin_chat_id = "1"
"""

    def _load(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(text, encoding="utf-8")
            return load_config(path)

    def test_optional_cleanup_section_always_present(self):
        # Every config["cleanup"] read depends on load_config supplying the default.
        self.assertEqual(self._load(self.MINIMAL)["cleanup"], {})

    def test_explicit_cleanup_section_is_preserved(self):
        config = self._load(self.MINIMAL + '\n[cleanup]\nenabled = true\n')
        self.assertEqual(config["cleanup"], {"enabled": True})

    def test_old_post_selector_follows_current_default_but_custom_selector_is_preserved(self):
        legacy = "#BH-master > section[id^='post_'] .c-post"
        default = self._load(self.MINIMAL)["selectors"]["post_selector"]
        self.assertIn(".main-container__center", default)
        for supplied, expected in ((legacy, default), (".custom-post", ".custom-post")):
            text = self.MINIMAL.replace("[selectors]", f'[selectors]\npost_selector = "{supplied}"')
            self.assertEqual(self._load(text)["selectors"]["post_selector"], expected)

    def test_short_retry_interval_is_rejected(self):
        with self.assertRaises(Exception):
            self._load(self.MINIMAL.replace("retry_interval_seconds = 900", "retry_interval_seconds = 5"))


class CleanupTests(unittest.TestCase):
    def test_floor_one_and_newest_reply_are_retained(self):
        posts = [
            PostInfo(1, "root", True, "2026-01-01 00:00:00", True),
            PostInfo(2, "old", True, "2026-01-02 00:00:00", True),
            PostInfo(3, "previous", True, "2026-01-03 00:00:00", True),
            PostInfo(4, "latest", True, "2026-01-04 00:00:00", True),
            PostInfo(5, "other-user", False, "2026-01-05 00:00:00", True),
        ]
        self.assertEqual([post.sn for post in deletion_candidates(posts, 1)], ["previous", "old"])

    def test_owned_non_bump_reply_is_never_a_candidate(self):
        posts = [
            PostInfo(2, "10", True, "2026-01-02 00:00:00", True),
            PostInfo(3, "20", True, "2026-01-03 00:00:00", False),
            PostInfo(4, "30", True, "2026-01-04 00:00:00", True),
        ]
        self.assertEqual([post.sn for post in deletion_candidates(posts, 1)], ["10"])

    def test_keep_two_replies(self):
        posts = [PostInfo(floor, str(floor), True, "2026-01-01 00:00:00", True) for floor in range(1, 6)]
        self.assertEqual([post.floor for post in deletion_candidates(posts, 2)], [3, 2])

    def test_latest_is_selected_by_post_number_not_page_floor(self):
        posts = [
            PostInfo(1, "100", True, "2026-01-01 00:00:00", True),
            PostInfo(8, "800", True, "2026-01-02 00:00:00", True),
            PostInfo(140, "1400", True, "2026-01-03 00:00:00", True),
            PostInfo(2, "1500", True, "2026-01-04 00:00:00", True),
        ]
        self.assertEqual([post.sn for post in deletion_candidates(posts, 1)], ["1400", "800"])


class FakePaginationPage:
    def __init__(self, url, hrefs):
        self.url = url
        self.hrefs = hrefs

    def locator(self, selector):
        return self

    def evaluate_all(self, script):
        return self.hrefs


class PaginationTests(unittest.TestCase):
    BASE = "https://forum.gamer.com.tw/C.php?bsn=1&snA=2"

    def test_scan_from_last_page_includes_that_page(self):
        # Regression: the viewed page is not a link, so page 18 used to be skipped.
        hrefs = [f"{self.BASE}&page={n}" for n in range(1, 18)]
        urls = _thread_page_urls(FakePaginationPage(f"{self.BASE}&page=18", hrefs), {})
        self.assertEqual(len(urls), 18)
        self.assertTrue(urls[-1].endswith("page=18"))

    def test_scan_from_first_page_uses_linked_pages(self):
        hrefs = [f"{self.BASE}&page={n}" for n in range(2, 19)]
        self.assertEqual(len(_thread_page_urls(FakePaginationPage(self.BASE, hrefs), {})), 18)


class BumpTextTests(unittest.TestCase):
    TEMPLATE = "頂🆙！\n（{timestamp}）"

    def test_rendered_bump_matches_template(self):
        self.assertTrue(is_bump_text("頂🆙！\n （2026-10-05 09:00:04 UTC+8）\n", self.TEMPLATE))

    def test_other_text_does_not_match(self):
        self.assertFalse(is_bump_text("頂🆙！（2026-10-05 09:00:04 UTC+8）伺服器今晚維修", self.TEMPLATE))
        self.assertFalse(is_bump_text("歡迎加入伺服器", self.TEMPLATE))
        self.assertFalse(is_bump_text("", self.TEMPLATE))

    def test_custom_template_is_respected(self):
        self.assertTrue(is_bump_text("up 2026-10-05 09:00:04 UTC+8", "up {timestamp}"))
        self.assertFalse(is_bump_text("頂🆙！（2026-10-05 09:00:04 UTC+8）", "up {timestamp}"))


class NotificationMenuTests(unittest.TestCase):
    def test_command_menu_uses_toggle_only(self):
        commands = {item["command"] for item in TelegramNotifier.COMMANDS}
        self.assertIn("toggle", commands)
        self.assertIn("test_login", commands)
        self.assertNotIn("enable", commands)
        self.assertNotIn("disable", commands)

    def test_buttons_show_chinese_labels_and_current_emoji_state(self):
        notifier = TelegramNotifier.__new__(TelegramNotifier)
        notifier.disabled = {"error", "system"}
        buttons = notifier._notification_buttons()
        labels = [row[0]["text"] for row in buttons]
        self.assertEqual(labels[:5], [
            f"✅ {NOTIFICATION_LABELS['success']}",
            f"❌ {NOTIFICATION_LABELS['error']}",
            f"✅ {NOTIFICATION_LABELS['auth']}",
            f"✅ {NOTIFICATION_LABELS['layout']}",
            f"❌ {NOTIFICATION_LABELS['system']}",
        ])
        self.assertEqual(labels[5], "❌ 全部通知")

    def test_callback_data_round_trips_through_toggle(self):
        notifier = TelegramNotifier.__new__(TelegramNotifier)
        notifier.disabled = set()
        notifier._write_state = lambda: None
        payloads = [row[0]["callback_data"] for row in notifier._notification_buttons()]
        self.assertEqual(payloads, [f"notify:{kind}" for kind in NOTIFICATION_ORDER] + ["notify:all"])
        for payload in payloads:
            kind = payload.split(":", 1)[1]
            self.assertTrue(kind == "all" or kind in NOTIFICATION_LABELS)
        notifier._toggle("error")
        self.assertEqual(notifier.disabled, {"error"})
        notifier._toggle("error")
        self.assertEqual(notifier.disabled, set())
        notifier._toggle("all")
        self.assertEqual(notifier.disabled, set(NOTIFICATION_ORDER))

    def test_send_prefixes_success_and_error_notifications(self):
        notifier = TelegramNotifier.__new__(TelegramNotifier)
        notifier.disabled = set()
        notifier.target_chat_id = "chat"
        notifier.admin_chat_id = "admin"
        sent = []
        notifier._api = lambda method, params: sent.append(params)
        notifier.send("success", "頂文成功")
        notifier.send("auth", "Cookie 已失效")
        self.assertEqual(sent[0]["text"], "✅ 頂文成功")
        self.assertEqual(sent[0]["chat_id"], "chat")
        self.assertEqual(sent[1]["text"], "❌ Cookie 已失效")
        self.assertEqual(sent[1]["chat_id"], "admin")


class RecordingPage:
    """Playwright stand-in that never deletes; records verify/delete calls."""

    def __init__(self):
        self.deleted = []
        self.verified = []


class PendingBumpTests(unittest.TestCase):
    def setUp(self):
        self.tz = ZoneInfo("Asia/Taipei")
        self.now = datetime(2026, 1, 5, 9, 0, tzinfo=self.tz)
        self.url = "https://forum.gamer.com.tw/C.php?bsn=1&snA=2"

    def _config(self, **cleanup):
        return {
            "thread": {"url": self.url},
            "selectors": {},
            "browser": {},
            "schedule": {"timezone": "Asia/Taipei", "state_file": "state.json"},
            "telegram": {},
            "cleanup": cleanup,
        }

    def _run(self, state, posts, config, page=None, delete=None, verify=None, current=None):
        import bahamut_auto_bump as mod
        page = page or RecordingPage()
        saved = (mod.delete_post, mod.verify_post_deleted, mod.state_path, mod.time.sleep, mod.current_post_is_own_bump)
        mod.delete_post = delete or (lambda p, c, post: p.deleted.append(post.sn))
        mod.verify_post_deleted = verify or (lambda p, c, post: p.verified.append(post.sn))
        mod.current_post_is_own_bump = current or (lambda p, c, sn: True)
        mod.time.sleep = lambda s: None
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            mod.state_path = lambda c: state_file
            try:
                done = finish_pending_bump(page, config, state, posts, self.now)
            finally:
                (mod.delete_post, mod.verify_post_deleted, mod.state_path, mod.time.sleep,
                 mod.current_post_is_own_bump) = saved
        return done, page, state

    def test_missing_new_reply_leaves_pending(self):
        state = {"pending_bump": {"thread_url": self.url, "before_sn": 100}}
        posts = [PostInfo(1, "50", True, "2026-01-01 00:00:00")]
        done, page, state = self._run(state, posts, self._config())
        self.assertFalse(done)
        self.assertIn("pending_bump", state)

    def test_confirms_new_reply_without_cleanup(self):
        state = {"pending_bump": {"thread_url": self.url, "before_sn": 100}}
        posts = [PostInfo(2, "80", True, "2026-01-04 09:00:00", True), PostInfo(3, "150", True, "2026-01-05 09:00:00", True)]
        done, page, state = self._run(state, posts, self._config())
        self.assertTrue(done)
        self.assertEqual(state["last_confirmed_date"], "2026-01-05")
        self.assertNotIn("pending_bump", state)
        self.assertEqual(page.deleted, [])

    def test_catches_up_every_older_bump_only(self):
        # The first cleanup builds the inventory from one full scan; only own
        # template-matching replies (70 and 80) are older bumps to delete.
        import bahamut_auto_bump as mod
        state = {"pending_bump": {"thread_url": self.url, "before_sn": 100}}
        all_posts = [
            PostInfo(1, "1", True, "2026-01-01 09:00:00", True),
            PostInfo(2, "70", True, "2026-01-02 09:00:00", True),
            PostInfo(3, "75", True, "2026-01-02 12:00:00", False),
            PostInfo(4, "80", True, "2026-01-03 09:00:00", True),
            PostInfo(5, "90", False, "2026-01-04 09:00:00", True),
            PostInfo(6, "150", True, "2026-01-05 09:00:00", True),
        ]
        scans = []
        saved = mod.collect_posts
        mod.collect_posts = lambda page, config, state=None, skip_seen=False: scans.append(skip_seen) or all_posts
        try:
            done, page, state = self._run(state, all_posts[-1:], self._config(enabled=True, dry_run=False))
        finally:
            mod.collect_posts = saved
        self.assertTrue(done)
        self.assertEqual(scans, [False])
        self.assertEqual(page.deleted, ["80", "70"])
        self.assertEqual(page.verified, ["80", "70"])
        self.assertEqual([entry["sn"] for entry in state["bump_inventory"]], ["150"])
        self.assertNotIn("pending_bump", state)

    def test_existing_inventory_gets_the_new_bump_and_needs_no_scan(self):
        state = {
            "pending_bump": {"thread_url": self.url, "before_sn": 100},
            "bump_inventory": [{"sn": "70", "floor": 2, "date": "2026-01-02"}, {"sn": "80", "floor": 4, "date": "2026-01-03"}],
        }
        posts = [PostInfo(6, "150", True, "2026-01-05 09:00:00", True)]
        done, page, state = self._run(state, posts, self._config(enabled=True, dry_run=False))
        self.assertTrue(done)
        self.assertEqual(page.deleted, ["80", "70"])
        self.assertEqual([entry["sn"] for entry in state["bump_inventory"]], ["150"])

    def test_edited_inventory_reply_is_kept_and_forgotten(self):
        state = {
            "pending_bump": {"thread_url": self.url, "before_sn": 100},
            "bump_inventory": [{"sn": "70", "floor": 2, "date": "2026-01-02"}, {"sn": "80", "floor": 4, "date": "2026-01-03"}],
        }
        posts = [PostInfo(6, "150", True, "2026-01-05 09:00:00", True)]
        current = lambda p, c, sn: sn != "80"
        done, page, state = self._run(state, posts, self._config(enabled=True, dry_run=False), current=current)
        self.assertTrue(done)
        self.assertEqual(page.deleted, ["70"])
        self.assertEqual([entry["sn"] for entry in state["bump_inventory"]], ["150"])

    def test_recovery_adds_confirmed_bump_missing_from_inventory(self):
        state = {
            "pending_bump": {"thread_url": self.url, "before_sn": 100, "posted_sn": "150", "posted_date": "2026-01-05"},
            "bump_inventory": [{"sn": "80", "floor": 4, "date": "2026-01-03"}],
        }
        posts = [PostInfo(4, "80", True, "2026-01-03 09:00:00", True), PostInfo(6, "150", True, "2026-01-05 09:00:00", True)]
        done, page, state = self._run(state, posts, self._config(enabled=True, dry_run=False))
        self.assertTrue(done)
        self.assertEqual(page.deleted, ["80"])
        self.assertEqual([entry["sn"] for entry in state["bump_inventory"]], ["150"])

    def test_missing_reply_reads_only_the_previous_page(self):
        import bahamut_auto_bump as mod
        state = {"pending_bump": {"thread_url": self.url, "before_sn": 100}, "last_page": 21}
        loaded = []
        saved = (mod._goto, mod._read_current_page_posts)
        mod._goto = lambda page, url, config: loaded.append(url)
        mod._read_current_page_posts = lambda page, config, first_page=False: [PostInfo(30, "150", True, "2026-01-05 09:00:00", True)]
        try:
            done, page, state = self._run(state, [PostInfo(31, "160", False, "2026-01-05 09:10:00")], self._config())
        finally:
            mod._goto, mod._read_current_page_posts = saved
        self.assertTrue(done)
        self.assertEqual(loaded, [f"{self.url}&page=20"])

    def test_dry_run_deletes_nothing(self):
        state = {"pending_bump": {"thread_url": self.url, "before_sn": 100}}
        state["bump_inventory"] = [{"sn": "80", "floor": 2, "date": "2026-01-04"}]
        posts = [PostInfo(2, "80", True, "2026-01-04 09:00:00", True), PostInfo(3, "150", True, "2026-01-05 09:00:00", True)]
        done, page, state = self._run(state, posts, self._config(enabled=True, dry_run=True))
        self.assertTrue(done)
        self.assertEqual(page.deleted, [])

    def test_failed_cleanup_keeps_pending_for_retry(self):
        def fail(p, c, post):
            raise CannotConfirm("delete failed")
        state = {"pending_bump": {"thread_url": self.url, "before_sn": 100}}
        state["bump_inventory"] = [{"sn": "80", "floor": 2, "date": "2026-01-04"}]
        posts = [PostInfo(2, "80", True, "2026-01-04 09:00:00", True), PostInfo(3, "150", True, "2026-01-05 09:00:00", True)]
        with self.assertRaises(CannotConfirm):
            self._run(state, posts, self._config(enabled=True, dry_run=False), delete=fail)
        self.assertEqual(state["pending_bump"]["posted_sn"], "150")

    def test_unrecognized_bump_is_confirmed_then_reported(self):
        # A template/markup mismatch must not block tomorrow's bump, but must not be silent.
        state = {"pending_bump": {"thread_url": self.url, "before_sn": 100}}
        posts = [PostInfo(2, "80", True, "2026-01-04 09:00:00", True), PostInfo(3, "150", True, "2026-01-05 09:00:00", False)]
        with self.assertRaises(CannotConfirm):
            self._run(state, posts, self._config(enabled=True, dry_run=False))
        self.assertEqual(state["last_confirmed_date"], "2026-01-05")
        self.assertNotIn("pending_bump", state)

    def test_rejects_pending_from_other_thread(self):
        state = {"pending_bump": {"thread_url": "https://other", "before_sn": 1}}
        with self.assertRaises(CannotConfirm):
            self._run(state, [], self._config())


class FakeResponse:
    def __init__(self, status, headers=None):
        self.status = status
        self.headers = headers or {}


class RateLimitedPage:
    """Returns HTTP 429 for the first `limited` navigations, then 200."""

    def __init__(self, limited, title="巴哈姆特"):
        self.limited = limited
        self.visits = []
        self._title = title
        self.url = ""

    def goto(self, url, wait_until=None):
        self.visits.append(url)
        self.url = url
        if len(self.visits) <= self.limited:
            return FakeResponse(429)
        return FakeResponse(200)

    def title(self):
        return "巴哈姆特電玩資訊站 -- 系統維修中" if len(self.visits) <= self.limited else self._title


class RateLimitTests(unittest.TestCase):
    def _goto(self, page, retries=3):
        import bahamut_auto_bump as mod
        sleeps = []
        saved = mod.time.sleep
        mod.time.sleep = sleeps.append
        mod._last_navigation = 0.0
        config = {"browser": {"navigation_interval_seconds": 0, "navigation_jitter_seconds": 0, "rate_limit_wait_seconds": 10, "rate_limit_retries": retries}}
        try:
            mod._goto(page, "https://forum.gamer.com.tw/C.php?bsn=1&snA=2", config)
        finally:
            mod.time.sleep = saved
        return sleeps

    def test_waits_out_rate_limit_then_succeeds(self):
        page = RateLimitedPage(limited=2)
        sleeps = self._goto(page)
        self.assertEqual(len(page.visits), 3)
        self.assertEqual(sleeps, [10, 20])

    def test_persistent_rate_limit_fails_closed(self):
        page = RateLimitedPage(limited=10)
        with self.assertRaises(CannotConfirm) as ctx:
            self._goto(page, retries=2)
        self.assertEqual(len(page.visits), 3)
        self.assertIn("429", str(ctx.exception))
        self.assertIsInstance(ctx.exception, RateLimited)
        self.assertNotIn("snA", str(ctx.exception))

    def test_no_wait_without_rate_limit(self):
        page = RateLimitedPage(limited=0)
        self.assertEqual(self._goto(page), [])


class FakeLink:
    def __init__(self, href):
        self.href = href

    def count(self):
        return 1

    def is_visible(self):
        return True

    def evaluate(self, script):
        return self.href


class CoverPage(RateLimitedPage):
    def __init__(self, href):
        super().__init__(limited=0)
        self.href = href

    def locator(self, selector):
        page = self

        class Locator:
            @property
            def first(self):
                return FakeLink(page.href) if ".sky" in selector else type("Missing", (), {"count": lambda s: 0})()

        return Locator()


class HomepageCoverTests(unittest.TestCase):
    def _enter(self, page):
        import bahamut_auto_bump as mod
        saved = mod.time.sleep
        mod.time.sleep = lambda s: None
        try:
            mod._enter_from_homepage_cover(page, {"selectors": {}, "browser": {"navigation_interval_seconds": 0}})
        finally:
            mod.time.sleep = saved

    def test_follows_cover_link_to_homepage(self):
        page = CoverPage("https://www.gamer.com.tw/index.php?ad=N")
        self._enter(page)
        self.assertEqual(page.visits, ["https://www.gamer.com.tw/index.php?ad=N"])

    def test_rejects_cover_link_to_other_host(self):
        page = CoverPage("https://ads.example.com/index.php")
        with self.assertRaises(CannotConfirm):
            self._enter(page)
        self.assertEqual(page.visits, [])


class StateRoundTripTests(unittest.TestCase):
    def test_write_then_read_preserves_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            payload = {"last_confirmed_date": "2026-01-05", "pending_bump": {"before_sn": 5}}
            write_state(path, payload)
            self.assertEqual(read_state(path), payload)

    def test_missing_state_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(read_state(Path(tmp) / "absent.json"), {})

    def test_corrupt_state_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("not json", encoding="utf-8")
            with self.assertRaises(CannotConfirm):
                read_state(path)



class FailureNoticeTests(unittest.TestCase):
    def test_the_same_failure_is_reported_once_a_day(self):
        from bahamut_auto_bump import FailureNotice

        notice = FailureNotice()
        self.assertTrue(notice.should_send("auth", "session expired", "2026-11-01"))
        self.assertFalse(notice.should_send("auth", "session expired", "2026-11-01"))
        self.assertTrue(notice.should_send("auth", "session expired", "2026-11-02"))

    def test_a_new_reason_or_a_success_reports_again(self):
        from bahamut_auto_bump import FailureNotice

        notice = FailureNotice()
        notice.should_send("auth", "session expired", "2026-11-01")
        self.assertTrue(notice.should_send("layout", "selector missing", "2026-11-01"))
        notice.reset()
        self.assertTrue(notice.should_send("layout", "selector missing", "2026-11-01"))


class ChallengedPage:
    def __init__(self, title, headers=None, status=200):
        self._title = title
        self.response = FakeResponse(status, headers)
        self.visits = []
        self.url = ""

    def goto(self, url, wait_until=None):
        self.visits.append(url)
        self.url = url
        return self.response

    def title(self):
        return self._title


class AntiBotChallengeTests(unittest.TestCase):
    config = {"browser": {"navigation_interval_seconds": 0, "rate_limit_retries": 3, "challenge_auto_solve_seconds": 0}}

    def _goto(self, page):
        import bahamut_auto_bump as mod
        mod._last_navigation = 0.0
        mod._goto(page, "https://www.gamer.com.tw/", self.config)

    def test_cloudflare_header_is_a_challenge(self):
        page = ChallengedPage("巴哈姆特電玩資訊站", {"cf-mitigated": "challenge"}, status=403)
        with self.assertRaises(AntiBotChallenge):
            self._goto(page)
        self.assertEqual(len(page.visits), 1)

    def test_bahamut_challenge_titles_are_challenges(self):
        for title in ("巴哈姆特電玩資訊站 - 系統異常回報", "請稍候..."):
            with self.subTest(title=title), self.assertRaises(AntiBotChallenge) as ctx:
                self._goto(ChallengedPage(title))
            self.assertIn(title, str(ctx.exception))

    def test_normal_page_passes(self):
        self._goto(ChallengedPage("巴哈姆特電玩資訊站"))

    def test_challenge_is_reported_as_auth(self):
        self.assertEqual(notification_kind(AntiBotChallenge("blocked")), "auth")

    def test_challenge_auto_resolve_waits_then_passes(self):
        """When the challenge clears mid-wait, _goto succeeds."""
        import bahamut_auto_bump as mod

        class ResolvingPage(ChallengedPage):
            """Simulates a challenge that resolves after two title() checks."""
            def __init__(self):
                super().__init__("請稍候...", {}, status=200)
                self._checks = 0

            def title(self):
                self._checks += 1
                return "請稍候..." if self._checks <= 2 else "巴哈姆特電玩資訊站"

            def wait_for_load_state(self, *a, **kw):
                pass

            def frame_locator(self, *a, **kw):
                class _Empty:
                    def locator(self, *a, **kw):
                        return self
                    def count(self):
                        return 0
                    def first(self):
                        return self
                return _Empty()

            def locator(self, *a, **kw):
                class _Empty:
                    def count(self):
                        return 0
                    def is_visible(self):
                        return False
                return _Empty()

        page = ResolvingPage()
        config = {"browser": {"navigation_interval_seconds": 0, "rate_limit_retries": 0, "challenge_auto_solve_seconds": 5}}
        mod._last_navigation = 0.0
        # Should not raise — challenge resolves before timeout
        mod._goto(page, "https://www.gamer.com.tw/", config)

    def test_challenge_auto_resolve_disabled_raises_immediately(self):
        """With challenge_auto_solve_seconds=0, behaviour matches the old code."""
        page = ChallengedPage("請稍候...", {"cf-mitigated": "challenge"}, status=403)
        config = {"browser": {"navigation_interval_seconds": 0, "rate_limit_retries": 0, "challenge_auto_solve_seconds": 0}}
        import bahamut_auto_bump as mod
        mod._last_navigation = 0.0
        with self.assertRaises(AntiBotChallenge):
            mod._goto(page, "https://www.gamer.com.tw/", config)
        self.assertEqual(len(page.visits), 1)


class LoginPauseTests(unittest.TestCase):
    def setUp(self):
        import bahamut_auto_bump as mod
        self.mod = mod
        self.saved = (mod.verify_imported_session, mod.login_from_homepage)
        self.logins = []

        def expired(page, config):
            raise CannotConfirm("session expired")

        mod.verify_imported_session = expired
        self.tmp = tempfile.TemporaryDirectory()
        session = Path(self.tmp.name) / "session.json"
        session.write_text("{}", encoding="utf-8")
        self.state = Path(self.tmp.name) / "state.json"
        self.config = {
            "browser": {"storage_state": str(session), "challenge_login_pause_seconds": 3600},
            "schedule": {"timezone": "Asia/Taipei", "state_file": str(self.state)},
        }

    def tearDown(self):
        self.mod.verify_imported_session, self.mod.login_from_homepage = self.saved
        self.tmp.cleanup()

    def _login(self, outcome):
        def login(page, config):
            self.logins.append(outcome)
            if outcome:
                raise outcome

        self.mod.login_from_homepage = login

    def _pause(self):
        return read_state(self.state).get("login_pause")

    def _expire_pause(self):
        state = read_state(self.state)
        state["login_pause"]["until"] = 0
        write_state(self.state, state)

    def test_challenged_login_is_not_retried_during_the_pause(self):
        self._login(AntiBotChallenge("homepage challenged"))
        with self.assertRaises(AntiBotChallenge) as first:
            self.mod.authenticate(None, self.config)
        with self.assertRaises(AntiBotChallenge) as second:
            self.mod.authenticate(None, self.config)
        self.assertEqual(len(self.logins), 1)
        self.assertEqual(str(first.exception), str(second.exception))
        self.assertIn("/session", str(first.exception))

    def test_pause_survives_a_restart_and_keeps_pending_bump(self):
        write_state(self.state, {"pending_bump": {"before_max_sn": 1}})
        self._login(AntiBotChallenge("homepage challenged"))
        with self.assertRaises(AntiBotChallenge):
            self.mod.authenticate(None, self.config)
        state = read_state(self.state)
        self.assertEqual(state["pending_bump"], {"before_max_sn": 1})
        self.assertEqual(state["login_pause"]["strikes"], 1)

    def test_each_further_challenge_doubles_the_pause_up_to_the_cap(self):
        self.config["browser"]["challenge_login_pause_max_seconds"] = 10000
        self._login(AntiBotChallenge("homepage challenged"))
        lengths = []
        for _ in range(4):
            with self.assertRaises(AntiBotChallenge) as ctx:
                self.mod.authenticate(None, self.config)
            lengths.append(ctx.exception)
            self._expire_pause()
        self.assertEqual(self._pause()["strikes"], 4)
        self.assertEqual(
            [self.mod.login_pause_seconds(self.config, n) for n in (1, 2, 3, 4)],
            [3600, 7200, 10000, 10000],
        )
        self.assertIn("paused for 10000 seconds", str(lengths[-1]))

    def test_login_is_retried_after_the_pause_and_success_clears_it(self):
        self._login(AntiBotChallenge("homepage challenged"))
        with self.assertRaises(AntiBotChallenge):
            self.mod.authenticate(None, self.config)
        self._expire_pause()
        self._login(None)
        self.mod.authenticate(None, self.config)
        self.assertEqual(len(self.logins), 2)
        self.assertIsNone(self._pause())

    def test_valid_session_is_used_during_the_pause(self):
        write_state(self.state, {"login_pause": {"until": 9e18, "strikes": 1, "message": "paused"}})
        self.mod.verify_imported_session = lambda page, config: None
        self._login(None)
        self.mod.authenticate(None, self.config)
        self.assertEqual(self.logins, [])


class ChallengeNoticeTests(unittest.TestCase):
    def test_alternating_titles_and_pause_times_are_one_notice(self):
        from bahamut_auto_bump import FailureNotice

        notice = FailureNotice()
        base = "blocked www.gamer.com.tw/; title={}; challenged {} time(s) in a row, paused for {} seconds (until {})"
        self.assertTrue(notice.should_send("auth", base.format("'巴哈姆特電玩資訊站 - 系統異常回報'", 1, 21600, "11-06 22:37"), "2026-11-07"))
        self.assertFalse(notice.should_send("auth", base.format("'請稍候...'", 2, 43200, "11-07 09:00"), "2026-11-07"))
        self.assertTrue(notice.should_send("auth", base.format("'請稍候...'", 2, 43200, "11-07 09:00"), "2026-11-08"))


class SessionUploadWakeTests(unittest.TestCase):
    def test_uploaded_session_ends_the_retry_sleep(self):
        import threading
        import time
        import bahamut_auto_bump as mod

        class Notifier:
            session_uploaded = threading.Event()

        notifier = Notifier()
        threading.Timer(0.05, notifier.session_uploaded.set).start()
        started = time.monotonic()
        mod.sleep_with_telegram(30, notifier)
        self.assertLess(time.monotonic() - started, 5)

    def test_sleep_ends_at_the_deadline_without_an_upload(self):
        import threading
        import time
        import bahamut_auto_bump as mod

        class Notifier:
            session_uploaded = threading.Event()

        started = time.monotonic()
        mod.sleep_with_telegram(0.05, Notifier())
        self.assertGreaterEqual(time.monotonic() - started, 0.04)


class CommandThreadTests(unittest.TestCase):
    def test_test_commands_are_refused_while_a_run_holds_the_browser(self):
        import bahamut_auto_bump as mod

        def no_browser(*args, **kwargs):
            raise AssertionError("Chrome must not start while a run is in progress")

        saved = mod.chrome_page
        mod.chrome_page = no_browser
        try:
            with mod._BROWSER_BUSY:
                with self.assertRaises(CannotConfirm):
                    mod.test_automatic_login({})
                with self.assertRaises(CannotConfirm):
                    mod.test_imported_session({})
        finally:
            mod.chrome_page = saved
        self.assertFalse(mod._BROWSER_BUSY.locked())

    def test_group_member_without_admin_user_id_is_ignored(self):
        events = []
        notifier = TelegramNotifier.__new__(TelegramNotifier)
        notifier.config = {}
        notifier.admin_chat_id = "-1001"
        notifier.admin_user_ids = {"42"}
        notifier.offset = 0
        notifier.awaiting_session = False
        notifier._write_state = lambda: None
        notifier._command_reply = lambda text: events.append(text)
        notifier._api = lambda method, params: {"result": [
            {"update_id": 5, "message": {"chat": {"id": -1001}, "from": {"id": 7}, "text": "/help"}},
            {"update_id": 6, "message": {"chat": {"id": -1001}, "text": "/help"}},
        ]}
        notifier.poll_commands()
        self.assertEqual(events, [])
        notifier._api = lambda method, params: {"result": [
            {"update_id": 7, "message": {"chat": {"id": -1001}, "from": {"id": 42}, "text": "/help"}},
        ]}
        notifier.poll_commands()
        self.assertEqual(len(events), 1)

    def test_slow_test_command_is_acknowledged_before_it_runs(self):
        import bahamut_auto_bump as mod

        events = []
        notifier = TelegramNotifier.__new__(TelegramNotifier)
        notifier.config = {}
        notifier.admin_chat_id = "1"
        notifier.admin_user_ids = set()
        notifier.offset = 0
        notifier.awaiting_session = False
        notifier._write_state = lambda: None
        notifier._command_reply = lambda text: events.append(("reply", text))
        notifier._api = lambda method, params: {"result": [
            {"update_id": 5, "message": {"chat": {"id": 1}, "from": {"id": 1}, "text": "/test_cookie"}},
        ]}
        saved = mod.test_imported_session
        mod.test_imported_session = lambda config: events.append(("test", ""))
        try:
            notifier.poll_commands()
        finally:
            mod.test_imported_session = saved
        self.assertEqual([kind for kind, _ in events], ["reply", "test", "reply"])
        self.assertIn("正在測試", events[0][1])
        self.assertIn("測試成功", events[2][1])

    def test_polling_thread_survives_a_failing_command(self):
        import threading
        import bahamut_auto_bump as mod

        notifier = TelegramNotifier.__new__(TelegramNotifier)
        notifier.config = {"telegram": {"poll_interval_seconds": 1}}
        calls = []
        third = threading.Event()

        def poll():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            if len(calls) >= 3:
                third.set()

        notifier.poll_commands = poll
        saved = mod.time.sleep
        mod.time.sleep = lambda seconds: saved(0.001)
        try:
            thread = notifier.start_polling()
            self.assertTrue(third.wait(5))
        finally:
            mod.time.sleep = saved
        self.assertTrue(thread.daemon)


class BrowserProxyTests(unittest.TestCase):
    def test_no_proxy_by_default(self):
        from bahamut_auto_bump import browser_proxy

        self.assertIsNone(browser_proxy({"browser": {}}))

    def test_proxy_with_credentials(self):
        from bahamut_auto_bump import browser_proxy

        config = {"browser": {"proxy": "http://vps:3128", "proxy_username": "u", "proxy_password": "p"}}
        self.assertEqual(browser_proxy(config), {"server": "http://vps:3128", "username": "u", "password": "p"})

    def test_bad_proxies_are_rejected(self):
        from bahamut_auto_bump import ConfigError, browser_proxy

        for browser in ({"proxy": "vps:1080"}, {"proxy": "socks5://vps:1080", "proxy_username": "u"}):
            with self.subTest(browser=browser), self.assertRaises(ConfigError):
                browser_proxy({"browser": browser})


class SaveSessionTests(unittest.TestCase):
    def test_refreshed_cookies_replace_the_file_privately(self):
        import bahamut_auto_bump as mod

        class Context:
            def storage_state(self):
                return {"cookies": [{"name": "BAHARUNE", "value": "new"}], "origins": []}

        page = type("Page", (), {"context": Context()})()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.json"
            path.write_text('{"cookies": []}', encoding="utf-8")
            mod._save_session(page, {"browser": {"storage_state": str(path)}})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["cookies"][0]["value"], "new")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual([item.name for item in Path(tmp).iterdir()], ["session.json"])


class ScheduleCapTests(unittest.TestCase):
    def test_late_schedule_with_jitter_stays_on_the_same_day(self):
        import bahamut_auto_bump as mod
        tz = ZoneInfo("Asia/Taipei")
        config = {"schedule": {"time": "23:59", "schedule_jitter_seconds": 1800}}
        for day in range(1, 29):
            now = datetime(2026, 11, day, 12, 0, tzinfo=tz)
            due = mod.scheduled_due(now, config)
            self.assertEqual(due.date(), now.date())
        config = {"schedule": {"time": "09:00", "schedule_jitter_seconds": 1800}}
        now = datetime(2026, 11, 15, 8, 0, tzinfo=tz)
        due = mod.scheduled_due(now, config)
        self.assertGreaterEqual(due, datetime(2026, 11, 15, 9, 0, tzinfo=tz))


if __name__ == "__main__":
    unittest.main()
