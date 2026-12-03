#!/usr/bin/env python3
"""Interactively log in once and export a Playwright storage_state JSON."""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from bahamut_auto_bump import _redact_proxy_credentials, _write_private_json, parse_proxy_url


def _save_private_storage_state(context: Any, output: Path) -> None:
    payload = json.dumps(context.storage_state(), ensure_ascii=False)
    temporary = output.with_suffix(output.suffix + ".tmp")
    _write_private_json(output, temporary, payload)


def _close_browser_safely(browser: Any, *, failed: bool) -> None:
    if browser is None:
        return
    try:
        browser.close()
    except Exception as exc:
        safe_msg = _redact_proxy_credentials(str(exc))
        if failed:
            print(f"警告：關閉瀏覽器時發生錯誤：{safe_msg}", file=sys.stderr)
        else:
            if safe_msg != str(exc):
                raise RuntimeError(safe_msg) from None
            raise


def _export_with_cloakbrowser(args: argparse.Namespace) -> None:
    import cloakbrowser

    launch_options: dict[str, object] = {
        "headless": False,
        "geoip": bool(args.geoip),
        "locale": None if args.geoip else "zh-TW",
        "timezone": None if args.geoip else "Asia/Taipei",
    }
    if args.proxy:
        launch_options["proxy"] = parse_proxy_url(args.proxy, allow_socks5_auth=True)

    browser = None
    context = None
    failed = False
    try:
        browser = cloakbrowser.launch(**launch_options)
        context = browser.new_context()
        page = context.new_page()
        page.goto(args.url, wait_until="domcontentloaded")
        print("在開啟的巴哈首頁點擊右上角『登入』，完成登入與必要的站方驗證。完成後回到終端機按 Enter。")
        input()
        _save_private_storage_state(context, args.output)
    except BaseException as exc:
        failed = True
        safe_msg = _redact_proxy_credentials(str(exc))
        if safe_msg != str(exc):
            raise RuntimeError(safe_msg) from None
        raise
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        _close_browser_safely(browser, failed=failed)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="https://www.gamer.com.tw/")
    parser.add_argument("--output", type=Path, default=Path("bahamut-session.json"))
    parser.add_argument("--engine", choices=("chrome", "cloakbrowser"), default="chrome", help="browser engine to launch")
    parser.add_argument("--channel", default="chrome", help="installed browser channel; defaults to Google Chrome Stable")
    parser.add_argument("--executable-path", help="explicit path to an installed Chrome executable")
    parser.add_argument(
        "--proxy",
        help="optional proxy URL (e.g. http://user:pass@host:port or socks5://...); "
             "for cloakbrowser license key use `cloakbrowser login` or CLOAKBROWSER_LICENSE_KEY",
    )
    parser.add_argument("--geoip", action="store_true", help="auto-detect locale/timezone from proxy IP (cloakbrowser only)")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.engine == "cloakbrowser":
        _export_with_cloakbrowser(args)
    else:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            launch_options: dict[str, Any] = {"headless": False}
            if args.executable_path:
                launch_options["executable_path"] = args.executable_path
            else:
                launch_options["channel"] = args.channel
            if args.proxy:
                launch_options["proxy"] = parse_proxy_url(args.proxy, allow_socks5_auth=False)
            browser = None
            context = None
            failed = False
            try:
                browser = playwright.chromium.launch(**launch_options)
                context = browser.new_context(locale="zh-TW", timezone_id="Asia/Taipei")
                page = context.new_page()
                page.goto(args.url, wait_until="domcontentloaded")
                print("在開啟的巴哈首頁點擊右上角『登入』，完成登入與必要的站方驗證。完成後回到終端機按 Enter。")
                input()
                _save_private_storage_state(context, args.output)
            except BaseException as exc:
                failed = True
                safe_msg = _redact_proxy_credentials(str(exc))
                if safe_msg != str(exc):
                    raise RuntimeError(safe_msg) from None
                raise
            finally:
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass
                _close_browser_safely(browser, failed=failed)
    print(f"已輸出 {args.output}（請用安全方式傳到服務主機，勿提交 Git）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
