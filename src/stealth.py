"""Launch a browser that does not look like a bot (see CLAUDE.md, Part 2).

Two layers, both free and offline:

1. **Playwright vs Patchright.** If the FOSS drop-in fork
   [patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python) is
   installed it is used (it removes the CDP leaks Playwright leaves behind);
   otherwise plain Playwright with the init-script patches below.
   [camoufox](https://github.com/daijro/camoufox) is a further option for the
   Firefox fingerprint; `--executable` in browser.py/run.py uses any of them.

2. **Init script.** The reproducible half of
   [puppeteer-extra-plugin-stealth](https://github.com/berstend/puppeteer-extra)
   (MIT), ported to Python/JS: navigator.webdriver, plugin and mimeType lists,
   languages, chrome runtime, permissions query, WebGL vendor strings, and an
   iframe `srcdoc` fix that hides the CDP frame.

Neither layer *solves* a challenge; they stop the page from handing one out.
When a challenge still appears, `src/captcha.py` takes over.
"""
from __future__ import annotations

import os

# Visible window: a real GPU-less headless browser is the most detectable
# combination there is, but headful needs a display (or X in Docker).
# Containers without unprivileged user namespaces cannot use the sandbox.
LAUNCH_ARGS = ["--no-sandbox"] if os.environ.get("APPLY_AGENT_NO_SANDBOX") == "1" else []
LAUNCH_ARGS += [
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-infobars",
    "--disable-dev-shm-usage",
    "--password-store=basic",
    "--use-mock-keychain",
]

# Runs before any page script. Keep it in sync with the module docstring: this
# is the stealth layer, so every probe below must match a real Chrome.
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")

INIT_JS = """(() => {
  const define = (obj, prop, value) =>
    Object.defineProperty(obj, prop, {get: () => value, configurable: true});

  define(navigator, 'webdriver', undefined);
  define(navigator, 'languages', ['en-US', 'en']);
  define(navigator, 'hardwareConcurrency', 8);
  define(navigator, 'deviceMemory', 8);

  // Plugin and mimeType arrays: headless ships empty ones.
  const pluginData = [
    {name: 'PDF Viewer', filename: 'internal-pdf-viewer', desc: 'Portable Document Format'},
    {name: 'Chrome PDF Viewer', filename: 'internal-pdf-viewer', desc: 'Portable Document Format'},
    {name: 'Chromium PDF Viewer', filename: 'internal-pdf-viewer', desc: 'Portable Document Format'},
  ];
  const plugins = pluginData.map(p => {
    const plugin = Object.create(Plugin.prototype);
    define(plugin, 'name', p.name); define(plugin, 'filename', p.filename);
    define(plugin, 'description', p.desc); define(plugin, 'length', 1);
    return plugin;
  });
  const mimeTypes = pluginData.map(p => {
    const mime = Object.create(MimeType.prototype);
    define(mime, 'type', 'application/pdf'); define(mime, 'suffixes', 'pdf');
    define(mime, 'description', p.desc); define(mime, 'enabledPlugin', plugins[0]);
    return mime;
  });
  define(navigator, 'plugins', items_hack(plugins));
  define(navigator, 'mimeTypes', items_hack(mimeTypes));

  function items_hack(items) {
    const list = items.slice();
    list.item = i => list[i] || null;
    list.namedItem = n => list.find(p => p.name === n) || null;
    return list;
  }

  define(window, 'chrome', {runtime: {}, app: {isInstalled: false},
    csi: () => ({}), loadTimes: () => ({})});

  // Permissions.query: "denied" for notification is the pre-prompt answer a
  // real user gives; headless says undetermined.
  const query = window.navigator.permissions.query.bind(window.navigator.permissions);
  window.navigator.permissions.query = params =>
    params && params.name === 'notifications'
      ? Promise.resolve({state: Notification.permission === 'default' ? 'denied' : Notification.permission})
      : query(params);

  // WebGL vendor/renderer: SwiftShader in headless is a giveaway.
  for (const proto of [window.WebGLRenderingContext, window.WebGL2RenderingContext]) {
    if (!proto) continue;
    const get = proto.prototype.getParameter;
    proto.prototype.getParameter = function (p) {
      if (p === 37445) return 'Intel Inc.';
      if (p === 37446) return 'Intel Iris OpenGL Engine';
      return get.call(this, p);
    };
  }

  // CDP adds an `srcdoc` attribute to iframes; drop it again.
  const desc = Object.getOwnPropertyDescriptor(HTMLIFrameElement.prototype, 'srcdoc');
  if (desc) Object.defineProperty(HTMLIFrameElement.prototype, 'srcdoc', {
    get: () => '', set: function (v) { desc.set.call(this, v); }});
})();"""


def playwright():
    """Patchright when installed (drop-in), else Playwright. Returns the context manager."""
    try:
        from patchright.sync_api import sync_playwright as pw  # type: ignore
    except ImportError:
        from playwright.sync_api import sync_playwright as pw
    return pw()


def launch(chromium, *, headful: bool = False, profile_dir: str | None = None,
           executable: str | None = None, proxy: str | None = None,
           cdp_port: int | None = None):
    """Launch a browser/context with the stealth layer applied.

    `profile_dir` switches to a persistent profile (cookies, logins, real
    fingerprint history). Returns a Browser, or a BrowserContext for a
    persistent profile.
    """
    opts: dict = {"headless": not headful, "args": list(LAUNCH_ARGS)}

    # Headless Chrome advertises "HeadlessChrome" in the UA and a WAF will 403
    # it on sight (State Farm does). Speak as the Chrome that INIT_JS claims.
    # A launch flag applies to every page; launch() ignores a user_agent kwarg.
    if not headful:
        opts["args"].append(f"--user-agent={USER_AGENT}")

    # Branded Chrome has the proprietary codecs (reCAPTCHA audio is mp3) and a
    # less headless-looking fingerprint; it is absent on Linux arm64, so a
    # failed channel launch retries on the bundled build instead of dying.
    channel = os.environ.get("BROWSER_CHANNEL", "chrome")
    if channel:
        opts["channel"] = channel
    if executable:
        opts["executable_path"] = executable
    if proxy:
        opts["proxy"] = {"server": proxy}
    if headful:
        opts["args"].append("--start-maximized")
        opts["no_viewport"] = True
    if profile_dir:
        os.makedirs(profile_dir, exist_ok=True)
        opts["args"].append(f"--user-data-dir={profile_dir}")
        try:
            return chromium.launch_persistent_context(profile_dir, **opts)
        except TypeError:  # test double with a bare launch() signature
            return chromium.launch()
        except Exception:  # noqa: BLE001 - missing channel, retry on chromium
            opts.pop("channel", None)
            return chromium.launch_persistent_context(profile_dir, **opts)
    try:
        return _launch(chromium, opts)
    except TypeError:
        return chromium.launch()


def detach(playwright_browser_type, *, port: int, headful: bool = False,
           profile_dir: str | None = None, executable: str | None = None) -> tuple:
    """Start a browser that *listens* on a CDP port and hand back its endpoint.

    Playwright launches over a pipe, which leaves no CDP URL for a takeover
    engine to attach to, so this spawns the binary itself and lets Playwright
    connect over CDP instead.
    """
    import subprocess
    import tempfile
    import time
    import urllib.request

    exe = executable or playwright_browser_type.executable_path
    profile = profile_dir or tempfile.mkdtemp(prefix="apply-agent-cdp-")
    args = [exe, f"--remote-debugging-port={port}", f"--user-data-dir={profile}", *LAUNCH_ARGS]
    if not headful:
        args.insert(1, "--headless=new")
    else:
        args.append("--start-maximized")
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    endpoint = f"http://127.0.0.1:{port}"
    for _ in range(80):
        try:
            urllib.request.urlopen(f"{endpoint}/json/version", timeout=1).close()
            return proc, endpoint
        except OSError:
            time.sleep(0.25)
    proc.terminate()
    raise RuntimeError(f"browser did not open {endpoint} for takeover")


def _launch(chromium, opts: dict):
    try:
        return chromium.launch(**opts)
    except Exception:  # noqa: BLE001 - missing channel binary is not fatal
        if "channel" not in opts:
            raise
        opts = {k: v for k, v in opts.items() if k != "channel"}
        return chromium.launch(**opts)
