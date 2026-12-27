"""Optional browser smoke test for the SettleBot website and team portal.

It serves the site on a temporary loopback port with temporary data. Every record is fictional or recorded
and settlement is simulated. Install Playwright and its Chromium browser first, then run

    python scripts/check_website.py
    python scripts/check_website.py --channel chrome
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import os
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

try:
    from playwright.sync_api import Error as BrowserError
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sys.exit("Run python -m pip install playwright, then python -m playwright install chromium.")

ROOT = Path(__file__).resolve().parents[1]
TIMEOUT = 45_000  # milliseconds, generous for slow Windows workers
PRIVATE = re.compile(r"^(SETTLEBOT|PG|PUBLIC_ORIGIN|ALLOW_SIGNUP|ANTHROPIC|OPENAI)|_PROXY$"
                     r"|KEY|TOKEN|SECRET|PASSW|CREDENTIAL|DATABASE|DSN", re.I)
VENDOR = {"vendor_id": "SMOKE-01", "name": "Fictional Smoke Traders", "domain": "smoke.example",
          "account": "1234567890", "ifsc": "TEST0123456"}
ADD_VENDOR = """body => fetch('/vendors', {method: 'POST', body: JSON.stringify(body),
  headers: {'Content-Type': 'application/json', 'X-SettleBot': '1'}}).then(r => r.status)"""
FIGURES = """rows => Object.fromEntries(rows.map(r =>
  [r.querySelector('dt').textContent, r.querySelector('dd').textContent]))"""
LAYOUT = """() => {
  const root = document.documentElement, width = root.clientWidth;
  const label = n => n ? n.tagName.toLowerCase() + (n.id ? '#' + n.id : '.' + (n.getAttribute('class') || '')) : 'page';
  const edges = [...document.querySelectorAll('body *')].filter(n => n.getBoundingClientRect().right > width + 1);
  const endless = document.getAnimations().filter(a => a.playState === 'running' && a.effect &&
    a.effect.getComputedTiming().iterations === Infinity && a.effect.getComputedTiming().duration > 50);
  const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
  return {wide: root.scrollWidth > width + 1, edges: edges.slice(0, 5).map(label),
    moving: reduced ? endless.slice(0, 5).map(a => label(a.effect.target)) : []};
}"""

# Phones, a phone on its side, a tablet, a desktop at 400% zoom and a laptop.
SCREENS = ((320, 568), (360, 640), (390, 844), (667, 375), (844, 390), (768, 1024), (320, 256), (1280, 720))
# What the reader is on must be on screen, clear of the guide, and the guide's next step must be on screen too.
HIDDEN = """() => {
  const box = n => n.getBoundingClientRect(), guide = document.querySelector('#guide');
  const on = document.activeElement, a = box(on), g = box(guide), next = box(document.querySelector('#go'));
  const apart = a.right <= g.left || a.left >= g.right || a.bottom <= g.top + 1 || a.top >= g.bottom - 1;
  const inside = r => r.top >= -1 && r.bottom <= innerHeight + 1;
  return {field: !(guide.contains(on) || apart) || !inside(a), next: !inside(next) || next.bottom > g.bottom + 1};
}"""
ORDERS = "() => JSON.parse(sessionStorage.getItem('settlebot-catch-1')).orders.length"
MASH = "() => { for (let i = 0; i < 5; i++) document.querySelector('#rgo').click(); }"


def clear_environment():
    for name in [name for name in os.environ if PRIVATE.search(name)]:
        del os.environ[name]
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.dont_write_bytecode = True


@contextlib.contextmanager
def local_site(folder: Path):
    clear_environment()
    sys.path.insert(0, str(ROOT))
    import uvicorn

    from settlebot.portal.server import create_site
    clear_environment()  # covers any settings file read during import
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        site = create_site(folder, f"sqlite:///{(folder / 'directory.db').as_posix()}", url, True)
        server = uvicorn.Server(uvicorn.Config(site, log_level="critical", access_log=False,
                                               timeout_graceful_shutdown=5))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + TIMEOUT / 1000
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("The local site did not start.")
                time.sleep(0.05)
            yield url
        finally:
            server.should_exit = True
            thread.join(TIMEOUT / 1000)
            if thread.is_alive():
                print("The local site is still shutting down.", file=sys.stderr)


class Check:
    """One browser run, its private values and the problems found so far."""

    def __init__(self, browser, url: str):
        self.browser, self.url, self.step = browser, url, "Starting"
        self.password = secrets.token_urlsafe(18)
        self.hidden, self.problems = [self.password], []

    def begin(self, step: str):
        self.step = step
        print(step)

    def need(self, passed, message: str):
        if not passed:
            for value in self.hidden:
                message = message.replace(value, "[hidden]")
            self.problems.append(f"{self.step}. {message}")

    def visitor(self, width: int, reduced: bool = False):
        context = self.browser.new_context(viewport={"width": width, "height": 900}, service_workers="block",
                                           reduced_motion="reduce" if reduced else "no-preference")
        context.set_default_timeout(TIMEOUT)
        local = (self.url + "/", "blob:", "data:")
        context.route(lambda address: not address.startswith(local), self.block)
        page = context.new_page()
        page.on("pageerror", lambda error: self.need(False, f"Script error. {error.message}"))
        page.on("console", self.console)
        page.on("response", self.response)
        return page

    def block(self, route):
        self.need(False, f"The page requested outside host {urlsplit(route.request.url).hostname}.")
        route.abort()

    def console(self, message):
        # Failed responses are reported separately with their path.
        if message.type == "error" and not message.text.startswith("Failed to load resource"):
            self.need(False, f"Console error. {message.text}")

    def response(self, response):
        path = urlsplit(response.url).path
        refused_viewer = path == "/vendors" and response.status == 403
        self.need(response.status < 400 or refused_viewer, f"{path} returned {response.status}.")

    def layout(self, page, name: str):
        original = page.viewport_size
        for width in (390, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            page.wait_for_timeout(150)
            found = page.evaluate(LAYOUT)
            self.need(not found["wide"], f"The {name} page overflows at {width}px near {found['edges']}.")
            self.need(not found["moving"], f"The {name} page ignores reduced motion in {found['moving']}.")
        page.set_viewport_size(original)

    def enter(self, page, email: str, organization: str = ""):
        if organization:
            page.locator("[name=organization]").fill(organization)
        page.locator("[name=email]").fill(email)
        page.locator("#password").fill(self.password)
        page.locator("#auth-submit").click()
        page.wait_for_url("**/app*")
        expect(page.locator("#signout")).to_be_visible()
        expect(page.locator(".hero")).to_be_visible()

    def join(self, owner, page, role: str):
        self.begin(f"Inviting a {role}")
        owner.locator("[data-tab=team]").click()
        owner.locator("#invite-role").select_option(role)
        owner.locator(".invite-form button").click()
        expect(owner.locator("label[for=invite-url]")).to_have_text(f"Invitation link for one {role}")
        address = owner.locator("#invite-url").input_value()
        self.hidden.append(urlsplit(address).fragment or address)
        self.need(address.startswith(f"{self.url}/join#"), "The invitation has an unexpected address.")
        page.goto(address)
        expect(page.locator("#auth-title")).to_have_text("Join your team")
        self.need(not urlsplit(page.url).fragment, "The invitation token stayed in the address bar.")
        self.layout(page, "join")
        self.enter(page, f"{role}@example.com")
        expect(page.locator("#user-role")).to_have_text(role.capitalize())

    def explain(self, error: Exception):
        self.need(False, f"{type(error).__name__}. {str(error)[:1500]}")
        for page in [page for context in self.browser.contexts for page in context.pages]:
            with contextlib.suppress(BrowserError):
                text = page.locator("body").inner_text(timeout=2000)[-300:]
                self.need(False, f"Page {urlsplit(page.url).path} ended with this text.\n{text}")


def homepage(check: Check, page):
    check.begin("Checking the homepage demo")
    calls = []
    page.on("request", lambda sent: calls.append(sent.method) if "/demo/api/" in sent.url else None)
    page.goto(check.url + "/")
    for choice in ("invoices", "bank-lines"):
        page.locator(f"[value={choice}]").check(force=True)
    check.layout(page, "home")
    page.wait_for_timeout(750)
    check.need(not calls, "The demo was contacted before the form was submitted.")
    for launches, (choice, lines) in enumerate((("bank-lines", 4), ("invoices", 6)), start=1):
        page.locator(f"[value={choice}]").check(force=True)
        page.locator("#try-run").click()
        expect(page.locator("#try-status")).to_contain_text("Finished.")
        expect(page.locator("#try-rows > li")).to_have_count(lines)
        tiles = page.locator("#try-tiles > div").evaluate_all(FIGURES)
        check.need(tiles.pop("Lines checked") == f"{lines} of {lines}", f"The {choice} sample is incomplete.")
        check.need(sum(map(int, tiles.values())) == lines, f"The {choice} totals do not reach {lines}. {tiles}")
        check.need(calls.count("POST") == launches, "Each submit should launch exactly one run.")
    check.need(int(tiles["Held"]) > 0, "The invoice sample should hold at least one line.")
    check.layout(page, "home results")
    run_id = page.locator("#try-run-id").text_content()
    expect(page.locator("#try-open")).to_have_attribute("href", f"/demo#/run/{run_id}")
    page.locator("#try-open").click()
    expect(page.locator("tr.row")).to_have_count(6)
    expect(page.locator(".demo-info")).to_have_text("Private demo")
    expect(page.locator(".demo-info")).to_have_accessible_name("Private demo details")
    check.need(run_id in page.url, "The full results link opened a different run.")
    check.layout(page, "full results")
    page.goto(check.url + "/docs")
    check.layout(page, "guide")


def challenge(check: Check):
    check.begin("Checking the challenge on eight screens with the keyboard")
    page = check.visitor(1280, reduced=True)
    asked = []
    page.on("request", lambda sent: asked.append(urlsplit(sent.url).path) if sent.url.startswith(check.url) else None)
    guide, pay, status = page.locator("#gh"), page.locator("#rgo"), page.locator("#bS")
    for width, height in SCREENS:
        page.set_viewport_size({"width": width, "height": height})
        page.goto(check.url + "/demo/challenge")
        page.locator("#reset").click()

        def visible(what, screen=f"{width}x{height}", after_choice=False):
            page.wait_for_timeout(60)
            found = page.evaluate(HIDDEN)
            check.need(not found["field"], f"{what} is hidden at {screen}.")
            check.need(not (after_choice and found["next"]), f"The next step after {what} is hidden at {screen}.")
        page.locator("[data-s=A][data-f=name]").focus()
        for key in ["ArrowDown"] * 5 + ["ArrowRight"] + ["ArrowUp"] * 5:
            page.keyboard.press(key)
            visible(f"The field after {key}")
        for field in ("received", "number", "total", "name", "bank"):
            page.locator(f"[data-s=B][data-f={field}]").focus()
            page.keyboard.press("Enter")
            visible(f"The {field} field", after_choice=True)
        check.need(not page.evaluate(LAYOUT)["wide"], f"The challenge overflows at {width}px.")
    page.set_viewport_size({"width": 390, "height": 844})
    page.reload()
    expect(guide).to_have_text("The bank account changed")  # a reload keeps the visitor's place

    check.begin("Checking that the challenge blocks the unsafe invoice and pays the other once")

    def approve():
        page.goto(check.url + "/demo/challenge")
        page.locator("#reset").click()
        expect(guide).to_have_text("Find two differences")
        page.locator("[data-pay=B]").click()
        expect(guide).to_have_text("Blocked. Nothing was sent.")
        page.locator("[data-pay=B]").click()
        expect(guide).to_have_text("Still blocked")
        check.need(page.evaluate(ORDERS) == 0, "A blocked invoice created an order.")
        page.locator("[data-pay=A]").click()
        page.locator("#go").click()
        expect(guide).to_have_text("Approved, not paid yet")

    def paid_once(story: str):
        expect(status).to_have_text("Paid")
        page.evaluate(MASH)
        expect(page.locator("#say")).to_contain_text("The real bill was paid once.")
        check.need(page.evaluate(ORDERS) == 1, f"{story} ended with {page.evaluate(ORDERS)} orders.")
        expect(page.locator("#pN")).to_have_text("1")
        page.reload()
        expect(page.locator("#pN")).to_have_text("1")

    for cut, orders in (("after", 1), ("before", 0)):
        approve()
        page.locator(f"#cut-{cut}").check(force=True)
        page.evaluate(MASH)
        expect(pay).to_have_text("Restart SettleBot")
        check.need(page.evaluate(ORDERS) == orders, f"A power cut {cut} the order left the wrong number of orders.")
        page.reload()
        page.evaluate(MASH)
        paid_once(f"A power cut {cut} the order")
    approve()
    page.locator("#cut-never").check(force=True)
    for moment in ("before the order", "after the order"):
        page.evaluate(MASH)
        if moment.startswith("after"):
            expect(page.locator("#pN")).to_have_text("1")
        page.reload()  # closing the page mid-payment is an interruption too
        expect(pay).to_have_text("Restart SettleBot")
        if moment.startswith("before"):
            check.need(page.evaluate(ORDERS) == 0, "The first reload came too late to test this.")
            page.locator("#rback").click()
    page.evaluate(MASH)
    paid_once("A reload in the middle of a payment")
    approve()
    page.evaluate(MASH)
    page.locator("#reset").click()
    page.wait_for_timeout(1500)  # anything still running would have placed its order by now
    check.need(page.evaluate(ORDERS) == 0, "A payment carried on after Start again.")
    expect(guide).to_have_text("Find two differences")
    expect(status).to_have_text("Nothing sent")
    extra = {path for path in asked if path != "/demo/challenge" and not path.startswith(("/assets/", "/static/"))}
    check.need(not extra, f"The challenge contacted {sorted(extra)}.")

    check.begin("Checking the challenge with motion and its way back")
    page = check.visitor(1280)
    page.goto(check.url + "/")
    page.locator('article a[href="/demo/challenge"]').click()
    began = time.monotonic()
    for heading in ("One letter changed", "The bank account changed", "Invoice B: do not pay", "Blocked. Nothing was sent.",
                    "Invoice A matches the record", "Approved, not paid yet"):
        page.locator("#go").click()
        expect(page.locator("#gh")).to_have_text(heading)
    page.locator("#go").click()
    for label in ("Send ₹58,590", "Restart SettleBot", "Try to pay again"):
        expect(page.locator("#rgo")).to_have_text(label)
        page.locator("#rgo").click()
    expect(page.locator("#say")).to_contain_text("The real bill was paid once.")
    check.need(time.monotonic() - began < 20, "The guided path leaves too little of its 30 seconds for reading.")
    check.layout(page, "challenge")
    page.locator(".brand").click()
    page.wait_for_url(check.url + "/")
    page.goto(check.url + "/demo")
    page.locator('.foot a[href="/demo/challenge"]').click()
    expect(page.locator("#gh")).to_have_text("Approved and paid once")
    page.locator('#end .acts a[href="/demo"]').click()
    expect(page.locator("#start-button")).to_be_visible()


def team_check(check: Check, owner, reviewer) -> str:
    check.begin("Checking reviewer sign-off and simulated settlement")
    owner.locator('a[href="/app/checks"]').first.click()
    expect(owner.locator("#start-button")).to_be_visible()
    expect(owner.locator(".demo-info")).to_have_text("Team checks")
    expect(owner.locator(".demo-info")).to_have_accessible_name("Team checks details")
    check.layout(owner, "team checks")
    owner.locator(".batch").nth(1).click()
    owner.locator("#slow").uncheck()
    owner.locator("#start-button").click()
    owner.wait_for_url(re.compile("#/run/"))
    expect(owner.locator("tr.row")).to_have_count(6)
    reviewer.goto(owner.url)
    reviewer.locator('button.approve[data-line="1"]').click()
    reviewer.locator("[data-act=settle]").click()
    expect(reviewer.locator("[data-outcome=paid]")).to_contain_text("1 paid")
    check.layout(reviewer, "settled run")
    return owner.url.split("#/run/")[1].split("/")[0]


def dashboard(check: Check, owner, run_id: str):
    check.begin("Checking the report and dashboard")
    owner.goto(check.url + "/app#reports")
    button = owner.get_by_role("button", name=re.compile("^Download CSV"))
    deadline = time.monotonic() + TIMEOUT / 1000
    while not button.count() and time.monotonic() < deadline:
        owner.wait_for_timeout(1000)
        owner.locator("#refresh").click()
    with owner.expect_download() as saved:
        button.click()
    check.need(saved.value.suggested_filename == f"settlebot-{run_id}.csv", "The CSV has the wrong filename.")
    with Path(saved.value.path()).open(encoding="utf-8-sig", newline="") as file:
        header, *rows = [row for row in csv.reader(file) if row]
    check.need(len(rows) == 6, f"The CSV has {len(rows)} data rows instead of 6.")
    check.need(all(len(row) == len(header) for row in rows), "The CSV rows do not match its header.")
    cells = "\n".join(cell for row in rows for cell in row)
    run = owner.evaluate("path => fetch(path).then(r => r.json())", f"/app/api/runs/{run_id}")
    for row, line in zip(rows, run["lines"], strict=True):
        check.need(row[0] == str(line["line"]) and row[1] == line["description"] and row[5] == line["outcome"],
                   f"The CSV does not match line {line['line']}.")
    check.need("paid" in cells.lower(), "The CSV does not show the simulated payment.")
    for tab in ("overview", "approvals", "reports", "vendors", "team", "activity"):
        owner.locator(f"[data-tab={tab}]").click()
        expect(owner.locator("#title")).to_have_text(tab.capitalize())
        expect(owner.locator("#view")).to_have_attribute("aria-busy", "false")
        check.layout(owner, tab)
        if tab == "overview":
            totals = owner.locator(".rollup > div").evaluate_all(FIGURES)
            check.need(sum(int(re.sub(r"\D", "", value)) for value in totals.values()) == 6,
                       f"The dashboard totals should add up to 6 lines. {totals}")
    expect(owner.locator("#view tbody tr").first).to_be_visible()


def recovery(check: Check, owner):
    check.begin("Checking a withdrawn invitation, a password link and a password change")
    owner.locator("[data-tab=overview]").click()
    expect(owner.locator("#title")).to_have_text("Overview")
    owner.locator("[data-tab=team]").click()
    owner.locator(".invite-form button").click()
    waiting = owner.locator("#waiting tbody tr")
    expect(waiting).to_have_count(1)
    check.hidden.append(urlsplit(owner.locator("#invite-url").input_value()).fragment)
    check.layout(owner, "team with a waiting invitation")
    waiting.locator("button").click()
    expect(owner.locator("#confirm-yes")).to_have_text("Withdraw")
    owner.locator("#confirm-yes").click()
    expect(waiting).to_have_count(0)
    owner.get_by_role("button", name="Create a password link for viewer@example.com").click()
    address = owner.locator("#password-url").input_value()
    check.hidden.append(urlsplit(address).fragment)
    check.need(address.startswith(f"{check.url}/reset#"), "The password link has an unexpected address.")
    check.layout(owner, "team with a password link")

    page, fresh = check.visitor(390), secrets.token_urlsafe(18)
    check.hidden.append(fresh)
    page.goto(address)
    expect(page.locator("#auth-title")).to_have_text("Choose a new password")
    expect(page.locator("[name=email]")).to_be_hidden()
    check.need(not urlsplit(page.url).fragment, "The password code stayed in the address bar.")
    check.layout(page, "new password")
    page.locator("#password").fill(fresh)
    page.locator("#auth-submit").click()
    page.wait_for_url("**/app*")
    expect(page.locator("#user-role")).to_have_text("Viewer")
    page.locator("[data-tab=account]").click()
    page.locator("#current-password").fill(fresh)
    page.locator("#new-password").fill(check.password)
    check.layout(page, "account")
    page.locator(".password-form button").click()
    expect(page.locator("#status")).to_contain_text("Your password was changed.")


def flow(check: Check):
    owner, reviewer, viewer = check.visitor(1280), check.visitor(390, reduced=True), check.visitor(390)
    homepage(check, owner)
    challenge(check)
    check.begin("Checking reduced motion and sign up")
    reviewer.goto(check.url + "/")
    check.layout(reviewer, "home with reduced motion")
    owner.goto(check.url + "/login#create")
    expect(owner.locator("[name=organization]")).to_be_visible()
    check.layout(owner, "sign up")
    check.enter(owner, "owner@example.com", "Fictional Smoke Team")
    check.join(owner, reviewer, "reviewer")
    dashboard(check, owner, team_check(check, owner, reviewer))
    check.join(owner, viewer, "viewer")
    check.begin("Checking viewer limits")
    for tab in ("team", "activity"):
        expect(viewer.locator(f"[data-tab={tab}]")).to_be_hidden()
    check.need(viewer.evaluate(ADD_VENDOR, VENDOR) == 403, "A viewer should be refused when adding a vendor.")
    check.need(owner.evaluate(ADD_VENDOR, VENDOR) == 201, "An owner should be able to add the same vendor.")
    recovery(check, owner)
    check.begin("Checking sign out")
    owner.locator("#signout").click()
    owner.wait_for_url("**/login")
    owner.goto(check.url + "/app")
    check.need(urlsplit(owner.url).path == "/login", "The workspace stayed open after sign out.")
    expect(owner.locator("#auth-form")).to_be_visible()
    check.layout(owner, "sign in")
    check.enter(owner, "owner@example.com")


def main() -> int:
    parser = argparse.ArgumentParser(description="Check the local SettleBot website in a headless browser.")
    parser.add_argument("--channel", help="use an installed browser such as chrome")
    options = parser.parse_args()
    expect.set_options(timeout=TIMEOUT)
    with (tempfile.TemporaryDirectory(prefix="settlebot-check-", ignore_cleanup_errors=True) as folder,
          local_site(Path(folder)) as url, sync_playwright() as playwright):
        browser = playwright.chromium.launch(channel=options.channel, headless=True, timeout=TIMEOUT)
        check = Check(browser, url)
        try:
            flow(check)
        except (BrowserError, AssertionError, LookupError, ValueError) as error:
            check.explain(error)
        finally:
            browser.close()
    for problem in dict.fromkeys(check.problems):
        print(f"FAILED {problem}", file=sys.stderr)
    if not check.problems:
        print("All website checks passed.")
    return 1 if check.problems else 0


if __name__ == "__main__":
    sys.exit(main())
