# SEC//CRAWLER (beta)

Crawler des derniers rapports financiers publics (10-K, 10-Q, 8-K) de la SEC (EDGAR),
avec une page style terminal. Mis a jour automatiquement par GitHub Actions, avec un historique des 600 derniers depots.

Secret a ajouter (Settings > Secrets and variables > Actions) : `SEC_CONTACT`, une adresse courriel
de contact exigee par la SEC.

- `crawler.py` : recupere les rapports + revenus / resultat net (XBRL) -> `site/data.json`
- `site/` : la page publique (GitHub Pages)
- `.github/workflows/crawl.yml` : robot quotidien

Lancer a la main : `python3 crawler.py site/data.json`
