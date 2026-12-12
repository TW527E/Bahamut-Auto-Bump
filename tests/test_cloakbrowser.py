import importlib.util
import inspect
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import bahamut_auto_bump as mod
import diagnose_access
import export_bahamut_session
from bahamut_auto_bump import CannotConfirm, ConfigError


class FakeLicenseError(RuntimeError):
    pass


class FakePage:
    def __init__(self):
        self.closed = False

    def goto(self, url, wait_until=None):
        return None


class FakeContext:
    def __init__(self, *, pages=None, storage_state=None, fail_storage_state=False, fail_new_page=False):
        if fail_storage_state and storage_state is not None:
            raise ValueError("malformed storage state")
        self.pages = list(pages or [])
        self._storage_state_arg = storage_state
        self.fail_new_page = fail_new_page
        self.closed = False
        self.init_scripts = []
        self.routes = []
        self.new_page_calls = 0

    def add_init_script(self, script):
        self.init_scripts.append(script)

    def route(self, pattern, handler):
        self.routes.append((pattern, handler))

    def new_page(self):
        self.new_page_calls += 1
        if self.fail_new_page:
            raise RuntimeError("new_page failed")
        page = FakePage()
        self.pages.append(page)
        return page

    def storage_state(self, path=None):
        payload = {"cookies": [{"name": "BAHARUNE", "value": "secret"}], "origins": []}
        if path is not None:
            Path(path).write_text(json.dumps(payload), encoding="utf-8")
        return payload

    def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, *, fail_storage_state=False, fail_new_page=False, fail_close=False):
        self.closed = False
        self.context_calls = []
        self.contexts = []
        self.fail_storage_state = fail_storage_state
        self.fail_new_page = fail_new_page
        self.fail_close = fail_close

    def new_context(self, **kwargs):
        self.context_calls.append(kwargs)
        ctx = FakeContext(
            storage_state=kwargs.get("storage_state"),
            fail_storage_state=self.fail_storage_state,
            fail_new_page=self.fail_new_page,
        )
        self.contexts.append(ctx)
        return ctx

    def close(self):
        self.closed = True
        if self.fail_close:
            raise RuntimeError("close failed http://u:closepass@127.0.0.1:8888")


def _make_fake_cloakbrowser(
    *,
    browser=None,
    persistent_ctx=None,
    launch_error=None,
    build_launch_options_result=None,
    license_codes=None,
    denial_code_from_file=None,
    include_build_launch_options=True,
):
    root = types.ModuleType("cloakbrowser")
    root.CloakBrowserLicenseError = FakeLicenseError
    root.launch_calls = []
    root.persistent_calls = []
    root.build_launch_options_calls = []

    def launch(**kwargs):
        root.launch_calls.append(kwargs)
        if launch_error is not None:
            raise launch_error
        return browser or FakeBrowser()

    def launch_persistent_context(**kwargs):
        root.persistent_calls.append(kwargs)
        if launch_error is not None:
            raise launch_error
        return persistent_ctx or FakeContext(pages=[FakePage()])

    def build_launch_options(**kwargs):
        root.build_launch_options_calls.append(kwargs)
        if launch_error is not None:
            raise launch_error
        if build_launch_options_result is not None:
            return dict(build_launch_options_result)
        return {
            "executable_path": "/opt/cloak/chrome",
            "args": ["--no-sandbox", "--fingerprint=12345"],
            "headless": kwargs.get("headless", True),
        }

    root.launch = launch
    root.launch_persistent_context = launch_persistent_context
    if include_build_launch_options:
        root.build_launch_options = build_launch_options

    cfg_mod = types.ModuleType("cloakbrowser.config")
    cfg_mod.seed_calls = []

    def persistent_seed_args(user_data_dir, stealth_args, args):
        cfg_mod.seed_calls.append((user_data_dir, stealth_args, args))
        return ["--fingerprint=99999", *(args or [])]

    cfg_mod.persistent_seed_args = persistent_seed_args

    lic_mod = types.ModuleType("cloakbrowser.license")
    lic_mod.LICENSE_STATUS_FILE_ENV = "CLOAKBROWSER_LICENSE_STATUS_FILE"
    codes = dict(license_codes or {76: "session limit reached", 77: "invalid license"})

    def license_error_for_code(code):
        msg = codes.get(code)
        return FakeLicenseError(msg) if msg else None

    def read_denial_file(path):
        return denial_code_from_file

    lic_mod.license_error_for_code = license_error_for_code
    lic_mod.read_denial_file = read_denial_file

    return {
        "cloakbrowser": root,
        "cloakbrowser.config": cfg_mod,
        "cloakbrowser.license": lic_mod,
    }


class CloakBrowserConfigTests(unittest.TestCase):
    MINIMAL = """
[thread]
url = "https://forum.gamer.com.tw/C.php?bsn=1&snA=2"
[selectors]
[browser]
{browser_lines}
[schedule]
timezone = "Asia/Taipei"
time = "09:00"
retry_interval_seconds = 900
[telegram]
bot_token = "t"
target_chat_id = "-100"
admin_chat_id = "1"
"""

    def test_browser_engine_defaults_and_validation(self):
        self.assertEqual(mod.browser_engine({"browser": {}}), "chrome")
        self.assertEqual(mod.browser_engine({"browser": {"engine": " CloakBrowser "}}), "cloakbrowser")
        with self.assertRaises(ConfigError):
            mod.browser_engine({"browser": {"engine": "firefox"}})

    def test_load_config_validates_cloakbrowser_fields_only_when_selected(self):
        for bad_lines in (
            'engine = "webkit"',
            'engine = "cloakbrowser"\nhuman_preset = "robot"',
            'engine = "cloakbrowser"\ncloakbrowser_release_channel = "nightly"',
        ):
            with self.subTest(bad_lines=bad_lines), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "config.toml"
                path.write_text(self.MINIMAL.format(browser_lines=bad_lines), encoding="utf-8")
                with self.assertRaises(ConfigError):
                    mod.load_config(path)

        # Switching back to chrome with stale CloakBrowser-only values must still load.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(
                self.MINIMAL.format(
                    browser_lines='engine = "chrome"\nhuman_preset = "robot"\ncloakbrowser_release_channel = "nightly"'
                ),
                encoding="utf-8",
            )
            loaded = mod.load_config(path)
            self.assertEqual(mod.browser_engine(loaded), "chrome")

    def test_proxy_url_parsing_and_socks5_auth(self):
        chrome_cfg = {
            "browser": {
                "engine": "chrome",
                "proxy": "socks5://127.0.0.1:1080",
                "proxy_username": "u",
                "proxy_password": "p",
            }
        }
        with self.assertRaises(ConfigError):
            mod.browser_proxy(chrome_cfg)

        # Inline SOCKS5 creds rejected for chrome, accepted for cloakbrowser.
        with self.assertRaises(ConfigError):
            mod.browser_proxy({"browser": {"engine": "chrome", "proxy": "socks5://u:p@127.0.0.1:1080"}})

        cloak_inline = mod.browser_proxy({
            "browser": {"engine": "cloakbrowser", "proxy": "socks5://u:p%40ss%3D1@127.0.0.1:1080"}
        })
        self.assertEqual(
            cloak_inline,
            {"server": "socks5://127.0.0.1:1080", "username": "u", "password": "p@ss=1"},
        )

        # Inline HTTP creds parsed into separate fields for both engines, including IPv6.
        http_inline = mod.browser_proxy({
            "browser": {"engine": "chrome", "proxy": "http://user:p%40ss@[::1]:8888"}
        })
        self.assertEqual(
            http_inline,
            {"server": "http://[::1]:8888", "username": "user", "password": "p@ss"},
        )

    def test_redact_proxy_credentials(self):
        raw = (
            "Failed to launch: --proxy-server=socks5://alice:s3cr%40t@127.0.0.1:1080 "
            "and http://bob:pw@proxy.local:3128"
        )
        redacted = mod._redact_proxy_credentials(raw)
        self.assertNotIn("s3cr%40t", redacted)
        self.assertNotIn("pw", redacted)
        self.assertIn("socks5://***@127.0.0.1:1080", redacted)
        self.assertIn("http://***@proxy.local:3128", redacted)

    def test_launch_kwargs_defaults_geoip_and_omits_empty_optionals(self):
        base_cfg = {
            "browser": {
                "engine": "cloakbrowser",
                "executable_path": "/usr/bin/google-chrome-stable",
                "cloakbrowser_license_key": "",
                "cloakbrowser_version": "",
                "cloakbrowser_release_channel": "",
            },
            "schedule": {"timezone": "Asia/Taipei"},
        }
        with self.assertLogs(mod.LOG, level="WARNING"):
            kwargs = mod._cloakbrowser_launch_kwargs(base_cfg)
        self.assertEqual(kwargs["locale"], "zh-TW")
        self.assertEqual(kwargs["timezone"], "Asia/Taipei")
        self.assertFalse(kwargs["geoip"])
        self.assertTrue(kwargs["humanize"])
        self.assertEqual(kwargs["human_preset"], "default")
        self.assertNotIn("executable_path", kwargs)
        self.assertNotIn("license_key", kwargs)
        self.assertNotIn("browser_version", kwargs)
        self.assertNotIn("release_channel", kwargs)
        self.assertNotIn("proxy", kwargs)

        geoip_cfg = {
            "browser": {
                "engine": "cloakbrowser",
                "geoip": True,
                "humanize": False,
                "human_preset": "careful",
                "cloakbrowser_license_key": "cb_test",
                "cloakbrowser_version": "158.0.0.1",
                "cloakbrowser_release_channel": "preview",
            },
            "schedule": {"timezone": "Asia/Taipei"},
        }
        geo_kwargs = mod._cloakbrowser_launch_kwargs(geoip_cfg)
        self.assertIsNone(geo_kwargs["locale"])
        self.assertIsNone(geo_kwargs["timezone"])
        self.assertTrue(geo_kwargs["geoip"])
        self.assertFalse(geo_kwargs["humanize"])
        self.assertEqual(geo_kwargs["human_preset"], "careful")
        self.assertEqual(geo_kwargs["license_key"], "cb_test")
        self.assertEqual(geo_kwargs["browser_version"], "158.0.0.1")
        self.assertEqual(geo_kwargs["release_channel"], "preview")

        override_cfg = {
            "browser": {
                "engine": "cloakbrowser",
                "geoip": True,
                "locale": "en-US",
                "timezone": "America/New_York",
            },
            "schedule": {"timezone": "Asia/Taipei"},
        }
        ov_kwargs = mod._cloakbrowser_launch_kwargs(override_cfg)
        self.assertEqual(ov_kwargs["locale"], "en-US")
        self.assertEqual(ov_kwargs["timezone"], "America/New_York")


class CloakBrowserPageTests(unittest.TestCase):
    def test_non_persistent_with_storage_state_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_file = Path(tmp) / "session.json"
            session_file.write_text(json.dumps({"cookies": []}), encoding="utf-8")
            browser = FakeBrowser()
            modules = _make_fake_cloakbrowser(browser=browser)
            config = {
                "browser": {"engine": "cloakbrowser", "storage_state": str(session_file), "headless": True},
                "schedule": {"timezone": "Asia/Taipei"},
            }
            with mock.patch.dict(sys.modules, modules):
                with mod.chrome_page(config) as page:
                    self.assertIsInstance(page, FakePage)
                    self.assertIn(id(page), mod._page_session_generation)
            self.assertNotIn(id(page), mod._page_session_generation)
            self.assertEqual(len(modules["cloakbrowser"].launch_calls), 1)
            self.assertEqual(browser.context_calls, [{"storage_state": str(session_file)}])
            self.assertEqual(browser.contexts[0].init_scripts, [])
            self.assertEqual(browser.contexts[0].routes, [])
            self.assertTrue(browser.contexts[0].closed)
            self.assertTrue(browser.closed)

    def test_non_persistent_closes_browser_on_exception_and_falls_back_on_bad_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_file = Path(tmp) / "bad.json"
            session_file.write_text("not-json", encoding="utf-8")
            browser = FakeBrowser(fail_storage_state=True)
            modules = _make_fake_cloakbrowser(browser=browser)
            config = {
                "browser": {"engine": "cloakbrowser", "storage_state": str(session_file)},
                "schedule": {"timezone": "Asia/Taipei"},
            }
            with mock.patch.dict(sys.modules, modules):
                with self.assertRaises(RuntimeError):
                    with mod.chrome_page(config):
                        raise RuntimeError("boom")
            self.assertEqual(
                browser.context_calls,
                [{"storage_state": str(session_file)}, {}],
            )
            self.assertTrue(browser.contexts[0].closed)
            self.assertTrue(browser.closed)

    def test_fault_injection_new_page_close_failure_and_proxy_redaction(self):
        browser = FakeBrowser(fail_new_page=True, fail_close=True)
        modules = _make_fake_cloakbrowser(browser=browser)
        config = {"browser": {"engine": "cloakbrowser"}, "schedule": {"timezone": "Asia/Taipei"}}
        with mock.patch.dict(sys.modules, modules):
            with self.assertRaises(RuntimeError) as ctx:
                with mod.chrome_page(config):
                    pass
        # Primary new_page error is preserved even when handle.close() also fails.
        self.assertEqual(str(ctx.exception), "new_page failed")
        self.assertTrue(browser.contexts[0].closed)
        self.assertTrue(browser.closed)

        # Launch error containing proxy credentials is redacted before surfacing.
        modules_secret = _make_fake_cloakbrowser(
            launch_error=RuntimeError("spawn --proxy-server=socks5://u:topsecret@127.0.0.1:1080 failed")
        )
        with mock.patch.dict(sys.modules, modules_secret):
            with self.assertRaises(CannotConfirm) as ctx2:
                with mod.chrome_page(config):
                    pass
        self.assertNotIn("topsecret", str(ctx2.exception))
        self.assertIn("socks5://***@127.0.0.1:1080", str(ctx2.exception))

    def test_persistent_profile_and_use_session_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile"
            persistent_ctx = FakeContext(pages=[FakePage()])
            browser = FakeBrowser()
            modules = _make_fake_cloakbrowser(browser=browser, persistent_ctx=persistent_ctx)
            config = {
                "browser": {"engine": "cloakbrowser", "user_data_dir": str(profile), "headless": False},
                "schedule": {"timezone": "Asia/Taipei"},
            }
            with mock.patch.dict(sys.modules, modules):
                with mod.chrome_page(config) as page:
                    self.assertIs(page, persistent_ctx.pages[0])
            self.assertEqual(len(modules["cloakbrowser"].persistent_calls), 1)
            self.assertEqual(modules["cloakbrowser"].persistent_calls[0]["user_data_dir"], str(profile))
            self.assertEqual(persistent_ctx.init_scripts, [])
            self.assertEqual(persistent_ctx.routes, [])
            self.assertTrue(persistent_ctx.closed)

            session_file = Path(tmp) / "session.json"
            session_file.write_text("{}", encoding="utf-8")
            config["browser"]["storage_state"] = str(session_file)
            with mock.patch.dict(sys.modules, modules):
                with mod.chrome_page(config, use_session=False):
                    pass
            self.assertEqual(len(modules["cloakbrowser"].launch_calls), 1)
            self.assertEqual(browser.context_calls, [{}])

    def test_license_error_and_missing_package_raise_cannot_confirm(self):
        config = {"browser": {"engine": "cloakbrowser"}, "schedule": {"timezone": "Asia/Taipei"}}
        modules = _make_fake_cloakbrowser(launch_error=FakeLicenseError("session limit reached"))
        with mock.patch.dict(sys.modules, modules):
            with self.assertRaises(CannotConfirm) as ctx:
                with mod.chrome_page(config):
                    pass
            self.assertIn("CloakBrowser license error", str(ctx.exception))

        with mock.patch.dict(sys.modules, {"cloakbrowser": None}):
            with self.assertRaises(CannotConfirm):
                with mod.chrome_page(config):
                    pass


class CloakBrowserManualLoginTests(unittest.TestCase):
    def test_manual_login_command_uses_seed_and_proxy_without_duplication(self):
        config = {
            "thread": {"url": "https://forum.gamer.com.tw/C.php?bsn=1&snA=2"},
            "browser": {
                "engine": "cloakbrowser",
                "user_data_dir": "/srv/profile",
                "headless": True,
                "humanize": True,
                "human_preset": "careful",
            },
            "schedule": {"timezone": "Asia/Taipei"},
        }
        opts = {
            "executable_path": "/opt/cloak/chrome",
            "args": ["--no-sandbox", "--fingerprint=99999"],
            "proxy": {"server": "http://127.0.0.1:8888", "bypass": "localhost"},
            "env": {"CLOAKBROWSER_LICENSE_KEY": "cb_key"},
        }
        modules = _make_fake_cloakbrowser(build_launch_options_result=opts)
        with mock.patch.dict(sys.modules, modules):
            command, env = mod._cloakbrowser_manual_login_launch(config)
        call_kwargs = modules["cloakbrowser"].build_launch_options_calls[0]
        self.assertFalse(call_kwargs["headless"])
        self.assertNotIn("humanize", call_kwargs)
        self.assertNotIn("human_preset", call_kwargs)
        self.assertEqual(call_kwargs["args"], ["--fingerprint=99999"])
        self.assertEqual(command[0], "/opt/cloak/chrome")
        self.assertIn("--user-data-dir=/srv/profile", command)
        self.assertIn("--password-store=basic", command)
        self.assertIn("--proxy-server=http://127.0.0.1:8888", command)
        self.assertIn("--proxy-bypass-list=localhost", command)
        self.assertEqual(command[-1], config["thread"]["url"])
        self.assertEqual(env, {"CLOAKBROWSER_LICENSE_KEY": "cb_key"})

        opts_with_flag = {
            "executable_path": "/opt/cloak/chrome",
            "args": ["--proxy-server=socks5://u:p@127.0.0.1:1080"],
            "proxy": {"server": "socks5://127.0.0.1:1080"},
        }
        modules2 = _make_fake_cloakbrowser(build_launch_options_result=opts_with_flag)
        with mock.patch.dict(sys.modules, modules2):
            cmd2 = mod.manual_login_command(config)
        self.assertEqual(sum(1 for arg in cmd2 if arg.startswith("--proxy-server=")), 1)

    def test_manual_login_requires_build_launch_options(self):
        config = {
            "thread": {"url": "https://forum.gamer.com.tw/C.php?bsn=1&snA=2"},
            "browser": {"engine": "cloakbrowser", "user_data_dir": "/srv/profile"},
            "schedule": {"timezone": "Asia/Taipei"},
        }
        modules = _make_fake_cloakbrowser(include_build_launch_options=False)
        with mock.patch.dict(sys.modules, modules):
            with self.assertRaises(CannotConfirm) as ctx:
                mod._cloakbrowser_manual_login_launch(config)
        self.assertIn("0.7.3", str(ctx.exception))

    def test_manual_login_maps_license_exit_status_file_and_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile"
            config = {
                "thread": {"url": "https://forum.gamer.com.tw/C.php?bsn=1&snA=2"},
                "browser": {"engine": "cloakbrowser", "user_data_dir": str(profile)},
                "schedule": {"timezone": "Asia/Taipei", "state_file": str(Path(tmp) / "state.json")},
            }
            # 1) Exit code 76 -> CannotConfirm("CloakBrowser license error...")
            modules = _make_fake_cloakbrowser()
            with mock.patch.dict(sys.modules, modules), mock.patch.object(
                mod.subprocess, "run", return_value=types.SimpleNamespace(returncode=76)
            ):
                with self.assertRaises(CannotConfirm) as ctx:
                    mod.manual_login(config)
            self.assertIn("CloakBrowser license error", str(ctx.exception))

            # 2) Denial status file -> CannotConfirm("CloakBrowser license error...")
            opts_with_denial = {
                "executable_path": "/opt/cloak/chrome",
                "args": [],
                "env": {"CLOAKBROWSER_LICENSE_STATUS_FILE": str(Path(tmp) / "denial.json")},
            }
            modules_denial = _make_fake_cloakbrowser(
                build_launch_options_result=opts_with_denial, denial_code_from_file=76
            )
            with mock.patch.dict(sys.modules, modules_denial), mock.patch.object(
                mod.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)
            ):
                with self.assertRaises(CannotConfirm) as ctx2:
                    mod.manual_login(config)
            self.assertIn("CloakBrowser license error", str(ctx2.exception))

            # 3) Generic nonzero exit code (1) must NOT verify profile or clear pause.
            verify_calls = []
            saved_verify = mod.verify_profile_session
            mod.verify_profile_session = lambda page, cfg: verify_calls.append(1)
            try:
                with mock.patch.dict(sys.modules, modules), mock.patch.object(
                    mod.subprocess, "run", return_value=types.SimpleNamespace(returncode=1)
                ):
                    with self.assertRaises(CannotConfirm) as ctx3:
                        mod.manual_login(config)
                self.assertIn("exited with status 1", str(ctx3.exception))
                self.assertEqual(verify_calls, [])

                # Same for Chrome engine.
                chrome_cfg = {
                    **config,
                    "browser": {"engine": "chrome", "user_data_dir": str(profile), "executable_path": "/bin/true"},
                }
                with mock.patch.object(mod.subprocess, "run", return_value=types.SimpleNamespace(returncode=1)):
                    with self.assertRaises(CannotConfirm) as ctx4:
                        mod.manual_login(chrome_cfg)
                self.assertIn("exited with status 1", str(ctx4.exception))
                self.assertEqual(verify_calls, [])
            finally:
                mod.verify_profile_session = saved_verify


class ExportAndDiagnoseTests(unittest.TestCase):
    def test_exporter_has_no_license_key_flag_and_writes_private_atomic_file(self):
        parser = export_bahamut_session.build_parser()
        option_strings = {opt for action in parser._actions for opt in action.option_strings}
        self.assertNotIn("--license-key", option_strings)

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "session.json"
            # Pre-existing world-readable .tmp file must NOT be reused/overwritten with 0644 perms.
            leftover_tmp = output.with_suffix(output.suffix + ".tmp")
            leftover_tmp.write_text("stale", encoding="utf-8")
            leftover_tmp.chmod(0o644)

            browser = FakeBrowser(fail_close=True)
            modules = _make_fake_cloakbrowser(browser=browser)
            old_umask = os.umask(0o022)
            try:
                with mock.patch.dict(sys.modules, modules), mock.patch("builtins.input", return_value=""):
                    args = parser.parse_args([
                        "--engine", "cloakbrowser",
                        "--proxy", "http://u:p%40ss@127.0.0.1:8888",
                        "--output", str(output),
                    ])
                    with self.assertRaises(RuntimeError) as ctx:
                        export_bahamut_session._export_with_cloakbrowser(args)
            finally:
                os.umask(old_umask)
            # Proxy password redacted in close error, file written atomically with 0600, leftover untouched.
            self.assertNotIn("closepass", str(ctx.exception))
            self.assertTrue(output.exists())
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertEqual(leftover_tmp.read_text(encoding="utf-8"), "stale")
            self.assertEqual(
                modules["cloakbrowser"].launch_calls[0]["proxy"],
                {"server": "http://127.0.0.1:8888", "username": "u", "password": "p@ss"},
            )

    def test_exporter_redacts_launch_error_and_preserves_keyboard_interrupt(self):
        parser = export_bahamut_session.build_parser()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "session.json"
            args = parser.parse_args(["--engine", "cloakbrowser", "--output", str(output)])

            modules_launch_err = _make_fake_cloakbrowser(
                launch_error=RuntimeError("launch failed --proxy-server=socks5://u:topsecret@127.0.0.1:1080")
            )
            with mock.patch.dict(sys.modules, modules_launch_err):
                with self.assertRaises(RuntimeError) as ctx:
                    export_bahamut_session._export_with_cloakbrowser(args)
            self.assertNotIn("topsecret", str(ctx.exception))
            self.assertIn("socks5://***@127.0.0.1:1080", str(ctx.exception))

            browser = FakeBrowser(fail_close=True)
            modules_kb = _make_fake_cloakbrowser(browser=browser)
            with mock.patch.dict(sys.modules, modules_kb), mock.patch("builtins.input", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    export_bahamut_session._export_with_cloakbrowser(args)

    def test_telegram_test_commands_redact_proxy_credentials(self):
        events = []
        uploads = []
        notifier = mod.TelegramNotifier.__new__(mod.TelegramNotifier)
        notifier.config = {}
        notifier.admin_chat_id = "1"
        notifier.admin_user_ids = set()
        notifier.disabled = set()
        notifier.offset = 0
        notifier.awaiting_session = False
        notifier._write_state = lambda: None
        notifier._command_reply = lambda text: events.append(text)
        notifier._api_multipart = lambda method, fields, file_field, filename, content, content_type: uploads.append(
            (method, fields, filename, content.decode("utf-8", "replace"))
        )
        notifier._api = lambda method, params: {"result": [
            {"update_id": 1, "message": {"chat": {"id": 1}, "from": {"id": 1}, "text": "/test_cookie"}},
            {"update_id": 2, "message": {"chat": {"id": 1}, "from": {"id": 1}, "text": "/test_login"}},
        ]}
        with mock.patch.object(mod, "test_imported_session", side_effect=CannotConfirm("socks5://u:pw1@127.0.0.1:1080")), \
             mock.patch.object(mod, "test_automatic_login", side_effect=CannotConfirm("http://u:pw2@127.0.0.1:8888")):
            notifier.poll_commands()
        joined = "\n".join(events) + "\n" + "\n".join(item[3] for item in uploads)
        self.assertNotIn("pw1", joined)
        self.assertNotIn("pw2", joined)
        self.assertIn("socks5://***@127.0.0.1:1080", joined)
        self.assertIn("http://***@127.0.0.1:8888", joined)
        self.assertEqual([u[0] for u in uploads], ["sendDocument", "sendDocument"])

    def test_error_report_captures_screenshot_sanitizes_dom_and_uploads_to_telegram(self):
        class _DiagPage(FakePage):
            url = "https://forum.gamer.com.tw/post2.php?bsn=1&sn=99&code=SECRET_CODE&pwd=SECRET_PWD"

            def title(self):
                return "巴哈姆特測試頁"

            def screenshot(self, **kw):
                return b"\x89PNG\r\n\x1a\nFAKEPNG"

            def evaluate(self, script, arg=None):
                return "<main#BH-master>\n<form name=\"frm\">\n<iframe#editor>"

            def locator(self, selector):
                if selector == "body":
                    return types.SimpleNamespace(inner_text=lambda timeout=None: "頁面文字內容 ProxyPass%3D99")
                visible = selector == "#editor"
                return types.SimpleNamespace(
                    count=lambda: 1 if visible else 0,
                    first=types.SimpleNamespace(is_visible=lambda: visible),
                )

        class _DiagContext(FakeContext):
            def new_page(self):
                page = _DiagPage()
                self.pages.append(page)
                return page

        class _DiagBrowser(FakeBrowser):
            def new_context(self, **kwargs):
                ctx = _DiagContext()
                self.contexts.append(ctx)
                return ctx

        cfg = {
            "account": {"username": "user", "password": "MySuperPassword123", "totp_secret": "MYTOTPSECRET1234"},
            "thread": {"url": "https://forum.gamer.com.tw/C.php?bsn=1&snA=2&token=LEAKED"},
            "selectors": {"editor": "#editor", "post_submit": "#quick-post"},
            "browser": {
                "engine": "cloakbrowser",
                "proxy": "socks5://u:ProxyPass%3D99@127.0.0.1:1080",
                "cloakbrowser_license_key": "cb_secret_key_999",
            },
            "schedule": {"timezone": "Asia/Taipei"},
            "telegram": {"bot_token": "123456:SECRET_BOT_TOKEN", "target_chat_id": "-100", "admin_chat_id": "1"},
        }
        modules = _make_fake_cloakbrowser(browser=_DiagBrowser())
        caught = None
        # Also test P2 #4: error containing proxy credentials is re-wrapped into CannotConfirm AND preserves _error_report!
        with mock.patch.dict(sys.modules, modules):
            try:
                with mod.chrome_page(cfg):
                    raise RuntimeError(
                        "Reply editor layout is not recognized; socks5://u:ProxyPass%3D99@127.0.0.1:1080 "
                        "ProxyPass=99 MySuperPassword123 cb_secret_key_999 123456:SECRET_BOT_TOKEN"
                    )
            except CannotConfirm as exc:
                caught = exc

        self.assertIsNotNone(caught)
        report = getattr(caught, "_error_report", None)
        self.assertIsInstance(report, mod.ErrorReport)
        self.assertEqual(report.screenshot_png, b"\x89PNG\r\n\x1a\nFAKEPNG")
        # P1 #1: query tokens code/pwd stripped from captured URL.
        self.assertEqual(report.url, "https://forum.gamer.com.tw/post2.php?bsn=1&sn=99")
        self.assertNotIn("SECRET_CODE", report.url)
        self.assertNotIn("SECRET_PWD", report.url)
        self.assertNotIn("ProxyPass", report.body_excerpt)
        self.assertEqual(report.selector_matches["editor"], {"count": 1, "first_visible": True})
        self.assertEqual(report.selector_matches["post_submit"], {"count": 0, "first_visible": False})

        uploads = []
        sent_messages = []
        notifier = mod.TelegramNotifier.__new__(mod.TelegramNotifier)
        notifier.config = cfg
        notifier.admin_chat_id = "1"
        notifier.target_chat_id = "-100"
        notifier.disabled = set()
        notifier.send = lambda kind, text: sent_messages.append((kind, text)) or True
        notifier._api_multipart = lambda method, fields, file_field, filename, content, content_type: uploads.append(
            (method, fields, file_field, filename, content, content_type)
        )
        ok = notifier.send_error_report("layout", caught, config=cfg, retry_delay=900)
        self.assertTrue(ok)

        self.assertEqual([u[0] for u in uploads], ["sendPhoto", "sendDocument"])
        self.assertEqual(sent_messages, [])
        photo_caption = uploads[0][1]["caption"]
        self.assertIn("頁面結構或選擇器不匹配", photo_caption)
        for leaked in ("MySuperPassword123", "cb_secret_key_999", "SECRET_BOT_TOKEN", "ProxyPass", "SECRET_CODE", "LEAKED"):
            self.assertNotIn(leaked, photo_caption)

        doc_text = uploads[1][4].decode("utf-8")
        self.assertIn("## 目前 [selectors] 設定", doc_text)
        self.assertIn("## 選擇器匹配診斷", doc_text)
        self.assertIn("## 頁面結構摘要", doc_text)
        for leaked in ("MySuperPassword123", "cb_secret_key_999", "SECRET_BOT_TOKEN", "ProxyPass", "SECRET_CODE", "LEAKED"):
            self.assertNotIn(leaked, doc_text)

        # P1 #2: group admin chat receives text-only summary (no photo, no document).
        uploads.clear()
        sent_messages.clear()
        notifier.admin_chat_id = "-100999"
        self.assertTrue(notifier.send_error_report("layout", caught, config=cfg))
        self.assertEqual(uploads, [])
        self.assertEqual(len(sent_messages), 1)

        # P1 #2: sensitive page suppresses screenshot capture during login.
        sensitive_page = _DiagPage()
        with mod._suppress_page_screenshots(sensitive_page):
            suppressed = mod._capture_page_diagnostics(sensitive_page, cfg)
        self.assertIsNone(suppressed.screenshot_png)

        # P2 #6: send_error_report returns False when delivery fails so FailureNotice does not record dedup.
        notifier.admin_chat_id = "1"
        notifier.send = lambda kind, text: False
        notifier._api_multipart = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("network down"))
        self.assertFalse(notifier.send_error_report("layout", caught, config=cfg))

        # Disabled kind suppresses both photo and document uploads.
        uploads.clear()
        notifier.disabled = {"layout"}
        self.assertTrue(notifier.send_error_report("layout", caught, config=cfg))
        self.assertEqual(uploads, [])

    def test_encode_multipart_roundtrip_and_summarize_error_zh(self):
        from email.parser import BytesParser
        from email.policy import default as email_policy

        body, ct = mod._encode_multipart({"chat_id": "1", "caption": "中文標題"}, "photo", "shot.png", b"PNGDATA", "image/png")
        msg = BytesParser(policy=email_policy).parsebytes(f"Content-Type: {ct}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + body)
        parts = {p.get_param("name", header="content-disposition"): p for p in msg.iter_parts()}
        self.assertEqual(parts["chat_id"].get_payload(decode=True).decode("utf-8"), "1")
        self.assertEqual(parts["caption"].get_payload(decode=True).decode("utf-8"), "中文標題")
        self.assertEqual(parts["photo"].get_filename(), "shot.png")
        self.assertEqual(parts["photo"].get_payload(decode=True), b"PNGDATA")

        self.assertIn("Cloudflare", mod.summarize_error_zh(mod.AntiBotChallenge("blocked"), "auth", {}))
        self.assertIn("429", mod.summarize_error_zh(mod.RateLimited("HTTP 429"), "error", {}, retry_delay=60))
        self.assertIn("授權金鑰", mod.summarize_error_zh(CannotConfirm("CloakBrowser license error: limit"), "error", {}))
        # P2 #7: post number containing "429" must NOT be misclassified as HTTP 429 rate limit.
        post_err = mod.summarize_error_zh(CannotConfirm("Could not read post 14291 before deleting it"), "error", {})
        self.assertNotIn("HTTP 429", post_err)
        self.assertNotIn("服務將自動", post_err)

    def test_diagnose_skips_plain_http_for_socks5_and_redacts_proxy(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                """
[thread]
url = "https://forum.gamer.com.tw/C.php?bsn=1&snA=2"
[selectors]
[browser]
engine = "cloakbrowser"
proxy = "socks5://alice:secret@127.0.0.1:1080"
[schedule]
timezone = "Asia/Taipei"
time = "09:00"
retry_interval_seconds = 900
[telegram]
bot_token = "t"
target_chat_id = "-100"
admin_chat_id = "1"
""",
                encoding="utf-8",
            )
            out_dir = Path(tmp) / "diag"
            plain_calls = []
            old_umask = os.umask(0o022)
            try:
                with mock.patch.object(diagnose_access, "plain_http", side_effect=lambda *a: plain_calls.append(a)), \
                     mock.patch.object(diagnose_access, "browser_visit", return_value={"label": "ok"}), \
                     mock.patch.object(diagnose_access.time, "sleep"), \
                     mock.patch.object(sys, "argv", ["diagnose_access.py", "--config", str(cfg_path), "--output", str(out_dir)]):
                    rc = diagnose_access.main()
            finally:
                os.umask(old_umask)
            self.assertEqual(rc, 0)
            self.assertEqual(plain_calls, [])
            report = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["engine"], "cloakbrowser")
            self.assertEqual(report["plain_http_via"], "skipped_socks5_proxy")
            self.assertEqual(report["browser_proxy"], "socks5://127.0.0.1:1080")
            self.assertNotIn("secret", json.dumps(report))


class ProductionConfigSmokeTests(unittest.TestCase):
    def test_production_config_loads_cleanly_if_present(self):
        prod_config = Path("config.toml")
        if not prod_config.exists():
            self.skipTest("config.toml not present")
        loaded = mod.load_config(prod_config)
        self.assertIn(mod.browser_engine(loaded), mod.BROWSER_ENGINES)


class AntiBotBehaviorAndDeployTests(unittest.TestCase):
    def test_is_cloakbrowser_humanized(self):
        self.assertFalse(mod._is_cloakbrowser_humanized({"browser": {"engine": "chrome", "humanize": True}}))
        self.assertTrue(mod._is_cloakbrowser_humanized({"browser": {"engine": "cloakbrowser"}}))
        self.assertFalse(mod._is_cloakbrowser_humanized({"browser": {"engine": "cloakbrowser", "humanize": False}}))

    def test_try_click_turnstile_clicks_once_and_skips_extra_mouse_simulation_when_humanized(self):
        class _Mouse:
            def __init__(self):
                self.clicks = []
                self.moves = []

            def move(self, x, y, **kw):
                self.moves.append((x, y))

            def click(self, x, y):
                self.clicks.append((x, y))

        class _BoxLocator:
            def __init__(self, visible=True, on_click=None):
                self._visible = visible
                self._on_click = on_click
                self.first = self

            def count(self):
                return 1 if self._visible else 0

            def is_visible(self):
                return self._visible

            def bounding_box(self, timeout=None):
                return {"x": 100.0, "y": 200.0, "width": 40.0, "height": 20.0}

            def click(self, **kw):
                if self._on_click:
                    self._on_click()

        class _Page:
            viewport_size = {"width": 1280, "height": 720}

            def __init__(self, *, checkbox_present=False, widget_present=True):
                self.mouse = _Mouse()
                self.direct_clicks = []
                self.checkbox_present = checkbox_present
                self.widget_present = widget_present

            def locator(self, selector):
                if "challenges.cloudflare.com" in selector:
                    return _BoxLocator(True, on_click=lambda: self.direct_clicks.append("iframe"))
                return _BoxLocator(self.widget_present, on_click=lambda: self.direct_clicks.append("widget"))

            def frame_locator(self, selector):
                return types.SimpleNamespace(
                    locator=lambda s: _BoxLocator(
                        self.checkbox_present,
                        on_click=lambda: self.direct_clicks.append("checkbox"),
                    )
                )

        # Even when iframe + outer widget both match, only one click happens.
        p_human = _Page(checkbox_present=False, widget_present=True)
        with mock.patch.object(mod.time, "sleep"):
            self.assertTrue(mod._try_click_turnstile(p_human, humanized=True))
        self.assertEqual(p_human.mouse.moves, [])
        self.assertEqual(len(p_human.mouse.clicks) + len(p_human.direct_clicks), 1)

        # When checkbox inside iframe + iframe + outer widget all match, only checkbox is clicked once.
        p_multi = _Page(checkbox_present=True, widget_present=True)
        with mock.patch.object(mod.time, "sleep"):
            self.assertTrue(mod._try_click_turnstile(p_multi, humanized=True))
        self.assertEqual(p_multi.direct_clicks, ["checkbox"])
        self.assertEqual(p_multi.mouse.clicks, [])

        p_chrome = _Page(checkbox_present=False, widget_present=True)
        with mock.patch.object(mod.time, "sleep"):
            self.assertTrue(mod._try_click_turnstile(p_chrome, humanized=False))
        self.assertGreater(len(p_chrome.mouse.moves), 0)
        self.assertEqual(len(p_chrome.mouse.clicks), 1)

    def test_submit_reply_humanized_iframe_prefers_editstyle_and_scoped_submit(self):
        typed = []
        pressed = []
        clicks = []
        eval_calls = []

        class _Keyboard:
            def press(self, key):
                pressed.append(key)

            def type(self, text, **kw):
                typed.append((text, kw))

        class _Locator:
            def __init__(self, name, tag="IFRAME", visible=True, count_val=1, raise_on_click=False):
                self.name = name
                self.tag = tag
                self._visible = visible
                self._count = count_val
                self._raise_on_click = raise_on_click
                self.first = self

            def count(self):
                return self._count

            def is_visible(self):
                return self._visible

            def scroll_into_view_if_needed(self, timeout=None):
                pass

            def evaluate(self, script):
                return self.tag

            def click(self, **kw):
                clicks.append(self.name)
                if self._raise_on_click:
                    raise RuntimeError("navigation interrupted after click")

            def locator(self, selector):
                if "[data-action='quick-post']" in selector or "#quick-post" in selector or selector == "button[type='submit']":
                    return _Locator("scoped_submit", "BUTTON", raise_on_click=self._raise_on_click)
                return _Locator("missing", count_val=0, visible=False)

        class _Page:
            def __init__(self, *, has_form=True, raise_on_submit_click=False):
                self.keyboard = _Keyboard()
                self.has_form = has_form
                self.raise_on_submit_click = raise_on_submit_click

            def frame_locator(self, selector):
                def _floc(sel):
                    if sel == ".editstyle":
                        return _Locator("editstyle", count_val=1)
                    return _Locator("iframe_body", count_val=1)
                return types.SimpleNamespace(locator=_floc)

            def locator(self, selector):
                if selector == "form[name='frm']":
                    return _Locator("frm", count_val=1 if self.has_form else 0, raise_on_click=self.raise_on_submit_click)
                # Simulate an unrelated page-wide button[type='submit'] outside form[name='frm'].
                if selector == "button[type='submit']":
                    return _Locator("unrelated_submit", "BUTTON", count_val=1, visible=True)
                return _Locator("none", count_val=0, visible=False)

            def evaluate(self, script, arg=None):
                eval_calls.append((script, arg))
                if "activeElement" in script:
                    return True
                return "頂🆙！\n（2026-12-03 10:00:00 UTC+8）"

        cfg = {
            "browser": {"engine": "cloakbrowser", "humanize": True, "navigation_interval_seconds": 0, "navigation_jitter_seconds": 0},
            "selectors": {},
        }
        page = _Page(has_form=True)
        with mock.patch.object(mod.time, "sleep"):
            mod._submit_reply(
                page, cfg, _Locator("editor", "IFRAME"), _Locator("unrelated", "BUTTON"), "#editor",
                "頂🆙！\n（2026-12-03 10:00:00 UTC+8）",
            )
        self.assertEqual(clicks, ["editstyle", "scoped_submit"])
        self.assertEqual(pressed, ["Control+a", "Backspace", "Enter"])
        self.assertEqual([t[0] for t in typed], ["頂🆙！", "（2026-12-03 10:00:00 UTC+8）"])
        self.assertEqual(typed[0][1], {})
        self.assertFalse(any("form.submit()" in s for s, _ in eval_calls))

        # Regression (P1 #3): if scoped_submit.click() raises after dispatch, NEVER call form.submit().
        clicks.clear()
        eval_calls.clear()
        page_err = _Page(has_form=True, raise_on_submit_click=True)
        with mock.patch.object(mod.time, "sleep"):
            mod._submit_reply(
                page_err, cfg, _Locator("editor", "IFRAME"), None, "#editor",
                "頂🆙！\n（2026-12-03 10:00:00 UTC+8）",
            )
        self.assertEqual(clicks, ["editstyle", "scoped_submit"])
        self.assertFalse(any("form.submit()" in s for s, _ in eval_calls))

        # Regression (P1 #4): unrelated page-wide button[type='submit'] outside form[name='frm'] is never clicked.
        clicks.clear()
        eval_calls.clear()
        page_no_frm = _Page(has_form=False)
        with mock.patch.object(mod.time, "sleep"):
            mod._submit_reply(
                page_no_frm, cfg, _Locator("editor", "IFRAME"), _Locator("unrelated", "BUTTON"), "#editor",
                "頂🆙！\n（2026-12-03 10:00:00 UTC+8）",
            )
        self.assertNotIn("unrelated", clicks)
        self.assertNotIn("unrelated_submit", clicks)
        self.assertTrue(any("form.submit()" in s for s, _ in eval_calls))

    def test_submit_reply_falls_back_to_dom_and_form_submit_when_needed(self):
        eval_scripts = []

        class _Editor:
            def scroll_into_view_if_needed(self, timeout=None):
                pass

            def evaluate(self, script):
                return "IFRAME"

        class _Page:
            def frame_locator(self, selector):
                raise RuntimeError("frame unavailable")

            def locator(self, selector):
                return types.SimpleNamespace(count=lambda: 0, first=types.SimpleNamespace(count=lambda: 0, is_visible=lambda: False))

            def evaluate(self, script, arg=None):
                eval_scripts.append(script)
                return ""

        cfg = {"browser": {"engine": "chrome", "navigation_interval_seconds": 0, "navigation_jitter_seconds": 0}, "selectors": {}}
        with mock.patch.object(mod.time, "sleep"):
            mod._submit_reply(_Page(), cfg, _Editor(), None, "#editor", "hello\nworld")
        self.assertEqual(len(eval_scripts), 2)
        self.assertIn("replaceChildren", eval_scripts[0])
        self.assertIn("form.submit()", eval_scripts[1])

    def test_exporter_write_failure_preserves_preexisting_tmp_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "session.json"
            leftover = output.with_suffix(output.suffix + ".tmp")
            leftover.write_text("keep-me", encoding="utf-8")
            with mock.patch.object(export_bahamut_session, "_write_private_json", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    export_bahamut_session._save_private_storage_state(FakeContext(), output)
            self.assertEqual(leftover.read_text(encoding="utf-8"), "keep-me")

    def test_deploy_install_script_safety_and_config_parsing(self):
        import subprocess

        script = Path("deploy/install.sh")
        self.assertTrue(script.exists())
        syntax = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        dry_install = subprocess.run(
            ["bash", str(script), "install", "--dry-run"], capture_output=True, text=True, check=False
        )
        self.assertEqual(dry_install.returncode, 0, dry_install.stderr)
        self.assertIn("[dry-run]", dry_install.stdout)
        self.assertIn("Environment=HOME=/opt/Bahamut-Auto-Bump", dry_install.stdout)

        dry_update = subprocess.run(
            ["bash", str(script), "update", "--dry-run"], capture_output=True, text=True, check=False
        )
        self.assertEqual(dry_update.returncode, 0, dry_update.stderr)
        self.assertIn("[dry-run]", dry_update.stdout)

        # P1: path traversal like /opt/../etc must be rejected before protected-path checks.
        traversal = subprocess.run(
            ["bash", str(script), "install", "--dry-run", "--prefix", "/opt/../etc"],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(traversal.returncode, 0)

        # P1 #6: purge-data must refuse arbitrary system directory without root marker.
        purge_etc = subprocess.run(
            ["bash", str(script), "uninstall", "--purge-data", "--yes", "--prefix", "/etc", "--dry-run"],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(purge_etc.returncode, 0)

        # P2 #10: reject systemd expansion metacharacters ($ and %) in unit-bound paths.
        for bad_prefix in ("/opt/bad$dir", "/opt/bad%dir"):
            res = subprocess.run(
                ["bash", str(script), "install", "--dry-run", "--prefix", bad_prefix],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(res.returncode, 0, f"expected failure for {bad_prefix}")

        # P2 #9: empty user_data_dir with socks5 proxy must NOT shift socks5 into user_data_dir;
        # malformed config must fail check.
        with tempfile.TemporaryDirectory() as tmp:
            socks_cfg = Path(tmp) / "socks.toml"
            socks_cfg.write_text(
                '[browser]\nengine = "cloakbrowser"\nheadless = true\nuser_data_dir = ""\nproxy = "socks5://127.0.0.1:1080"\n',
                encoding="utf-8",
            )
            chk = subprocess.run(
                ["bash", str(script), "check", "--config", str(socks_cfg)],
                capture_output=True, text=True, check=False,
            )
            self.assertIn("proxy=socks5", chk.stdout)
            self.assertNotIn("user_data_dir 仍指向 socks5", chk.stderr)

            bad_cfg = Path(tmp) / "bad.toml"
            bad_cfg.write_text('[browser]\nheadless = "not-a-bool"\n', encoding="utf-8")
            bad_chk = subprocess.run(
                ["bash", str(script), "check", "--config", str(bad_cfg)],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(bad_chk.returncode, 0)

    def test_login_from_homepage_verifies_auth_when_submit_click_detaches_iframe(self):
        filled = []
        clicked = []

        class _Field:
            def __init__(self, name, *, visible=True, raise_on_fill=False, raise_on_click=False):
                self.name = name
                self._visible = visible
                self._raise_on_fill = raise_on_fill
                self._raise_on_click = raise_on_click
                self.first = self

            def filter(self, *, visible):
                return self

            def or_(self, other):
                return self if self.is_visible() else other

            def wait_for(self, state=None, timeout=None):
                return None

            def count(self):
                return 1 if self._visible else 0

            def is_visible(self):
                return self._visible

            def fill(self, value):
                if self._raise_on_fill:
                    raise RuntimeError(f"failed typing secret {value}")
                filled.append((self.name, value))

            def click(self, **kw):
                clicked.append(self.name)
                if self._raise_on_click:
                    raise RuntimeError("Frame was detached")

        def _make_frame(*, raise_on_fill=False, raise_on_submit=True):
            class _Frame:
                def locator(self, selector):
                    if "userid" in selector:
                        return _Field("user", raise_on_fill=raise_on_fill)
                    if "password" in selector:
                        return _Field("pass")
                    if "submit" in selector or "btn-login" in selector:
                        return _Field("submit", raise_on_click=raise_on_submit)
                    return _Field("totp", visible=True)

            return _Frame()

        class _Page:
            def __init__(self):
                self.waits = []

            def set_default_timeout(self, timeout):
                pass

            def locator(self, selector):
                return _Field("trigger", visible="main-nav__profile" not in selector)

            def wait_for_timeout(self, ms):
                self.waits.append(ms)

        cfg = {
            "browser": {"homepage_url": "https://www.gamer.com.tw/", "navigation_timeout_ms": 5000},
            "account": {"username": "alice", "password": "secret-password", "totp_secret": "JBSWY3DPEHPK3PXP"},
            "selectors": {},
        }

        # Case 1: submit_btn.click() raises because iframe detached after login -> verifies auth & saves session.
        page = _Page()
        with mock.patch.object(mod, "_goto"), \
             mock.patch.object(mod, "_enter_from_homepage_cover"), \
             mock.patch.object(mod, "_dismiss_homepage_onboarding"), \
             mock.patch.object(mod, "_login_frame", return_value=_make_frame(raise_on_submit=True)), \
             mock.patch.object(mod, "_authenticated_thread_page") as mock_auth, \
             mock.patch.object(mod, "_save_session") as mock_save:
            mod.login_from_homepage(page, cfg)
        self.assertEqual([name for name, _ in filled], ["user", "pass", "totp"])
        self.assertEqual(clicked, ["trigger", "submit"])
        self.assertEqual(page.waits, [1500])
        mock_auth.assert_called_once_with(page, cfg)
        mock_save.assert_called_once_with(page, cfg)

        # Case 2: submit_btn.click() raises AND auth verification fails -> fails closed without saving session.
        page2 = _Page()
        with mock.patch.object(mod, "_goto"), \
             mock.patch.object(mod, "_enter_from_homepage_cover"), \
             mock.patch.object(mod, "_dismiss_homepage_onboarding"), \
             mock.patch.object(mod, "_login_frame", return_value=_make_frame(raise_on_submit=True)), \
             mock.patch.object(mod, "_authenticated_thread_page", side_effect=mod.CannotConfirm("still logged out")), \
             mock.patch.object(mod, "_save_session") as mock_save2:
            with self.assertRaises(mod.CannotConfirm) as ctx:
                mod.login_from_homepage(page2, cfg)
        self.assertIn("Automatic homepage login failed: still logged out", str(ctx.exception))
        mock_save2.assert_not_called()

        # Case 3: fill() fails -> raises CannotConfirm without leaking credentials or raw exception cause.
        page3 = _Page()
        with mock.patch.object(mod, "_goto"), \
             mock.patch.object(mod, "_enter_from_homepage_cover"), \
             mock.patch.object(mod, "_dismiss_homepage_onboarding"), \
             mock.patch.object(mod, "_login_frame", return_value=_make_frame(raise_on_fill=True)):
            with self.assertRaises(mod.CannotConfirm) as ctx3:
                mod.login_from_homepage(page3, cfg)
        self.assertIn("could not be filled (RuntimeError)", str(ctx3.exception))
        self.assertNotIn("secret-password", str(ctx3.exception))
        self.assertIsNone(ctx3.exception.__cause__)


@unittest.skipUnless(importlib.util.find_spec("cloakbrowser") is not None, "cloakbrowser not installed")
class CloakBrowserContractTests(unittest.TestCase):
    def test_real_cloakbrowser_api_signatures_match_caller(self):
        import cloakbrowser
        from cloakbrowser.config import persistent_seed_args
        from cloakbrowser.license import LICENSE_STATUS_FILE_ENV, license_error_for_code, read_denial_file

        self.assertTrue(callable(cloakbrowser.launch))
        self.assertTrue(callable(cloakbrowser.launch_persistent_context))
        self.assertTrue(callable(cloakbrowser.build_launch_options))
        self.assertTrue(issubclass(cloakbrowser.CloakBrowserLicenseError, Exception))
        self.assertTrue(callable(persistent_seed_args))
        self.assertTrue(callable(license_error_for_code))
        self.assertTrue(callable(read_denial_file))
        self.assertEqual(LICENSE_STATUS_FILE_ENV, "CLOAKBROWSER_LICENSE_STATUS_FILE")

        sample_cfg = {
            "browser": {
                "engine": "cloakbrowser",
                "headless": True,
                "geoip": False,
                "humanize": True,
                "human_preset": "careful",
                "proxy": "socks5://u:p@127.0.0.1:1080",
                "cloakbrowser_license_key": "cb_test",
                "cloakbrowser_version": "158.0.0.1",
                "cloakbrowser_release_channel": "stable",
            },
            "schedule": {"timezone": "Asia/Taipei"},
        }
        kwargs = mod._cloakbrowser_launch_kwargs(sample_cfg)
        launch_sig = inspect.signature(cloakbrowser.launch)
        persistent_sig = inspect.signature(cloakbrowser.launch_persistent_context)
        for key in kwargs:
            self.assertIn(key, launch_sig.parameters)
            self.assertIn(key, persistent_sig.parameters)

    def test_real_build_launch_options_offline_with_binary_override(self):
        import cloakbrowser

        with mock.patch.dict(os.environ, {"CLOAKBROWSER_BINARY_PATH": "/bin/true"}):
            opts = cloakbrowser.build_launch_options(
                headless=False,
                geoip=False,
                locale="zh-TW",
                timezone="Asia/Taipei",
                proxy={"server": "socks5://127.0.0.1:1080", "username": "u", "password": "p"},
            )
        self.assertEqual(opts["executable_path"], "/bin/true")
        self.assertFalse(opts["headless"])
        self.assertIn("--lang=zh-TW", opts["args"])
        self.assertIn("--fingerprint-timezone=Asia/Taipei", opts["args"])
        self.assertTrue(any(a.startswith("--proxy-server=socks5://u:p@127.0.0.1:1080") for a in opts["args"]))


if __name__ == "__main__":
    unittest.main()
