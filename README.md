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

## Development

```bash
make test     # 16 tests: parsing, memory, undo/forget, nudges, auth, SMS signatures
make demo     # sample garden on :8001 with separate data (for screenshots)
```

The earlier single-file React prototype lives in `prototype/`.

## Next steps

- **An extraction eval:** a labeled set of real-style notes, scored on names, facts and
  dates, to measure prompt and model changes instead of guessing.
- **Morning texts:** once A2P registration clears, send the day's nudge proactively.
