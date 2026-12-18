# Travel Planner

Travel planning application that combines destination research, structured travel guidance, maps, saved itineraries, and PDF export.

Live frontend: [jfor12.github.io/ai-travel-planner](https://jfor12.github.io/ai-travel-planner)

## Architecture

```mermaid
flowchart LR
    A[GitHub Pages] --> B[FastAPI API on Render]
    B --> C[(Supabase PostgreSQL)]
    B --> D[Tavily Search]
    B --> E[Groq]
    B --> F[PDF and map processing]
```

The frontend is a static single-page application hosted on GitHub Pages. The backend is a Dockerized FastAPI service hosted on Render's free web service. Supabase stores saved guides and provides the database-backed cache.

## Features

- Any city: type it (suggestions include the cities already saved), pick a month. The page checks the name the same way the server does
- Destination and month-specific travel guides, in fixed sections: Food (local dishes and where to try them), Neighbourhoods, Logistics (tipping, getting around), Scams, and Weather and crowds
- Five focused Tavily searches, then Groq writes the guide as JSON in a fixed shape. The server checks it (`validate_guide` in `ai.py`): markets and venues are dropped from Neighbourhoods, international food from Food, generic advice from Scams; weather lines that contradict the typical temperatures go, and the crowd level must be low, medium or high. Anything it can't repair is asked for again once. Only then is the Markdown written (`render_guide`), with the sources listed
- Dishes, and the restaurants and markets named for them, must appear in the research notes; anything the notes don't mention is dropped (no invented dishes or venues)
- Guides cached before this format are written again on the next request. Saved trips are kept as they were: an older one says when it was saved and offers to write a fresh one
- Each view has its own history entry, so the back button returns to the previous view; going back to a briefing doesn't ask the server again
- Map pins that would overlap are nudged apart at every zoom
- The theme choice is stored as `travel:theme` (the apps on jfor12.github.io share one storage area)
- Before writing a new briefing, the page offers a saved trip for the same city and month (open it, or write a fresh one)
- Saved trips grouped by city, newest briefing per month, with a filter
- Up to three recent saved briefings under the form («Or read a recent briefing»), so a first visit can see the result before asking
- Cached guides to reduce repeated API usage (only the server writes to the cache)
- Rate limits per IP per hour: five new guides, 20 questions, 10 saved trips and 20 PDFs, plus overall hourly caps. Saving a guide that is already saved returns the existing trip. `/health` pings the database at most once a minute
- On phones and tablets the map comes first, under the title, with the places as a row of chips, so the pin numbers in the text point at something already seen. "Ask a question" beside Save and PDF jumps to the chat. A bar fills while a new briefing is written
- Interactive Leaflet maps: the neighbourhoods and the restaurants and markets named for dishes, checked against OpenStreetMap (Nominatim). Each place in the text shows its pin number; tapping it shows the pin
- Shared saved itineraries backed by PostgreSQL
- PDF export with full Unicode text
- Follow-up questions about a generated guide

## Technology

- Python, FastAPI, Uvicorn, Pydantic
- Groq and Tavily (their own Python clients)
- PostgreSQL with `psycopg`
- Vanilla JavaScript (ES modules, no build step), HTML, CSS, Leaflet 1.9.4
- Docker and Render
- GitHub Pages

## Local Development

Install dependencies and start the API:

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
# Optional: use one exact model ID returned by Groq's /models endpoint.
GROQ_MODEL_ID=your_available_groq_model_id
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

The API is available at `http://localhost:8000`. Serve the repository with a static file server for the frontend (it uses ES modules, so opening `index.html` straight from disk won't work):

```bash
python -m http.server 3000   # then open http://localhost:3000
```

| Frontend file | What it does |
|---|---|
| `index.html` | The page |
| `styles.css` | Styles, light and dark themes |
| `app.js` | Talks to the API, renders briefings, the map and saved trips |
| `markdown.js` | Turns guide Markdown into safe HTML (everything is escaped first) |
| `fonts/` | Bebas Neue (poster headlines) and Work Sans (text), self-hosted (SIL Open Font License) |

Briefings have shareable links: `?destination=Paris&month=March` or `?trip=12`.

## Deployment

### Backend on Render

The repository includes [render.yaml](render.yaml), which defines the free Docker web service. In Render:

1. Create a Blueprint and connect the GitHub repository.
2. Select the `main` branch.
3. Enter `DATABASE_URL`, `GROQ_API_KEY`, and `TAVILY_API_KEY` as secret environment variables. Optionally add `ADMIN_TOKEN` (a long random string) to enable the admin endpoints below.
4. Optionally set the single model setting, `GROQ_MODEL_ID`, to an exact model ID available to your Groq key. Remove any older model variables such as `GROQ_MODEL_NAME`, `GROQ_MODEL_INTEL`, or `GROQ_MODEL_CHAT`.
5. Apply the Blueprint and wait for the Docker deployment to finish.

Render supplies the `PORT` environment variable used by the Dockerfile. The free service may sleep when idle, so the first request after inactivity can be slow.

### Frontend on GitHub Pages

The production API URL is configured in `index.html`. Push changes to `main` and enable GitHub Pages from the repository's Pages settings using the root directory on the branch.

## API

| Endpoint | Body | Notes |
|---|---|---|
| `GET /health` | | |
| `POST /api/generate-intel` | `destination`, `month`, optional `fresh` | Served from the cache when possible (not with `fresh: true`); otherwise rate limited |
| `POST /api/chat` | `user_query` (max 500 chars) and either `trip_id` or `destination` + `month` | The guide is loaded on the server, never sent by the client |
| `POST /api/save-itinerary` | `destination`, `month` | Saves the server-generated guide to the shared trips; the same guide saved again returns the existing trip. Rate limited |
| `POST /api/export-pdf` | `destination`, `month`, `guide_text` | Rate limited |
| `GET /api/itineraries` | | Most recent 200 |
| `GET /api/itinerary/{trip_id}` | | |
| `PUT /api/itinerary/{trip_id}` | `guide_text` | Admin only |
| `DELETE /api/itinerary/{trip_id}` | | Admin only |
| `POST /api/init-db` | | Admin only |

Admin endpoints need the `X-Admin-Token` header to match the `ADMIN_TOKEN` environment variable, and are disabled when it isn't set. For example:

```bash
curl -X DELETE -H "X-Admin-Token: $ADMIN_TOKEN" https://ai-travel-planner-api-9d5f.onrender.com/api/itinerary/42
```

On Render, check which address the rate limits see by calling `GET /api/admin/request-info` with the admin token. If `rate_limit_key` is the same for different visitors, set `CLIENT_IP_HEADER` or `FORWARDED_IP_INDEX` to match the headers it shows.

The API creates any missing tables when it starts. `python init_db.py` does the same by hand.

### Moving guides from the old cache

Guides generated before `guide_cache` existed are stored in `saved_itineraries`. To reuse them instead of generating them again, run [scripts/import_old_cache.sql](scripts/import_old_cache.sql) in the Supabase SQL editor. It copies only rows that look clean (no HTML) and takes the oldest version of each guide.

## Tests

GitHub runs both suites on every pull request and push to `main` (`.github/workflows/ci.yml`), with a throwaway PostgreSQL database and fake keys, so no paid service is called.

A second workflow (`.github/workflows/keep-warm.yml`) asks the API's `/health` every 10 minutes during the day, so Render's free plan doesn't put it to sleep and visitors don't wait for it to wake. GitHub pauses scheduled workflows after 60 days without commits; turn it back on under Actions if that happens.

Frontend (Node 20+): `npm test` checks the Markdown renderer's escaping.

Backend: the tests run against a real PostgreSQL database. Use a throwaway one, never production:

```bash
pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/postgres?sslmode=disable pytest
```

## Notes

Generated travel information can be inaccurate, outdated, or incomplete. Verify important details with official sources, local authorities, and current travel advisories.
