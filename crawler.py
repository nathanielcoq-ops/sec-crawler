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
    out = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "source": "SEC EDGAR (public)", "count": len(uniq), "errors": errors, "filings": uniq}
    json.dump(out, open(path, "w"), ensure_ascii=False, indent=1)
    print(f"{len(uniq)} filings, {done} enrichis, erreurs: {errors or 'aucune'} -> {path}")


if __name__ == "__main__":
    main(*sys.argv[1:2])
