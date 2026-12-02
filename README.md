# Job alerts to Telegram / WhatsApp

Checks job sources every 10 minutes and sends new **Java + Spring Boot** roles
(Pune, Remote India, Remote Global; any job a 5.1-year candidate fits: minimum up to 5.5, maximum at least 5.1) to Telegram, and to WhatsApp
through CallMeBot when that is configured. Either channel works on its own. A Java-titled job that never mentions Spring is
sent with the label "Spring not stated" (`java_title_without_spring`).

## What it checks

| Source | Covers |
| --- | --- |
| RemoteOK, Remotive, Jobicy, Himalayas, We Work Remotely | Remote roles, global and India |
| 75 company career boards (Greenhouse, Lever, Ashby) | Pune and remote roles at the companies listed in `config.json` |
| 14 big-company career sites on Workday (Mastercard, Citi, Deutsche Bank, Accenture, Northern Trust, FIS, Fiserv, …) | Pune roles |
| 4 career sites on SmartRecruiters (Bosch, Endava, Experian, ServiceNow) | Pune and remote roles |
| Adzuna (optional, needs free keys) | India-wide postings, including Pune |

LinkedIn and Naukri are not scraped directly; both block automated access.

## One-time setup: Telegram

1. In Telegram, message **@BotFather**, send `/newbot`, pick a name and a username
   ending in `bot`. It replies with a token.
2. Run `python3 setup_telegram.py`, paste the token, then tap **Start** on your new bot.
   The script sends a test message and saves `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`
   as GitHub secrets.

## Optional: WhatsApp via CallMeBot

CallMeBot sometimes stops accepting new users ("The bot is currently full").

1. **Get a CallMeBot key.** Save `+34 644 71 81 99` as a contact and send it the
   WhatsApp message `I allow callmebot to send me messages`. It replies with an API key.
   Check <https://www.callmebot.com/blog/free-api-whatsapp-messages/> first in case
   the number has changed.
2. **Add repository secrets** (GitHub repo → Settings → Secrets and variables → Actions):
   - `CALLMEBOT_PHONE`: your number with country code, e.g. `+9198…`
   - `CALLMEBOT_APIKEY`: the key from step 1
3. **Optional, for much better Pune coverage:** create a free app at
   <https://developer.adzuna.com/> and add `ADZUNA_APP_ID` and `ADZUNA_APP_KEY` as secrets.
4. **Test:** Actions tab → Job alerts → Run workflow → tick "Send a test WhatsApp message".

## Run locally

```bash
python3 job_alerts.py --dry-run
```

```bash
python3 job_alerts.py --dry-run --verbose --max-age-days 30
```

`--dry-run` prints matches and sends nothing. `--verbose` shows why each job was skipped.

## Run every 10 minutes (external scheduler)

GitHub's own schedule fires only every few hours, so a free scheduler starts the workflow.

1. GitHub → Settings → Developer settings → **Fine-grained tokens** → Generate.
   Repository access: only `job-alerts`. Permissions: **Actions: Read and write**, nothing else.
   Set an expiry and renew it when GitHub emails you.
2. Create a free account at <https://cron-job.org> and add a cronjob, every 10 minutes:
   - URL: `https://api.github.com/repos/yashgandhi876/job-alerts/actions/workflows/job-alerts.yml/dispatches`
   - Method: `POST`
   - Headers: `Accept: application/vnd.github+json`, `Content-Type: application/json`,
     `Authorization: Bearer <your token>`
   - Body: `{"ref":"main"}`
3. Turn on its failure notifications. A successful call returns a 2xx status, and a new run
   appears in the Actions tab.

## Workday on your Mac

Workday rate-limits GitHub's servers unpredictably, so GitHub checks everything else and
this Mac checks Workday, every 10 minutes while it is awake and online. A missed stretch
is caught up on wake (jobs stay eligible for `max_age_days`). It backs off for 30 minutes to
6 hours if Workday ever limits it.

```bash
python3 mac_job.py install
```

It asks for the Telegram bot token (hidden, kept in your Keychain), finds your chat, then starts
the job. Other commands: `status`, `test` (check now, send nothing), `uninstall`.
Files are copied to `~/Library/Application Support/job-alerts` because macOS stops background
jobs reading Downloads. Run `install` again after editing `config.json` or the code.

The two jobs keep separate records, so a job on both Workday and Adzuna can arrive twice.

## Pune vs remote mix

`pune_share: null` sends everything, Pune first. Set it to e.g. `0.85` to keep remote alerts
to about 15% over `window_days`; `remote_min_per_day` then lets a few through regardless.

## Source warnings

When a source fails for 24 hours without a break, one Telegram warning is sent, repeated
weekly while it lasts (`health` in `config.json`).

## Cost

Everything is free: GitHub Actions minutes are free for public repositories, the
Telegram Bot API is free, and every job source is a free public API (Adzuna's free tier
if you add it).

## Tuning

Everything is in `config.json`: age window, messages per run, experience range,
title filters, and the company board lists. To add a company, find its board name
in its careers URL (for example `boards.greenhouse.io/<name>`) and add it to the
matching list.

Jobs already sent are recorded in `state/seen.json`, which the workflow commits back.
