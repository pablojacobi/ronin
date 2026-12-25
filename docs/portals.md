# Write a portal

A portal is one Python class in one file. It lives in its own package: you do not need to
change this repository. The full contract, with every limit and error, is in
[architecture.md](architecture.md); this page is the path to a working portal.

**Read the site's terms of use first.** Check that they allow automatic reading, and automatic
applications if yours sends. Prefer an official API or feed, respect its limits and give the
attribution it asks for. If a site forbids it, do not write the portal: the owner's account is
the one at risk.

The examples below are complete and tested in
[examples/portals](../examples/portals/README.md). The sites do not exist.

## What a portal can do

Declare only what the site offers. Each capability asks for its methods:

| Capability | Methods | Used for |
| --- | --- | --- |
| `SEARCH` | `fetch`; optional `prefilter` | Its command and the scheduled search. |
| `SAVED_SEARCHES` | `search_run` | Searches the owner writes, one by one. |
| `QUERY` | `query` | `/buscar` with words. |
| `FETCH_JOB` | `job_id_from_url`, `get_job` | A link pasted in the chat. |
| `INVITATIONS` | `invitations` | Invitations from clients. |
| `SUBMIT` | `prepare`, `confirm` | Applying from Telegram. |
| `OUTCOMES` | `outcomes` | What happened to each proposal. |
| `REPLIES` | `replies` | Telling the owner that a client answered. |
| `LOGIN` | `login` | `uv run ronin login <portal>`. |

Without `SUBMIT` the job still gets a card with the letter, and the owner applies by email or
on the site. That is enough for most sites. Saved searches are the longest part of the
contract: see [architecture.md](architecture.md#methods).

## A portal that searches

1. Copy `examples/portals/` to a directory of its own and rename the package.
2. Keep [board.py](../examples/portals/ronin_example_portals/board.py) and fill in
   `PortalInfo`:

   ```python
   info = PortalInfo(
       name="exampleboard",
       label="Example Board",
       homepage="https://board.example",
       hosts=("board.example",),
       attribution="Source: Example Board (board.example)",
       capabilities=frozenset({Capability.SEARCH}),
       config_help="queries (required)",
       config_keys={"queries": "texts"},
   )
   ```

   `name` is stored with every job and is also the bot command: lowercase, and never changed
   later. `config_keys` are the portal's own keys of `searches.yaml`, each with its type:
   `bool`, `number`, `text`, `texts` or `map`.

   `PortalInfo`, `Capability`, `Portal` and the errors come from `ronin.portals.base`.
3. Write `fetch()`. It returns a list of jobs, each with a stable `id`, `title`, `url` and
   `description`. The `id` is what stops a job from being processed twice. `external_job()`,
   `pay_terms()` and `parse_iso_time()`, in `ronin.portals.parsing`, build it from the site's
   answer. Add the [optional fields](architecture.md#writing-a-portal) the site has, such as the
   date, the budget or the proposals so far: the filters and the score use them.

   ```python
   async def fetch(self):
       text = await self.ctx.http.get_text("https://board.example/api/jobs")
       return parse_jobs(text)
   ```

   If the answer is not what you expected, raise `PortalError`. Returning an empty list would
   hide that the site changed. The owner reads the text of the error: see
   [Errors](#errors-the-owner-reads).
4. Write `validate_config()` if a key is required. It returns a list of problems and uses no
   network.
5. Name the class in `pyproject.toml`. The name on the left is the one of `PortalInfo`:

   ```toml
   [project.entry-points."ronin.portals"]
   exampleboard = "ronin_example_portals.board:ExampleBoard"
   ```
6. [Test it](#test-it), then [install it](#install-it).

Everything the portal needs arrives in `self.ctx`: `config` (its section of `searches.yaml`),
`secrets`, `http`, a clock, and `store`, where it can keep small values between runs. An
instance lives for one operation, so nothing else is remembered. The store has
`get(key, default=None)` and `set(key, value)`, only holds text and cannot delete: store an empty
text instead.

A portal with saved searches also uses `ctx.paced`, `ctx.interval_minutes` and
`ctx.ticks_per_day` to share out its quota, and `starter_searches()` to give `uv run ronin setup` its
first searches: [Saved searches](architecture.md#saved-searches).

### Errors the owner reads

The first text of an error is in Spanish and the second, optional, in English. Ronin shows the one
of `ui_language`; with only one text, it is used for both:

```python
raise PortalError("la respuesta no es JSON", "the answer is not JSON", code="not_json")
```

- `code` is a fixed value that tells apart two problems of the same type. In scheduled saved
  searches the owner is told once about each, and again every 24 hours while it lasts.
- `PortalRateLimited` needs `wait_seconds`: a number, or the text of a `Retry-After` header. Pass
  `None` when the site does not say. With a known wait, Ronin resumes a scheduled run by itself:
  [What a retry runs](architecture.md#what-a-retry-runs).
- `attribution`, `config_help` and the problems of `validate_config()` can have both languages with
  `BilingualText("español", "English")`, from `ronin.errors`.

## A portal that sends

Start from [bids.py](../examples/portals/ronin_example_portals/bids.py). On top of the previous
steps:

1. Add `Capability.SUBMIT`, the secrets it reads and the default limits:

   ```python
   info = PortalInfo(
       name="examplebids",
       label="Example Bids",
       capabilities=frozenset({Capability.SEARCH, Capability.SUBMIT}),
       secrets=("EXAMPLEBIDS_TOKEN",),
       submit=SubmitInfo(per_day=2, per_month=6),
   )
   ```

   The owner writes the secret in `examplebids.env`, in the config directory. The portal gets
   the variables it declares and no others.
2. Write `prepare(lead, draft)`. It returns a dictionary with exactly what will be sent
   (`description`, `amount`, `url`...). The owner sees it and confirms it. It sends nothing.
3. Write `confirm(lead, preview)`. It makes one request with that preview and returns the
   receipt.
4. Decide what each answer means. This is the part that matters most:

   | Raise | When |
   | --- | --- |
   | `PortalAuthNeeded` | The token was refused. Nothing was sent. |
   | `PortalRateLimited` | The site answered before reading the request. Nothing was sent. |
   | `PortalJobClosed` | The job is closed. Nothing was sent. |
   | `PortalRejected` | The site refused it, or there was never a connection. Nothing was sent. |
   | `PortalPolicyRefused` | It is against the site's rules. Nothing was sent. |
   | `PortalResultUnknown` | Anything else: a timeout after sending, a 500, an odd answer. |

   The first five are a promise. When in doubt, use the last one: a proposal the owner has to
   check by hand is better than two proposals to the same client.

Automatic sending checks less on a portal that does not declare these two traits of `PortalInfo`,
both off by default:

- `client_signals`: the jobs have the client's history and the proposals so far. With it, Ronin
  also scores the client, requires its floor, and holds a job with many proposals or with somebody
  already hired.
- `posting_rules`: the letter has to follow the rules of the posting. With it, Ronin also holds a
  job whose main experience your profile may not cover, or that asks for a phrase or a detail that
  the letter lacks.

Declare them only if the site gives those data: see the
[fields](architecture.md#writing-a-portal). Of the included portals, only Upwork does. Without them
the score, the fit and autonomy floors, the pause and the caps still apply:
[Automatic sending](operations.md#automatic-sending).

An owner with `proposal.auto_send_checks: true` gets
[most of those checks](operations.md#checks-on-the-other-portals) on your portal without any trait.
Give `bid_count` or `proposals_tier`, and `client_record` with `payment_verified` as a boolean or
the client's history: a job without them is held. Leave out what the site does not say; do not fill
it in.

Ronin does not check again that the job is
open: `confirm()` has to raise `PortalJobClosed`.

`ctx.http` only reads pages, with one retry. To send, open your own client with its transport,
as the example does, so that tests can replace the network.

## What Ronin guarantees

The portal does not have to do any of this, and cannot skip it:

- Nothing is sent in `dry_run`, with the bot paused, over a limit or with `send_enabled` off,
  which is the default.
- The owner confirms every send, unless they turned automatic sending on.
- The job is claimed in the database, with a unique key, before `confirm()` is called. Two taps
  or two processes make one call.
- `confirm()` is called once. An unknown result is stored as `send_unknown` and never retried.
- Each call has a [time limit](architecture.md#methods). A portal that fails does not stop the
  others.
- Secrets and contact data are removed from what the portal returns before it is shown or
  stored.

## What a portal must never do

- Send outside `confirm()`, or repeat a send, also when it failed.
- Raise one of the "nothing was sent" errors without being sure.
- Block: no `time.sleep()`, no synchronous network. It stops the whole bot, `/pausa` included.
- Call `sys.exit()`, or `uncancel()` on the current task.
- Log or print the text of a job, a letter or a secret.
- Change `name` after the first use.
- Get around a captcha, a login or a limit of the site.

## Sites we looked at and left out

Checked on 2026-12-24, looking for freelance work that Ronin could read. This is what we found that
day, not legal advice: sites change, so look again before you write or rule out a portal.

| Site | Why it was left out |
| --- | --- |
| Arbeitnow | almost all permanent jobs |
| Authentic Jobs | no contract work in its feed |
| Codeur.com | terms ask for permission before automatic reading |
| Coroflot | could not read the terms (403) |
| Dribbble | terms rule out automatic copying; little contract work |
| FL.ru | `robots.txt` excludes its feeds |
| Freelancehunt | could not read the terms (403) |
| freelancermap | the feed it links to is gone (404) |
| FreelanceWriting.com | feed gone (404) |
| freelancewritinggigs.com | no connection |
| Habr Freelance | no feed found |
| Jobspresso | `robots.txt` excludes its feed; terms allow personal viewing only |
| JobTech (Sweden) | almost no freelance work |
| ProBlogger | the feed works, but we found no terms |
| ProZ | blocks automatic reading (403) |
| ReliefWeb | blocks automatic reading with a challenge |
| Remote OK | almost all permanent jobs |
| remote.co | no connection |
| Remotive | `robots.txt` excludes its API; its terms and its RSS page disagree |
| TranslatorsCafe | feed not available (503); we found no terms |
| Useme | blocks automatic reading (403) |

## Test it

`ronin.portals.testing` checks the contract and builds a context without network:

```python
import httpx

from ronin.portals.testing import contract_problems, make_context
from ronin_example_portals.board import ExampleBoard


def test_contract():
    assert contract_problems(ExampleBoard) == []


async def test_fetch():
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text='{"jobs": []}'))
    ctx = make_context(ExampleBoard, config={"queries": ["maps"]}, transport=transport)
    assert await ExampleBoard(ctx).fetch() == []
```

The second test needs `pytest-asyncio` with `asyncio_mode = "auto"`. For a portal that sends,
test every answer of the table above and that one confirmation makes one request.
[tests/test_example_portals.py](../tests/test_example_portals.py) does both.

## Install it

From the directory of Ronin:

```sh
uv pip install -e <path-to-your-package>
uv run ronin portals
```

`uv sync` removes packages that are not in Ronin's lock file: install the portal again after it.

Then turn it on in the `searches.yaml` of your config directory:

```yaml
sources:
  exampleboard:
    enabled: true
    queries: [photo archive]
```

A portal that is not enabled is not even imported. `uv run ronin check` says whether
it loads and what it lacks, and the bot gets a command with its name, here `/exampleboard`. In
Docker, add the package to the image.
