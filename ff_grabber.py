# ff_grabber.py — FitGirl FuckingFast link extractor (Python 3.10+, Windows/Linux, tkinter GUI)
import os
import sys
import json
import time
import queue
import threading
import re
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

APP_NAME = "FitGirl FF Link Extractor"
APP_VERSION = "2.0"
POLL_SEC = 0.25
PER_LINK_TIMEOUT_SEC = 45
DEFAULT_CONCURRENCY = 4
MAX_CONCURRENCY = 8

WINDOW_OPEN_RE = re.compile(r'window\.open\(\s*["\']([^"\']+)["\']')


def config_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".config")
    p = Path(base) / "FitGirlLinkExtractor"
    p.mkdir(parents=True, exist_ok=True)
    return p / "config.json"


def load_config() -> dict:
    try:
        return json.loads(config_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(cfg: dict) -> None:
    try:
        config_path().write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        pass


def output_dir() -> Path:
    # next to the exe when frozen, else the script dir
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).parent
    else:
        base = Path(__file__).parent
    out = base / "extracted"
    out.mkdir(parents=True, exist_ok=True)
    return out


def slug_for(url: str) -> str:
    path = urlparse(url).path.strip("/").split("/")[-1] or "fitgirl"
    return re.sub(r"[^A-Za-z0-9._-]+", "-", path)[:80] or "fitgirl"


def find_browser(selected: str) -> tuple[str, str] | None:
    """Return (browser_key, executable_path). browser_key in: chrome, edge, brave, chromium, firefox, zen."""
    is_linux = sys.platform.startswith("linux")
    table = {
        "Google Chrome": ("chrome", [
            r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
            r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
            r"%LocalAppData%\Google\Chrome\Application\chrome.exe",
            "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
            "/var/lib/flatpak/exports/bin/com.google.Chrome",
        ]),
        "Chromium": ("chromium", [
            r"%ProgramFiles%\Chromium\Application\chrome.exe",
            r"%ProgramFiles(x86)%\Chromium\Application\chrome.exe",
            r"%LocalAppData%\Chromium\Application\chrome.exe",
            "/usr/bin/chromium", "/usr/bin/chromium-browser",
        ]),
        "Microsoft Edge": ("edge", [
            r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
            r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
            r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe",
            "/usr/bin/microsoft-edge-stable", "/usr/bin/microsoft-edge",
        ]),
        "Brave": ("brave", [
            r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe",
            r"%ProgramFiles(x86)%\BraveSoftware\Brave-Browser\Application\brave.exe",
            r"%LocalAppData%\BraveSoftware\Brave-Browser\Application\brave.exe",
            "/usr/bin/brave-browser", "/usr/bin/brave",
            "/var/lib/flatpak/exports/bin/com.brave.Browser",
        ]),
        "Mozilla Firefox": ("firefox", [
            r"%ProgramFiles%\Mozilla Firefox\firefox.exe",
            r"%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe",
            r"%LocalAppData%\Mozilla Firefox\firefox.exe",
            "/usr/bin/firefox",
            "/var/lib/flatpak/exports/bin/org.mozilla.firefox",
        ]),
        "Zen Browser": ("zen", [
            r"%LocalAppData%\zen\zen.exe",
            r"%AppData%\zen\zen.exe",
            r"%ProgramFiles%\Zen Browser\zen.exe",
            r"%ProgramFiles(x86)%\Zen Browser\zen.exe",
            "/usr/bin/zen-browser",
            "/var/lib/flatpak/exports/bin/io.github.zen_browser.zen",
        ]),
    }

    def resolve(paths):
        for p in paths:
            ep = os.path.expandvars(p)
            if os.path.exists(ep):
                return ep
        return None

    if selected != "Auto-Detect Browser":
        key, paths = table.get(selected, (None, []))
        ep = resolve(paths)
        return (key, ep) if ep else None

    # Auto priority: edge first on Windows (ubiquitous and now fixed), then chrome, brave, chromium, firefox, zen
    order = ["Microsoft Edge", "Google Chrome", "Brave", "Chromium", "Mozilla Firefox", "Zen Browser"] if not is_linux \
        else ["Google Chrome", "Chromium", "Brave", "Microsoft Edge", "Mozilla Firefox", "Zen Browser"]
    for name in order:
        key, paths = table[name]
        ep = resolve(paths)
        if ep:
            return (key, ep)
    return None


def build_driver(browser_key: str, executable: str):
    """Return a Selenium-style driver that defeats fuckingfast's Turnstile.

    Chromium family (chrome/edge/brave/chromium): SeleniumBase UC Mode. The uc patcher
    operates on chromedriver, and SeleniumBase launches Edge/Brave against that patched
    driver by pointing binary_location at the alt binary — this is what fixes Edge for real.
    Firefox family (firefox/zen): plain selenium Firefox with privacy prefs. Good enough
    against fuckingfast's Turnstile widget today.
    """
    if browser_key in ("firefox", "zen"):
        from selenium import webdriver
        from selenium.webdriver.firefox.options import Options
        opts = Options()
        opts.binary_location = executable
        opts.set_preference("dom.webdriver.enabled", False)
        opts.set_preference("useAutomationExtension", False)
        opts.set_preference("privacy.resistFingerprinting", False)
        opts.set_preference("media.volume_scale", "0.0")
        return webdriver.Firefox(options=opts)

    # Chromium family via SeleniumBase UC Mode
    from seleniumbase import Driver
    sb_browser = "edge" if browser_key == "edge" else "chrome"
    return Driver(
        uc=True,
        browser=sb_browser,
        binary_location=executable,
        headless=False,
        incognito=False,
        do_not_track=True,
        locale_code="en",
    )


def extract_direct_url(driver) -> str | None:
    """One cheap probe. Returns a direct URL if the page has revealed it."""
    try:
        # Preferred: the Download button sets up window.open(<direct>) in an onclick handler.
        js = (
            "var el=document.querySelector('a[onclick*=\"window.open\"], button[onclick*=\"window.open\"]');"
            "if(el){var m=el.getAttribute('onclick').match(/window\\.open\\(\\s*[\"']([^\"']+)/);"
            "if(m){return m[1];}} return null;"
        )
        url = driver.execute_script(js)
        if url:
            return url
    except Exception:
        pass
    try:
        m = WINDOW_OPEN_RE.search(driver.page_source)
        if m:
            return m.group(1)
    except Exception:
        pass
    return None


def click_turnstile(driver) -> None:
    """Nudge the Turnstile widget if the auto-solve stalls. Harmless if nothing to click."""
    try:
        driver.execute_script(
            "var f=document.querySelector('iframe[src*=\"challenges.cloudflare.com\"]');"
            "if(f){var r=f.getBoundingClientRect();"
            "var ev=new MouseEvent('click',{bubbles:true,clientX:r.left+20,clientY:r.top+28});"
            "f.dispatchEvent(ev);}"
        )
    except Exception:
        pass


class WorkerPool:
    """Opens N tabs in one browser and feeds links to them round-robin."""

    def __init__(self, driver, concurrency: int, on_result):
        self.driver = driver
        self.on_result = on_result  # (idx, link, direct_url_or_None, error_str_or_None)
        self.q: queue.Queue = queue.Queue()
        self.stop_flag = threading.Event()
        self.handles: list[str] = []
        self.threads: list[threading.Thread] = []
        self.concurrency = max(1, min(concurrency, MAX_CONCURRENCY))
        self._lock = threading.Lock()

    def start(self):
        # First tab is the one we already have
        self.handles.append(self.driver.current_window_handle)
        for _ in range(self.concurrency - 1):
            self.driver.switch_to.new_window("tab")
            self.handles.append(self.driver.current_window_handle)
        for h in self.handles:
            t = threading.Thread(target=self._worker, args=(h,), daemon=True)
            t.start()
            self.threads.append(t)

    def submit(self, idx: int, link: str):
        self.q.put((idx, link))

    def finish(self):
        for _ in self.handles:
            self.q.put(None)
        for t in self.threads:
            t.join(timeout=PER_LINK_TIMEOUT_SEC + 5)

    def stop(self):
        self.stop_flag.set()

    def _worker(self, handle: str):
        while not self.stop_flag.is_set():
            item = self.q.get()
            if item is None:
                return
            idx, link = item
            try:
                with self._lock:
                    self.driver.switch_to.window(handle)
                    self.driver.get(link)
                url = self._poll_tab(handle)
                self.on_result(idx, link, url, None if url else "timeout")
            except Exception as e:
                self.on_result(idx, link, None, str(e))

    def _poll_tab(self, handle: str) -> str | None:
        deadline = time.time() + PER_LINK_TIMEOUT_SEC
        nudged = False
        while time.time() < deadline and not self.stop_flag.is_set():
            time.sleep(POLL_SEC)
            with self._lock:
                try:
                    self.driver.switch_to.window(handle)
                except Exception:
                    return None
                url = extract_direct_url(self.driver)
                if url:
                    return url
                if not nudged and time.time() > deadline - PER_LINK_TIMEOUT_SEC + 6:
                    click_turnstile(self.driver)
                    nudged = True
        return None


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = load_config()
        root.title(f"{APP_NAME} v{APP_VERSION}")
        root.geometry("820x820")
        root.minsize(620, 640)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)
        root.rowconfigure(6, weight=1)

        self.row_widgets: dict[str, dict] = {}  # link -> {var, status_var, frame}
        self.result_lock = threading.Lock()
        self.driver = None
        self.pool: WorkerPool | None = None
        self.extract_thread: threading.Thread | None = None

        self._setup_style()
        self._setup_ui()
        root.bind_all("<MouseWheel>", self._on_mousewheel)
        root.bind_all("<Button-4>", self._on_mousewheel)
        root.bind_all("<Button-5>", self._on_mousewheel)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _setup_style(self):
        self.style = ttk.Style()
        if "clam" in self.style.theme_names():
            self.style.theme_use("clam")
        self.style.configure(
            "Custom.Horizontal.TProgressbar",
            background="#24890d", troughcolor="#e0e0e0",
            bordercolor="#24890d", lightcolor="#24890d", darkcolor="#24890d",
        )

    def _setup_ui(self):
        # Input
        f = ttk.Frame(self.root, padding="10 10 10 5")
        f.grid(row=0, column=0, sticky="ew")
        f.columnconfigure(0, weight=1)
        ttk.Label(f, text="FitGirl Game URL:", font=("Segoe UI", 10, "bold")).grid(row=0, column=0, sticky="w")
        self.url_var = tk.StringVar(value=self.cfg.get("last_url", "https://fitgirl-repacks.site/grand-theft-auto-6-xbox-recompile/"))
        self.url_entry = ttk.Entry(f, textvariable=self.url_var, font=("Segoe UI", 10))
        self.url_entry.grid(row=1, column=0, sticky="ew", pady=4)
        self.fetch_btn = ttk.Button(f, text="1. Fetch Links", command=self.start_fetch)
        self.fetch_btn.grid(row=1, column=1, padx=(8, 0))

        # Status
        self.status_var = tk.StringVar(value="Ready.")
        ttk.Label(self.root, textvariable=self.status_var, font=("Segoe UI", 9, "italic"), foreground="#555") \
            .grid(row=1, column=0, sticky="w", padx=12)

        # Checklist
        box = ttk.LabelFrame(self.root, text="Parts", padding=4)
        box.grid(row=2, column=0, sticky="nsew", padx=10, pady=5)
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        self.canvas = tk.Canvas(box, highlightthickness=0)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.canvas.yview)
        self.scrollable = ttk.Frame(self.canvas)
        self.scrollable.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.create_window((0, 0), window=self.scrollable, anchor="nw")
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")

        # Row 3: controls
        ctrl = ttk.Frame(self.root, padding="10 5 10 0")
        ctrl.grid(row=3, column=0, sticky="ew")
        ttk.Button(ctrl, text="Select All", command=self.select_all).pack(side="left", padx=2)
        ttk.Button(ctrl, text="Deselect All", command=self.deselect_all).pack(side="left", padx=2)

        ttk.Label(ctrl, text="Concurrency:").pack(side="left", padx=(16, 4))
        self.conc_var = tk.IntVar(value=int(self.cfg.get("concurrency", DEFAULT_CONCURRENCY)))
        ttk.Spinbox(ctrl, from_=1, to=MAX_CONCURRENCY, width=4, textvariable=self.conc_var).pack(side="left")

        ttk.Label(ctrl, text="Browser:").pack(side="left", padx=(16, 4))
        self.browser_var = tk.StringVar(value=self.cfg.get("browser", "Auto-Detect Browser"))
        browsers = ("Auto-Detect Browser", "Microsoft Edge", "Google Chrome", "Chromium", "Brave", "Mozilla Firefox", "Zen Browser")
        ttk.Combobox(ctrl, textvariable=self.browser_var, values=browsers, state="readonly", width=20).pack(side="left")

        self.extract_btn = ttk.Button(ctrl, text="2. Extract Selected", command=self.start_extract, state="disabled")
        self.extract_btn.pack(side="right", padx=2)
        self.cancel_btn = ttk.Button(ctrl, text="Cancel", command=self.cancel_extract, state="disabled")
        self.cancel_btn.pack(side="right", padx=2)

        # Progress
        self.progress = ttk.Progressbar(self.root, orient="horizontal", mode="determinate",
                                        style="Custom.Horizontal.TProgressbar")
        self.progress.grid(row=4, column=0, sticky="ew", padx=10, pady=(8, 4))

        # Output
        out = ttk.LabelFrame(self.root, text="Extracted Direct Links", padding=4)
        out.grid(row=6, column=0, sticky="nsew", padx=10, pady=5)
        out.columnconfigure(0, weight=1)
        out.rowconfigure(0, weight=1)
        self.text_area = tk.Text(out, wrap="none", font=("Consolas", 10), height=10)
        self.text_area.grid(row=0, column=0, sticky="nsew")
        sy = ttk.Scrollbar(out, orient="vertical", command=self.text_area.yview)
        sy.grid(row=0, column=1, sticky="ns")
        sx = ttk.Scrollbar(out, orient="horizontal", command=self.text_area.xview)
        sx.grid(row=1, column=0, sticky="ew")
        self.text_area.configure(yscrollcommand=sy.set, xscrollcommand=sx.set)

        # Bottom
        bot = ttk.Frame(self.root, padding="10 4 10 10")
        bot.grid(row=7, column=0, sticky="ew")
        ttk.Button(bot, text="📋 Copy All", command=self.copy_clip).pack(side="right")
        ttk.Button(bot, text="💾 Save As…", command=self.save_as).pack(side="right", padx=8)
        ttk.Button(bot, text="📂 Open Output Folder", command=self.open_output_folder).pack(side="right")
        ttk.Button(bot, text="Clear", command=self.clear_output).pack(side="left")

    # -------- UI helpers --------

    def _on_mousewheel(self, event):
        try:
            w = self.root.winfo_containing(event.x_root, event.y_root)
            if w == self.canvas or (w and str(w).startswith(str(self.scrollable))):
                if getattr(event, "delta", 0):
                    self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
                elif getattr(event, "num", None) in (4, 5):
                    self.canvas.yview_scroll(-1 if event.num == 4 else 1, "units")
        except Exception:
            pass

    def _on_close(self):
        self.cfg["last_url"] = self.url_var.get().strip()
        self.cfg["browser"] = self.browser_var.get()
        self.cfg["concurrency"] = int(self.conc_var.get())
        save_config(self.cfg)
        if self.pool:
            self.pool.stop()
        if self.driver:
            try: self.driver.quit()
            except Exception: pass
        self.root.destroy()

    def set_status(self, s: str):
        self.status_var.set(s)

    def ui(self, fn, *a):
        self.root.after(0, lambda: fn(*a))

    # -------- fetch --------

    def start_fetch(self):
        url = self.url_var.get().strip()
        if not url.startswith("http"):
            messagebox.showerror("Error", "Enter a FitGirl URL.")
            return
        self.fetch_btn.config(state="disabled")
        self.extract_btn.config(state="disabled")
        self.set_status("Fetching page…")
        for w in self.scrollable.winfo_children():
            w.destroy()
        self.row_widgets.clear()
        threading.Thread(target=self._do_fetch, args=(url,), daemon=True).start()

    def _do_fetch(self, url: str):
        try:
            r = requests.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"},
                timeout=15,
            )
            r.raise_for_status()
            soup = BeautifulSoup(r.text, "html.parser")
            links, seen = [], set()
            for a in soup.find_all("a", href=True):
                h = a["href"]
                if "fuckingfast.co" in h and h not in seen:
                    seen.add(h)
                    links.append(h)
            self.ui(self._populate, links)
        except requests.exceptions.ConnectionError:
            self.ui(self.set_status, "Network error: cannot reach FitGirl. Try a VPN or custom DNS.")
            self.ui(self.fetch_btn.config, {"state": "normal"})
        except Exception as e:
            self.ui(self.set_status, f"Fetch error: {e}")
            self.ui(self.fetch_btn.config, {"state": "normal"})

    def _populate(self, links: list[str]):
        if not links:
            self.set_status("No FuckingFast links on this page.")
            self.fetch_btn.config(state="normal")
            return
        for link in links:
            row = ttk.Frame(self.scrollable)
            row.pack(fill="x", padx=4, pady=1)
            var = tk.BooleanVar(value=True)
            fname = link.split("#", 1)[-1] if "#" in link else link.rsplit("/", 1)[-1]
            cb = ttk.Checkbutton(row, text=fname, variable=var)
            cb.pack(side="left")
            st = tk.StringVar(value="pending")
            ttk.Label(row, textvariable=st, foreground="#888", font=("Segoe UI", 9, "italic")) \
                .pack(side="right", padx=6)
            self.row_widgets[link] = {"var": var, "status": st, "row": row}
        self.set_status(f"Found {len(links)} parts. Select and extract.")
        self.fetch_btn.config(state="normal")
        self.extract_btn.config(state="normal")

    def select_all(self):
        for w in self.row_widgets.values():
            w["var"].set(True)

    def deselect_all(self):
        for w in self.row_widgets.values():
            w["var"].set(False)

    # -------- extract --------

    def start_extract(self):
        selected = [k for k, w in self.row_widgets.items() if w["var"].get()]
        if not selected:
            messagebox.showwarning("Nothing to do", "No links selected.")
            return
        self.fetch_btn.config(state="disabled")
        self.extract_btn.config(state="disabled")
        self.cancel_btn.config(state="normal")
        self.clear_output()
        self.extract_thread = threading.Thread(target=self._do_extract, args=(selected,), daemon=True)
        self.extract_thread.start()

    def cancel_extract(self):
        if self.pool:
            self.pool.stop()
            self.set_status("Cancelling…")

    def _do_extract(self, links: list[str]):
        total = len(links)
        self.ui(self._reset_progress, total)
        for link in links:
            self.ui(self._set_row_status, link, "queued", "#555")

        selected = self.browser_var.get()
        found = find_browser(selected)
        if not found:
            self.ui(self.set_status, f"Could not find {selected}.")
            self.ui(self._reset_buttons)
            return
        browser_key, binary = found
        self.ui(self.set_status, f"Starting {browser_key} ({Path(binary).name})…")

        try:
            self.driver = build_driver(browser_key, binary)
        except Exception as e:
            self.ui(self.set_status, f"Driver failed: {e}")
            self.ui(self._reset_buttons)
            return

        try:
            # auto-save file
            auto_path = output_dir() / f"{slug_for(self.url_var.get().strip())}.txt"
            try:
                auto_path.write_text(f"# {self.url_var.get().strip()}\n", encoding="utf-8")
            except Exception:
                pass

            done_count = [0]

            def on_result(idx: int, link: str, url: str | None, err: str | None):
                with self.result_lock:
                    done_count[0] += 1
                    done = done_count[0]
                if url:
                    self.ui(self._set_row_status, link, "done", "#24890d")
                    self.ui(self._append, url)
                    try:
                        with auto_path.open("a", encoding="utf-8") as f:
                            f.write(url + "\n")
                    except Exception:
                        pass
                else:
                    label = err or "failed"
                    self.ui(self._set_row_status, link, label, "#b00000")
                    self.ui(self._append, f"# FAILED ({label}): {link}")
                self.ui(self._advance_progress, done, total)

            conc = max(1, min(int(self.conc_var.get()), MAX_CONCURRENCY, total))
            self.pool = WorkerPool(self.driver, conc, on_result)

            # Warm the driver with a blank page before spawning tabs
            try:
                self.driver.get("about:blank")
            except Exception:
                pass

            self.pool.start()
            self.ui(self.set_status, f"Extracting {total} links, {conc} parallel…")
            for i, link in enumerate(links, 1):
                self.pool.submit(i, link)
                self.ui(self._set_row_status, link, "working", "#8a6d00")
            self.pool.finish()

            if self.pool.stop_flag.is_set():
                self.ui(self.set_status, "Cancelled.")
            else:
                self.ui(self.set_status, f"Done. Saved to {auto_path}")
        except Exception as e:
            self.ui(self.set_status, f"Error: {e}")
        finally:
            if self.driver:
                try: self.driver.quit()
                except Exception: pass
                self.driver = None
            self.pool = None
            self.ui(self._reset_buttons)

    def _reset_progress(self, total: int):
        self.progress.config(maximum=total, value=0)

    def _advance_progress(self, done: int, total: int):
        self.progress.config(value=done)

    def _reset_buttons(self):
        self.fetch_btn.config(state="normal")
        self.extract_btn.config(state="normal")
        self.cancel_btn.config(state="disabled")

    def _set_row_status(self, link: str, text: str, color: str):
        w = self.row_widgets.get(link)
        if not w:
            return
        w["status"].set(text)

    def _append(self, line: str):
        self.text_area.insert(tk.END, line + "\n")
        self.text_area.see(tk.END)

    # -------- bottom --------

    def copy_clip(self):
        s = self.text_area.get(1.0, tk.END).strip()
        if not s:
            messagebox.showwarning("Empty", "No links to copy.")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(s)
        self.set_status("Copied to clipboard.")

    def save_as(self):
        s = self.text_area.get(1.0, tk.END).strip()
        if not s:
            messagebox.showwarning("Empty", "Nothing to save.")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".txt",
            initialfile=f"{slug_for(self.url_var.get().strip())}.txt",
            filetypes=[("Text", "*.txt"), ("All files", "*.*")],
        )
        if path:
            Path(path).write_text(s + "\n", encoding="utf-8")
            self.set_status(f"Saved {path}")

    def open_output_folder(self):
        p = output_dir()
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(p))  # noqa
            elif sys.platform == "darwin":
                import subprocess; subprocess.Popen(["open", str(p)])
            else:
                import subprocess; subprocess.Popen(["xdg-open", str(p)])
        except Exception as e:
            messagebox.showerror("Error", str(e))

    def clear_output(self):
        self.text_area.delete(1.0, tk.END)
        self.progress.config(value=0)


def main():
    root = tk.Tk()
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
