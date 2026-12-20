#!/usr/bin/env python3
"""Crawler beta : derniers rapports financiers publics (SEC EDGAR).

Etapes : 1) flux "latest filings" (10-K, 10-Q, 8-K)  2) enrichissement XBRL
(revenus, resultat net) pour les 10-K/10-Q  3) ecriture de data.json.
Usage : python3 crawler.py [sortie.json]
"""
import json, re, sys, time, urllib.request, html
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

UA = "DayclipsCrawler/0.1 (beta; contact@example.com)"  # SEC exige un User-Agent identifiable
FEED = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type={t}&count={n}&output=atom"
FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
NS = {"a": "http://www.w3.org/2005/Atom"}
TYPES = {"10-K": 20, "10-Q": 20, "8-K": 20}
ENRICH_MAX = 14
REV_TAGS = ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
            "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet", "SalesRevenueGoodsNet"]


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.read()


def parse_feed(form, n):
    root = ET.fromstring(get(FEED.format(t=form, n=n)))
    out = []
    for e in root.findall("a:entry", NS):
        title = e.findtext("a:title", "", NS)
        m = re.match(r"(\S+)\s+-\s+(.*?)\s+\((\d{10})\)", title)
        if not m:
            continue
        summ = html.unescape(e.findtext("a:summary", "", NS))
        filed = re.search(r"Filed:</b>\s*([\d-]+)", summ)
        link = e.find("a:link", NS).get("href")
        out.append({
            "form": m.group(1), "company": m.group(2), "cik": m.group(3),
            "filed": filed.group(1) if filed else "", "url": link,
            "updated": e.findtext("a:updated", "", NS),
        })
    return out


def latest_fact(facts, tags, unit="USD", end=None, days=None):
    """Dernier chiffre trimestriel (~90 j) ou annuel (~365 j) disponible."""
    us = facts.get("facts", {}).get("us-gaap", {})
    best = None
    for tag in tags:
        for it in us.get(tag, {}).get("units", {}).get(unit, []):
            if it.get("form") not in ("10-K", "10-Q") or "start" not in it or "val" not in it:
                continue
            d = (datetime.fromisoformat(it["end"]) - datetime.fromisoformat(it["start"])).days
            if not (80 <= d <= 100 or 350 <= d <= 380):
                continue
            if end and (it["end"] != end or d != days):
                continue
            if not best or it["end"] > best["end"]:
                best = {"value": it["val"], "end": it["end"], "days": d}
    return best


def enrich(row):
    try:
        facts = json.loads(get(FACTS.format(cik=row["cik"])))
    except Exception:
        return
    rev = latest_fact(facts, REV_TAGS)
    if not rev or (datetime.now() - datetime.fromisoformat(rev["end"])).days > 450:
        return  # donnee absente ou perimee : on ne l'affiche pas
    row["revenue"], row["period_end"], row["period_days"] = rev["value"], rev["end"], rev["days"]
    net = latest_fact(facts, ["NetIncomeLoss", "ProfitLoss"], end=rev["end"], days=rev["days"])
    if net: row["net_income"] = net["value"]


DOC_RE = re.compile(r'href="(?:/ix\?doc=)?(/Archives/edgar/data/[^"]+?\.htm)"', re.I)


def clean_text(raw):
    """HTML -> texte brut en gardant les paragraphes (un paragraphe par ligne)."""
    raw = re.sub(r"(?is)<ix:header>.*?</ix:header>", " ", raw)
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)</(p|div|tr|li|h[1-6]|table)>|<br\s*/?>", "\n", raw)
    raw = html.unescape(re.sub(r"(?s)<[^>]+>", " ", raw))
    lines = [re.sub(r"[ \t\r\f\v\xa0]+", " ", l).strip() for l in raw.split("\n")]
    return "\n".join(l for l in lines if l)


def _cut(text, start, n=2000):
    chunk = text[start:start + n + 200]
    if len(chunk) > n:
        chunk = chunk[:n]
        cut = max(chunk.rfind(". "), chunk.rfind(".\n"))
        chunk = chunk[:cut + 1] if cut > n * 0.6 else chunk.rsplit(" ", 1)[0]
    return chunk


def _prose_score(ex):
    """Plus c'est bas, plus c'est du vrai texte (peu de chiffres, lignes longues)."""
    if len(ex) < 600 or len(re.findall(r"Item\s+\d", ex)) > 3:
        return 9
    digits = sum(c.isdigit() for c in ex) / len(ex)
    lines = [l for l in ex.split("\n") if l.strip()]
    long_share = sum(len(l) > 70 for l in lines) / max(1, len(lines))
    return digits + (1 - long_share) * 0.15


def pick_excerpt(text, form):
    """Cherche le passage le plus lisible (prose) apres la page de garde."""
    if form.startswith("8-K"):
        m = re.search(r"Item\s+\d\.\d\d", text)
        starts = [m.start() if m else len(text) // 8]
    else:
        pat = r"(Item\s+1A?\.?\s|Overview|Management.s Discussion and Analysis|Forward-Looking Statements|Executive Summary|Business Overview|General)"
        starts = [m.start() for m in re.finditer(pat, text)][:40] or [len(text) // 8]
    best, bs = "", 9
    for st in starts:
        ex = _cut(text, st)
        sc = _prose_score(ex)
        if sc < bs:
            best, bs = ex, sc
    return best if bs < 0.075 else ""


def fetch_excerpt(row):
    try:
        idx = get(row["url"]).decode("utf-8", "ignore")
        m = DOC_RE.search(idx)
        if not m:
            return
        raw = urllib.request.urlopen(urllib.request.Request(
            "https://www.sec.gov" + m.group(1), headers={"User-Agent": UA, "Accept-Encoding": "identity"}), timeout=25).read(1_500_000)
        ex = pick_excerpt(clean_text(raw.decode("utf-8", "ignore")), row["form"])
        if ex:
            row["excerpt"] = ex
    except Exception:
        return


def main(path="data.json"):
    rows, errors = [], []
    for form, n in TYPES.items():
        try:
            rows += parse_feed(form, n)
        except Exception as ex:
            errors.append(f"{form}: {ex}")
        time.sleep(0.4)  # politesse envers la SEC (max 10 req/s)
    seen, uniq = set(), []
    for r in sorted(rows, key=lambda r: r["updated"], reverse=True):
        if r["url"] not in seen:
            seen.add(r["url"]); uniq.append(r)
    done = 0
    for r in uniq:
        if r["form"] in ("10-K", "10-Q") and done < ENRICH_MAX:
            enrich(r); done += 1; time.sleep(0.25)
    quota = {"8-K": 8, "10-Q": 3, "10-K": 3}
    for r in uniq:
        if quota.get(r["form"], 0) > 0:
            fetch_excerpt(r)
            if "excerpt" in r:
                quota[r["form"]] -= 1
            time.sleep(0.3)
    out = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "source": "SEC EDGAR (public)", "count": len(uniq), "errors": errors, "filings": uniq}
    json.dump(out, open(path, "w"), ensure_ascii=False, indent=1)
    print(f"{len(uniq)} filings, {done} enrichis, erreurs: {errors or 'aucune'} -> {path}")


if __name__ == "__main__":
    main(*sys.argv[1:2])
