# Ronin architecture

Goal: anyone can clone the repo and start their own copy, and adding a freelance portal
means adding one module, or installing one package, with no edits to the core.

This document describes what exists.

## Rules for every change

- A pull request moves code or changes behaviour, never both.
- An existing install (its `ronin.yaml`, `searches.yaml`, `rubric.yaml`, `*.env`,
  `profile.md`, `data.key` and SQLite database) keeps working with the same results and no
  manual step. New safe defaults apply to new installs only.
- No abstraction without two users today, except the portal contract.
- No secrets or personal data in code, tests, logs or docs.

## Layout

    ronin/
      service/          RoninService, split into parts that core.py joins
        core.py         constructor and shared helpers
        searches.py  ingest.py  drafting.py  cards.py  holds.py  prepare.py  confirm.py ...
        portal_send.py  the one sending path for every portal with SUBMIT
        portal_failures.py  retries after a limit, failure notices and clean error texts
      portals/
        base.py         Portal, PortalInfo, SubmitInfo, Capability, PortalContext, errors
        registry.py     built-in portals and installed ones
        testing.py      contract checks and an in-memory context for tests
        parsing.py      reading helpers used by two or more portals
        hn.py  wwr.py  himalayas.py  jobicy.py  pythonorg.py  workingnomads.py
        contractsfinder.py
        freelancer/     API client, and the portal that searches and bids
        upwork/         client (errors and answer reading apart), login and quota, and the portal that does all but sending
      telegram_bot.py  cli.py  preflight.py  config/  db.py  backup.py  rubric.py  llm/ ...

## Who owns what

The core owns lead states, the claim before an external send, retries, encryption, hard
filters, scoring, drafting, cards, owner confirmation and local caps. A portal reads
postings and, when it declares it, talks to its site to send. It never decides to send.

## Portal contract

A portal is a subclass of `Portal` with an `info: PortalInfo`.

### PortalInfo

Data only. `name` and `label` are required and every trait has a neutral default. A portal
also has to declare its `capabilities`, because with none it does nothing. The type of every
field is checked when the portal is registered. An `info` that is computed when read is read only
then: the portal keeps a plain copy.

| Field | Use |
| --- | --- |
| `name` | Stored in `leads.source`; also the bot command and `<name>.env`. Never renamed. |
| `label` | Name shown in summaries and status. |
| `homepage`, `hosts` | Site, and the domains of its postings. |
| `attribution` | Line the site requires on each card. |
| `capabilities` | What it can do. Nothing is guessed from its methods. |
| `config_help` | Its own `searches.yaml` keys, in one line, for `uv run ronin portals`. |
| `secrets` | Variables it reads from `<name>.env`. It gets these and no others. |
| `submit` | A `SubmitInfo`: how the send is named in messages, its config keys and default caps. Read only with `SUBMIT`. |
| `config_keys` | The same keys with their type, for `uv run ronin setup` and `uv run ronin check`. |
| `posting_rules` | The letter follows the site's rules: requested opening word, requested details, core experience and hours. |
| `max_words` | Word cap of the letter. With 0 the core's applies. |
| `client_signals` | The posting has the client's history and the proposals tier, so both are scored. |
| `proposal_extras` | The proposal takes payment milestones and portfolio items. |
| `daily_searches` | Daily search quota, shown in the status. |
| `auto_prepare` | The core prepares the preview of the best postings by itself. |
| `letter_hosts` | Domains a letter sent through this portal may name. A letter for a lead applied to outside a portal, by email or by hand, may name those of every portal. |
| `research_blocked_hosts` | Domains the model's web research cannot open. |
| `card_only` | Default false, and not allowed with `SUBMIT`. Its postings rarely have an address, so Ronin does not report that it could not send by itself. |

Without `SUBMIT` the owner applies by email, when the posting has an address, or by hand on
the site.

Traits are added when a check in the core needs one, not before.

### Methods

| Capability | Methods | Used by the core |
| --- | --- | --- |
| `SEARCH` | `fetch()`, optional `prefilter(jobs)` | its command and the scheduled search |
| `SAVED_SEARCHES` | `search_run(manual, resume)`; optional `starter_searches` | the searches the owner writes |
| `QUERY` | `query(text)` | `/buscar <text>` |
| `FETCH_JOB` | `job_id_from_url(url)`, `get_job(job_id)` | a pasted link, and the detail of a new posting |
| `INVITATIONS` | `invitations()`, in pages | before each scheduled search |
| `SUBMIT` | `prepare(lead, draft)` returns a preview, `confirm(lead, preview)` sends once; optional `key_parts`, `preview_lines`, `before_confirm` | sending |
| `OUTCOMES` | `outcomes()`, in pages | maintenance |
| `REPLIES` | `replies(lead)` | the poll of client replies |
| `LOGIN` | `login()`; optional `session_status` | `uv run ronin login <name>`, `uv run ronin check` |

`validate_config(raw)` is always available. It returns a list of problems, without network,
for `uv run ronin check` and `uv run ronin portals`.

`prefilter(jobs)` drops postings before they reach the scoring step and returns how many it
dropped, so the search summary can count them. It is synchronous and blocks the bot while it
runs, so it must not use the network or wait.

`fetch()` plus `prefilter()` have `PORTAL_FETCH_TIMEOUT_SECONDS` (30 minutes) to finish,
because they hold the search lock. The slowest built-in portal can take 10 minutes: five
queries in a row, each with every network phase and its one retry at the 20 second limit.
Going over counts as an error of that portal. The core can only interrupt code that awaits:
a portal that blocks the thread is reported when it returns, not cut.

Every other call that is not part of a send has `PORTAL_CALL_TIMEOUT_SECONDS` (1 hour): each
batch of `batches()`, each page of `invitations()` and `outcomes()`, and each `query()`,
`get_job()` and `replies()`. Going over is a failure of that portal in that run: the next portal
goes on and the search lock is released. The longest legitimate wait of a built-in portal is one
Upwork search of three pages, about 40 minutes with a turn of 90 seconds before each request, slow
answers and network retries. The cap is for a call that hangs, so a portal should set shorter
timeouts of its own. The methods of `SUBMIT` have the limits described under "Sending".

Two class methods about the draft have a neutral default and need no capability: `amount(...)`, the price of
a proposal, and `draft_meta(job, estimated_hours)`, what is stored in `lead.meta` with the
draft. The card shows `period_days` and `bid_count` when they are there. If one of them
fails, gives something that cannot be stored or uses a key of the core (`CORE_META_KEYS`),
that part is left out, the card says so and the lead is never sent automatically.

`other_job_ids(job_id)` is for a site that writes the id of one posting in more than one way, as
Upwork does. It is a class method that returns the other forms: a few, worked out from the id,
without network. The core looks for the lead under all of them, so a search, an invitation or an
outcome finds the lead that exists and does not create a second one. By default there are none. If it
fails, gives more than 50 forms, one longer than 200 characters or one that is not valid UTF-8, only
the id received is looked up. When a posting already has two leads, the one sent or being sent comes
first, then the most advanced one. An invitation gives one card, and then no lead of that posting can
be used to apply.

### Saved searches

`ctx.config["searches"]` has the entries of `searches:` that are for the portal and
`ctx.config["defaults"]` the common values. What an entry means is up to the portal.

`search_run(manual=..., resume=...)` returns a `SearchRun`, one pass over the searches that are
due. It is synchronous and makes no requests: it only decides what to run.

- `manual=True`: the owner asked. Run every search the quota allows, due or not.
- `resume=True`: go on with the run that a limit cut, from where it stopped. If the portal has
  no such run saved, it must do nothing: `batches()` yields nothing.
- Neither: a scheduled run. A new pass starts, even if an old one was left halfway.

A portal instance lives for one operation, so the core does not remember where a run was. **The
portal saves its own cycle in `ctx.store`**: which searches are in it, and the position after
each `finish()`. When the cycle ends it stores an empty text, which has to mean that there is
nothing to resume: the store has no way to delete a key. A portal that does not save it can only
answer `resume=True` with an empty run, and the rest waits for the next scheduled search. A manual
run is never resumed and should not touch the saved cycle.

A site with a daily quota: `ctx.ticks_per_day` is how many scheduled searches there are per day, so
a scheduled run can use about `quota // ctx.ticks_per_day`, and never more than what is left of the
day. `ctx.interval_minutes` is the time between them, to decide if a search is due, or None when the
bot searches at fixed hours. `ctx.paced` is True in a scheduled run: nobody is waiting for the
answer, so it is better to wait for a turn than to fail. The portal counts its own requests, in
`ctx.store`.

`SearchRun.skipped` is how many searches were left out for lack of quota. The core reads it once,
right after calling `batches()` and before the first batch, so it has to be set by then. With a
value over 0, an owner who asked for the search and got no cards is told that the quota was not
enough.

`SearchRun.batches()` is an async generator that yields one `SearchBatch` per search. It runs the
next search only when the core asks for it, after reviewing the previous batch:

| Field | Use |
| --- | --- |
| `label` | Name of the search in the summary. |
| `rows` | Postings, each with a stable `id`. With `FETCH_JOB` a summary is enough: the core calls `get_job()` for the new ones and merges both. Without it, the same fields as in `fetch()`. |
| `name` | Name of the search as stored with the lead. |
| `payment_verified` | The search only asks for clients with a verified payment. |
| `proposals_max` | A posting whose `proposals_tier` starts above this number is skipped. |
| `failed` | This search could not be read. It counts as one error and the others go on. |
| `finish` | Called by the core when it has reviewed the batch. |

`finish(new_found, errors, exc)` tells the portal how the batch went, so it can save its position
and decide when the search is due again. `new_found` is how many postings were new and `errors` how
many errors there were, including the one of `failed` and the jobs left without a score because no
model was available. `exc` is the `PortalRateLimited` or
`PortalAuthNeeded` that cut the review, or None. With `exc` the run ends there: no other batch is
asked for. `finish()` is synchronous, and it is not called when the review ends with an unexpected
exception or a cancellation, so a portal must not depend on it to release anything.

Raise `PortalRateLimited` or `PortalAuthNeeded` from `batches()` when the site asks to wait or the
session expired, after saving what is needed to resume. For a single search that fails, yield a
batch with `failed=True` instead: any other exception ends the run of this portal.

`starter_searches(keywords)` is a class method that gives what `uv run ronin setup` writes in
`searches.yaml` from the owner's keywords. It returns a dict with `searches`, a list of entries,
and optionally `defaults`, a dict that is merged with the one of the file. The setup adds
`portal: <name>` to each entry. The base class returns this for `["python"]`:

    {"searches": [{"name": "python", "query": "python"}]}

### What a retry runs

When a limit cuts a scheduled run, the bot schedules a retry for when `wait_seconds` is over, one
for each portal that was cut. Those that end within 5 seconds of each other share it. The retry
runs, only for those portals and in this order: `invitations()`, `search_run(resume=True)` and the
poll of `replies()`. The portals that were not cut and the ones with `SEARCH` are not called again.

There is no retry when the wait is unknown or longer than the search interval or 24 hours, or after
a search the owner asked for. The next scheduled search covers those.

A retry stays pending until the search of its portal starts. If it finds another search running, it
calls nothing and tries again a minute later. A scheduled search that finds a retry running waits
and runs when it ends; one that finds any other search running is skipped. A retry does not move the
turn of the next scheduled search: a portal that keeps when each search last ran must store the time
of the run that was cut, not the time of the retry. A scheduled search drops the pending retry of each
portal when it gets to it, because it covers it; if a limit cuts it again, there is a new retry. A
search the owner asked for drops none. Retries are kept in memory: after a restart, the next
scheduled search covers all portals again.

### Invitations, outcomes and replies

`invitations()` is an async generator of pages, and each page is a list of dicts:

| Key | Use |
| --- | --- |
| `id` | The posting's id, the same one its searches give. Without it the item is ignored. |
| `invitation_id` | The invitation's id, stored with the lead. Optional. |
| the rest | The same fields as in `fetch()`. With `FETCH_JOB`, the core also calls `get_job()` and its values win. `can_apply: False` skips the item. |

The core stops asking for pages when it has `invitations_max_new_per_tick` new ones. The
portal does not need to remember which ones it already gave.

`outcomes()` is an async generator of pages with the state of the proposals sent:

| Key | Use |
| --- | --- |
| `job_id` | Id of the posting. An item without a lead of this portal is ignored. |
| `proposal_id` | Stored in `lead.meta`. Without it the replies of that lead are not polled. |
| `viewed` | True or False, or None if the site does not say. |
| `outcome` | One of `models.OUTCOMES`, or None if nothing is known. |

`replies(lead)` returns a list with the messages of the conversation about one lead, in any order:

| Key | Use |
| --- | --- |
| `id` | Stable id, so a message is told once. |
| `sender` | Who wrote it. The same person has to have the same value in every message. |
| `text` | Plain text. A message without text is ignored. |
| `timestamp` | A `datetime`. A message without it is ignored; without a time zone it is read as UTC. |
| `own` | True when the owner wrote it. |
| `kind` | Type of message, optional. One that contains `system`, `event`, `offer`, `invitation` or `proposal-submitted` is not a reply (case is ignored and `_` counts as `-`). Leave it out for normal messages. |

The core has to know who the owner is in each conversation. A sender is the owner if one of its
messages has `own: True` or starts like the letter that was sent. If no message tells, nothing is
notified, because a message of the owner could be taken for one of the client.

Replies are polled only for leads with status `sent` that were sent in the last 30 days and have
`proposal_id` or `room_id` in `lead.meta`. Both keys belong to the core: a portal cannot write them
from `draft_meta()`, and the receipt of `confirm()` is stored under `receipt_key` and does not count.
The core takes `proposal_id` from `outcomes()`, so a portal with `REPLIES` needs `OUTCOMES` too, and
its replies start after the first maintenance that finds the proposal.

### Which portals are used

A portal with `SAVED_SEARCHES` is in use when at least one entry of `searches:` is for it. An
entry names its portal with `portal:`; without it, it is for Upwork, as in the files written
before the key existed. Any other portal is in use when it is enabled under `sources`.

That is for portals that are loaded. The built-in ones always are, but **an installed one is
imported only when `sources.<name>.enabled` is on**, also when it has `SAVED_SEARCHES`. So an
installed portal with saved searches needs both things:

    sources:
      acme:
        enabled: true
    searches:
      - name: python
        portal: acme
        query: python

With only the entry in `searches:`, the portal is unknown and the start and `uv run ronin check` fail
with that message.

An explicit `sources.<name>.enabled: false` switches any portal off, also one with
`SAVED_SEARCHES` whose searches are still there. Without that key the searches of a built-in
portal decide, so older files work the same. While such a portal is off, nothing is prepared or
sent through it automatically, not even a lead the owner adds by pasting a link.

`enabled` takes a boolean, the texts `true`/`false`, `yes`/`no`, `y`/`n` and `on`/`off` in any
case, or `1`/`0` as an integer or text. Anything else, other numbers included, leaves the portal
off. The bot names the key and the accepted values at every start and in `/estado`, and it is an
error in `uv run ronin check`. Code reads it only through `switched_on()` and `switched_off()`, in
`registry.py`.

A portal that is not in use is not called or mentioned in the status, the help or
`uv run ronin check`. There are two exceptions: something the owner asks for, such as a button on one
of its cards, and the outcomes and replies of what was already sent through it.

### Sending

`service/portal_send.py` does the same for every portal with `SUBMIT`:

1. `prepare`: is sending on for this portal, are its secrets there, pause and caps; then the
   portal's `prepare()`, and the preview is stored and shown. If the letter, the amount or the
   state changed meanwhile there is no preview and the change stays. In dry run the secrets and caps
   are not checked. With automatic sending the core goes on to confirm.
2. `confirm`: sending on, dry run, preview made by this portal, secrets, pause and caps; then
   the portal's optional `before_confirm()`. If the lead did not change meanwhile, and the
   switch, live mode, pause and caps still allow it, the lead is claimed with its idempotency
   key and the portal's `confirm()` is called once.
3. The final state is stored before the owner is told.

`before_confirm(lead, preview)` is for lookups that have to happen before the send. An error
that promises nothing was sent ends in `failed`, with the same text as in `confirm()`.
Anything else, cancellation included, leaves the lead in `preview_ready` and the owner is told
that nothing was sent. Either way there is no idempotency key and no cap is used. If another
confirmation of the same lead claimed it meanwhile, the owner is told that instead. `confirm()`
runs on the same portal instance.

`prepare()` and `before_confirm()` have 60 seconds each and `confirm()` 120, unless
`SubmitInfo` sets `prepare_seconds` or `confirm_seconds`. Going over in the first two is a
normal failure. In `confirm()` it ends in `send_unknown`, whatever the portal raises when it
is cut, and is never retried. The core can only interrupt code that awaits: synchronous code
that blocks cannot be cut and stops the whole bot, `/pausa` included, until it returns.
A limit has to be above the slowest request the portal's client allows: the HTTP timeout is
per step (connect, TLS, each write and read), not for the whole request. Freelancer uses 180
seconds for each.

The key is `sha256("<name>:<job_id>:<key_parts...>")`. The switch and the caps are read from
the portal's section of `searches.yaml`: `send_enabled`, `send_per_day` (2) and
`send_per_month` (6), unless `SubmitInfo` names others. A cap that is not a number refuses
the send. With the switch off the owner gets
the letter and the link. The portal gets copies of the lead, so it cannot change its state.

The preview is a JSON dict. The core shows `amount`, `period_days`, `url` and `description`
when present, plus the lines of `preview_lines()`. It adds `dry_run` and the portal's name as
a mark, so a preview made for a portal is never sent by email or the other way around.

The values of the portal's secrets are removed from the preview, its lines and the receipt
before they are shown or stored. A receipt that cannot be stored is kept empty: the lead is
still `sent`.

Prepare and confirm look for a portal with `SUBMIT` first, then pasted text, then email or
by hand for any other source. The Upwork code runs last, and only for `source == "upwork"`.

### Context

A portal instance is created for each operation with a `PortalContext`: a copy of its
config section, its secrets (without surrounding spaces), the HTTP client, the clock, and a
key-value store where it only sees its own keys. It never gets the service, the database or
the settings. State that has to last goes in the store.

`ctx.store` has two methods, `get(key, default=None)` and `set(key, value)`, and the values are
text: use `json.dumps()` for anything else. Nothing can be deleted; store an empty text and read it
as absent.

### Errors

The texts of an error are `PortalError(es, en="", *, code=None)`: Spanish first, and English, which
is optional. The owner reads the one of `ui_language`, also in `ctx.language`. How to write them is
in [portals.md](portals.md#errors-the-owner-reads).

| Error | Meaning |
| --- | --- |
| `PortalAuthNeeded` | The session or token is missing or expired. |
| `PortalRateLimited` | Not executed; wait `wait_seconds`. A number written as text, like a `Retry-After`, counts as the number. Anything else, `nan` and `inf` included, means that the wait is not known. |
| `PortalJobClosed` | The posting is closed, private or gone. From `prepare()` it discards the lead. |
| `PortalRejected` | Refused and not executed. Carries the site's `code`, and a `notice` when an earlier step failed and not the send. |
| `PortalResultUnknown` | The send may have happened. Reconciled by hand, never retried. |
| `PortalPolicyRefused` | Against the site's rules; repeating it is useless. |

Every portal fails alone, in searches, invitations, outcomes and replies: the core logs the
type of the exception, never the text, and continues with the next portal. In the search of a
portal under `sources` it counts one error. A `fetch()` or `prefilter()` result of the wrong shape
and a timeout count the same way.

When a scheduled saved search, the invitations or the replies fail for something that is not a
limit or an expired session, the owner is told once, then at most once every 24 hours while it
lasts. When that operation works again, the next failure is told at once. Two failures are the
same when they have the same operation, portal, type and `code`, whatever their text. `code` is an
optional keyword of `PortalError` and its subclasses that separates two problems of the same type:
`PortalError("…", code="no_service")` and `PortalError("…", code="account_blocked")` have a notice
each. It has to be a fixed value, not one that changes in every run. In invitations and replies a `PortalError` goes only to the log. The log has every failure.

What the owner has to fix is told once. `notice(exc)` returns the text and the key of `ctx.store`
that marks it as told; the base class has one for `PortalAuthNeeded`. A search that works clears
the mark. When the owner asked for the operation, the notice is sent again.

When several portals fail in a search the owner asked for, one answer names them all.

A rate limit that cuts a search is told once when the wait is over 90 seconds or after three
searches cut in a row. The bot resumes that run by itself: see "What a retry runs".

`sys.exit()` inside a portal method is a failure of that portal, never the end of the
service. `KeyboardInterrupt` and the cancellation of the task still get through. A cancelled
task stays cancelled even if `fetch()` or the portal's sending methods answer with an error or a
result, and in `confirm()` the lead ends in `send_unknown` at the next start, when the
owner is told. A `CancelledError` that the portal raises on its own, with nobody cancelling the
task, ends in `send_unknown` at once. A portal must not call `uncancel()` on
the current task: that hides a cancellation and the lead can end in `failed` after a send.

A `SystemExit` inside a child task that the portal creates (`asyncio.create_task`, `gather`,
`TaskGroup`) is not contained: the event loop raises it on its own and the service stops. A
portal must not call code that can exit from a task of its own.

Out of `confirm()` the type decides the state. `PortalAuthNeeded`, `PortalRateLimited`,
`PortalJobClosed`, `PortalRejected` and `PortalPolicyRefused` promise that nothing was sent:
the lead ends in `failed`. Anything else, including a plain `PortalError`, an unexpected
exception or a cancelled task, ends in `send_unknown` and is never retried. A rate limit
answered after the request left is `PortalResultUnknown`.

The text of a `PortalError` reaches the owner and `last_error`, always through
`portal_error_text()`. The core replaces
the portal's secrets and any contact data in it: emails, phones, handles and links outside
`hosts`. It keeps the first 500 characters, ending in `…` when it was cut, and never part of a
hidden value. It never goes to the logs or the audit, because it can repeat the posting. Of any
other exception only the type is kept.

## Registry

Built-in portals are one tuple in `registry.py`, in the order of their bot commands. They
are always loaded, so a card, a label or a command of a disabled one still works.

Other packages add portals through the entry point group `ronin.portals`. The entry point
name is the portal name:

    [project.entry-points."ronin.portals"]
    acme = "ronin_acme:AcmePortal"

- Only the names enabled under `sources` in `searches.yaml` are imported, also for a portal with
  `SAVED_SEARCHES`: an entry in `searches:` does not load it.
- A portal that cannot be loaded does not stop the others, also when its import calls
  `sys.exit()`, reading its `info` fails, or a `PortalInfo` or `SubmitInfo` field has the wrong type.
  It is logged with the exception type only, and shown in the status and in `uv run ronin check`.
- A name has to be a valid Telegram command and cannot be a bot command, `pasted`,
  the name of one of the core's `.env` files, or a preview key of the core
  (`CORE_PREVIEW_KEYS`: `dry_run`, `amount`…).
- The keys in `SubmitInfo` cannot be empty, repeated or belong to the core: `enabled_key`,
  `per_day_key` and `per_month_key` against `CORE_CONFIG_KEYS`, `receipt_key` against
  `CORE_META_KEYS`.
- A repeated name is an error and no copy wins: searches with that name stop until one of
  the packages is removed.
- An enabled name that no portal has counts as an error in the search summary.
- A lead whose portal is no longer loaded can only be applied to by email or by hand. It
  never reaches another portal's sending path.
- Only leads with source `upwork` reach the Upwork code in `prepare.py` and `confirm.py`. That
  check is the last one before it and does not depend on the registry.

The bot's commands and help text, the labels, the attribution lines, `uv run ronin portals` and the
email or manual route all come from the registry.

## Writing a portal

The step by step, with tested examples, is in [portals.md](portals.md). The minimum is:

    import json

    from ronin.portals.base import Capability, Portal, PortalInfo
    from ronin.portals.parsing import html_to_text


    class AcmePortal(Portal):
        info = PortalInfo(
            name="acme",
            label="Acme Jobs",
            capabilities=frozenset({Capability.SEARCH}),
        )

        async def fetch(self):
            text = await self.ctx.http.get_text("https://acme.example/jobs.json")
            return [
                {
                    "id": str(row["id"]),
                    "title": row["title"],
                    "url": row["url"],
                    "description": html_to_text(row["body"]),
                }
                for row in json.loads(text)
            ]

The `id` has to be stable: with the portal name it is the key that stops a posting from
being processed twice. `title`, `url` and `description` are the rest of the minimum. These fields
are optional. The filters of the rubric and the scoring read them, so give the ones the site has, in
the unit of the table, and leave out the others:

| Field | Value |
| --- | --- |
| `created_at` | When it was posted: ISO 8601 text or an epoch number. An old posting is discarded. |
| `job_type` | `fixed` or `hourly`. |
| `budget` | A number, or text like `$500` or `$30-$50/hr`. With `hourly`, a number is the highest rate. It is compared with the minimums in USD. |
| `budget_min`, `budget_max`, `currency` | The range the client gave and its currency. |
| `skills` | List of texts. |
| `client` | Dict with `country`. |
| `client_record` | Dict with what is known of the client, such as `payment_verified`. |
| `proposals_tier` | Proposals so far, as text like `20 to 50`. Too many discard the posting. Scored with the `client_signals` trait. |
| `bid_count`, `bid_period` | Number of bids, and the days the client expects, as integers. |
| `screening_questions` | List of texts. The draft answers them. |
| `job_activity`, `freelancers_to_hire` | Dict with `total_hired`, and the number of openings. A posting with every opening taken is discarded. |
| `connects_cost` | What applying costs in Upwork Connects. Leave it out on another site. |
| `applied`, `can_apply` | Booleans. A posting the owner has applied to, or cannot apply to, is discarded. |

In the portal's tests, use `contract_problems` and `make_context` from `ronin.portals.testing`.
`contract_problems(AcmePortal)` has to return an empty list. It reports reserved names and keys, methods that should or should not be async,
and a `validate_config`, `amount`, `draft_meta`, `preview_lines` or `other_job_ids` that is not a
`classmethod` or `staticmethod`: the core calls those on the class.
`make_context(AcmePortal, transport=...)` builds a context that refuses
any real request.

## Not moved yet

- Sending to Upwork is still in `service/prepare.py` and `service/confirm.py`, with its
  reconciliation in `service/outcomes.py`. `CORE_SENDER`, in `registry.py`, marks that portal,
  which does not declare `SUBMIT` yet. Until it moves, the core creates the Upwork client and
  shares it with the portal as `ctx.client`.

After that, no portal name should appear as a literal outside `ronin/portals/`, except in
database migrations and config compatibility. Keys that a portal stored before it had its own
store are listed in `LEGACY_KEYS`, in `registry.py`, and are only read. Upwork keeps its keys
without a prefix (`UNPREFIXED_STORES`), as existing installs have them.
