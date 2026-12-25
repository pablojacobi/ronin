# Ronin

Private assistant for one freelancer: it searches for jobs, scores them, writes a draft and
leaves the sending to the owner in Telegram. This file is for AI assistants and contributors.
What Ronin is: [README.md](README.md). The code's comments are in Spanish.

## Set Ronin up for a new owner

Work in this order. Do not invent answers: a proposal states what the owner tells you here.

1. **Install.** `uv sync`, in the root of the repository.
2. **Look first.** If `~/.config/ronin/ronin.yaml` exists, this owner already has Ronin: do not
   run the setup again; go to step 6 and ask what they want to change. Setup never overwrites a
   file, so fix a wrong answer by editing the file.
3. **Ask.** `config/answers.example.yaml` has every question. Ask in the owner's language, a few
   at a time: language of the bot and time zone; trade, what they do best, what else they accept,
   languages, hours a week; lowest hourly rate and smallest fixed price, in USD; which portals
   (`uv run ronin portals`); words to search; name and facts about their work; which language
   model. For the facts, ask for true things that can be shown, and write them as given.
4. **Write the answers** in `answers.local.yaml`, which git ignores, and show it to the owner.
   Replace every value of the example: setup refuses its name, location and fact. No secrets in
   it: setup refuses them too.
5. **Run it:** `uv run ronin setup --answers answers.local.yaml`. It exits with 1 while secrets
   are missing: that is expected. Delete the answers file afterwards.
6. **Secrets.** Do not ask for them in the chat. Tell the owner which files to create and how to
   get each value ([docs/setup.md](docs/setup.md#secrets)), and let them write the files in
   their own editor, with mode 600. The other way is that they run `uv run ronin setup` in their
   own terminal: with the configuration written, it only asks for the missing secrets.
7. **Check:** `uv run ronin check --json`. Read `checks`, apply the `fix` of each `error`, and
   repeat until `ok` is `true`. Explain the warnings to the owner.
8. **Upwork**, if chosen: the owner runs `uv run ronin login upwork` and approves in the browser.
9. **Demo**, optional: [docs/setup.md](docs/setup.md#demo). It needs a second bot.
10. **Start:** `uv run ronin run`, or [as a service](docs/operations.md#run-as-a-service). Ask the
    owner to send `/estado` to the bot.

Leave `mode: dry_run` and `proposal.auto_send: false`. Only the owner decides to change them, and
only after seeing what each one does ([docs/operations.md](docs/operations.md#automatic-sending)).

## Secrets and private data

Never print, copy into the chat, log or commit:

- every `*.env`, `data.key` and `telegram_token` in the config directory;
- `upwork-oauth.json`, the database and the logs in the data directory;
- the owner's `profile.md`, `portfolio.yaml` and answers file;
- the directories that `uv run ronin backup` creates, which hold all of the above.

To know whether a secret exists, use `uv run ronin check`, which hides the values, not `cat`.

## Configuration

- The live files are in `RONIN_CONFIG_DIR` (default `~/.config/ronin`), not in `config/`, which
  only has examples. A change in the repository does not reach an installation.
- The data is in `RONIN_DATA_DIR` (default `~/.local/share/ronin`). The log is `logs/ronin.log`.
- Before editing a live file, copy it to `<file>.bak-YYYYMMDD-<label>` with mode 600, and run
  `uv run ronin check` afterwards.
- Every key: [docs/configuration.md](docs/configuration.md). A new key goes there in the same
  change: a test compares the page with the loader.
- A default that existing installations rely on does not change. Change the examples instead.

To try commands while developing, point both variables at empty temporary directories. Without
them a command loads the owner's real configuration.

## Add a portal

Follow [docs/portals.md](docs/portals.md) and start from
[examples/portals](examples/portals/README.md). Check the site's terms of use first and tell the
owner what they say. A portal lives in its own package. The contract is in
[docs/architecture.md](docs/architecture.md); test it with `contract_problems()`.

## Checks

Everything runs with fakes: no network, Upwork, Telegram, SMTP or real language model.

```sh
scripts/check.sh            # lint|tests|all (all by default)
```

The coverage of `ronin/`, with branches, has a minimum: `fail_under` in `pyproject.toml`. It only
goes up. `uv run pytest -q <file>` does not measure it. Docker is not part of the test cycle. The
CI runs the same script on Python 3.12 and 3.14 only while the repository is public; in a private
one, run it yourself.

`tests/test_personal_data.py` checks that the repository has no personal data or secrets. To make it
look for your own words too (name, user name, city, clients), write them in
`local/personal-words.txt`, one per line; lines with `#` are comments and upper or lower case makes
no difference. That file is outside git: do not commit it. If something appears, the test gives the
file, the line and the type of data, never the value; if the data is in the name of the file, it
gives only the folder.

## Rules

- Tokens, OAuth, `data.key`, a real `profile.md` and every `*.env` stay out of git.
- Logs and audit without tokens or the text of jobs and letters.
- Proposals invent nothing: only what is in `profile.md`. Do not claim adoption or usage figures
  for a product that was delivered or only measured in tests.
- A job without an application address is not sent by itself: the card stays, to copy.
- A send is never retried when its result is unknown.

## Only for changes to this repository

These two rules are for whoever contributes changes here. Setting up or running your own copy does
not need them.

- A deploy needs the owner's OK. After a merge, compare `config/` with the live files and add what
  is missing.
- Commits, PRs, issues and docs do not say which model or tool did the work. Naming a provider
  that the product uses is fine.
