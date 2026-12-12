#!/usr/bin/env python3
"""
Verfuegbarkeits-Waechter (laeuft in GitHub Actions, eine Pruefung pro Lauf).

Umgebungsvariablen:
  PRODUCT_URL  Produktseite
  SIZE         Groesse, z. B. L
  NTFY_TOPIC   ntfy-Thema fuer Push aufs Handy
  TEST_MODE    "true" -> immer Status-Push senden (auch wenn ausverkauft)

Exit-Codes: 0 = Pruefung geklappt, 1 = Groesse nicht erkannt / Fehler (GitHub schickt dann eine Mail)
"""

import json
import os
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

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
  return results;
}
"""


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def push(title, message, priority="default", tags="shopping_cart"):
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
        for txt in ["Alle akzeptieren", "Akzeptieren", "Zustimmen", "Alle Cookies akzeptieren", "Einverstanden"]:
            try:
                page.get_by_role("button", name=txt).first.click(timeout=1500)
                log(f"Cookie-Banner geklickt: {txt}")
                break
            except Exception:
                pass
        time.sleep(3)

        save_debug(page, "seite")
        found = page.evaluate(CHECK_JS, {"size": SIZE, "badWords": UNAVAILABLE_WORDS})
        # Magento blendet ausverkaufte Groessen teils komplett aus -> andere Groessen da, L fehlt
        other_sizes = page.evaluate(
            "() => [...document.querySelectorAll('.swatch-option.text, .swatch-option')]"
            ".map(e => (e.innerText || '').trim()).filter(Boolean)")
        log(f"Größenauswahl auf der Seite: {other_sizes}")
        (OUT / "gefunden.json").write_text(json.dumps(found, ensure_ascii=False, indent=2), encoding="utf-8")
        browser.close()

    log(f"Gefundene Elemente für {SIZE}: {json.dumps(found, ensure_ascii=False)}")
    if not found:
        if other_sizes:
            return "ausverkauft", f"Größe {SIZE} wird nicht angeboten (vorhanden: {', '.join(other_sizes)})"
        return "unklar", f"Größe {SIZE} nicht auf der Seite erkannt"
    if any(not f["unavailable"] for f in found):
        return "verfuegbar", f"Größe {SIZE} ist auswählbar"
    return "ausverkauft", f"Größe {SIZE} ist ausverkauft"


def main():
    try:
        status, info = run()
    except Exception as e:
        status, info = "fehler", str(e)
    log(f"ERGEBNIS: {status} – {info}")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"### Ergebnis: {status}\n{info}\n\n{URL}\n")

    if status == "verfuegbar":
        push(f"Groesse {SIZE} verfuegbar!", "Jetzt schnell bestellen – tippen öffnet den Shop.",
             priority="urgent", tags="rotating_light")
    elif TEST_MODE:
        push(f"Test: Groesse {SIZE} = {status}", info)

    sys.exit(0 if status in ("verfuegbar", "ausverkauft") else 1)


if __name__ == "__main__":
    main()
