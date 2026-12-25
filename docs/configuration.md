# Configuration reference

`uv run ronin setup` writes these files in the config directory (`RONIN_CONFIG_DIR`, by default
`~/.config/ronin`). Ronin reads them there, never from the `config/` folder of the
repository, which only holds examples.

| File | What it decides |
| --- | --- |
| `ronin.yaml` | Mode, language, hours, the `owner:` block, the language model, sending. |
| `searches.yaml` | Which portals are used and what is searched in each. |
| `rubric.yaml` | Which jobs are discarded, how they are scored, limits. |
| `profile.md` | The facts a proposal may state. Plain text. |
| `portfolio.yaml` | Optional. Your Upwork portfolio projects. |

After changing any of them run `uv run ronin check` and restart the service. The secrets
are in separate files, described in [setup.md](setup.md#secrets).

In the tables, "none" means that without the key there is no such limit or feature.

## ronin.yaml

A complete example is in [config/ronin.example.yaml](../config/ronin.example.yaml). A
misspelled top-level key is not reported: check the name here. Unknown keys inside `owner:`
and `llm:` are errors.

### General

| Key | Default | Effect |
| --- | --- | --- |
| `config_version` | `1` | Format of the file. Setup writes `2`. It decides the default of `proposal.auto_send`. |
| `mode` | `dry_run` | `dry_run` does everything except sending. `live` can send. |
| `ui_language` | `es` | Language of the bot: `es` or `en`. |
| `timezone` | see below | IANA name, such as `Europe/Lisbon`. Used for hours, daily limits and reports. |
| `search_interval_minutes` | `45` | Minutes between searches, 15 or more. `null` uses `schedule` instead. |
| `schedule` | `["09:00", "14:00", "19:00"]` | Fixed search hours. Only read when `search_interval_minutes` is `null`. |
| `active_hours` | `["07:00", "23:30"]` | Between which hours it searches at intervals. It closes at the start of the last minute: with `23:59` nothing starts after 23:59:00. |
| `invitations_max_new_per_tick` | `5` | New invitations read in each search, 1 or more. |

Without `timezone`, Ronin uses the zone of the machine; in a container that is usually UTC.
A file with neither `timezone` nor `owner` keeps the fixed zone of older installs.
`uv run ronin check` shows the zone in use and where it comes from.

### The `owner:` block

It tells the prompts who the proposals are for. Every key is optional, each text has 200
characters at most, and a language is a code (`de`, `en`, `es`, `fr`, `it`, `pt`) or a name.

| Key | Default | Effect |
| --- | --- | --- |
| `owner` | older fixed texts | The block itself. Present but empty, the neutral defaults below apply. |
| `owner.role` | none | Your trade, in a few words. |
| `owner.core_stack` | the profile | What you do best: full marks in `fit`. |
| `owner.other_stack` | any | What you also accept, for half the marks. Without it, any other work whose result can be checked. |
| `owner.letter_language` | `posting` | Language of the letters: `posting` for the one of each job, or a fixed one. |
| `owner.languages` | none | Languages you work in, the preferred one first. A job that requires another is discarded. |
| `owner.max_hours_per_week` | none | A job that asks for more hours is discarded. Up to 168. |

### Sending and letters

| Key | Default | Effect |
| --- | --- | --- |
| `proposal.auto_send` | off with `config_version: 2`, on without it | In `live`, sends by itself the jobs that pass every rule. Only a literal `true` turns it on. |
| `proposal.auto_send_checks` | `false`; setup writes `true` | Before sending by itself on a portal other than Upwork, also checks the client, the proposals so far and your main experience: [what holds a job](operations.md#checks-on-the-other-portals). `true` or `false` only. Not for email. |
| `proposal.prepare_priority` | `false` | In `live`, prepares the preview of priority Upwork jobs, without sending. |
| `proposal.ai_line` | a sentence saying that AI tools were used | Last line of every letter. In a letter in a language that is not Spanish, English or the one of your line, the language model translates it; without a translation that mentions AI the letter has no such line, is not sent by itself and its card says so. A line of yours that does not mention AI is never translated for that reason. The letter can be sent by itself again when you add your configured line as it is. If you say it in your own words, the text stays as you wrote it, but Ronin does not know that it is the notice: you send that letter yourself. If you only delete the translated line, Ronin puts it back and tells you; if you write something else in its place, it does not. An answer to a client that has no text in that language is held the same way. A follow-up only shows the warning, because you always confirm it. |
| `proposal.allowed_links` | `[]` | Your own links that an Upwork letter may include. Contact channels are refused. |
| `email.allowed_links` | `[]` | Your own links that an application by email may include. |
| `email.follow_up_days` | `4` | Days without an answer before Ronin offers one follow-up, 1 or more. |
| `email.follow_up_window_days` | `3` | Extra days in which it is still offered, 0 or more. |
| `client_replies.enabled` | `true` | Tells you when a client answers, on portals that can read replies. |
| `client_replies.poll_minutes` | `30` | Minutes between checks, 1 or more. |
| `client_replies.max_rooms_per_tick` | `10` | Conversations read in each check, 1 or more. |
| `upwork.org_uid` | asked to Upwork | Upwork account to use, when you have several. |

### Language model: `llm:`

What to choose is explained in [setup.md](setup.md#language-model). Ronin has four steps:
`score` rates a job, `draft` writes the letter, `answer` answers you about a card, and
`research` looks something up on the web when you ask for it.

| Key | Default | Effect |
| --- | --- | --- |
| `llm` | the older keys below | The section. With it, the older keys are an error. |
| `llm.provider` | required | Main provider: a name declared in `llm.providers`. |
| `llm.model` | per step with `claude_cli` | Model of the main provider. Required with an `openai` provider, unless every step has its own. |
| `llm.providers.<name>.type` | required | `claude_cli` (the Claude command line) or `openai` (any compatible API). |
| `llm.providers.<name>.binary` | `claude_binary` | `claude_cli` only. Path of the program. |
| `llm.providers.<name>.base_url` | required | `openai` only. Without query, fragment or credentials. |
| `llm.providers.<name>.api_key_env` | required outside a local address | `openai` only. Name of the variable that holds the key, never the key. |
| `llm.providers.<name>.temperature` | not sent | `openai` only. From 0 to 2. Leave it unset with [Anthropic](setup.md#language-model). |
| `llm.providers.<name>.timeout_seconds` | `llm_timeout_seconds` | Seconds for each call. A local model needs more, such as 600. |
| `llm.providers.<name>.sources` | `[]` | Portals whose text it may receive. Required for every provider that is not the main one. |
| `llm.steps.<step>.provider` | `llm.provider` | Another provider for one step. A job from a portal outside its `sources` goes to the main one. |
| `llm.steps.<step>.model` | `llm.model` | Another model for one step. |
| `llm.steps.<step>.effort` | `medium` in score and research, `high` in draft and answer | `low`, `medium`, `high`, `xhigh` or `max`. Only `claude_cli` uses it. |
| `llm.fallback[].provider` | required | Provider to try, in order, when a step fails for any reason. It only gets jobs from its `sources`. `research` has no fallback. It also changes [which jobs wait](operations.md#jobs-without-a-score). |
| `llm.fallback[].model` | required | Its model. |

`research` needs a `claude_cli` provider; with any other, web lookups are off.

### Language model: older keys

Files written before `llm:` existed use these. They cannot be combined with it, except
`claude_binary` and the two timeouts.

| Key | Default | Effect |
| --- | --- | --- |
| `claude_binary` | `claude` | Path of the Claude command line. `RONIN_CLAUDE_BINARY` wins. |
| `llm_timeout_seconds` | `120` | Seconds for each call to a model. |
| `research_timeout_seconds` | `240` | Seconds for each web lookup. |
| `model` | `claude-opus-5-5` | Main model. When written, it also applies to the steps without their own. |
| `fallback_model` | `claude-sonnet-5-5` | Second attempt when the main model fails. |
| `steps.<step>.model` | `claude-sonnet-5-5` in score and research, `claude-opus-5-5` in draft and answer | Model of one step. |
| `steps.<step>.effort` | as in `llm.steps` | Effort of one step. |
| `llm_fallback[].name` | required | Compatible API to try after the Claude models. |
| `llm_fallback[].base_url` | required | Its address. |
| `llm_fallback[].model` | required | Its model. |
| `llm_fallback[].api_key_env` | required | Name of the variable that holds the key. |
| `llm_fallback[].sources` | required | Portals whose text it may receive. |
| `llm_fallback[].timeout_seconds` | `llm_timeout_seconds` | Seconds for each call. |

## searches.yaml

The commented example is [config/searches.yaml](../config/searches.yaml), and a full one for a
software freelancer is
[examples/searches/software.yaml](../examples/searches/software.yaml).

| Key | Default | Effect |
| --- | --- | --- |
| `defaults` | `{}` | Values for every entry of `searches` that does not set its own. |
| `searches` | `[]` | Saved searches, for portals that have them (Upwork). |
| `sources` | `{}` | One section for each of the other portals. |

A portal in `sources` is used only when its `enabled` is on. A portal with saved searches is
used when it has at least one, unless `sources.<portal>.enabled` is off, which switches any
portal off.

`enabled` accepts `true`/`false`, `yes`/`no`, `on`/`off`, `y`/`n` and `1`/`0`, with or without
quotes and in any case. Anything else leaves the portal off: the bot says so at every start and
in `/estado`, and `uv run ronin check` reports it as an error.

### Entries of `searches`

| Key | Default | Effect |
| --- | --- | --- |
| `portal` | `upwork` | Portal of the search. The keys below are Upwork's. |
| `name` | its position | Name shown in summaries. Keep it: the search remembers its turn by name. |
| `action` | `search` | `search`, or `smart_search` for what Upwork recommends to your profile. |
| `mode` | `best_match` | Only with `smart_search`: `best_match` or `most_recent`. |
| `lane` | none | `reputation` marks a search for the reputation lane of the rubric. |
| `pages` | `1` | Pages of results, up to 3. |
| `limit` | `10` | Results per page, up to 10. |
| `query` | none | Words to search. Not together with `title`. |
| `title` | none | Words to search in the title only. |
| `skills` | none | Up to 5 skills. |
| `sort` | Upwork's | `recency`, `relevance`... `relevance` cannot go with `title`, `skills`, `category` or `subcategory`. |
| `days_posted` | none | Only jobs of the last days. Not together with `from_date` or `to_date`. `best_match` ignores it. |
| `proposals_max` | none | Also skips, when reading results, the jobs with more proposals than this. |

Any other key goes to Upwork's search as it is: `job_type`, `rate_min`, `rate_max`,
`budget_min`, `budget_max`, `experience_level`, `duration`, `verified_payment_only`,
`client_hires_min`, `category`... `smart_search` accepts neither `query`, `title` nor
`skills`, and only passes on the filters it supports.

Upwork's searches have a local budget of 750 a day, of which Ronin uses 90 %. When they do not
all fit, some wait for a later turn. A search that finds nothing new waits twice as long each
time, up to 4 hours.

### Keys of every portal in `sources`

| Key | Default | Effect |
| --- | --- | --- |
| `enabled` | `false` | Uses the portal. The accepted values are above. |
| `max_new_per_run` | `15` | New jobs processed in each search. |
| `max_age_hours` | `filters.posted_within_hours` of the rubric | Discards older jobs. Boards that publish little need more. |

A portal installed from another package adds its own keys. One that sends uses `send_enabled`
(`false`), `send_per_day` (`2`) and `send_per_month` (`6`), unless it names others.

### Keys of each portal

| Key | Default | Effect |
| --- | --- | --- |
| `hn.threads` | `[hiring]` | Monthly threads to read: `hiring`, `freelancer`. |
| `hn.contract_only` | `true` | Only contract or freelance work. |
| `wwr.feeds` | three feeds of software development | RSS feeds to read. Setup writes the feed with every category, `https://weworkremotely.com/remote-jobs.rss`. In a file without the key, set it if you do anything else. |
| `wwr.contract_only` | `true` | Only contract or freelance work. |
| `himalayas.queries` | software terms | Words to search. Set it if you do anything else. |
| `jobicy.url` | the public feed | Address of the feed. |
| `jobicy.contract_only` | `true` | Only contract or freelance work. |
| `pythonorg.url` | the public feed | Address of the feed. The board only has Python jobs: setup warns you if you choose it and none of your answers mentions Python. |
| `pythonorg.contract_only` | `true` | Only contract or freelance work. |
| `workingnomads.url` | the public feed | Address of the feed. |
| `workingnomads.categories` | all | Categories to keep. |
| `workingnomads.contract_only` | `true` | Only contract or freelance work. |
| `workingnomads.max_per_company` | `2` | Jobs of one company in each search. |
| `contractsfinder.keywords` | all | Keeps the notices with any of these words or phrases in the title or the text. They match from the start of a word: `translat` finds "translation", and `art` finds "artist" but not "part". The notices are in English. Without it, services of every trade arrive. |
| `contractsfinder.max_value_gbp` | `50000` | Skips contracts of a larger total value, in pounds. `0` is no maximum. A notice without a value is kept. |
| `freelancer.queries` | software terms | Words to search. Set it if you do anything else. |
| `freelancer.limit` | `20` | Results per word. |
| `freelancer.min_fixed_usd` | `500` | Smallest fixed budget. |
| `freelancer.min_hourly_usd` | `45` | Smallest hourly rate. |
| `freelancer.max_bids` | `40` | Skips projects with more bids. |
| `freelancer.bids_enabled` | `false` | Lets Ronin send bids. Needs `FREELANCER_TOKEN` in `freelancer.env`: without it, `uv run ronin check` gives an error. |
| `freelancer.bids_per_day` | `2` | Bids a day. |
| `freelancer.bids_per_month` | `6` | Bids a month. |

## rubric.yaml

The shipped file is [config/rubric.yaml](../config/rubric.yaml); setup copies it with the
reputation lane off and the amounts adapted to your rates. "Default" is the value in the shipped
file. Amounts are in USD and may have cents.

Setup writes your lowest rate in `filters.hourly_rate_min` and `filters.fixed_rate_min`, your
smallest fixed price in `filters.fixed_budget_min` and the rate you propose in
`pricing.floor_hourly`. It scales three more: `scoring.rate.bands[].min` and
`scoring.client.low_rate.caps[].below` with your lowest rate, and
`pricing.small_fixed_budget_max` with the rate you propose. If you change your rates later,
change these too: nothing recalculates them.

The language model gives points for autonomy and fit, estimates the hours and says whether a
discard reason applies. The code calculates the rest from the numbers here.

### Filters and prices

| Key | Default | Effect |
| --- | --- | --- |
| `filters.hourly_rate_min` | `25` | Discards hourly jobs whose highest rate is lower. |
| `filters.fixed_budget_min` | `50` | Discards fixed-price jobs with a smaller budget. |
| `filters.fixed_rate_min` | `25` | Discards fixed-price jobs whose budget divided by the estimated hours is lower. |
| `filters.proposals_max` | `30` | Discards jobs that already have this many proposals. |
| `filters.auto_send_proposals_below` | `20` | From this many proposals on, nothing is sent by itself: the card stays for you. |
| `filters.posted_within_hours` | `24` (`48` if the key is missing) | Discards older jobs. |
| `filters.connects_max` | `20` | Discards Upwork jobs that cost more Connects. |
| `pricing.floor_hourly` | `45` | The least that is proposed per hour. Required. When rounding to whole dollars would go under it, the next whole dollar is proposed. |
| `pricing.small_job_hours_max` | `20` | A job with this many hours or fewer is small and may go under the floor. Required. |
| `pricing.small_fixed_budget_max` | `500` | The same for a fixed budget. Required. Setup scales it, but never below `filters.fixed_budget_min`: under that it never applies, and `ronin check` warns. |

### Scoring

| Key | Default | Effect |
| --- | --- | --- |
| `scoring.max_total` | `100` | Highest score. |
| `scoring.criteria.autonomy.max` | `30` | Points for work that can be done alone and delivered. Given by the model. |
| `scoring.criteria.fit.max` | `20` | Points for how well it matches you. Given by the model. |
| `scoring.criteria.rate.max` | `10` | Points for the pay. |
| `scoring.criteria.client.max` | `30` | Points for the client's record. |
| `scoring.criteria.competition.max` | `10` | Points for few proposals, a recent posting and a low cost. |
| `scoring.bonus.<name>.points` | `5` in `recurring` | Extra points. Add your own names. |
| `scoring.bonus.<name>.when` | recurring work | When the model gives them, in your words. |
| `scoring.discard_reasons` | five reasons | Reasons to discard a job, in your words, such as one against the portal's terms. The model applies them. |
| `scoring.rate.neutral` | `4` | Points when the pay is unknown. |
| `scoring.rate.bands[].min` | `50`, `35`, `25`, `0` | Hourly pay from which the band applies, highest first. Setup scales them. |
| `scoring.rate.bands[].points` | `10`, `7`, `4`, `0` | Its points. |
| `scoring.client.max` | `30` | Highest points of the client. |
| `scoring.client.no_history` | `6` | Points of a client without history. |
| `scoring.client.external` | `12` | Points on portals that do not show the client's record. |
| `scoring.client.feedback.weight` | `14` | Highest points for reviews. |
| `scoring.client.feedback.min_score` | `4.0` | Review average that gives no points. |
| `scoring.client.feedback.full_score` | `4.8` | Review average that gives them all. |
| `scoring.client.feedback.full_count` | `5` | Reviews needed to trust the average in full. |
| `scoring.client.bad.min_count` | `3` | Reviews from which a low average limits the client. |
| `scoring.client.bad.max_score` | `4.0` | Average under which it does. |
| `scoring.client.bad.cap` | `4` | Highest points of that client. |
| `scoring.client.low_rate.min_hours` | `100` | Paid hours from which the average pay counts. |
| `scoring.client.low_rate.caps[].below` | `15`, `25` | Average hourly pay under which the limit applies. Setup scales them. An empty `caps` turns it off. |
| `scoring.client.low_rate.caps[].cap` | `8`, `18` | Highest points of that client. |
| `scoring.client.signals.<name>.field` | three signals | Number of the client's record: hire rate, contracts, jobs with hires. |
| `scoring.client.signals.<name>.weight` | `8`, `4`, `4` | Highest points of the signal. |
| `scoring.client.signals.<name>.full` | `50`, `5`, `5` | Value that gives them all. |
| `scoring.competition.proposals.missing` | `3` | Points when the number of proposals is unknown. |
| `scoring.competition.proposals.bands[].max` | `4`, `9`, `14`, `19`, `29`, `null` | Up to this many proposals. `null` is the rest. |
| `scoring.competition.proposals.bands[].points` | `5` to `0` | Points of the band. |
| `scoring.competition.age.missing` | `2` | Points when the date is unknown. |
| `scoring.competition.age.bands[].max` | `2`, `8`, `24`, `null` | Up to this many hours since it was posted. |
| `scoring.competition.age.bands[].points` | `3` to `0` | Points of the band. |
| `scoring.competition.connects.missing` | `1` | Points when the cost is unknown. |
| `scoring.competition.connects.bands[].max` | `8`, `12`, `null` | Up to this many Connects. |
| `scoring.competition.connects.bands[].points` | `2` to `0` | Points of the band. |

If `scoring.rate`, `scoring.client` or `scoring.competition` are missing, or lack a key, the
shipped values are used. `scoring.criteria` is required.

### Decisions and limits

| Key | Default | Effect |
| --- | --- | --- |
| `scoring.decisions.card_min` | `60` | From this score you get a card. |
| `scoring.decisions.priority_min` | `75` | From this score it is a priority, and the only kind that can be sent by itself. |
| `scoring.decisions.digest_min` | `50` | From this score it is a line of the summary. Under it, it is only stored. |
| `scoring.decisions.auto_send_floors.client` | `18` | Client points needed to send by itself. |
| `scoring.decisions.auto_send_floors.fit` | `15` | Fit points needed to send by itself. |
| `scoring.decisions.auto_send_floors.autonomy` | `20` | Autonomy points needed to send by itself. |
| `limits.proposals_per_day` | `5` | Proposals a day on Upwork and by email. A portal that sends, such as Freelancer, is not stopped by it and has its own caps (`bids_per_day`, `bids_per_month`), but its sends count here and use up the day for the other two. |
| `limits.monthly_connects` | `120` | Connects a month. |
| `limits.stop_loss_proposals` | `15` | Proposals sent, on any portal or by email, after which sending pauses everywhere. The count starts again when Upwork reports an offer or a contract, or with `/reanudar`. A reply, an interview or `/resultado` do not restart it. Without Upwork only `/reanudar` does, so sending pauses every 15 proposals even if clients answer: send `/reanudar` or raise the number. |

### Reputation lane

Small jobs that would not get a card by score, taken on to earn the first reviews. It is only
for portals that show the client's record, and offers the client's highest rate or budget.
Without the block it is off.

| Key | Default | Effect |
| --- | --- | --- |
| `reputation.enabled` | `true` in the shipped file, `false` if missing or written by setup | Uses the lane. |
| `reputation.auto_send` | `false` | Lets its jobs be prepared and sent without you. |
| `reputation.until_hired` | `5` | The lane closes after this many hires. |
| `reputation.budget_min` | `50` | Smallest fixed budget. Not under `filters.fixed_budget_min`. |
| `reputation.budget_max` | `300` | Largest fixed budget. |
| `reputation.hours_max` | `10` | Most estimated hours. |
| `reputation.proposals_max` | `10` | Most proposals the job may already have. |
| `reputation.autonomy_min` | `24` | Autonomy points needed. |
| `reputation.fit_min` | `15` | Fit points needed. |
| `reputation.client_min_hires` | `1` | Earlier hires the client needs. |
| `reputation.per_week` | `3` | Proposals of the lane a week. |
| `reputation.connects_per_month` | `40` | Its share of `limits.monthly_connects`. |
| `reputation.cards_per_day` | `3` | Cards of the lane a day. |

## portfolio.yaml

Optional. Up to eight Upwork portfolio projects that a proposal may attach. Each line is the
numeric ID of the project, in quotes, and its title, up to 42 characters. Only you add them:
neither a job nor a letter can.

```yaml
"1234567890": Catalogue of a photo archive
```

## Environment variables

| Variable | Effect |
| --- | --- |
| `RONIN_CONFIG_DIR` | Config directory. Default `~/.config/ronin`. |
| `RONIN_DATA_DIR` | Data directory. Default `~/.local/share/ronin`. |
| `RONIN_CLAUDE_BINARY` | Path of the Claude command line. Wins over the files. |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `CLAUDE_CODE_OAUTH_TOKEN` | Win over `telegram.env` and `claude.env`. |
| the one named in `api_key_env` | Wins over `llm.env`. |
