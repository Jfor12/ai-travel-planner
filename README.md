# Travel Planner

Type a city and a month and get a one-page travel briefing: local dishes and where to eat them, neighbourhoods, getting around, common scams and the weather, with every place pinned on a map and the sources listed. Save it, share a link, ask follow-up questions or download a PDF.

Behind it, a FastAPI service searches the web with Tavily, has a Groq model write the briefing from what it found, checks the result so nothing is invented, and keeps briefings in PostgreSQL. The page itself is plain HTML, CSS and JavaScript on GitHub Pages.

**Live:** [jfor12.github.io/ai-travel-planner](https://jfor12.github.io/ai-travel-planner/)

## What it does

- Type any city and pick a month. Suggestions include the cities already saved, and the page checks the name the same way the server does.
- You get a briefing in fixed sections: Food (local dishes and where to try them), Neighbourhoods, Logistics (tipping, getting around), Scams, and Weather and crowds, with the sources listed.
- The research skips video, social and question-and-answer sites (YouTube, TripAdvisor, Facebook, Quora and similar: `WEAK_SOURCES` in `ai.py`), and lists each page once. The examples on the first screen are only briefings written in the checked format; older saved ones stay under Saved trips with a warning.
- The neighbourhoods, restaurants and markets it names are pinned on a Leaflet map. Each place in the text shows its pin number; tapping it shows the pin. On phones and tablets the map comes first, with the places as a row of chips.
- Ask follow-up questions about the briefing, save it to the shared trips, or export it as a PDF (full Unicode text).
- Saved trips are grouped by city, newest briefing per month, with a filter. Up to three recent ones appear under the form («Or read a recent briefing»), so a first visit can see a result before asking for one.
- Before writing a new briefing, the page offers a saved trip for the same city and month (open it, or write a fresh one).
- Briefings have shareable links (`?destination=Paris&month=March` or `?trip=12`), and each view has its own history entry, so the back button works and going back to a briefing doesn't ask the server again.

## How it works

```mermaid
flowchart LR
    A[Front end<br>GitHub Pages] --> B[FastAPI API<br>Render]
    B --> C[(Supabase PostgreSQL<br>cache and saved trips)]
    B --> D[Tavily search]
    B --> E[Groq]
    B --> F[Nominatim<br>map pins]
```

- **Research.** Five focused Tavily searches per city and month.
- **Writing.** Groq writes the guide as JSON in a fixed shape. The server checks it (`validate_guide` in `ai.py`): markets and venues are dropped from Neighbourhoods, international food from Food, and generic advice from Scams; weather lines that contradict the typical temperatures go, and the crowd level must be low, medium or high. Anything it can't repair is asked for again once. Only then is the Markdown written (`render_guide`).
- **No invented places.** Dishes, and the restaurants and markets named for them, must appear in the research notes; anything the notes don't mention is dropped. The places left are checked against OpenStreetMap (Nominatim) before they get a pin: of the map's matches for a name, the one nearest the middle of the destination is used, and only if it lies within the destination's own extent (10 to 20 km), so a namesake village outside the city gets no pin. The destination itself must be a city, region or island the map knows, or no guide is written, and pins that would overlap are nudged apart at every zoom.
- **Cache.** Guides are cached in PostgreSQL (only the server writes to it) for 90 days. Guides cached before the current format are written again on the next request. Saved trips are kept as they were: an older one says when it was saved and offers a fresh one.
- **Limits.** Per IP per hour: five new guides, 20 questions, 10 saved trips and 20 PDFs, plus overall hourly caps. Saving a guide that is already saved returns the existing trip.
- **Keeping the API awake.** Render's free plan puts the API to sleep after about 15 quiet minutes. A Cloudflare cron trigger (the `personal-website` Worker in [Jfor12/personal_website](https://github.com/Jfor12/personal_website), `worker/schedule.ts`) asks `/health` every 10 minutes from 06:00 to 22:50 UTC (about 6 AM to 11 PM in the UK), so daytime visitors don't wait for it to wake. `/health` pings the database at most once a minute. Until 19 December 2026 a GitHub workflow did this, but GitHub's timer ran it twice a day instead of every 10 minutes.
- **Theme.** The light or dark choice is stored as `travel:theme` (the apps on jfor12.github.io share one storage area).

## Files

| File | What it does |
|---|---|
| `api.py` | The FastAPI app: endpoints, rate limits, cache and saved trips |
| `ai.py` | Research, guide writing and checking (`validate_guide`, `render_guide`) |
| `geo.py` | Checks the places a guide names against OpenStreetMap (Nominatim) for the map pins |
| `maps.py` | Puts the guide together, pulls out the map data, and makes the PDF (fpdf2) |
| `db.py`, `init_db.py` | Database connection and tables |
| `index.html` | The page |
| `styles.css` | Styles, light and dark themes |
| `app.js` | Talks to the API, renders briefings, the map and saved trips |
| `markdown.js` | Turns guide Markdown into safe HTML (everything is escaped first) |
| `fonts/` | Bebas Neue (headlines) and Work Sans (text), self-hosted (SIL Open Font License) |
| `pdf-fonts/` | DejaVu Sans, for the PDF |
| `scripts/import_old_cache.sql` | One-off move of guides from the old cache (see below) |
| `tests/` | API tests (pytest) and Markdown escaping tests (Node) |
| `Dockerfile`, `render.yaml` | The API's container and Render service |

## Running it locally

Start the API (Python 3.12):

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m uvicorn api:app --reload --port 8000
```

Create a `.env` file with:

```env
DATABASE_URL=your_supabase_connection_string
GROQ_API_KEY=your_groq_api_key
TAVILY_API_KEY=your_tavily_api_key
```

Optional settings:

| Variable | Default | What it does |
|---|---|---|
| `ADMIN_TOKEN` | unset (admin endpoints off) | Secret for the admin endpoints below |
| `GROQ_MODEL_ID` | `openai/gpt-oss-120b` | Groq model; if it isn't available to your key, the strongest available gpt-oss model is used |
| `GROQ_REASONING_EFFORT` | `medium` | How long gpt-oss models think before writing a guide: `low`, `medium` or `high`. Reasoning uses the same output budget as the guide, so `high` can leave no room for it; an empty answer is retried once on `low` |
| `CACHE_MAX_AGE_DAYS` | `90` | Cached guides older than this are regenerated |
| `CLIENT_IP_HEADER` | unset | A header your proxy sets to the visitor's IP (for example `cf-connecting-ip`), used for rate limits |
| `FORWARDED_IP_INDEX` | `1` | Otherwise, which `X-Forwarded-For` entry is the visitor, counting from the right |
| `GEOCODER_URL` | Nominatim | Geocoding endpoint for map pins |

The API creates any missing tables when it starts (`python init_db.py` does the same by hand) and listens on `http://localhost:8000`.

Then serve the front end from the repository root. It uses ES modules, so opening `index.html` straight from disk won't work; on `localhost` it talks to the local API:

```bash
python -m http.server 3000   # then open http://localhost:3000
```

## Tests

GitHub runs both suites on every pull request and push to `main` (`.github/workflows/ci.yml`), with a throwaway PostgreSQL database and fake keys, so no paid service is called.

```bash
npm test                     # front end (Node 20+): the Markdown renderer's escaping

pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/postgres?sslmode=disable pytest
```

The API tests run against a real PostgreSQL database. Use a throwaway one, never production.

## Deployment

**API on Render.** [render.yaml](render.yaml) defines the free Docker web service. In Render:

1. Create a Blueprint, connect this repository and select the `main` branch.
2. Enter `DATABASE_URL`, `GROQ_API_KEY` and `TAVILY_API_KEY` as secret environment variables. Optionally add `ADMIN_TOKEN` (a long random string) to turn on the admin endpoints, and `GROQ_MODEL_ID` to pick a model. Remove any older model variables such as `GROQ_MODEL_NAME`, `GROQ_MODEL_INTEL` or `GROQ_MODEL_CHAT`.
3. Apply the Blueprint and wait for the Docker deployment to finish. Render supplies the `PORT` variable the Dockerfile uses.

**Front end on GitHub Pages.** Pages serves the repository root from `main`. The production API address is set at the top of `app.js`.

**Keep-warm job.** It runs on Cloudflare (see «Keeping the API awake»); its results are in Cloudflare → personal-website → Observability. Outside its hours the first request after a quiet spell can take up to a minute.

## API

| Endpoint | Body | Notes |
|---|---|---|
| `GET /health` | | Also accepts `HEAD` and `POST` |
| `POST /api/generate-intel` | `destination`, `month`, optional `fresh` | Served from the cache when possible (not with `fresh: true`); otherwise rate limited |
| `POST /api/chat` | `user_query` (max 500 chars) and either `trip_id` or `destination` + `month` | The guide is loaded on the server, never sent by the client |
| `POST /api/save-itinerary` | `destination`, `month` | Saves the server-generated guide to the shared trips; the same guide saved again returns the existing trip. Rate limited |
| `POST /api/export-pdf` | `destination`, `month`, `guide_text` | Rate limited |
| `GET /api/itineraries` | | Most recent 200 |
| `GET /api/itinerary/{trip_id}` | | |
| `PUT /api/itinerary/{trip_id}` | `guide_text` | Admin only |
| `DELETE /api/itinerary/{trip_id}` | | Admin only |
| `POST /api/init-db` | | Admin only |
| `GET /api/admin/request-info` | | Admin only: what the rate limits see |

Admin endpoints need the `X-Admin-Token` header to match `ADMIN_TOKEN`, and are off when it isn't set. For example:

```bash
curl -X DELETE -H "X-Admin-Token: $ADMIN_TOKEN" https://ai-travel-planner-api-9d5f.onrender.com/api/itinerary/42
```

If `rate_limit_key` from `/api/admin/request-info` is the same for different visitors, set `CLIENT_IP_HEADER` or `FORWARDED_IP_INDEX` to match the headers it shows.

**Moving guides from the old cache.** Guides generated before `guide_cache` existed are stored in `saved_itineraries`. To reuse them instead of generating them again, run [scripts/import_old_cache.sql](scripts/import_old_cache.sql) in the Supabase SQL editor. It copies only rows that look clean (no HTML) and takes the oldest version of each guide.

## Notes

- Generated travel information can be inaccurate, outdated or incomplete. Check important details with official sources, local authorities and current travel advisories.
- Rate limits are counted in the `rate_limit_hits` table in Postgres (one row per counted request, created at startup like the other tables), so they survive restarts and are shared by every instance. Rows older than an hour are deleted on each check, so visitors' addresses are kept for an hour at most. If the database can't be reached, rate-limited requests get a 503 instead of being allowed, to protect the paid APIs. Without `DATABASE_URL` (local development only) they fall back to memory.
