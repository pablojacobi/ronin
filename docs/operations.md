# Operations

How to keep Ronin running, what its messages mean and what to do about them. The bot speaks
Spanish or English, according to `ui_language`; its command names are the same in both.

## Bot commands

| Command | What it does |
| --- | --- |
| `/estado` | Mode, proposals sent today and by which way, whether email is configured, new jobs and cards of the last 24 hours, whether sending is paused, and portals that did not load or have an `enabled` it cannot read. With Upwork, also its searches and the Connects of the month, and the reputation lane if it is on. It does not show `limits` or the portals in use: see `rubric.yaml` and `searches.yaml`. |
| `/buscar` | Searches now. With words after it, searches them on the portals that accept free text: of the included ones, only Upwork. The others search what you configured. |
| `/hn`, `/wwr`, `/himalayas`, `/jobicy`, `/pythonorg`, `/workingnomads`, `/freelancer`, `/contractsfinder` | Searches one portal now. It ignores words after it: it says where they are configured, in `searches.yaml`, and searches anyway. |
| `/pausa`, `/reanudar` | Stops sending, follow-ups included, and allows it again. Searches go on. `/pausa` takes effect at once, even while something is being sent: that send can no longer be stopped, and the answer says so, but nothing goes out after it. |
| `/resultado <id> <result>` | Records what happened to a proposal. As a reply to a card, without the id. |
| `/reporte [days]` | Response, interview and hire rates. It also arrives on Mondays at 09:00. |
| `/nota <text>` | Saves a note about Ronin itself. `uv run ronin notas` prints them. |
| `/help` | The list, the same in both languages, with the portals you use. |

The results are `viewed`, `replied`, `interview`, `offer`, `hired`, `declined` and
`no_response`, or their names in Spanish. A result never goes back. A proposal without an
answer becomes `no_response` after 14 days.

When Ronin could not know whether a proposal was sent, look at the site or at your Sent folder and
close it with `/resultado <id> sent` or `/resultado <id> not_sent` (`enviado`, `no_enviado`). It only
records what you saw and sends nothing. These two work only for a send in doubt, and until you give
one of them the other results are refused. An uncertain send counts towards the limits only on the
day of the attempt.

On Upwork, Ronin also looks for it in your list of proposals: when it starts, if the send was cut
halfway, and in the daily maintenance, up to five sends a day, taking turns if there are more. If it
is there, it is recorded as sent on the day of the attempt and you are told. If it is not, that does
not prove that it was not sent, so Ronin never records it as not sent: only you can. When it starts,
Ronin tells you that it did not find it; in the daily maintenance it says nothing, except once after
3 days. Once you answer, it stops looking and does not ask again. This only reads: it never sends or
prepares anything. On the other portals and by email only you can settle it.

After `not_sent` the job is `failed`, and the answer says what you can do. Only an email that failed
while Ronin was running can be prepared again, with the Prepare button of its card. The rest, such
as an Upwork proposal, a bid or an email cut by a restart, you send by hand.

You can also:

- Send an Upwork link, or paste the text of any job, to have it scored and get a letter.
- Reply to a card in your own words: ask about the score, or for another letter, amount or
  milestones. A change needs your tap on "Use this version", and a preview made earlier stops
  being valid.
- Tap "Search: ..." when an answer offers it. Only that query goes to the web, without the job
  or your profile, and never to upwork.com. It needs the `claude` provider.

In the terminal, `uv run ronin status`, `uv run ronin reporte`, `uv run ronin notas` and
`uv run ronin borradores` show the state, the report, the notes and the rejected drafts.
`uv run ronin maintenance` runs the daily cleanup by hand and may write to you on Telegram.

## How a proposal is sent

1. A search finds a job. The rubric discards it, or the model and the code score it.
2. With enough score you get a card with the letter. In the summary of the search you see the
   rest.
3. **Prepare** builds the preview: exactly what will be sent, and what it costs.
4. **Edit** changes it, and then it has to be prepared again. **Confirm** sends it, once.

Without an application address or a portal that can send, the last step gives you the text to
paste on the site. Ronin never opens the company's link. For a fixed price on Upwork you choose
to be paid by milestones or by project. If Upwork asks you to accept terms, such as Dispute
Assistance, they are shown in full and the button says "I understand and confirm".

Invitations from Upwork clients always get a card, whatever their score, and are never answered
by Ronin: you do it on Upwork. If one [could not be scored](#jobs-without-a-score), you get its
title and link. When a client writes, you get the message and a draft; the answer is also yours to
send.

By email, Ronin reads the address in the text of the job, also when it is disguised, and sends
one plain text message without attachments. If it says that the email was not sent, nothing was
handed over: fix the cause and tap Prepare to try again. It never tries again by itself. After
some days without an answer it offers one
follow-up, which you confirm or cancel.

### Automatic sending

Off in installations made with `uv run ronin setup`. With `mode: live` and
`proposal.auto_send: true`, a job is sent without your tap only when all of this is true, on any portal:

- its score reaches `scoring.decisions.priority_min`, and fit and autonomy reach
  `auto_send_floors`;
- the bot is not paused and no [limit](configuration.md#decisions-and-limits) of that way of
  sending has been reached;
- no contact data had to be removed from the letter, and the portal gave data that can be used;
- the letter has the line saying that you use AI, as configured or translated by the program
  ([`proposal.ai_line`](configuration.md)), and no answer to the client was left out for lack of a
  text in its language;
- there is a way to send: Upwork without another preview waiting, an application address that
  Ronin has not written to in the last 30 days, or a portal with sending turned on.

On Upwork it also checks that:

- the client points reach their floor;
- the job is still open just before sending, the client has not already hired for it, and it does
  not have many proposals;
- your profile covers the main experience it asks for, and the letter answers the phrases and
  details it requests.

**By email, automatic sending checks less:** none of the Upwork list is looked at. It can write to
a job that already has many proposals or somebody hired, or that asks for a detail the letter
lacks. If that matters to you, leave it off and confirm each one. The other portals check the same
little unless you turn on the key below.

#### Checks on the other portals

With `proposal.auto_send_checks: true`, Freelancer and the portals you install also go through
these checks before sending by itself. `uv run ronin setup` writes it in new installations;
without the key it is off, and `uv run ronin check` warns if a portal sends by itself unchecked.
It never applies to email, because those postings do not carry the data.

| Check | Holds the job when | If the portal does not say |
| --- | --- | --- |
| Proposals so far | they reach `filters.auto_send_proposals_below`, or might (“Less than 50”) | Holds: it may be crowded. |
| Client with history (a count above 0) | its points, counted as on Upwork, are under the `client` floor | The next row decides. |
| Client without history | the payment is not verified | Holds: nothing else vouches for the client. |
| Already hired | the openings are filled, or somebody was hired and the openings are unknown | Goes on, as on Upwork: most sites never say it. If what it says cannot be read, holds. |
| Main experience, opening phrase and requested details | your profile or the letter may lack them | They come from the posting; without an answer about the main experience, holds. |

A held job is not lost: its card arrives with its button and the reason. When the reason is that the
portal did not give a datum, the card says so and how to stop requiring it, which does not mean that
the job would then go out. A `client` floor of 0 skips the client.

Outside Upwork the job is not read again before sending, so the proposal count is the one from the
search.

**Not seen yet with real answers from Freelancer.** It was only tested with invented ones. If the site
does not say whether the payment is verified, every job will wait for your tap.

A portal you install can declare that it gives all the Upwork data: see
[A portal that sends](portals.md#a-portal-that-sends).

#### When it does not send

Otherwise the card waits for you. When Upwork asks for its terms, automatic sending accepts them
and says so in the message. `/pausa` stops it at once, except for a send already under way.

A `ronin.yaml` from before `config_version: 2` that says nothing about `proposal.auto_send`
sends automatically in `live`. `uv run ronin check` warns about it; write the key to decide.

## Safety guarantees

- In `dry_run` nothing leaves: no proposal is confirmed and no mail connection is opened.
- One job, one proposal. Before sending, the job is marked in the database with a unique key.
- A send is never repeated by itself. `failed` means that nothing was sent; an email that failed
  can be prepared again by hand. If the result is not known, it is stored as `send_unknown` and
  never retried.
- Email goes only over an encrypted connection to a server whose
  [certificate is checked](setup.md#email).
- On Upwork, Ronin can only call the actions of a fixed list. It never boosts, attaches files or
  accepts offers. Only you choose the projects of `portfolio.yaml`, and automatic proposals carry
  none.
- Letters state only what is in `profile.md`. Emails, phones and links that you did not allow
  are taken out or block the draft.
- The bot only answers the configured chat.
- The text of jobs and conversations is stored encrypted, and [deleted](#what-is-deleted) in the
  first daily cleanup after it is 24 hours old; rejected drafts, after 30 days. The title, the
  skills and other data of the job are not encrypted.
- Logs hold events, never the text of jobs, letters or messages, nor secrets.
- Missing data never discards a job by itself. Upwork does not tell whether the client's payment
  is verified, and the card says so.

States of a job: `new → scored → carded → preview_ready → sending → sent | send_unknown | failed`.

### What is deleted

A cleanup runs every day at 03:00, in your time zone, if Ronin is running at that time. For every
job more than 24 hours old it deletes the title, the text, the conversation about the card, the
content of the preview and most of the other data of the posting. So a job can stay for about 48
hours, or longer if Ronin is off at 03:00: starting it later does not run the cleanup, but
`uv run ronin maintenance` does.

One title can stay longer: the one of a job that still [waits for its score](#jobs-without-a-score)
and that you have not been told about, because that message gives it. It goes in the cleanup in
which you are told, or when 24 hours pass without a new try.

Until then, the text of the job and the conversation are encrypted with `data.key`. The title, the
skills, the country and history of the client, the budget and the proposals so far are not: whoever
can read the database can read them.

It keeps what is yours or avoids a repetition:

- ids, state, scores, decisions and results;
- the link of the job, the address to apply to, why it was discarded, and the notes on its risks
  and autonomy;
- your letter, whether its AI line or an answer is missing, the subject of the email, the duration
  and the portfolio project you proposed;
- the follow-up: its text, dates and attempts;
- which client messages you were already told about, and which jobs were invitations.

After it, a card answers without the text of the job. An email whose subject was not kept, from an
older version, is not sent: send it by hand.

## Run as a service

`uv run ronin run` stays in the foreground. Any supervisor can keep it alive; run only one copy
for each bot. On Linux with systemd, write `~/.config/systemd/user/ronin.service` with the path
of your clone:

```ini
[Unit]
Description=Ronin
After=network-online.target

[Service]
WorkingDirectory=/path/to/ronin
ExecStart=/path/to/ronin/.venv/bin/ronin run
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now ronin
loginctl enable-linger
```

The last command keeps it running when you log out. A service has a short `PATH`: with the
`claude` provider, write the absolute path of the program in `binary`. Set `Environment=` lines
if you use other directories. On macOS, the same command works from a launchd agent.

### Docker

The first start is in [setup.md](setup.md#docker). After that:

```sh
docker compose logs -f
docker compose stop
docker compose up -d --build
docker compose down
```

The container restarts by itself, uses at most 512 MB and mounts the configuration read-only.
Commands that write in it, such as `uv run ronin setup` and `uv run ronin init-key`, run on the
host. To run another one inside: `docker compose run --rm --entrypoint ronin ronin status`.
Removing the container does not delete the configuration or the data, which stay on the host.

## Stop and uninstall

To stop it, press Ctrl+C in its terminal, run `systemctl --user stop ronin` if it is a service, or
`docker compose stop`. `/pausa` only stops sending. Nothing is lost: start it again when you want.

To remove it completely:

1. Stop it and remove the service: `systemctl --user disable --now ronin` and delete
   `~/.config/systemd/user/ronin.service`, unload your launchd agent, or run
   `docker compose down --rmi local`.
2. In Telegram, send `/deletebot` to @BotFather and choose your bot. Do the same with the one of
   the demo.
3. Withdraw the accesses. Deleting the files does not cancel them:
   - Upwork: in the settings of your account, remove the access of the application named Ronin;
   - Freelancer: delete the token in the
     [developer settings](https://accounts.freelancer.com/settings/develop);
   - the key of the language model and the app password of your mail, where you created them.
4. Delete the directories. This cannot be undone, and it includes your profile and the record of
   what you already sent; without it, a new installation can offer the same jobs again:
   - `~/.config/ronin` and `~/.local/share/ronin`, or the ones in `RONIN_CONFIG_DIR` and
     `RONIN_DATA_DIR`;
   - `~/.config/ronin-demo` and `~/.local/share/ronin-demo`, if you tried the demo;
   - your [backups](#backups), which hold the same secrets;
   - the clone of the repository.

## Logs

`<data directory>/logs/ronin.log`, one file a day, kept for 14 days. It survives the container;
`docker compose logs` does not. When a message says "check the logs", look there for the type of
the error.

## Backups

```sh
uv run ronin backup
```

It leaves a new directory `ronin-backup-YYYYMMDD-HHMMSS` in your home directory, or in the one you
write after the command, which has to exist. Ronin can keep running: the command only reads, and
the bot can write to its database between one small batch and the next. If Ronin uses other
directories, run it with the same `RONIN_CONFIG_DIR` and `RONIN_DATA_DIR`: they may be set in the
service and not in your terminal.

| In the backup | From |
| --- | --- |
| `config/` | the configuration directory, with your secrets |
| `data/` | the data directory: the database, the Upwork session and any other file |

- **It holds your secrets.** Only your user can read it, so the command refuses a directory inside a
  git repository or inside Ronin's own directories. Some external disks do not keep permissions:
  there, anyone with the disk can read it.
- **Left out:** the logs, and the `-wal`, `-shm` and `-journal` files of the database, whose content
  is already in the copy. A link is replaced by the file it points to. Links to directories, broken
  links and special files are not copied, and the command lists them.
- **The database is checked** after copying it. Other SQLite files, which a portal you installed may
  keep, are copied as they are, without a check.
- **If the backup fails**, it removes what it had copied. A directory that ends in `.partial` was cut
  by a power failure, a closed terminal or a `kill`: delete it.
- **Do not suspend it** with Ctrl+Z: it can block the bot's database until it goes on.
- **Nothing is deleted for you.** Old backups stay until you remove them. They also keep the text of
  jobs that Ronin [has already deleted](#what-is-deleted).

Without `data.key`, the encrypted texts of the database cannot be read; everything else can.

### Backup with Docker

On Linux, run `uv run ronin backup` on the host, as above. If the host has no `uv`, or on macOS, where
the host and the container do not see each other's database locks, run it in a container. Its home
directory is lost when it ends, so mount a directory of the host:

```sh
mkdir -p -m 700 ~/ronin-backups
docker compose run --rm -v ~/ronin-backups:/backup --entrypoint ronin ronin backup /backup
```

The command prints a path that starts with `/backup/`, which is `~/ronin-backups` on the host. If your directories
are not the default ones, set `RONIN_CONFIG_DIR` and `RONIN_DATA_DIR` as you do to start it.

### Go back to a backup

There is no command for this, because each case puts back different files. Always stop Ronin first,
and [make another backup](#backups) of what you have now, if it can still be read.

The examples use the default directories. Write the name of your backup instead of
`ronin-backup-YYYYMMDD-HHMMSS`.

**Undo a change of the configuration.** Put back only the files you changed, for example:

```sh
cp -p ~/ronin-backup-YYYYMMDD-HHMMSS/config/rubric.yaml ~/.config/ronin/
```

Leave the data directory alone: with an older database, Ronin forgets what it sent since the backup.
Do not replace `data.key` either: the texts saved with another key could no longer be read.

**Move to a new computer.** Stop Ronin on the old one for good, and only then make the backup, so that
it has everything. Two copies with the same bot and the same accounts can apply twice. On the new
computer, install the code (`git clone` and `uv sync`), do not run the setup, and put back both
directories:

```sh
mkdir -p ~/.config ~/.local/share
cp -Rp ~/ronin-backup-YYYYMMDD-HHMMSS/config ~/.config/ronin
cp -Rp ~/ronin-backup-YYYYMMDD-HHMMSS/data ~/.local/share/ronin
rm -f ~/.local/share/ronin/upwork-oauth.json
```

The two destinations must not exist yet: otherwise `cp` puts the copy inside them. The last line
removes the Upwork session, which [changes each time it is renewed](#go-back-to-the-previous-version);
run `uv run ronin login upwork` if you use Upwork. Correct the paths in `ronin.yaml` that are different
on this computer, such as `binary`, install your [portals](portals.md#install-it) again, and run
`uv run ronin check` before you start.

**A broken disk or a lost database.** Put back the same files as for a new computer. If only the data
was lost, put back only `data/`, also without `upwork-oauth.json`. Ronin does not know what happened
after the backup, so before you start it:

1. Set `mode: dry_run` and, under `proposal`, `auto_send: false` in `ronin.yaml`. Nothing is sent
   while you look.
2. Expect jobs you already answered to be offered again. Look at your proposals on Upwork and
   Freelancer, and at your Sent folder, before you confirm one or a follow-up. The daily and monthly
   counts do not include what was sent since the backup either.
3. Run `uv run ronin login upwork` if you use Upwork, and `uv run ronin check`.
4. Do not use the cards from after the backup, nor their ids with `/resultado`: they can now point
   at another job.
5. When you have gone through the jobs of those days, put back the `mode` and `auto_send` you had.

## Update

If you already have Ronin, this is all you need:

1. Make a [backup](#backups) and stop Ronin. If your version does not have the command yet
   (`invalid choice: 'backup'`), stop Ronin first and copy both directories:

   ```sh
   cp -Rp ~/.config/ronin ~/ronin-backup-config
   cp -Rp ~/.local/share/ronin ~/ronin-backup-data
   ```

   Note the commit you are on, in case you want to
   [go back](#go-back-to-the-previous-version): `git rev-parse HEAD`.
2. Update the code:

   ```sh
   git pull
   uv sync
   ```

3. Compare your files with the examples in `config/` and copy what you want. An update never
   touches your configuration, and new keys have defaults. Running `uv run ronin setup` again only
   adds files that are missing, and does not adapt an existing `rubric.yaml` or `searches.yaml`.
4. Run `uv run ronin check`, fix what it reports and start again.

What changes the first time, in an installation from before these checks existed:

- **Email.** The certificate of the mail server is now checked. If `SMTP_HOST` is not a name
  in that certificate, or the certificate is self-signed, sending fails until you
  [fix it](setup.md#email). Nothing changes with `localhost`.
- **Portals.** An `enabled` that is not [understood](configuration.md#searchesyaml) leaves the portal
  off, and the bot tells you at each start.
- **Follow-ups.** One that was already due at the first start is not offered if the older version
  had already [cleaned up](#what-is-deleted) its job, because it may have been offered before. The
  others are.
- **Private files.** New files get mode 600 and new directories 700, but the ones you have keep their
  mode. If other users have an account on the machine, correct them:

  ```sh
  chmod 700 ~/.config/ronin ~/.local/share/ronin ~/.local/share/ronin/logs
  chmod 600 ~/.local/share/ronin/ronin.sqlite3* ~/.local/share/ronin/logs/*
  ```

- **Freelancer.** `bids_enabled: true` without `FREELANCER_TOKEN` is now an error of
  `uv run ronin check`.
- **Automatic sending.** If a portal other than Upwork sends by itself, `uv run ronin check` warns
  that it does not look at the client or the proposals. Nothing changes until you add
  [`proposal.auto_send_checks: true`](#checks-on-the-other-portals).
- **Client messages.** You may be told once more about the last message of a client, at most.

Installed portals go away with `uv sync`: [install them again](portals.md#install-it).

### Go back to the previous version

1. Stop Ronin.
2. Return to the commit you noted before updating:

   ```sh
   git checkout <commit>
   uv sync
   ```

   With Docker, `docker compose up -d --build` builds that version and starts it, so do step 3
   first.
3. If you changed your configuration for the new version, put back those files from `config/` in the backup.
   Run `uv run ronin check` and start again.

To update again later, run `git switch main` before `git pull`.

- **Do not restore the database.** Keep the one in use: the copy does not know what was sent after
  it was made, and Ronin could offer it again.
- **Never restore `upwork-oauth.json`.** Its token changes each time it is renewed, so the one in
  the copy may no longer work. If Upwork asks for it, run `uv run ronin login upwork`.
- **Before confirming a follow-up, look in your Sent folder.** An older version deletes the record
  of the follow-up in its daily cleanup, so it can offer one that already went out.
- **Open the link of an invitation that is waiting for a score.** An older version does not try it
  again.

## Expired sessions

**Upwork.** The session renews itself. When it cannot, the bot says once that it expired, and
again if you ask for something that needs it. Until you log in, nothing is searched or sent on
Upwork; the other portals go on.

```sh
uv run ronin login upwork
```

`uv run ronin upwork-login` is the older name of the same command. A network cut while renewing
is not an expired session and gives no such message. In Docker, log in on the host: the session
is saved in the data directory, which the container shares.

**Language model.** If the key or the token is refused, cards stop and the bot says that no
model was available. Create a new one, write it in its [file](setup.md#secrets) and restart. What
happens to the jobs meanwhile is in [Jobs without a score](#jobs-without-a-score).

**Freelancer.** An invalid token only affects bids. Replace it in `freelancer.env`.

## What each message means

### Something to do

| Message | What to do |
| --- | --- |
| The Upwork session expired | [Log in again](#expired-sessions). |
| I could not pick a single TALENT account | Write yours in `upwork.org_uid`, in `ronin.yaml`. |
| I do not know whether it was sent; I will not retry | Look at your proposals on the site, or at the Sent folder of your mail. Then close it with `/resultado <id> sent` or `not_sent`. Send it yourself only if it is not there. On Upwork, Ronin also looks for it every day and tells you if it finds it. |
| I did not find the proposal in the Upwork list | That does not prove that it was not sent. Look at your proposals on Upwork and close it with `/resultado <id> sent` or `not_sent`. Until then Ronin looks again every day. |
| Sending paused after several proposals without an answer | Review your letters, rates and rubric. `/reanudar` allows sending and starts the count again. Without Upwork this comes even if clients answered: see [`limits.stop_loss_proposals`](configuration.md#decisions-and-limits). |
| No model could score the jobs, or the profile cannot be used | Run `uv run ronin check`. See [Jobs without a score](#jobs-without-a-score). |
| I could not score a job you sent | Send it again later. |
| I could not score these jobs | Open the links that interest you. See [Jobs without a score](#jobs-without-a-score). |
| A send was left halfway, when starting | Look where it says and close it with `/resultado <id> sent` or `not_sent`. Ronin checks an Upwork one by itself first. |
| To turn sending on, set... | Do what it lists: the key of the portal, its token and, in `dry_run`, `mode: live`. Then restart. |
| Secrets are missing for a portal | Write them in `<portal>.env` and restart. |
| Not sent to an address; you can prepare it again | Nothing was sent. Fix the cause it names (login, certificate, server or recipient) and tap Prepare. For the certificate, see [Email](setup.md#email). |
| This email no longer has a subject | It was [deleted](#what-is-deleted). Send the text by hand. |
| `sources.<portal>.enabled` must be true/false... | The portal is off. Write one of the [accepted values](configuration.md#searchesyaml) and restart. |
| Email is not configured | Paste the text yourself, or create [`smtp.env`](setup.md#secrets). |
| The preview expired, or something changed | Tap Prepare again. |
| The Upwork search budget did not allow every search | Use fewer searches or a longer `search_interval_minutes`. |
| Bot token not recognized, when starting | Copy the token again from @BotFather to `telegram.env`. |
| A portal failed in a search | On a portal with saved searches you are told once, and again every 24 hours while it lasts. On the others it counts as an error in the summary. If it goes on, check the site and the logs. Turn it off with `sources.<portal>.enabled: false`. |
| Unexpected error | Look for its type in the [logs](#logs). |

### Jobs without a score

- **The model is out.** That is three failures in a row with no job scored in between, or one that
  affects every call (missing key, HTTP 401 or 404, no connection, missing program, a profile that
  cannot be used). Ronin stops asking in that search and leaves the jobs new; the summary counts
  them as pending. You are told once, and at least 6 hours pass between two of these messages.
- **The next search tries again** with one call for each portal, and one more for its invitations,
  until one works. A waiting job is scored when a search returns it again.
- **One job keeps failing while others are scored.** A failure counts as a try when another job was
  scored since the previous failure of this one, so the first never counts. At the third counted
  try it goes to error, and the message gives its title.
- **A job is still waiting 6 hours after its last try.** You get its title and link once, because
  the site may no longer list it. One message names up to 10 and only counts the rest, which are
  not named later. There is at most one every 6 hours.
- **The answer cannot be used, or the job is too long for the model** (HTTP 413). The job goes to
  error at once and no search tries it again.
- **With [`llm.fallback`](configuration.md#language-model-llm)**, a job fails only when no provider
  could score it. Whatever the reason, it waits and its tries count as above. Except for the
  profile, the model is out only after three failures in a row.

The message says what to check. HTTP 400: the name of the model and the spend limit of your account.
HTTP 529: nothing, the provider is overloaded and Ronin tries again by itself.

New invitations go before the ones waiting for a score. If one cannot be scored you get its title and
link once, also while the model is out, and Ronin keeps trying. A job that you send always gets an
answer too.

### Review and send by hand

The card stays, but nothing is sent by itself, when contact data was removed from the letter,
the portal gave data that cannot be used, the job asks for a phrase or a detail that the letter
may lack, it has many proposals, the client already hired someone, or your profile may not cover
the main experience. Read the letter, edit it if needed and tap Prepare.

### Nothing to do

| Message | Meaning |
| --- | --- |
| DRY RUN: not sent | The mode is `dry_run`. |
| Upwork paused until..., or continues from... | Upwork's limit of queries. A scheduled search goes on by itself when the wait ends. |
| Local limit, retry in N seconds | The same, before asking Upwork. |
| A portal set a query limit | With a known wait, a scheduled search of saved searches goes on by itself. Otherwise the next one covers it. One you asked for is not repeated: ask again later. |
| A search is already running | Wait for its summary. |
| The job is closed or private | The client closed it. It is discarded. |
| Already contacted | That address got a message from Ronin in the last 30 days. |
| Reputation lane closed | It reached `reputation.until_hired` hires. |
| A card could not be delivered | It is sent again in the next search. |
| Telegram cannot be reached, when starting | Network or Telegram trouble. A supervisor starts it again. |

A scheduled search with nothing to tell sends no message. A portal that does not answer is cut
after a [time limit](architecture.md#methods) and the others go on.
