# SmartCart

**Live demo: [smart-cart-rouge.vercel.app](https://smart-cart-rouge.vercel.app)**

SmartCart tells you what your whole grocery cart costs at each supermarket in
Argentina. Every night it scrapes **Coto, Día, Carrefour, Vea, ChangoMás and Jumbo**
and unifies their catalogs by barcode (EAN). For a cart, it prices every chain
with promotions, bank discounts and delivery, swapping what a chain doesn't sell
for its closest equivalent there. When splitting the cart across chains saves
enough, a constraint solver (OR-Tools CP-SAT) offers the cheapest split, counting
each store's minimum purchase.

**⚠️ While scraping, it uncovered a card skimmer in Jumbo, Disco and Vea's online stores. You can read about it [here](https://www.brodersendarknews.com/p/disco-jumbo-y-vea-un-estudiante-de)**

| | |
|---|---|
| Chains | Coto, Día, Carrefour, Vea, ChangoMás, Jumbo |
| Catalog | 85 shared shelves; each chain covers 79 to 85 of them (a category a chain mixes with others is left out rather than compared wrong) |
| Refresh | Nightly, GitHub Actions |
| Tests | 2,200+ (pytest) |
| Infra | API on Cloud Run, Postgres + pgvector on Neon, frontend on Vercel — all free tiers |

<p align="center">
  <img src="docs/demo.gif" width="800" alt="SmartCart demo: browsing a category, adding products, reviewing the cart and getting the cheapest split across three supermarkets">
  <br><sub>Browse or search, build the cart, and see what it costs at each chain (recorded before the per-store comparison became the main view).</sub>
</p>

## Architecture

```mermaid
flowchart LR
    subgraph Nightly["Nightly · GitHub Actions"]
        S[Scrapers<br/>Coto REST · VTEX GraphQL] --> U[Unify by EAN<br/>+ promos]
        U --> E[Embeddings<br/>all-MiniLM-L6-v2]
    end
    U --> DB[(Postgres + pgvector<br/>Neon)]
    E --> DB
    DB <--> API[FastAPI · Cloud Run<br/>/search · /compare · /optimize]
    API --> L[Delivery coverage<br/>and cost per store]
    API --> O[CP-SAT solver<br/>OR-Tools]
    FE[React · Vercel] <--> API
    API -. event per cart .-> AN[Analytics service<br/>→ Power BI]
```

## How it works

1. **Scraping.** Each chain's internal API: a REST BFF at Coto, VTEX GraphQL at
   the other five. Every chain sweeps the same shelves, because prices are only
   comparable over the same aisle.
2. **Unification.** The EAN is the identity (`prod_<ean>`): one row per product,
   one offer per chain.
3. **Search.** Products are embedded with `all-MiniLM-L6-v2` and queried through
   pgvector, so "gaseosa cola" finds Coca-Cola.
4. **Comparison.** The whole cart at each chain. A product a chain doesn't sell
   is replaced by the most similar one on the same shelf that shares its
   attributes (lactose-free stays lactose-free); with no acceptable replacement,
   it is priced at the most expensive other chain, so the chain missing the most
   never looks cheapest. Bank discounts vary by weekday, so each chain also
   reports its cheapest day of the week.
5. **Split (opt-in).** CP-SAT minimizes subtotal + delivery − bank discount, with
   each store's minimum purchase as a hard constraint. It is only offered when it
   saves a lot against the cheapest complete chain: every extra store is another
   checkout.

## Design decisions

One rule runs through the whole project: **erring expensive only loses a saving; erring
cheap breaks the promise the app makes.** When in doubt, it quotes higher.

- **The barcode is the identity, and categories are an explicit table.** Products unify
  by EAN, so they only compare if every chain swept the same aisle. I first tried
  matching categories by embedding similarity, but true duplicates and merely related
  categories overlapped (0.798 vs 0.778): no threshold separates them. `src/shelves.py`
  maps 85 shelves to each chain's own categories by hand, and fresh produce (whose scale
  codes are invented per chain) is curated the same way.
- **A replacement is the most similar product, never the cheapest.** Defaulting to the
  cheapest would flatter the chain that needs the most replacements. A product with no
  acceptable replacement is priced at the most expensive other chain, so the chain
  missing the most never comes out cheapest.
- **Splitting the cart is opt-in.** It is offered only when it saves at least $15.000 or
  20%: every extra store is another login, checkout and delivery to wait for.
- **Fail open on delivery.** Only an explicit "we don't deliver there" excludes a chain;
  a timeout keeps it competing at the estimated cost, and only successful lookups are
  cached.
- **Never delete what you didn't see fail.** The nightly sweep prunes products that
  disappeared, which makes a silently truncated scrape destructive. Every early exit in
  a page loop raises, an empty sweep never prunes, and deleting over 30% of a scope
  aborts.
- **No server-side checkout.** Buying with stored store sessions would need users'
  passwords, turn a database leak into purchases, and break on captchas and 3DS. The
  cart link uses the session already in the user's browser.
- **Free tiers, chosen by measurement.** WSL cron never fired, AWS has no free tier for
  new accounts and Oracle never delivered capacity, so the sweep runs on GitHub Actions.
  The API needs ~413 MB, which ruled out Render, Koyeb and Hugging Face Spaces.

## Problems I ran into

- **A card skimmer in the data.** Vea's product descriptions carried
  `<img onerror="eval(atob(…))">`. Descriptions are now stored as plain text only, and a
  test pins a defanged copy. The same finding started [skimwatch](https://github.com/aviollaz/skimwatch).
- **"Success" that wasn't.** A rotated GraphQL hash answers HTTP 200 with errors and no
  data; read naively, that is an empty last page, and pruning would have deleted the
  catalog. It now raises, and only retries when every error is a 429/5xx.
- **10 sequential queries × 100 ms.** With the database in São Paulo and the API in the
  US, `/optimize` was slow for reasons no code change could fix. Moving Neon to the
  API's region fixed it.
- **A 10 GB image.** PyPI's torch wheel ships CUDA: it filled the Actions runner's disk
  and made the Docker image 10.3 GB. Installing from PyTorch's CPU index brought it to
  2.78 GB.
- **Deadlocks between chains.** The six chains save in parallel, and different lock
  orders deadlocked 3 runs out of 3 in a test. Batches are now sorted before writing.
- **A discount the user didn't have.** One bank publishes several plans (20/25/30%) under
  one name. Quoting the top tier promised 30% to people on the 20% plan; now the lowest
  tier is used.

## Limitations

- **Prices are for CABA.** Chains price per branch (the same yerba costs ~17% less in
  Córdoba than in CABA), and the catalog is read without a region. Per-address stock
  isn't checked either.
- **Data can be a day old.** The sweep takes ~1 h 15 min, and GitHub has delayed
  scheduled runs by hours.
- **Coto's shipping is an estimate**: it stopped publishing a tariff in Nov 2026.
- **Vea shows no product promos** anywhere a scraper can read, so it's quoted without
  them.
- **Substitutions stay within a shelf**, so a different cut of meat can replace another.
- **Fresh produce is hand-curated**, so a re-listed product drops out until someone
  updates the table.

## Tech stack

- **Backend:** Python, FastAPI, PostgreSQL + pgvector, OR-Tools, sentence-transformers
- **Frontend:** React, Vite, Tailwind CSS, Leaflet
- **Infra:** GitHub Actions, Google Cloud Run, Neon, Vercel

## Running it locally

```bash
docker-compose up -d                  # Postgres + pgvector on localhost:5432
cp .env.example .env                  # Copy-Item in PowerShell; defaults work locally
pip install -r requirements.txt
python -m src.scripts.run_scrapers --store dia   # ~45 min; all six chains take ~6 h
uvicorn src.api:app --reload          # API on :8000, docs at /docs
cd frontend && npm install && npm run dev        # app on :5173
```

- The schema creates itself (`src/schema.py`); there are no migrations.
- **Search only finds products with an embedding.** The scraper script generates
  them at the end; if you stop it early, run it again.
- The frontend reads `VITE_API_URL` (`frontend/.env`, default
  `http://localhost:8000`) at build time.

There is no sample dump: a sweep rebuilds the whole catalog. For read-only access
to the production database, ask.

## Tests

```bash
pytest -m "not catalogo"   # what CI runs: no populated database or model needed
pytest                     # everything; needs Postgres populated and downloads the model
```

## Documentation (in Spanish)

- [`docs/arquitectura.md`](docs/arquitectura.md): how it's built, stage by stage.
- [`docs/operacion.md`](docs/operacion.md): where it runs, how to deploy, which limits to watch.
- [Issues](https://github.com/aviollaz/SmartCart/issues): pending work and known risks.
- [SmartCart Performance Analyzer](https://github.com/aviollaz/SmartCart-Performance-Analyzer):
  the analytics service that receives one event per optimized split and feeds the Power BI KPIs.
