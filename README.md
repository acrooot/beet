# Beet

**A living garden for the people in your life.** You text it the way you'd tell a friend
("coffee w Devin at Carlsbad, he's leaving his job to start a studio"), and it remembers.
When something matters, like a birthday coming up or a friend you haven't seen in longer
than usual, it brings it up. Otherwise it stays out of the way.

Beet is not a CRM. People aren't leads, and there are no streaks, scores or quotas.

## The design, in one idea

> A bike disappears under you on a long ride. Software for the people you love should too.

Most relationship apps give you ten surfaces to maintain. Beet has **one field and one
thought**:

- **One field.** Write a sentence and it's remembered. Write a name and that person opens.
  End with `?` and Beet answers from what you've told it. There are no forms, tags or tabs.
- **One thought.** At most one nudge at a time, chosen from what's due soon (a birthday,
  with the gift idea you once noted) or someone close you're seeing less often than *your
  own* usual rhythm with them. The rhythm comes from your history, never a fixed rule.
- **Anywhere you already are.** Text it over SMS, tap an iOS Shortcut, or open the web app.
  All three go through the same brain.
- **Yours.** Everything lives in one SQLite file on your machine (`~/.beet/beet.db`, outside
  iCloud). You can forget a person, which erases everything recorded only about them.

## Use it tonight

Prerequisites: macOS with Homebrew. `uv` and `cloudflared` are already installed on this Mac.

```bash
cp .env.example .env        # add ANTHROPIC_API_KEY (console.anthropic.com → API keys)
make dev                    # → prints a one-click sign-in link
```

Without an API key Beet still works, using a simpler offline parser (names, places, roles,
questions). With Claude it also captures **facts** ("training for a marathon"), **dates**
("her birthday's the 18th" becomes a reminder) and answers free-form questions.

### On your phone (no accounts needed)

1. In a second terminal, run `make tunnel`. It prints a `https://….trycloudflare.com` URL.
2. On your iPhone, open that URL in Safari, paste your key (in `~/.beet/token`), then tap
   **Share → Add to Home Screen**. Beet now opens like an app.
3. **The Shortcut.** This is the fastest way to log a moment. In the Shortcuts app, create
   a shortcut named *Beet* with these actions:
   1. **Ask for Input** (Text) with the prompt "Who did you see?"
   2. **Get Contents of URL**: `https://<your-tunnel>/api/log`, method **POST**, header
      `Authorization: Bearer <your key>`, Request Body **JSON** with `text` set to
      *Provided Input* and `source` set to `shortcut`
   3. **Get Dictionary Value** `reply` → **Show Result**

   Put it on your home screen or Back Tap, or say "Hey Siri, Beet" when voice works again.

The tunnel URL changes every time you restart `make tunnel`, and your Mac has to be awake.
For a permanent address, see *Next steps*.

### Texting a real number (Twilio)

1. Buy a number in [Twilio](https://console.twilio.com) (about $1.15/month).
2. Under the number's **Messaging → A message comes in**, set the webhook to
   `https://<your-tunnel>/sms` (HTTP POST).
3. In `.env`, set `TWILIO_AUTH_TOKEN`, `BEET_OWNER_PHONES=+1…` (your cell) and
   `BEET_SMS_NUMBER`, then restart `make dev`.

Every request is verified with Twilio's signature, and texts from any number other than
yours are ignored. **One catch:** US carriers require *A2P 10DLC* registration (or toll-free
verification) before they deliver app-sent texts, and that takes days. Until it's approved,
your texts *in* are remembered, but Beet's replies may be filtered. The Shortcut has no such
limit, so use it tonight and start the registration in Twilio now.

## Live on Fly.io

Beet runs at a permanent address on [Fly.io](https://fly.io), so your Mac can sleep. The
machine sleeps when idle and wakes in about a second on the next request. The SQLite file
lives on an encrypted 1 GB volume with daily snapshots.

```bash
fly deploy                                         # ship changes
fly secrets set ANTHROPIC_API_KEY=sk-ant-...       # turn on Claude
fly secrets set TWILIO_AUTH_TOKEN=... BEET_OWNER_PHONES=+1... BEET_SMS_NUMBER=+1...
fly logs                                           # watch it
```

Use your Fly URL wherever this guide says `<your-tunnel>` (the Shortcut, the Twilio
webhook). The sign-in key is the `BEET_TOKEN` secret, the same as `~/.beet/token`.

## How it works

```mermaid
flowchart LR
  SMS[SMS via Twilio] -->|signed webhook| API
  SC[iOS Shortcut] -->|bearer token| API
  WEB[Web app / PWA] -->|session cookie| API
  API[FastAPI] --> BRAIN[Brain<br/>commands · log · recall · nudge]
  BRAIN -->|structured output| CLAUDE[Claude<br/>claude-opus-5-5]
  BRAIN -.->|offline / outage| HEUR[Heuristic parser]
  BRAIN --> DB[(SQLite<br/>~/.beet/beet.db)]
```

- **Reading** (`beet/parse.py`): Claude turns a note into a validated schema (people,
  relation, circle, facts, place, a 12-word summary, dated follow-ups). It uses JSON-schema
  structured outputs, `effort: low` so an SMS reply stays under Twilio's 15-second limit,
  server-side refusal fallbacks, and a strict 12-second timeout. Any failure falls back to the
  heuristic parser, so a note is never lost.
- **Remembering** (`beet/store.py`): people, moments, facts, follow-ups and snoozes. Undo
  removes the last moment and anyone who existed only because of it.
- **Nudging** (`beet/brain.py`): first anything due within 3 days, then the person whose
  gap since you last saw them most exceeds `max(7, 1.5 × median gap)`. Acquaintances are
  never nudged.
- **Interface** (`beet/static/index.html`): one HTML file with no build step. It follows the
  system's light/dark setting and works with the keyboard (`/` to write, `Esc` to go back).

## Places: the spatiotemporal graph

Places are first-class nodes, and every tie between a person and a place is a typed,
timestamped edge. "Met Alex at Mantra Sukha Tea Lounge at 9am, he lives in Encinitas"
becomes:

```
(Alex) ─MET_AT @ 09:00─▶ (Mantra Sukha Tea Lounge · cafe)
(Alex) ─LIVES_IN──────▶ (Encinitas · area)
```

### Schema

| Table | Columns | Notes |
|---|---|---|
| `places` | `id`, `name`, `formatted_address`, `latitude`, `longitude`, `category`, `external_place_id` | `name` is what *you* call it; the geocoder supplies the address and coordinates. `external_place_id` is provider-prefixed (`osm:node/123`, `mapbox:…`, `google:…`) and unique. |
| `person_places` | `person_id`, `place_id`, `moment_id`, `relation_type`, `occurred_at`, `routine_window`, `notes`, `visibility` | `MET_AT` edges accumulate, one per encounter. `LIVES_IN`, `FREQUENTS` and `WORKED_AT` are kept once per person and place, and refreshed when mentioned again. |
| `places_rtree` | R*Tree over `places` | Kept in sync by triggers. Falls back to a `(latitude, longitude)` B-tree if SQLite lacks R*Tree. |

- `category` is one of `gym`, `cafe`, `restaurant`, `bar`, `campus`, `office`, `park`, `event`, `home`, `shop`, `area` or `other`.
- `routine_window` is JSON such as `{"days": ["mon", "wed"], "time_of_day": "morning"}`.
- `visibility` (`PRIVATE` by default, `MUTUAL`, `PUBLIC`) is recorded for future sharing
  features. Today nothing leaves your instance, whatever the value.

Edges cascade: forgetting a person removes their edges, and `undo` removes the edges its
moment created. The migration to schema v2 is automatic and idempotent: existing
free-text places become `places` rows, and each person at each moment gets a `MET_AT` edge.

### From a note to the graph

1. **Extract** (`beet/parse.py`). Claude's structured output adds `place`, `place_category`,
   `occurred_at` ("at 9am" or "yesterday" becomes a local timestamp) and, per person,
   `places[]` with `relation_type`, `category` and an optional `routine`. The offline parser
   recognizes the same shapes ("lives in X", "works at X", "climbs at X on Tuesdays").
2. **Resolve** (`beet/places.py`), cheapest first:
   - A place you've already named this way is reused, with no network call.
   - A geocoder hit with a known `external_place_id` is the same place.
   - An existing place **within 100 m with a similar name** is reused. A distinctive word must
     be shared, so a taco stand next to your gym stays separate.
   - Otherwise a new place is created. If geocoding fails, it's kept by name, and
     `python -m beet geocode` fills in coordinates later.
3. **Write** (`beet/brain.py`). Places are resolved *before* the database transaction, so a
   slow geocoder never holds a lock. Then the moment and its edges are written in one transaction.

### Geocoding

| Setting | Default | |
|---|---|---|
| `BEET_GEOCODER` | `nominatim` | `off` disables all lookups |
| `BEET_GEOCODE_CONTACT` | — | Your email, added to the User-Agent as OSM's usage policy asks |
| `BEET_NOMINATIM_URL` | public OSM | Point at a self-hosted Nominatim |
| `BEET_MAPBOX_TOKEN` | — | Mapbox Geocoding v6, used when Nominatim finds nothing or fails |
| `BEET_GOOGLE_PLACES_KEY` | — | Google Places Text Search (New), tried after Mapbox |
| `BEET_HOME` | — | `lat,lng` to bias ambiguous names; otherwise the middle of your known places |

Only the **place name** (and a bias point) is sent to a provider: never your note, never a
person. Nominatim calls are throttled to one per second. Results are best-effort: a provider
may match a nearby business with a similar name, and your own name for the place is always kept.

### Proximity API

```http
GET /api/proximity?lat=33.196&lng=-117.38&radius_km=5
GET /api/proximity?place_id=12              # that spot (100 m), or add radius_km
GET /api/places
```

```json
{
  "center": {"lat": 33.196, "lng": -117.38, "place_id": null},
  "radius_km": 5,
  "places": [{"id": 1, "name": "Oceanside Gym", "category": "gym", "distance_km": 0.048}],
  "people": [{
    "id": 5, "name": "John", "emoji": "🌱", "score": 1.0, "ties": 2, "days_since": 0.0,
    "nearest_km": 0.048,
    "places": [{"id": 1, "name": "Oceanside Gym", "relations": ["FREQUENTS", "MET_AT"],
                "routine": {"days": ["mon", "wed"], "time_of_day": "morning"}, "distance_km": 0.048}]
  }]
}
```

People are ranked by `0.6 · recency + 0.4 · frequency` (`beet/proximity.py`). Recency is
`exp(-days since their latest tie there / 30)`, and frequency is ties in the area, log-scaled
against whoever has the most. The query runs in two passes: an R*Tree bounding box (which
handles the poles and the antimeridian), then exact Haversine distance. In the app,
**"Who's around here?"** in the footer asks for your location only when tapped.

### Module map

| Module | Responsibility |
|---|---|
| `beet/geo.py` | Haversine distance and bounding boxes. Pure, with no dependencies. |
| `beet/geocode.py` | The `Geocoder` protocol, Nominatim/Mapbox/Google providers, `ChainGeocoder`, `categorize` |
| `beet/places.py` | `PlaceResolver`: dedupe, enrich, backfill |
| `beet/store.py` | Schema, migrations, place and edge queries, `places_within` |
| `beet/proximity.py` | Ranking. A pure function over edges, easy to tune and test. |

To add a provider, implement `lookup(query, near) -> GeoResult | None` and append it in
`build_geocoder`.

## Who reads your notes, and how well

Beet can read notes three ways, and falls back to the offline rules whenever a model is
unavailable, so a note is never lost:

| Reader | Cost | Where notes go | Set with |
|---|---|---|---|
| Offline rules | free | nowhere | default |
| Local model via [Ollama](https://ollama.com) | free | stays on your machine | `BEET_OLLAMA_MODEL=qwen2.5:3b` |
| Claude | per note | Anthropic | `ANTHROPIC_API_KEY` (and optional `BEET_MODEL`) |

`BEET_READER` (`auto`, `offline`, `ollama`, `claude`) forces a choice. `make local` runs
Beet with Qwen 2.5 3B on your Mac.

### The evaluation

`evals/notes.jsonl` holds 40 realistic notes (lowercase texts, initials, groups, family,
"works at" and "lives in", routines, times, questions, notes with nobody in them), each
with what a careful human would extract. `python -m beet.evaluate` scores a reader on:
- whether it's a question,
- people (precision, recall, F1),
- where the moment happened,
- standing ties,
- time,
- circle,
- the share of notes that come out **fully correct**.

Every case runs against the same fixed "now", so results are comparable. Each run is saved
in `evals/results/`.

```bash
make eval          # offline rules
make eval-local    # a local model (BEET_OLLAMA_MODEL, default qwen2.5:3b)
python -m beet.evaluate --reader claude --model claude-haiku-5-5
```

### Results so far (Apple M3, 8 GB)

| Reader | Fully correct | People F1 | Place | Ties F1 | Time | Mean speed |
|---|---|---|---|---|---|---|
| Offline rules | 70.0% | 93.5% | 83.3% | 80.0% | 100% | instant |
| Qwen 2.5 3B, first prompt | 2.5% | 99.0% | 62.2% | 6.5% | 100% | 6.9 s |
| + placeholder examples & tighter schema | 10.0% | 100% | 67.6% | 17.5% | 100% | 8.8 s |
| **+ grounding check** | **82.5%** | **100%** | **85.2%** | 66.7% | 100% | 9.2 s |

What each step fixed:
1. **The first prompt** contained real example names ("Carlsbad Coffee Shop"), and the
   small model copied them into unrelated notes. It also restated where you met as a
   standing tie.
2. **Placeholders** (`<place>`) stopped the copying. Removing `MET_AT` from the ties schema
   made that duplicate impossible to express. But the model still filled the ties list,
   relabeling the meeting place as "frequents".
3. **Grounding** (`beet/parse.py → ground`) is a deterministic check applied to every model's
   output. A person or place must be named in the note. A tie needs its cue word ("lives",
   "works", "goes to", "every…"). Calls ("zoom", "facetime") aren't places. A follow-up must
   rest on something the note says. "My friends" can raise someone to friend but never
   lower anyone. Grounding only ever removes; it never invents.

Caveats: 40 notes is a small set, and it was used for tuning, so these numbers are
optimistic. The next step is a held-out set of real notes. Facts and follow-ups aren't
scored yet. Claude hasn't been measured here; with an API key, one command adds its row.

## Development

```bash
make test     # 42 tests: parsing, grounding, memory, nudges, auth, SMS, geometry, migration, geocoding, proximity, eval scoring
make demo     # sample garden on :8001 with separate data (for screenshots)
```

The earlier single-file React prototype lives in `prototype/`.

## Next steps

- **A held-out eval set** of real notes, plus scoring for facts and follow-ups.
- **Fine-tuning:** LoRA on the 3B model with MLX, measured against the same eval.
- **The local model from anywhere:** let Fly reach a Mac's Ollama over Tailscale, falling
  back to offline rules when the Mac sleeps.
- **Morning texts:** once A2P registration clears, send the day's nudge proactively.
