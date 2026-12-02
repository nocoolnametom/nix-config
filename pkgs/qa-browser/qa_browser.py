"""Load a local web page in headless Chromium and report what a tester needs.

For each viewport (desktop, high-DPI laptop, phone) it:
  - loads the page from a file path (file:// only),
  - blocks and records every request that is not file:// or data:/blob:,
  - records console errors/warnings and uncaught page errors,
  - checks for horizontal overflow (content wider than the viewport),
  - optionally runs extra JavaScript snippets and records their results,
  - saves a full-page screenshot.

The report is printed to stdout as JSON; screenshots go to --out.
Exit status: 0 if no viewport had page errors, blocked requests or overflow,
1 otherwise, 2 on a usage error.

Chromium is driven over a pipe, not a debugging port, so this works for a user
that is not allowed to open any network connection, loopback included.
"""

import argparse
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

VIEWPORTS = {
    "desktop": {"viewport": {"width": 1920, "height": 1080}, "device_scale_factor": 1},
    "laptop-hidpi": {"viewport": {"width": 1440, "height": 900}, "device_scale_factor": 2},
    "phone": {
        "viewport": {"width": 390, "height": 844},
        "device_scale_factor": 3,
        "is_mobile": True,
        "has_touch": True,
    },
}

LOCAL_SCHEMES = ("file:", "data:", "blob:", "about:")


def _route_handler(blocked):
    def handle(route, request):
        if request.url.startswith(LOCAL_SCHEMES):
            route.continue_()
        else:
            blocked.append(request.url)
            route.abort()

    return handle


def _console_handler(console):
    def handle(msg):
        if msg.type in ("error", "warning"):
            console.append(f"{msg.type}: {msg.text}")

    return handle


def check(page_path, out_dir, names, wait_ms, snippets):
    url = page_path.resolve().as_uri()
    results = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for name in names:
                ctx = browser.new_context(**VIEWPORTS[name])
                page = ctx.new_page()
                console, page_errors, blocked = [], [], []

                # Playwright passes handlers extra positional arguments (a
                # route handler also gets the request), so the lists are bound
                # by closure, not by default arguments.
                page.route("**/*", _route_handler(blocked))
                page.on("console", _console_handler(console))
                page.on("pageerror", lambda e: page_errors.append(str(e)))

                page.goto(url, wait_until="load")
                page.wait_for_timeout(wait_ms)

                # Compared with the screen width, not innerWidth: a phone page
                # without a viewport meta tag gets a wider layout viewport, so
                # innerWidth grows with the content and hides the problem.
                overflow = page.evaluate(
                    "() => ({scrollWidth: document.documentElement.scrollWidth,"
                    " innerWidth: window.innerWidth})"
                )
                overflow["screenWidth"] = VIEWPORTS[name]["viewport"]["width"]
                evals = []
                for js in snippets:
                    try:
                        evals.append({"js": js, "result": page.evaluate(js)})
                    except Exception as e:  # report, don't abort the run
                        evals.append({"js": js, "error": str(e)})

                shot = out_dir / f"{page_path.stem}-{name}.png"
                page.screenshot(path=str(shot), full_page=True)
                results[name] = {
                    "screenshot": str(shot),
                    "page_errors": page_errors,
                    "console": console,
                    "blocked_requests": blocked,
                    "horizontal_overflow": max(overflow["scrollWidth"], overflow["innerWidth"])
                    > overflow["screenWidth"],
                    "overflow_detail": overflow,
                    "evaluations": evals,
                }
                ctx.close()
        finally:
            browser.close()
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("page", type=Path, help="Path to the HTML file to load")
    ap.add_argument("--out", type=Path, default=Path("qa-shots"), help="Screenshot directory")
    ap.add_argument(
        "--viewport",
        action="append",
        choices=sorted(VIEWPORTS),
        help="Viewport to check (repeatable; default: all)",
    )
    ap.add_argument("--wait-ms", type=int, default=1500, help="Settle time after load")
    ap.add_argument(
        "--eval",
        action="append",
        default=[],
        metavar="JS",
        help="JavaScript expression or arrow function to run after load (repeatable)",
    )
    args = ap.parse_args()

    if not args.page.is_file():
        print(f"qa-browser: no such file: {args.page}", file=sys.stderr)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)

    results = check(args.page, args.out, args.viewport or list(VIEWPORTS), args.wait_ms, args.eval)
    print(json.dumps(results, indent=2))
    bad = any(
        r["page_errors"] or r["blocked_requests"] or r["horizontal_overflow"]
        for r in results.values()
    )
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
