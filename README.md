# Ronin

Ronin is a private assistant for one freelancer. It reads job boards, discards what does not
suit you, scores the rest, writes a draft proposal and shows it to you in Telegram. You decide
what is sent.

It runs on your own machine, with your accounts and your language model. There is no Ronin
service, and nobody else sees your data except the providers you choose.

## What it does

- Searches the portals you turn on, at the hours you set.
- Scores each job with rules you can read and change, and says why.
- Writes a letter that only states facts from your profile.
- Sends a proposal, a bid or an email after you confirm its preview, where that is possible.
- Tells you when an Upwork client answers, and reports what works.

## What it does not do

- It never applies unless your rules allow it. A new installation sends nothing: you first
  change `mode` to `live`, and even then each proposal needs your tap. Sending by itself is a
  separate switch, off by default, with [limits and conditions](docs/operations.md#automatic-sending).
- It never sends twice. If it cannot know whether something was sent, it tells you and does not
  retry.
- It does not answer clients, accept offers or fill in forms on company sites.
- It does not go around captchas, logins or limits.

## Who it is for

Freelancers of any trade who are comfortable with a terminal, or who have an AI assistant that
is: open the repository with it and say "set up Ronin for me". [AGENTS.md](AGENTS.md) tells it
how. Each installation serves one person.

## What you need

- macOS or Linux, Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).
- A Telegram account.
- A language model: a Claude subscription, an API key (Anthropic, OpenAI, OpenRouter, Gemini or
  any compatible one) or a local model.
- Optional: an Upwork or Freelancer account, and a mail account to apply by email.

## Quick start

1. Get the code and install it:

   ```sh
   git clone https://github.com/pablojacobi/ronin.git ronin
   cd ronin
   uv sync
   ```

2. Create a Telegram bot: open [@BotFather](https://t.me/BotFather), send `/newbot` and copy the
   token. Then send any message to your new bot.

3. Answer the questions. It asks about your trade, rates, portals, model and secrets, and writes
   the configuration in `~/.config/ronin`:

   ```sh
   uv run ronin setup
   ```

   It finds your chat id and saves it in `~/.config/ronin/telegram.env`. You can also
   [look it up by hand](docs/setup.md#your-chat-id).

4. Check it. Each problem comes with how to fix it; repeat until it reports none:

   ```sh
   uv run ronin check
   ```

5. If you chose Upwork, log in:

   ```sh
   uv run ronin login upwork
   ```

6. Start it, and send `/estado` to your bot:

   ```sh
   uv run ronin run
   ```

   `/buscar` searches now. You are in `dry_run`: everything works except sending. Ctrl+C stops it.

7. When you like what you see, set `mode: live` in `~/.config/ronin/ronin.yaml` and restart. To
   bid on Freelancer you also need your token in `freelancer.env` and `bids_enabled: true` under
   `freelancer` in `searches.yaml`: [Freelancer](docs/setup.md#freelancer).

### Try the demo

The demo walks through the cards with invented jobs. Portals, model and mail are fake; Telegram
is real, so it needs a bot of its own.

```sh
uv run ronin demo
```

The first run creates `~/.config/ronin-demo` and stops, because it has no bot yet. Save the token
of a second bot, alone, in `~/.config/ronin-demo/telegram_token`, run
`chmod 600 ~/.config/ronin-demo/telegram_token`, put your [numeric chat id](docs/setup.md#your-chat-id) in
`telegram_chat_id` in the `ronin.yaml` beside it, send any message to that bot and run the command
again. Then send it `/demo`.

## Portals

| Portal | Name | Finds jobs | Applies |
| --- | --- | --- | --- |
| Upwork | `upwork` | your saved searches, any words, invitations, links | from Telegram, with a login |
| Freelancer.com | `freelancer` | by the words you configure | from Telegram, with a token; off by default |
| Hacker News | `hn` | monthly hiring threads | by email, or you on the site |
| We Work Remotely | `wwr` | by category | by email, or you on the site |
| python.org Jobs | `pythonorg` | all; Python only | by email, or you on the site |
| Himalayas | `himalayas` | by the words you configure | you, on the site |
| Jobicy | `jobicy` | all contract work | you, on the site |
| Working Nomads | `workingnomads` | by category | you, on the site |
| Contracts Finder | `contractsfinder` | small public contracts of any trade, or by word; United Kingdom | you, on the site |

`/buscar <words>` searches those words on Upwork only. Freelancer and Himalayas always search the
words in `searches.yaml`, and the others read their whole list or the part you choose.

`uv run ronin portals` shows the state of each one. To add yours, write
[one Python file](docs/portals.md). You are responsible for using each site within its terms.

## Where to go next

| Page | Content |
| --- | --- |
| [docs/setup.md](docs/setup.md) | Every question, unattended setup, secrets, models, Docker. |
| [docs/configuration.md](docs/configuration.md) | Every key, with its default and effect. |
| [docs/operations.md](docs/operations.md) | Running it as a service, messages, backups, updates, uninstalling. |
| [docs/portals.md](docs/portals.md) | Write a portal. |
| [docs/architecture.md](docs/architecture.md) | How portals and the core fit together. |
| [GUIDE.es.md](GUIDE.es.md) | Guía corta en español. |
| [AGENTS.md](AGENTS.md) | Instructions for AI assistants and contributors. |

## Development

```sh
scripts/check.sh
```

It runs the linter and the tests, all with fakes: no network and no accounts. The minimum
coverage is in `pyproject.toml`.

## License

[MIT](LICENSE).
