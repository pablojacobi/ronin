# Setup

`uv run ronin setup` asks what it needs, writes the configuration and checks it. It only creates
files that are missing, so running it again never overwrites your changes.

```sh
uv sync
uv run ronin setup
```

You need Python 3.12 or newer, [uv](https://docs.astral.sh/uv/), a Telegram account and a
language model: a subscription, an API key or a local model.

## Where things live

| What | Default | Change it with |
| --- | --- | --- |
| Configuration and secrets | `~/.config/ronin` | `RONIN_CONFIG_DIR` |
| Database, logs, Upwork session | `~/.local/share/ronin` | `RONIN_DATA_DIR` |

New directories get mode 700 and new files mode 600, so only your user can read them. Those that
already exist keep their mode: [how to correct them](operations.md#update). The `config/` folder of the repository
only holds examples: editing it changes nothing in your installation.

## The questions

Press Enter to accept the default shown. Amounts are in US dollars, without thousands
separators. The last column is the key of the same question in the
[answers file](#answers-file).

| Question | Default | Key |
| --- | --- | --- |
| Language of the bot, `es` or `en` | `es` | `ui_language` |
| Time zone, as an IANA name such as `Europe/Lisbon` | the one of the machine | `timezone` |
| Language model provider | required | `llm.provider` |
| Address of the API | `http://localhost:11434/v1` with `local`; required with `api` | `llm.base_url` |
| Name of the variable that holds the key (`api` only) | `LLM_API_KEY` | `llm.api_key_env` |
| Model, with the name the provider uses | required, except with `claude` | `llm.model` |
| Model (`claude` only) | the recommended one for each step | `llm.claude_model` |
| Your trade | required | `owner.role` |
| What you do best | required | `owner.core_stack` |
| What you also accept | none | `owner.other_stack` |
| Languages you work in, the preferred one first | required | `owner.languages` |
| Most hours a week | no limit | `owner.max_hours_per_week` |
| Language of the letters: `posting` or a fixed one | `posting` | `owner.letter_language` |
| Lowest hourly rate you accept; jobs under it are discarded | required | `rates.hourly_min` |
| Lowest hourly rate you propose | the previous one | `rates.hourly_floor` |
| Smallest fixed-price job | required | `rates.fixed_min` |
| Portals to use | required | `portals` |
| Words to search | what you do best | `search.keywords` |
| Your name, as proposals sign it | required | `profile.name` |
| Where you are | none | `profile.location` |
| Facts about your work, one per line | required | `profile.facts` |

The facts matter most: a proposal can only state what is in `profile.md`. Write things that
are true and that you could show, and add more later by editing the file.

Then it asks for the [secrets](#secrets), hidden while you type, and finishes with
`uv run ronin check`.

## What it writes

| File | Content |
| --- | --- |
| `ronin.yaml` | Mode, language, zone, `owner:` and the language model. |
| `searches.yaml` | Your portals and words. For Upwork, one starter search per word; for We Work Remotely, the feed with every category. |
| `rubric.yaml` | The shipped rubric with your rates, the other amounts [scaled to them](configuration.md#rubricyaml) and the reputation lane off. |
| `profile.md` | Your name, location and facts. |
| `data.key` | Key that encrypts stored texts. If you lose it, they cannot be read. |

python.org only has Python jobs. If you choose it and none of your answers mentions Python, setup
warns you.

A new installation is careful by default: `mode: dry_run` sends nothing, and automatic
sending is off (`proposal.auto_send: false`). To send, change `mode` to `live`; every
proposal then waits for your tap on Confirm. With `auto_send: true` as well, Ronin sends
by itself the jobs that pass [every rule](operations.md#automatic-sending). Setup also writes
`proposal.auto_send_checks: true`, which makes the portals other than Upwork
[check more](operations.md#checks-on-the-other-portals) before that.

Every key is explained in [configuration.md](configuration.md).

## Answers file

For an unattended run, or when an assistant prepares the setup with you:

```sh
cp config/answers.example.yaml answers.local.yaml
# replace the values of the example with yours
uv run ronin setup --answers answers.local.yaml
```

Replace the example's values first. Setup refuses the file while the name, the location or the
fact of the example is still there, because a proposal would state them as yours.

It asks nothing and reports every mistake at once. It refuses secrets, unknown keys and keys
the chosen provider does not use. Afterwards create the secret files by hand: the command
lists the ones that are missing, and exits with 1 until they exist. Delete the answers file
when you finish, or keep it outside the repository.

## Secrets

Each secret goes in its own file of the config directory, with one `NAME=value` line per
variable and mode 600 (`chmod 600 <file>`). Never put them in `ronin.yaml`, in the answers
file or in the repository.

| File | Variables | Needed | How to get it |
| --- | --- | --- | --- |
| `telegram.env` | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | always | Below. |
| `claude.env` | `CLAUDE_CODE_OAUTH_TOKEN` | with the `claude` provider | Run `claude setup-token` ([documentation](https://code.claude.com/docs/en/authentication)). |
| `llm.env` | the variable of the provider | with any API | [Language model](#language-model). |
| `freelancer.env` | `FREELANCER_TOKEN` | only to send bids | [Developer settings](https://accounts.freelancer.com/settings/develop) of Freelancer. |
| `smtp.env` | `SMTP_HOST`, `SMTP_PORT` (587), `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` | only to apply by email | Your mail provider. Use an app password, not the one of your account. See [Email](#email). |
| `<portal>.env` | the ones it declares | depends on the portal | `uv run ronin portals` lists them. |

Two more are not typed by you: `data.key`, created by setup, and `upwork-oauth.json` in the
data directory, created by the [Upwork login](#upwork). Setup does not ask for `smtp.env`.

**Telegram.** Open a chat with [@BotFather](https://t.me/BotFather), send `/newbot`, choose a
name and copy the token. Then send any message to your new bot: setup finds your chat id with
it and asks you to confirm. Ronin only answers that chat.

### Your chat id

The easy way is `uv run ronin setup`: in an existing installation it only asks for what is missing.
By hand, with the bot stopped:

1. Send any message to your bot from your account.
2. Open `https://api.telegram.org/bot<token>/getUpdates` in your browser, with your token in place
   of `<token>`.
3. Your chat id is the number in `"chat":{"id":...}`. If `result` is empty, send another message and
   reload.

That address contains the token, and whoever has the token controls the bot: do not share it, and
remove it from the history of the browser.

### Email

Ronin connects without encryption and changes to TLS with STARTTLS, usually on port 587. Port 465,
which starts encrypted, is not supported.

It checks the certificate of the server and its name, so `SMTP_HOST` has to be the name in the
certificate, not another name for it. A self-signed certificate is accepted only when `SMTP_HOST` is
`localhost` or a loopback address such as `127.0.0.1`, as with a mail bridge on the same machine.

From Docker, a bridge on the host is not a loopback address, so its certificate is checked. For
that, or for a server with a private authority, make one PEM file with the public authorities and
the private one, and give its path in the environment variable `SSL_CERT_FILE`. Keep the public
ones in it: other connections may use the same file. The name still has to match the certificate.

## Language model

| Provider | Variable | Where to get the key |
| --- | --- | --- |
| `claude` | `CLAUDE_CODE_OAUTH_TOKEN` | A Claude subscription and its [command line](https://code.claude.com/docs/en/setup) installed. |
| `anthropic` | `ANTHROPIC_API_KEY` | <https://platform.claude.com/settings/keys> |
| `openai` | `OPENAI_API_KEY` | <https://platform.openai.com/api-keys> |
| `openrouter` | `OPENROUTER_API_KEY` | <https://openrouter.ai/settings/keys> |
| `gemini` | `GEMINI_API_KEY` | <https://aistudio.google.com/apikey> |
| `local` | none | A server on your machine, such as [Ollama](https://ollama.com). |
| `api` | the one you name | Any other API compatible with OpenAI. |

The provider receives the text of the jobs and your profile. With `local` they stay on your
machine. Looking something up on the web from a card only works with `claude`.

`claude` and `anthropic` are two ways to the same models: the first uses your subscription through
its command line, the second a key that is billed by use and needs nothing installed.

Setup writes the `llm:` section of `ronin.yaml`. By hand, it is one of these three.

Claude subscription through its command line:

```yaml
llm:
  provider: claude
  providers:
    claude:
      type: claude_cli
      binary: claude
```

An API compatible with OpenAI. `api_key_env` is the name of the variable, never the key:

```yaml
llm:
  provider: api
  model: <model>
  providers:
    api:
      type: openai
      base_url: https://api.openai.com/v1
      api_key_env: OPENAI_API_KEY
```

With an Anthropic key it is the same block, with `base_url: https://api.anthropic.com/v1` and
`api_key_env: ANTHROPIC_API_KEY`. Anthropic describes
[that address](https://platform.claude.com/docs/en/api/openai-sdk) as mainly for testing and
comparing models. Leave `temperature` unset there. Ronin does not send `response_format` to it: the
prompt asks for the JSON, and an answer that cannot be used is an error of that job.

A local model:

```yaml
llm:
  provider: local
  model: <model>
  providers:
    local:
      type: openai
      base_url: http://localhost:11434/v1
      timeout_seconds: 600
```

You can use another model for each step and add fallbacks:
[configuration.md](configuration.md#language-model-llm).

## Portals

```sh
uv run ronin portals
```

It lists every portal, what it can do, its keys and its secrets. Most need no account.

### Upwork

Upwork needs a session. Log in once from a machine with a browser:

```sh
uv run ronin login upwork
```

It opens the browser, or prints a link to open, and you approve the access there. Upwork answers
to port 48765 of the same machine; for a server without a browser, forward it first with
`ssh -L 48765:127.0.0.1:48765 <server>` and open the link on your computer. The session is saved
in the data directory. When it expires, [log in again](operations.md#expired-sessions).

### Freelancer

Searching needs no account. To send bids you need all of this:

1. `FREELANCER_TOKEN` in `freelancer.env`, with mode 600. Create it in the
   [developer settings](https://accounts.freelancer.com/settings/develop).
2. `bids_enabled: true` in `searches.yaml`, next to `enabled: true`:

   ```yaml
   sources:
     freelancer:
       enabled: true
       bids_enabled: true
   ```

3. `mode: live` in `ronin.yaml`.

With `bids_enabled: true` and no token, `uv run ronin check` gives an error.

Restart Ronin afterwards. The caps are `bids_per_day` and `bids_per_month`:
[configuration.md](configuration.md#searchesyaml).

## Check

```sh
uv run ronin check
uv run ronin check --json
```

Before the first setup, `check` and every other command that needs the configuration print one line
that asks you to run `uv run ronin setup`, and exit with 1. Only `portals`, `init-key`, `login` and
`upwork-login` go on, besides `setup` and `demo`. `check --json` still answers in JSON, with one
error.

After the setup, `check` reads the files,
runs `<claude> --version` if you use that provider, and uses no network. Each problem comes with
how to fix it. It exits with 0 when nothing is wrong; warnings do not count. The JSON has this
shape, with `status` as `ok`, `warning`, `error` or `skipped`:

```json
{"ok": false, "checks": [{"name": "telegram", "status": "error", "message": "...", "fix": "..."}]}
```

## Demo

The demo shows the whole path, from the card to the confirmation, with invented jobs. Portals,
model and mail are fake; only Telegram is real, so it needs a bot. Use a separate one.

```sh
uv run ronin demo
```

The first run creates its own directories (`~/.config/ronin-demo` and
`~/.local/share/ronin-demo`) and stops because the token is missing. Then:

1. Create a second bot with @BotFather and save its token, alone, in
   `~/.config/ronin-demo/telegram_token`, with mode 600.
2. Set `telegram_chat_id` in `~/.config/ronin-demo/ronin.yaml` to [your chat id](#your-chat-id).
   With the example number still there, the demo does not start and says so.
3. Send any message to the bot and run the command again.

The cards of the demo are always in English. Its jobs are of several trades when its `ronin.yaml` has an `owner:`
block or `ui_language: en`; otherwise they are software jobs.

Tap Prepare, Edit and Confirm on the cards; `/demo` creates them again. It refuses to use the
directories of a real installation.

## Start

```sh
uv run ronin run
```

Leave it open and send `/estado` to the bot. To keep it running, see
[operations.md](operations.md#run-as-a-service).

## Docker

Optional. The image runs `ronin run` and reads the configuration without being able to change
it, so do the setup on the host first:

```sh
uv run ronin setup
cp .env.example .env
docker compose run --rm --entrypoint ronin ronin check
docker compose up -d --build
```

In `.env`, set `RONIN_UID` and `RONIN_GID` to your user (`id -u`, `id -g`): the files have mode
600 and nobody else can read them. `CLAUDE_BINARY` is only needed with the `claude` provider: the
absolute path of a Linux build of the command line, which is mounted into the container. A
`local` model or a [mail bridge](#email) on the host is not `localhost` from inside the container. Set `timezone` in
`ronin.yaml`, because the container is usually in UTC.
