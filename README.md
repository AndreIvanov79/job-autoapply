# job-autoapply

A job application assistant you control from Telegram. It collects vacancies from your sources, scores them
against your resumes, tailors the resume and writes a cover letter, fills the application form in a real browser
with an AI agent — and **sends nothing until you press "Send"**.

[Русская версия](README.ru.md)

```
sources ──► score (AI) ──► open the posting ──► tailor resume + letter ──► find where to apply ──► fill the form
(Telegram, hirify,                                                         (contacts, apply links,      │
 job boards, RSS)                                                           original posting search)    ▼
                                                                         Telegram: screenshot + fields + PDF
                                                                         [✅ Send] [🖐 I'll finish it] [⏭ Skip]
```

## What it does

For every vacancy the bot:

1. **Scores it (0–100)** against your resumes and `profile.yaml` preferences and picks the best resume from your
   folder. Stacks and industries you exclude (`matching.exclude_*`) are skipped silently.
2. **Opens the posting** in its own browser (Playwright), reads the full text and re-scores if needed.
3. **Tailors the resume**: order, emphasis, headline and summary. **It never invents facts** — if a company or a
   number appears that is not in the original, you get a warning. It also writes a cover letter and a short
   Telegram message.
4. **Finds where to apply**: a recruiter's Telegram, an email, an "Apply" link, the source's own contact button
   (e.g. hirify's "Show contacts"), a Telegram post with the contact — or, if the source gave nothing, the
   **original posting on the web** (official search APIs only, see [Finding the original posting](#finding-the-original-posting)).
5. **Fills the form** with an AI browser agent on the company site or ATS (Greenhouse, Lever, Workable, …),
   attaches the resume and answers the questionnaire.
6. **Stops before sending** and sends you in Telegram a screenshot of the filled form, the real values of all
   fields and the PDF resume with **✅ Send / 🖐 I'll finish it / ⏭ Skip**.
7. For a Telegram contact it prepares the message and, after your "Send", writes to the recruiter from your account.
   For an email it sends you a ready draft.

The bot **never** types passwords, creates accounts, solves captchas, buys anything or presses the final button
without your approval. When a login or a captcha is needed it sends "🙋 Needs help" and **moves on to the next
vacancy** — the tab stays open in its window. Press "🙋 I'll help now" (the bot freezes so tabs don't switch), do
what is needed and press "▶️ Continue": it carries on from the same place. Site sessions are kept, so you log in to
each site once.

A required form field with no data in the resume or profile (notice period, work permit, …) is **asked in
Telegram**; the answer is remembered in `data/answers.yaml` and reused.

### Problem sites never stop the work
- **A site does not open** — the vacancy is marked ❌ at once, no AI is spent, the bot takes the next one.
- **A site loads forever or the agent is stuck** — each vacancy gets `apply.vacancy_timeout_min` minutes (8 by
  default; time waiting for you does not count). Then "⏱ skipped, moving on" with a "🔁 Retry" button.
- **A site you don't want the bot on** — "🚫 Never visit site" under a problem message; such vacancies then come
  as a plain link. `/sites`, `/skipsite hh.ru`, `/unskip hh.ru`, or permanently `apply.skip_domains`.
- **"429 Too Many Requests"** — the bot visits rate-limited sites at most once per `browser.host_min_interval`
  seconds; after a 429 it pauses by itself (1, 2, 4… min) and continues the vacancy from the same place. One
  message in Telegram about it.
- **The browser window was closed** — it reopens with the same profile (logins kept) and the vacancy is retried.

## Responsible use

This is a personal assistant for applying to jobs you are interested in, with you approving every application.
Please use it accordingly:

- **Respect the terms of your sources.** The public code reads only what your own accounts can read and uses
  official APIs and feeds (Telegram, RSS, the public job-board APIs of Greenhouse/Lever/Ashby, the hh.ru API with
  your app token, Brave/Tavily search APIs). It does **not** scrape search engines and **does not get around
  paywalls**: when a source keeps contacts behind a paid subscription (e.g. hirify Plus), the bot tells you and
  stops.
- **LinkedIn** forbids automation in its user agreement and may restrict accounts: `apply.linkedin` is `skip` by
  default (the bot sends you the link instead).
- **Telegram applications** go from your account to people who don't have you in contacts. Keep a sane
  `matching.daily_limit`; the bot warns when you already wrote to the same person within 2 weeks.
- Only apply to vacancies that really fit — the scoring threshold exists for that.
- Plugins (see [Plugins](#plugins)) run with the bot's permissions; what a plugin does is your responsibility.

## Installation (Linux)

```bash
git clone <this repository> job-autoapply && cd job-autoapply
./setup.sh
```
The script creates `.venv`, installs the dependencies and Chromium, and copies the `.env`, `config.yaml` and
`profile.yaml` templates. Python 3.10+.

## Configuration

**1. `.env`** (see `.env.example` — every option is documented there)
- `TG_API_ID`, `TG_API_HASH` — from https://my.telegram.org → *API development tools*. Needed to read your
  Telegram sources with your account (bots can't read other chats).
- `TG_BOT_TOKEN` — create a control bot with @BotFather (`/newbot`). Vacancies for approval and buttons come
  through it; it answers only you.
- `CV_PATH` — a resume file or a folder (walked recursively; one subfolder per resume works well; the subfolder
  name also hints the role). PDF, DOCX, TXT, MD. The same resume in several formats counts once (the PDF is sent);
  cover letters, certificates, photos and duplicates are skipped. `./run.sh check` shows what was found.
- `SOURCES` — where vacancies come from, see [Sources](#sources).
- AI models — see [Models](#models).
- `UI_LANG` — `en` or `ru` for the bot's messages (also `/lang` in the chat).

**2. `config.yaml`** — thresholds (`matching.apply_threshold`), exclusions (`matching.exclude_stacks: [php, go]`,
`js_only_requires: [java, python]`, `exclude_industries: [gaming, crypto]`), timeouts, source filters, etc.

**3. `profile.yaml`** — contacts, location, citizenship / work permit, salary expectations, work format, what you
look for and what to avoid. Used in forms and in scoring.

## Sources

`SOURCES` in `.env` (or `sources:` in `config.yaml`): entries separated by `;` or new lines, each
`kind:target[,target…]`.

| Kind | Example | What it reads |
|---|---|---|
| `hirify` | `hirify:@hirifyme_bot` | the [hirify.me](https://hirify.me) Telegram bot: vacancies by your hirify filters, its "Show contacts" button and vacancy pages |
| `telegram` | `telegram:@remote_jobs,@devjobs_chat` | any channels / chats your account can read; new posts are polled and **AI picks out the vacancies** (a digest post becomes several) |
| `rss` | `rss:https://weworkremotely.com/categories/remote-programming-jobs.rss` | RSS / Atom feeds of job boards |
| `greenhouse`, `lever`, `ashby` | `greenhouse:gitlab,stripe` | the public job boards of these companies (the name from `boards.greenhouse.io/<name>`, `jobs.lever.co/<name>`, `jobs.ashbyhq.com/<name>`) |
| `hh` | `hh:text=python developer&area=1` | the hh.ru vacancy search API. Since 2026 hh.ru rejects anonymous API requests: register an application at https://dev.hh.ru and set `HH_ACCESS_TOKEN` (+ `HH_USER_AGENT`) |

Without `SOURCES` the bot reads the hirify bot chat from `telegram.source_chat` (as older versions did).
For API/RSS/channel sources, `source_filter` in `config.yaml` limits what is taken: `include` words (the title or
text must contain one), `exclude` words, `max_age_days`, `max_new_per_poll`, `poll_interval_min`. On the first
poll of a big board only the newest `max_new_per_poll` postings are processed; older ones are remembered as seen.
`/sources` shows the sources and their state.

## Models

Three tiers: **fast** (scoring, search, summaries), **smart** (tailoring, letters) and **agent** (drives the
browser; needs a vision model while `llm.vision: true`). `./run.sh check` tests each of them, including whether the
agent model sees screenshots.

| `LLM_*_MODEL` | Provider |
|---|---|
| `qwen3.7-plus`, `deepseek-chat`, … (no prefix) | the OpenAI-compatible server from `LLM_API_BASE` + `LLM_API_KEY` (Qwen/DashScope, DeepSeek, Venice, vLLM, LM Studio…) |
| `openai/gpt-5-mini` | OpenAI API (`OPENAI_API_KEY`) |
| `anthropic/…`, `gemini/…`, `xai/…`, `mistral/…`, `groq/…` | their APIs ([LiteLLM providers](https://docs.litellm.ai/docs/providers)) |
| `openrouter/<vendor>/<model>` | [OpenRouter](https://openrouter.ai) (`OPENROUTER_API_KEY`) |
| `ollama/<model>` | local [Ollama](https://ollama.com) (`OLLAMA_API_BASE`, default `http://localhost:11434`) |
| `claude-code/sonnet`, `codex/`, `gemini-cli/…`, `qwen-code/…` | **subscriptions** through the official CLIs, see below |

Every tier can use its own server and key: `LLM_FAST_API_BASE`, `LLM_FAST_API_KEY`, `LLM_SMART_…`, `LLM_AGENT_…`
— e.g. cheap scoring on DeepSeek, tailoring on Claude, the browser agent on a local vision model.

**Fallback.** `LLM_FALLBACK_MODEL` (optionally with `LLM_FALLBACK_API_BASE` / `LLM_FALLBACK_API_KEY`) takes over
when a model hits its usage limit or quota — e.g. a subscription's 5-hour limit — for 30 minutes, and whenever a
model keeps failing.

### Subscriptions (no API key)
The bot can use your subscription through the official command-line programs, each with the login you made in it:

| In `.env` | Subscription | Program |
|---|---|---|
| `claude-code/haiku`, `claude-code/sonnet`, `claude-code/opus` | Claude Pro / Max | [Claude Code](https://code.claude.com): install and run `claude` once to log in |
| `codex/` or `codex/<model>` | ChatGPT Plus / Pro | [Codex CLI](https://github.com/openai/codex): `codex login` |
| `gemini-cli/<model>` | Google account | Gemini CLI |
| `qwen-code/<model>` | Qwen account | Qwen Code |

Each request runs the program in an empty temporary folder with its built-in tools disabled (Codex in read-only
mode): the model only answers with text and runs nothing on your computer. The bot never reads or stores the
programs' tokens. Requests count against the subscription's limits; one application is 10–30 requests and every
call adds a few seconds.

## First run

```bash
./run.sh check     # does the bot see the resumes, do the models answer
./run.sh browser   # the bot's browser opens: log in to hirify.me / job sites you use, then close it
                   # another site: ./run.sh browser https://site
./run.sh login     # Telegram login: by code or QR code (once)
./run.sh           # start
```
**Telegram login.** Telegram decides where the code goes — usually the Telegram app (the "Telegram" chat with a
blue tick), sometimes a call or the login email. The bot says where it went; press Enter to get it another way,
or type `qr` and scan the QR code with your phone (Settings → Devices → Link Desktop Device).

After the start the control bot writes "🤖 Started". To try it on recent vacancies send `/backfill 10`.
Debugging without Telegram: `./run.sh try-url https://...` — one application with confirmation in the console.

## Control bot commands

| | |
|---|---|
| `/status` | today's summary, AI usage per model |
| `/queue` | the queue and what waits for approval |
| `/pause`, `/resume` | pause and resume |
| `/threshold 75` | the auto-preparation threshold |
| `/sources`, `/backfill 20` | the sources; re-read the last N messages of the Telegram sources |
| `/apply <link or text>` | apply to any vacancy; you can also just forward it to the bot |
| `/login <link>` | open a site in the bot's browser to log in |
| `/retry ID`, `/skip ID` | retry or skip |
| `/sites`, `/skipsite hh.ru`, `/unskip hh.ru` | sites the bot does not visit |
| `/find ID` | search for the original posting and show the report |
| `/agent_mode` | who applies: the bot itself (`bot`) or Claude via MCP (`external`); saved to `.env` |
| `/lang en\|ru` | the interface language |
| `/restart` | restart (rarely needed: the bot restarts itself after a code update as soon as it is free) |

Vacancies scored between `notify_threshold` and `apply_threshold` come with "Apply anyway"; lower ones are skipped
silently.

## Finding the original posting

When a source gives neither a contact nor an apply link, the bot can look for the original posting
(`finder.mode`: `missing` — default, `always`, `never`):

- **Official search APIs only**: [Brave Search API](https://brave.com/search/api/) (`BRAVE_API_KEY`) and
  [Tavily](https://tavily.com) (`TAVILY_API_KEY`). Queries are verbatim sentences of the description ("full-text"
  search) plus the exact title.
- **Company job boards**: when the company is known, its public Greenhouse / Lever / Ashby boards are checked for a
  posting with the same title (`finder.ats_lookup`).
- **A web-search model** (optional, runs in the background — the bot keeps working on other vacancies):
  `SEARCH_LLM_MODEL` + `SEARCH_LLM_API_KEY` (+ `SEARCH_LLM_API_BASE`): Perplexity Sonar, OpenAI / Gemini / xAI models
  with web search, Qwen with `enable_search`, OpenRouter's web plugin.

AI ranks the results, the bot opens the candidates and checks that it is the same, still open vacancy; aggregator
pages only help to learn the company. The link, company, text and contacts of the original go to whoever writes the
application. Contacts that a source keeps behind its paywall are **not** searched for.

## Working through Claude / Codex (MCP)

The bot can be an MCP server for an agent — Claude (desktop app), Claude Code, Codex or Gemini CLI. Then the agent
scores vacancies, tailors resumes and fills forms, and you approve right in the chat with it.

1. Set `AGENT_MODE=external` in `.env` (or `/agent_mode external`) and run `./run.sh`: in this mode the bot only
   collects vacancies and sends the Telegram applications the agent approved. Without the bot running, the agent
   fetches hirify vacancies itself with `sync_hirify`.
2. Connect the server (`<project>/run.sh mcp`; run `./run.sh check` once first so the dependencies are installed):
   - **Claude desktop app on Linux:** `./scripts/connect-claude-desktop.sh` (adds the server to
     `~/.config/Claude/claude_desktop_config.json`, keeps a `.bak` copy, checks the server starts). Quit Claude
     completely and open it again. Save the skill from `skills/job-autoapply/SKILL.md` in your account.
   - **Claude Code:** in the project folder
     `claude mcp add job-autoapply -- "$PWD/run.sh" mcp` and
     `mkdir -p .claude/skills && cp -r skills/job-autoapply .claude/skills/`.
   - **Codex:** `codex mcp add job-autoapply -- "$PWD/run.sh" mcp` (instructions in `AGENTS.md`).
   - **Gemini CLI:** `gemini mcp add job-autoapply "$PWD/run.sh" mcp`.
3. Ask the agent: "process the new vacancies".

The guard is on the server side: the button that sends an application is not clicked without
`user_approved_submit=true`, and a message to a recruiter does not go without `user_approved=true`; the agent may
set them only after your explicit "yes".

## Plugins

Local extensions live in `plugins/<name>/` or `private/<name>/` (both git-ignored) and register hooks: extra
search providers, a custom background search step, new source kinds, extra `check` lines. See
[plugins/README.md](plugins/README.md) and `autoapply/plugins.py`. `AUTOAPPLY_PLUGINS=off` disables them.

## Good to know

- **hh.ru and other one-click sites.** "Apply" may send the application at once, so the bot always asks before that
  button (`apply.one_click_domains`). On hh your resumes *on hh* are used, not the PDF.
- **hirify.** Contacts are shown only to logged-in users: log in once in the bot's browser (`./run.sh browser`).
  Vacancies whose contacts need hirify Plus come to you as "contacts only with Plus".
- **A LinkedIn post as the contact.** The bot reads the post and looks for a link or an email; it never writes to
  people on LinkedIn on your behalf.
- **The tailored resume** is rebuilt in a clean template (`autoapply/templates/resume.html`); the original PDF
  design is not kept. So `tailor: auto` tailors only when it clearly helps; `tailor: never` always sends the original.
- **AI usage.** One vacancy = scoring + tailoring + 5–20 browser steps with screenshots. `/status` shows the tokens
  per model; `llm.vision: false` or a cheaper agent model saves money.
- Until you press "Send", the bot prepares up to `apply.max_pending_approvals` applications, each in its own tab;
  approve them in any order.

## Server without a display

```bash
sudo apt install -y xvfb x11vnc novnc websockify
./scripts/server-display.sh
# from your laptop: ssh -L 6080:localhost:6080 user@server → http://localhost:6080/vnc.html
```
noVNC shows the bot's browser window: log in to sites or solve a captcha there.

## Autostart

See `scripts/autoapply.service` (a systemd user service).

## Project layout

```
autoapply/
  app.py          the Telegram bot: sources, queue, routing, outcomes, approvals
  control.py      control-bot commands and buttons
  core.py         scoring → opening the vacancy → documents → agent (shared with the MCP server)
  agent.py        the AI browser agent + the final-button guard
  browser.py      Playwright: the agent's "vision" (elements, text, labelled screenshot), PDF, 429 gentle mode
  sources/        vacancy sources: hirify, Telegram channels, RSS, Greenhouse/Lever/Ashby, hh.ru
  finder.py       finding the original posting (official search APIs, ATS boards, web-search model)
  ats.py          public Greenhouse / Lever / Ashby job-board APIs
  hirify.py       the "Contacts" button on hirify pages
  scorer.py       scoring and choosing the resume;  filters.py — excluded stacks/industries
  tailor.py       resume tailoring, letters, fact check;  resumes.py — reading resumes, summaries
  llm.py          LiteLLM routing, per-tier endpoints, fallback;  cli_llm.py — subscription CLIs
  mcp_server.py   the MCP server for Claude / Codex / Gemini
  i18n.py, locales/   interface translations
  plugins.py      the plugin hooks
  tglogin.py      Telegram login (code / QR);  db.py — SQLite;  config.py — config.yaml + .env
skills/job-autoapply/SKILL.md   the agent's workflow (for Claude Code copy it to .claude/skills)
tests/          offline tests (pytest);  tools/i18n_check.py — translation catalog check
data/           sessions, the browser profile, the database, tailored resumes, logs (git-ignored)
```

## Development

```bash
pip install -r requirements-dev.txt
ruff check . && python tools/i18n_check.py && pytest -q
```
Code, comments and logs are in English. Every user-facing Telegram text goes through `t("…")` with its translation
in `autoapply/locales/ru.json` (the check fails on a missing one). CI runs the same on every push.

## License

MIT — see [LICENSE](LICENSE).
