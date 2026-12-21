#!/usr/bin/env python3
"""Crawler beta : rapports financiers publics (SEC EDGAR).

1) flux "latest filings" (10-K, 10-Q, 8-K)
2) type d'evenement des 8-K (items) + chiffres XBRL des 10-K/10-Q
3) passage de texte lisible de chaque document (pour l'animation)
4) alertes classees par gravite
5) achats / ventes d'actions des dirigeants (Form 4)
Sortie : data.json.   Usage : python3 crawler.py [sortie.json]
"""
import json, os, re, sys, time, urllib.request, html
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

# la SEC exige un User-Agent avec un vrai contact : secret GitHub SEC_CONTACT (jamais ecrit dans le depot)
CONTACT = os.environ.get("SEC_CONTACT", "").strip()
UA = "DayclipsCrawler/0.3 (beta; " + (CONTACT or "+https://github.com/nathanielcoq-ops/sec-crawler") + ")"
FEED = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type={t}&start={s}&count={n}&output=atom"
FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
NS = {"a": "http://www.w3.org/2005/Atom"}
TYPES = ["10-K", "10-Q", "8-K"]
PAGE = 100          # depots par page du flux
MAX_PAGES = 5       # on remonte jusqu'aux depots deja connus, au plus 500 par type
KEEP = 600          # taille de l'historique
KEEP_EXCERPTS = 40  # extraits de texte conserves (les plus recents)
ALERT_DAYS = 4      # une alerte reste affichee 4 jours (couvre un week-end)
ENRICH_MAX = 14
FORM4_MAX = 50
PAUSE = 0.15  # la SEC tolere ~10 requetes/s
REV_TAGS = ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
            "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet", "SalesRevenueGoodsNet"]

# items des 8-K qui meritent une alerte : code -> (gravite, libelle)
ITEMS = {
    "4.02": ("critique", "Les états financiers passés ne sont plus fiables (correction)"),
    "1.03": ("critique", "Faillite ou protection contre les créanciers"),
    "3.01": ("critique", "Avis de radiation de la cote (delisting)"),
    "1.05": ("critique", "Cyberattaque déclarée"),
    "2.04": ("important", "Dette devenue exigible ou accélérée"),
    "1.02": ("important", "Fin d'un accord important"),
    "2.06": ("important", "Perte de valeur importante (dépréciation)"),
    "4.01": ("important", "Changement d'auditeur"),
    "5.01": ("important", "Changement de contrôle de l'entreprise"),
    "2.01": ("important", "Acquisition ou cession finalisée"),
    "5.02": ("important", "Mouvement parmi les dirigeants"),
    "1.01": ("info", "Accord important signé"),
    "2.03": ("info", "Nouvelle dette ou engagement financier"),
    "2.02": ("info", "Résultats financiers publiés"),
    "3.02": ("info", "Vente d'actions non enregistrée"),
}
SEV_RANK = {"critique": 0, "important": 1, "info": 2}


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.read()


def parse_feed(form, n, start=0):
    root = ET.fromstring(get(FEED.format(t=form, n=n, s=start)))
    out = []
    for e in root.findall("a:entry", NS):
        title = e.findtext("a:title", "", NS)
        m = re.match(r"(\S+)\s+-\s+(.*?)\s+\((\d{10})\)", title)
        if not m:
            continue
        summ = html.unescape(e.findtext("a:summary", "", NS))
        filed = re.search(r"Filed:</b>\s*([\d-]+)", summ)
        out.append({
            "form": m.group(1), "company": m.group(2), "cik": m.group(3),
            "filed": filed.group(1) if filed else "", "url": e.find("a:link", NS).get("href"),
            "updated": e.findtext("a:updated", "", NS),
        })
    return out


# ---------- chiffres XBRL ----------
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


def new_filings(form, known):
    """Pages du flux, de la plus recente a la plus ancienne, jusqu'a rejoindre l'historique."""
    out = []
    for page in range(MAX_PAGES):
        batch = parse_feed(form, PAGE, page * PAGE)
        out += batch
        time.sleep(0.4)
        if not known or len(batch) < PAGE * 0.8 or any(r["url"] in known for r in batch):
            break
    return out


def load_history(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("filings", [])
    except (OSError, ValueError):
        return []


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
    if net:
        row["net_income"] = net["value"]


# ---------- page d'index d'un depot : items (8-K) + document principal ----------
DOC_RE = re.compile(r'href="(?:/ix\?doc=)?(/Archives/edgar/data/[^"]+?\.htm)"', re.I)


def fetch_index(row):
    if "_idx" in row:
        return row["_idx"]
    try:
        idx = get(row["url"]).decode("utf-8", "ignore")
    except Exception:
        idx = ""
    row["_idx"] = idx
    if row["form"].startswith("8-K"):
        m = re.search(r'Items</div>\s*<div class="info">(.*?)</div>', idx, re.S)
        if m:
            row["items"] = re.findall(r"Item\s+(\d\.\d\d)", m.group(1))
            row["item_titles"] = {c: t.strip() for c, t in re.findall(r"Item\s+(\d\.\d\d):\s*([^<]+)", m.group(1))}
    time.sleep(PAUSE)
    return idx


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
        m = DOC_RE.search(fetch_index(row))
        if not m:
            return
        raw = urllib.request.urlopen(urllib.request.Request(
            "https://www.sec.gov" + m.group(1), headers={"User-Agent": UA, "Accept-Encoding": "identity"}),
            timeout=25).read(1_500_000)
        text = clean_text(raw.decode("utf-8", "ignore"))
        ex = pick_excerpt(text, row["form"])
        if ex:
            row["excerpt"] = ex
        if re.search(r"substantial doubt[^.]{0,80}going concern|going concern[^.]{0,80}substantial doubt", text, re.I):
            row["going_concern"] = True
    except Exception:
        return
    time.sleep(PAUSE)


# ---------- alertes ----------
def money_str(v):
    a = abs(v)
    return ("-" if v < 0 else "") + (f"{a/1e9:.2f} G$" if a >= 1e9 else f"{a/1e6:.1f} M$" if a >= 1e6 else f"{a/1e3:.0f} k$" if a >= 1e3 else f"{a:.0f} $")


def first_sentence(row, limit=175):
    for l in (row.get("excerpt") or "").split("\n"):
        l = l.strip()
        if len(l) > 70 and not l.lower().startswith("item"):
            return (l[:limit].rsplit(" ", 1)[0] + "…") if len(l) > limit else l
    return ""


def alerts_for(row):
    out = []
    base = {"company": row["company"], "form": row["form"], "filed": row["filed"], "url": row["url"], "updated": row["updated"]}
    ex = row.get("excerpt") or ""
    if row["form"].startswith("8-K"):
        found = [(SEV_RANK[ITEMS[c][0]], c) for c in row.get("items", []) if c in ITEMS]
        if found:
            rank, code = min(found)
            sev, label = ITEMS[code]
            if code == "5.02" and ex:
                if re.search(r"resign|retire|terminat|step down|depart|removed", ex, re.I):
                    label = "Départ d'un dirigeant ou administrateur"
                elif re.search(r"appoint|elect|named|promot", ex, re.I):
                    label = "Nomination d'un dirigeant ou administrateur"
            detail = first_sentence(row)
            if not detail:
                others = [t for c, t in row.get("item_titles", {}).items() if c not in ("9.01", "7.01", "8.01", "5.07")]
                detail = "Sujets déclarés : " + " · ".join(others)[:170] if others else ""
            mo = re.search(r"\$\s?[\d][\d,.]*(?:\s?(?:million|billion))?", ex)
            if mo and code in ("1.01", "2.01", "2.03", "2.04", "2.06"):
                detail = ("Montant cité : " + mo.group(0).strip() + " · " + detail).strip(" ·")
            out.append({**base, "sev": sev, "kind": "evenement", "code": code, "title": label, "detail": detail})
    else:
        rev, net = row.get("revenue"), row.get("net_income")
        if row.get("going_concern"):
            out.append({**base, "sev": "critique", "kind": "risque", "title": "Doute sur la continuité d'exploitation",
                        "detail": "Le rapport mentionne un « going concern » : l'entreprise pourrait ne pas tenir 12 mois."})
        if rev and net is not None:
            ratio = net / rev
            per = "sur l'année" if row.get("period_days", 0) > 200 else "sur le trimestre"
            if net < 0 and ratio <= -0.5:
                pct = f"{ratio*100:.0f} %" if ratio > -3 else f"{abs(ratio):.0f} fois les revenus"
                out.append({**base, "sev": "important", "kind": "finance", "title": "Grosse perte nette",
                            "detail": f"Perte de {money_str(-net)} pour {money_str(rev)} de revenus {per} ({pct})."})
            elif ratio >= 0.4 and rev > 1e6:
                out.append({**base, "sev": "info", "kind": "finance", "title": "Marge nette exceptionnelle",
                            "detail": f"Résultat net de {money_str(net)} pour {money_str(rev)} de revenus {per} ({ratio*100:.0f} %)."})
            elif rev >= 1e10:
                out.append({**base, "sev": "info", "kind": "finance", "title": "Géant : plus de 10 G$ de revenus",
                            "detail": f"{money_str(rev)} de revenus {per}, résultat net {money_str(net)}."})
    return out


# ---------- achats / ventes des dirigeants (Form 4) ----------
def parse_form4(xml_bytes):
    root = ET.fromstring(xml_bytes)
    owner = (root.findtext("reportingOwner/reportingOwnerId/rptOwnerName") or "").strip()
    rel, role = root.find("reportingOwner/reportingOwnerRelationship"), ""
    if rel is not None:
        title = (rel.findtext("officerTitle") or "").strip()
        if title:
            role = title
        elif (rel.findtext("isDirector") or "") in ("1", "true"):
            role = "Administrateur"
        elif (rel.findtext("isTenPercentOwner") or "") in ("1", "true"):
            role = "Actionnaire > 10 %"
    sides = {"P": [0.0, 0.0, ""], "S": [0.0, 0.0, ""]}  # valeur, actions, date
    for t in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        code = (t.findtext("transactionCoding/transactionCode") or "").strip()
        if code not in sides:
            continue
        try:
            sh = float(t.findtext("transactionAmounts/transactionShares/value") or 0)
            pr = float(t.findtext("transactionAmounts/transactionPricePerShare/value") or 0)
        except ValueError:
            continue
        s = sides[code]
        s[0] += sh * pr
        s[1] += sh
        s[2] = t.findtext("transactionDate/value") or s[2]
    return {"issuer": (root.findtext("issuer/issuerName") or "").strip(),
            "symbol": (root.findtext("issuer/issuerTradingSymbol") or "").strip(),
            "owner": owner, "role": role, "sides": sides}


def fetch_insiders():
    rows, seen = [], set()
    try:
        entries = parse_feed("4", 100)
    except Exception:
        return rows
    for e in entries:
        if e["url"] in seen or len(seen) >= FORM4_MAX:
            continue
        seen.add(e["url"])
        try:
            idx = get(e["url"]).decode("utf-8", "ignore")
            m = [h for h in re.findall(r'href="(/Archives/edgar/data/[^"]+?\.xml)"', idx) if "xsl" not in h.lower()]
            if not m:
                continue
            info = parse_form4(get("https://www.sec.gov" + m[0]))
        except Exception:
            continue
        for code, side in (("P", "achat"), ("S", "vente")):
            val, shares, date = info["sides"][code]
            if shares <= 0 or val < (25_000 if code == "P" else 100_000):
                continue
            rows.append({"side": side, "issuer": info["issuer"], "symbol": info["symbol"], "owner": info["owner"],
                         "role": info["role"], "value": round(val), "shares": round(shares),
                         "price": round(val / shares, 2), "date": date or e["filed"], "url": e["url"],
                         "updated": e["updated"]})
        time.sleep(PAUSE)
    uniq, keys = [], set()
    for r in sorted(rows, key=lambda r: -r["value"]):
        k = (r["issuer"], r["owner"], r["side"], r["value"], r["shares"])
        if k not in keys:
            keys.add(k); uniq.append(r)
    return uniq[:14]


def insider_alerts(ins):
    out = []
    for r in ins:
        if r["side"] == "achat" and r["value"] >= 250_000:
            sev = "important"
        elif r["side"] == "vente" and r["value"] >= 5_000_000:
            sev = "info"
        else:
            continue
        out.append({"company": r["issuer"], "form": "4", "filed": r["date"], "url": r["url"], "updated": r["updated"],
                    "sev": sev, "kind": "initie",
                    "title": ("Achat" if r["side"] == "achat" else "Vente") + f" d'initié : {money_str(r['value'])}",
                    "detail": f"{r['owner']}{' (' + r['role'] + ')' if r['role'] else ''} : {r['shares']:,} actions à {r['price']} $.".replace(",", " ")})
    return out


def main(path="data.json"):
    if not CONTACT:
        print("AVERTISSEMENT : secret SEC_CONTACT absent, la SEC peut bloquer le crawler")
    rows, errors = [], []
    history = load_history(path)
    known = {r["url"] for r in history}
    for form in TYPES:
        try:
            rows += new_filings(form, known)
        except Exception as ex:
            errors.append(f"{form}: {ex}")
    # l'historique passe en premier : ses lignes sont deja enrichies
    seen, uniq = set(), []
    for r in history + rows:
        if r["url"] not in seen:
            seen.add(r["url"]); uniq.append(r)
    uniq.sort(key=lambda r: r["updated"], reverse=True)
    uniq = uniq[:KEEP]
    # types d'evenement des 8-K (seulement ceux pas encore lus)
    for r in uniq:
        if r["form"].startswith("8-K") and "items" not in r:
            if fetch_index(r):
                r.setdefault("items", [])  # lu : ne pas relire au prochain passage
    # chiffres XBRL
    done = 0
    for r in uniq:
        if r["form"] in ("10-K", "10-Q") and not r.get("xbrl_done") and done < ENRICH_MAX:
            enrich(r); r["xbrl_done"] = True; done += 1; time.sleep(0.2)
    # extraits de texte : 8-K les plus graves d'abord
    def prio(r):
        codes = [SEV_RANK[ITEMS[c][0]] for c in r.get("items", []) if c in ITEMS]
        return min(codes) if codes else 9
    quota = {"10-Q": 3, "10-K": 3}
    k8 = 0
    for r in sorted(uniq, key=lambda r: r["updated"], reverse=True):
        r.setdefault("text_done", "excerpt" in r)
    for r in sorted((r for r in uniq[:100] if not r["text_done"]), key=prio):  # tri stable : recents d'abord
        if r["form"].startswith("8-K") and k8 < 10:
            fetch_excerpt(r)
            r["text_done"] = True
            k8 += "excerpt" in r
        elif quota.get(r["form"], 0) > 0:
            fetch_excerpt(r)
            r["text_done"] = True
            quota[r["form"]] -= "excerpt" in r
    insiders = fetch_insiders()
    alerts = []
    since = (datetime.now(timezone.utc) - timedelta(days=ALERT_DAYS)).date().isoformat()
    for r in uniq:
        if r["filed"] >= since:
            alerts += alerts_for(r)
    alerts += insider_alerts(insiders)
    alerts.sort(key=lambda a: (SEV_RANK[a["sev"]], -int(re.sub(r"\D", "", a["updated"])[:14] or 0)))
    n_text = 0
    for r in uniq:  # tries du plus recent au plus ancien
        r.pop("_idx", None)
        if "excerpt" in r:
            n_text += 1
            if n_text > KEEP_EXCERPTS:
                del r["excerpt"]
    out = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "source": "SEC EDGAR (public)", "count": len(uniq), "errors": errors,
           "alerts": alerts[:16], "insiders": insiders, "filings": uniq}
    json.dump(out, open(path, "w"), ensure_ascii=False, indent=1)
    print(f"{len(uniq)} filings, {done} enrichis, {len(out['alerts'])} alertes, {len(insiders)} transactions d'inities, erreurs: {errors or 'aucune'} -> {path}")


if __name__ == "__main__":
    main(*sys.argv[1:2])
