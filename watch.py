#!/usr/bin/env python3
"""
Verfuegbarkeits-Waechter (laeuft in GitHub Actions, eine Pruefung pro Lauf).

Umgebungsvariablen:
  PRODUCT_URL  Produktseite
  SIZE         Groesse, z. B. L
  NTFY_TOPIC   ntfy-Thema fuer Push aufs Handy
  TEST_MODE    "true" -> immer Status-Push senden, Zustand nicht speichern
  DAILY_STATUS "true" -> zusaetzlich kurzen Statusbericht senden

Benachrichtigt nur bei Aenderungen (merkt sich die Groessen in state.json).
"""

import json
import os
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

URL = os.environ.get("PRODUCT_URL", "").strip()
SIZE = os.environ.get("SIZE", "L").strip()
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
TEST_MODE = os.environ.get("TEST_MODE", "false").lower() == "true"
QUEUE_MAX_WAIT_SEC = 8 * 60

OUT = Path("ergebnis")
OUT.mkdir(exist_ok=True)

UNAVAILABLE_WORDS = ["ausverkauft", "nicht verfügbar", "nicht verfuegbar", "nicht lieferbar",
                     "sold out", "out of stock", "vergriffen", "unavailable"]

CHECK_JS = r"""
(args) => {
  const size = args.size;
  const badWords = args.badWords;
  const badClass = /(disabled|unavailable|not-available|notavailable|sold|out-of-stock|outofstock|inactive|ausverkauft|nicht-verf)/i;
  const results = [];
  const textOf = el => (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
  const hasBadWord = s => { s = (s || "").toLowerCase(); return badWords.some(w => s.includes(w)); };

  function unavailable(el) {
    let node = el;
    for (let i = 0; i < 3 && node && node !== document.body; i++, node = node.parentElement) {
      if (node.disabled === true) return "disabled";
      if (node.getAttribute && node.getAttribute("aria-disabled") === "true") return "aria-disabled";
      const cls = typeof node.className === "string" ? node.className : "";
      if (badClass.test(cls)) return "class:" + cls;
      for (const a of ["title", "aria-label", "data-tooltip", "data-title"]) {
        const v = node.getAttribute && node.getAttribute(a);
        if (v && hasBadWord(v)) return a + ":" + v;
      }
    }
    if (el.tagName === "LABEL" && el.htmlFor) {
      const inp = document.getElementById(el.htmlFor);
      if (inp && inp.disabled) return "input-disabled";
    }
    const inp = el.querySelector && el.querySelector("input");
    if (inp && inp.disabled) return "input-disabled";
    return null;
  }

  for (const opt of document.querySelectorAll("option")) {
    const t = textOf(opt);
    const re = new RegExp("^" + size + "(\\b|\\s|$|[-–(:,])");
    if (t === size || (re.test(t) && !new RegExp("^" + size + "[a-zäöü]").test(t))) {
      const why = opt.disabled ? "disabled" : (hasBadWord(t) ? "text:" + t : null);
      results.push({kind: "option", text: t, unavailable: why});
    }
  }

  const sel = "button, a, li, label, span, div, input[type=radio], input[type=button]";
  for (const el of document.querySelectorAll(sel)) {
    const t = el.tagName === "INPUT" ? (el.value || "") : textOf(el);
    if (t !== size) continue;
    if (el.children.length > 3) continue;
    if ([...el.querySelectorAll("*")].some(c => textOf(c) === size)) continue;
    if (el.offsetParent === null && el.tagName !== "INPUT") continue;
    results.push({kind: el.tagName.toLowerCase(), text: t,
                  cls: typeof el.className === "string" ? el.className.slice(0, 120) : "",
                  unavailable: unavailable(el)});
  }

  for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
    try {
      const walk = o => {
        if (!o || typeof o !== "object") return;
        if (Array.isArray(o)) return o.forEach(walk);
        const name = String(o.size || o.name || o.sku || "");
        if (o.offers && (o.size === size || new RegExp("(\\s|-|/)" + size + "$").test(name))) {
          const offers = Array.isArray(o.offers) ? o.offers : [o.offers];
          const avail = offers.map(x => String(x.availability || "")).join(",");
          results.push({kind: "json-ld", text: name,
                        unavailable: /InStock|LimitedAvailability/i.test(avail) ? null : "json:" + avail});
        }
        Object.values(o).forEach(walk);
      };
      walk(JSON.parse(s.textContent));
    } catch (e) {}
  }
  const swatches = [...document.querySelectorAll(".swatch-option")]
    .filter(e => textOf(e))
    .map(e => ({text: textOf(e), unavailable: e.offsetParent === null ? "hidden" : unavailable(e)}));
  const main = document.querySelector(".product-info-main") || document.body;
  const outOfStock = !!main.querySelector(".stock.unavailable") ||
    /nicht auf lager|nicht vorrätig|ausverkauft/i.test(textOf(main));
  return {found: results, swatches: swatches, outOfStock: outOfStock};
}
"""


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def push(title, message, priority="high", tags="shopping_cart"):
    if not NTFY_TOPIC:
        log("Kein NTFY_TOPIC gesetzt – kein Push.")
        return
    try:
        req = urllib.request.Request(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={"Title": title, "Priority": priority, "Tags": tags, "Click": URL},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=15).read()
        log("Push gesendet.")
    except Exception as e:
        log(f"Push fehlgeschlagen: {e}")


def in_queue(page):
    u = page.url.lower()
    return "queue." in u or "queue-it" in u or "/queue" in u


def save_debug(page, name):
    try:
        (OUT / f"{name}.html").write_text(page.content(), encoding="utf-8")
        (OUT / f"{name}.txt").write_text(page.url + "\n\n" + page.inner_text("body"), encoding="utf-8")
        page.screenshot(path=str(OUT / f"{name}.png"), full_page=True)
    except Exception as e:
        log(f"Debug speichern fehlgeschlagen: {e}")


def run():
    if not URL:
        raise RuntimeError("PRODUCT_URL fehlt")
    log(f"Prüfe Größe {SIZE} auf {URL}")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel="chromium", headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        ua = browser.new_page().evaluate("navigator.userAgent").replace("HeadlessChrome", "Chrome")
        ctx = browser.new_context(user_agent=ua, locale="de-DE", timezone_id="Europe/Berlin",
                                  viewport={"width": 1366, "height": 900})
        ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        page = ctx.new_page()

        page.goto(URL, wait_until="domcontentloaded", timeout=90_000)
        if in_queue(page):
            log("Warteschlange erkannt – warte …")
            save_debug(page, "warteschlange")
            deadline = time.time() + QUEUE_MAX_WAIT_SEC
            while in_queue(page) and time.time() < deadline:
                time.sleep(10)
            if in_queue(page):
                save_debug(page, "warteschlange_ende")
                return "warteschlange", "Warteschlange nach 8 Minuten nicht durch"
            log("Warteschlange durch.")

        try:
            page.wait_for_load_state("networkidle", timeout=20_000)
        except PWTimeout:
            pass
        for txt in ["Einwilligen", "Alle akzeptieren", "Akzeptieren", "Zustimmen", "Alle Cookies akzeptieren", "Einverstanden"]:
            try:
                page.get_by_role("button", name=txt).first.click(timeout=1500)
                log(f"Cookie-Banner geklickt: {txt}")
                break
            except Exception:
                pass
        time.sleep(3)

        save_debug(page, "seite")
        res = page.evaluate(CHECK_JS, {"size": SIZE, "badWords": UNAVAILABLE_WORDS})
        (OUT / "gefunden.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        browser.close()

    found, swatches = res["found"], res["swatches"]
    log(f"Elemente für {SIZE}: {json.dumps(found, ensure_ascii=False)}")
    log(f"Größen-Kacheln: {json.dumps(swatches, ensure_ascii=False)}")

    l_available = any(not f["unavailable"] for f in found)
    if swatches:
        sizes = []
        for sw in swatches:
            if not sw["unavailable"] and sw["text"] not in sizes:
                sizes.append(sw["text"])
        if l_available and SIZE not in sizes:
            sizes.append(SIZE)
    else:
        sizes = [SIZE] if l_available else []

    if not found and not swatches:
        if res.get("outOfStock"):
            return "ausverkauft", "Artikel komplett nicht auf Lager", []
        return "unklar", f"Größe {SIZE} nicht auf der Seite erkannt", None
    if l_available:
        return "verfuegbar", f"Größe {SIZE} ist auswählbar", sizes
    return "ausverkauft", f"Größe {SIZE} ist ausverkauft", sizes


STATE_FILE = Path("state.json")
DAILY_MODE = os.environ.get("DAILY_STATUS", "auto").lower()   # auto | true | false
STATUS_HOURS = [9, 19]   # Statusbericht ab 9 und ab 19 Uhr (Berliner Zeit)


def fmt(sizes):
    return ", ".join(sizes) if sizes else "keine"


def main():
    try:
        status, info, sizes = run()
    except Exception as e:
        status, info, sizes = "fehler", str(e), None
    log(f"ERGEBNIS: {status} – {info} – verfügbare Größen: {sizes}")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"### Ergebnis: {status}\n{info}\n\nVerfügbare Größen: {fmt(sizes or [])}\n\n{URL}\n")

    if TEST_MODE:
        push(f"Status jetzt: Groesse {SIZE} = {status}", f"{info}\nVerfügbar: {fmt(sizes or [])}")
        sys.exit(0 if sizes is not None else 1)

    state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    first_run = URL not in state
    st = state.setdefault(URL, {"available": [], "problems": 0})
    now_dt = datetime.now(ZoneInfo("Europe/Berlin"))
    now_berlin = now_dt.strftime("%d.%m. %H:%M")
    slot = None
    for h in STATUS_HOURS:
        if now_dt.hour >= h:
            slot = f"{now_dt:%Y-%m-%d}-{h}"
    if DAILY_MODE == "auto":
        DAILY_STATUS = slot is not None and st.get("last_status_slot") != slot
    else:
        DAILY_STATUS = DAILY_MODE == "true"

    if sizes is None:
        st["problems"] = st.get("problems", 0) + 1
        if st["problems"] == 3:
            push("Waechter: Problem", f"Die Seite konnte 3x hintereinander nicht geprüft werden ({info}). "
                 "Ich melde mich, sobald es wieder klappt.", priority="high", tags="warning")
        if DAILY_STATUS:
            push("Waechter-Status", f"Letzte Prüfung fehlgeschlagen: {info}\n"
                 f"Zuletzt bekannt verfügbar: {fmt(st['available'])}", priority="high", tags="warning")
    else:
        if st.get("problems", 0) >= 3:
            push("Waechter laeuft wieder", "Die Seite kann wieder geprüft werden.", priority="high", tags="white_check_mark")
        st["problems"] = 0
        prev = st.get("available", [])
        new = [x for x in sizes if x not in prev]
        gone = [x for x in prev if x not in sizes]

        if first_run:
            push("Waechter aktiv", f"Überwache Größe {SIZE}. Aktuell verfügbar: {fmt(sizes)}",
                 priority="urgent" if SIZE in sizes else "default", tags="eyes")
        elif SIZE in new:
            push(f"Groesse {SIZE} verfuegbar!", "Jetzt schnell bestellen – tippen öffnet den Shop.",
                 priority="urgent", tags="rotating_light")
        elif new:
            push("Neue Groessen verfuegbar", f"Neu: {fmt(new)} – {SIZE} weiterhin ausverkauft.",
                 priority="high", tags="shopping_cart")
        if SIZE in gone:
            push(f"Groesse {SIZE} wieder weg", f"{SIZE} ist wieder ausverkauft.", priority="high", tags="x")

        if DAILY_STATUS:
            if SIZE in sizes:
                text = f"{SIZE} ist VERFÜGBAR! Alle verfügbaren Größen: {fmt(sizes)}"
            else:
                text = f"Noch nichts Neues – {SIZE} ausverkauft. Verfügbar: {fmt(sizes)}"
            push("Waechter-Status", f"{text}\n(Prüfung {now_berlin})", priority="high", tags="calendar")
        st["available"] = sizes

    if DAILY_STATUS:
        st["last_daily"] = now_berlin
        if slot:
            st["last_status_slot"] = slot
    st["last_check"] = now_berlin
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    sys.exit(0)


if __name__ == "__main__":
    main()
