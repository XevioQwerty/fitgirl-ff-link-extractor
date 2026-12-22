"""
Driver layer for ff_grabber (Dec 2026 edition).

Chromium browsers (chrome / edge / brave / chromium) are driven via `nodriver`
(the maintained successor to undetected-chromedriver from the same author).
nodriver talks to Chromium over CDP without a chromedriver binary, which is the
only approach we've found that lets Edge 159 pass fuckingfast.co's Cloudflare
front end as of Dec 2026.

Firefox / Zen keep the plain `selenium.webdriver.Firefox` path with a few
privacy prefs; Turnstile does not currently challenge stock Firefox at this host.

Only `nodriver` needs to be added to the caller's existing env:

    pip install nodriver
"""

import asyncio
import json
import tempfile
import threading
from typing import Optional

PIP_INSTALL = "pip install nodriver"


# The page does NOT expose the direct URL in its initial HTML. The DOWNLOAD
# button is an htmx <a hx-post="/f/<id>/go" hx-swap="none">; the server answers
# with HTTP 200 body "OK" plus an `HX-Redirect` response header whose value is
# the direct URL on dl.fuckingfast.co. So we just have to POST to that endpoint
# from inside the browser (so the cf_clearance cookie is sent) and read the
# header. One call per page is enough — the "First click opens ads" copy is
# about window.open() side-effects in a real user session; the URL itself is
# valid first try.
_EXTRACT_JS = r"""
if (window.__ff_url) { return window.__ff_url; }
if (!window.__ff_inflight) {
    window.__ff_inflight = true;
    try {
        var _id = location.pathname.replace(/^\/+/, '').split('/')[0];
        if (_id) {
            fetch('/f/' + _id + '/go', {method: 'POST', credentials: 'same-origin'})
                .then(function(r){
                    if (r.status === 200) {
                        var u = r.headers.get('hx-redirect') || r.headers.get('HX-Redirect');
                        if (u) { window.__ff_url = u; }
                    }
                    window.__ff_inflight = false;
                })
                .catch(function(){ window.__ff_inflight = false; });
        } else {
            window.__ff_inflight = false;
        }
    } catch (e) { window.__ff_inflight = false; }
}
return window.__ff_url || '';
"""


# --------------------------------------------------------------------------- #
# nodriver (Chromium) adapter                                                 #
# --------------------------------------------------------------------------- #

class _NoDriverAdapter:
    """Selenium-compatible facade over an async nodriver.Browser."""

    def __init__(self, browser_executable_path: str):
        import nodriver as _uc  # imported lazily so Firefox-only users don't need it
        self._uc = _uc

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="nodriver-loop"
        )
        self._thread.start()

        self._browser = self._run(
            _uc.start(
                browser_executable_path=browser_executable_path,
                headless=False,
            )
        )

        self._page = None
        self._tabs: dict = {}
        self._handle: Optional[str] = None

    # ---- asyncio plumbing ----
    def _run_loop(self):
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_forever()
        finally:
            try:
                self._loop.close()
            except Exception:
                pass

    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    # ---- Selenium surface ----
    def get(self, url: str):
        if self._page is None:
            self._page = self._run(self._browser.get(url))
            handle = f"nd-{id(self._page)}"
            self._tabs[handle] = self._page
            self._handle = handle
        else:
            self._run(self._page.get(url))

    @property
    def page_source(self) -> str:
        return self._run(self._page.get_content())

    def execute_script(self, script: str, *args):
        if args:
            prelude = f"var arguments = {json.dumps(list(args))};"
            body = prelude + script
        else:
            body = script
        wrapped = f"(function(){{ {body} }})()"
        result = self._run(
            self._page.evaluate(wrapped, await_promise=False, return_by_value=True)
        )
        return self._unwrap(result)

    @staticmethod
    def _unwrap(obj):
        # Scalars (int/str/bool) come back as native Python types already.
        if isinstance(obj, (str, int, float, bool)) or obj is None:
            return obj
        dsv = getattr(obj, "deep_serialized_value", None)
        if dsv is None:
            return None
        return _NoDriverAdapter._dsv_to_py(dsv.type_, dsv.value)

    @staticmethod
    def _dsv_to_py(type_, value):
        if type_ in ("null", "undefined"):
            return None
        if type_ in ("number", "string", "boolean"):
            return value
        if type_ == "array" and isinstance(value, list):
            return [_NoDriverAdapter._dsv_item(x) for x in value]
        if type_ == "object" and isinstance(value, list):
            return {k: _NoDriverAdapter._dsv_item(v) for k, v in value}
        return value

    @staticmethod
    def _dsv_item(item):
        if isinstance(item, dict):
            return _NoDriverAdapter._dsv_to_py(item.get("type"), item.get("value"))
        return item

    @property
    def current_window_handle(self) -> str:
        return self._handle or "main"

    @property
    def window_handles(self):
        return list(self._tabs.keys())

    @property
    def switch_to(self):
        return _NoDriverSwitchTo(self)

    def quit(self):
        try:
            self._browser.stop()
        except Exception:
            pass
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:
            pass


class _NoDriverSwitchTo:
    def __init__(self, outer: _NoDriverAdapter):
        self._outer = outer

    def window(self, handle: str):
        page = self._outer._tabs.get(handle)
        if page is not None:
            self._outer._page = page
            self._outer._handle = handle
            try:
                self._outer._run(page.bring_to_front())
            except Exception:
                pass

    def new_window(self, type_: str = "tab"):
        new_page = self._outer._run(
            self._outer._browser.get("about:blank", new_tab=True)
        )
        handle = f"nd-{id(new_page)}"
        self._outer._tabs[handle] = new_page
        self._outer._page = new_page
        self._outer._handle = handle


# --------------------------------------------------------------------------- #
# Firefox / Zen                                                                #
# --------------------------------------------------------------------------- #

def _build_firefox(executable: str):
    from selenium import webdriver
    from selenium.webdriver.firefox.options import Options as FirefoxOptions

    opts = FirefoxOptions()
    if executable:
        opts.binary_location = executable

    # Selenium picks a throwaway profile by default. Add light anti-fingerprint
    # tweaks; don't flip resistFingerprinting (that one breaks sites).
    opts.set_preference("dom.webdriver.enabled", False)
    opts.set_preference("useAutomationExtension", False)
    opts.set_preference("privacy.trackingprotection.enabled", True)
    opts.set_preference("browser.cache.disk.enable", False)

    return webdriver.Firefox(options=opts)


# --------------------------------------------------------------------------- #
# Public entry points                                                         #
# --------------------------------------------------------------------------- #

def build_driver(browser_key: str, executable: str):
    """Return a Selenium-compatible WebDriver that defeats Cloudflare Turnstile.

    browser_key: one of chrome, edge, brave, chromium, firefox, zen.
    executable:  absolute path to that browser's binary.
    """
    key = (browser_key or "").strip().lower()
    if key in ("firefox", "zen"):
        return _build_firefox(executable)
    if key in ("chrome", "edge", "brave", "chromium"):
        return _NoDriverAdapter(executable)
    raise ValueError(f"unsupported browser_key: {browser_key!r}")


def extract_direct_url(driver) -> Optional[str]:
    """Return a direct fuckingfast.co download URL if the current page has
    yielded one, else None. Safe to call repeatedly; triggers one in-flight
    POST per page and memoises the result on `window.__ff_url`."""
    try:
        result = driver.execute_script(_EXTRACT_JS)
    except Exception:
        return None
    if isinstance(result, str) and result.startswith("http"):
        return result
    return None
