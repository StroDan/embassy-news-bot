# Embassy of Ukraine in the USA — News Bot

A Telegram bot that checks for new posts from the
[Embassy of Ukraine in the USA](https://usa.mfa.gov.ua/timeline?type=posts) every 5 minutes and forwards them
to you on Telegram: the text, the photo (if there is one) and a link to the original.

It runs for free on GitHub Actions, so you don't need to keep your computer on.

## How it works

| File | What it does |
|---|---|
| `bot.py` | The bot itself: finds new posts and sends them to Telegram |
| `requirements.txt` | Python libraries the bot needs (`requests`, `beautifulsoup4`) |
| `.github/workflows/bot.yml` | The GitHub schedule: run the bot every 5 minutes |
| `sent_posts.json` | Created automatically after the first run: the list of posts already sent |

**Where the posts come from.** The embassy website has no RSS feed. Instead, its news page loads the
list of posts in JSON format from an internal address: `https://usa.mfa.gov.ua/api/timeline?type=posts`.
The bot takes the list from there, and gets the full text and the large photo from each post's own page.

**RSS instead of the website.** If you add an `RSS_URL` secret (for example, a link from a service that
turns the embassy's Facebook page into an RSS feed), the bot reads posts from that feed instead of the website.
Standard RSS and Atom feeds are both supported.

**What the bot handles on its own:**
- On the first run it doesn't send any old posts. It marks the existing ones as sent and posts "Bot started".
- It remembers the last 200 sent posts in `sent_posts.json`.
- Long text is split into several messages (Telegram allows 4096 characters per message and 1024 per photo caption).
- If a photo can't be loaded, it still sends the text.
- If the website or Telegram is temporarily down, nothing is lost: it tries again in 5 minutes.
- Once a month it updates a date in `sent_posts.json`, so GitHub doesn't turn off the schedule for "inactivity".

> Messages the bot sends to Telegram (for example "Bot started" and "Original post") are in Ukrainian.

---

## Step-by-step setup

### Step 1. Create a bot with @BotFather

1. Open Telegram and find **@BotFather** (the one with the blue check mark).
2. Tap **Start**, then send the command `/newbot`.
3. Enter a display name for the bot, for example `Embassy News`.
4. Enter a username for the bot in Latin letters, ending in `bot`, for example `my_embassy_news_bot`.
5. BotFather replies with a **token** that looks like this:
   `1234567890:AAH...long-string...`
   Copy it and keep it somewhere safe. **Never show it to anyone or paste it into the code.**
   Whoever has the token controls the bot.
6. Open your new bot (using the link from BotFather) and tap **Start**.
   The bot can't message you until you do this.

### Step 2. Find your chat ID

1. Send your bot any message, for example `hello`.
2. Open this address in a browser (replace `TOKEN` with your token):
   ```
   https://api.telegram.org/botTOKEN/getUpdates
   ```
3. Find `"chat":{"id":123456789` on the page. The number after `"id":` is your **chat ID**.
   - If you see `{"ok":true,"result":[]}`, send the bot another message and refresh the page.
   - A group's chat ID starts with a minus sign (for example `-1001234567890`). Copy the minus sign too.

You can also message **@userinfobot**, which replies with your ID.

### Step 3. Create a public GitHub repository

1. Sign up or log in at [github.com](https://github.com).
2. In the top-right corner click **+** → **New repository**.
3. **Repository name**: for example `embassy-news-bot`.
4. Choose **Public**. GitHub Actions minutes are free and unlimited for public repositories.
5. **Don't** tick "Add a README", ".gitignore" or "license". The files already exist.
6. Click **Create repository**.
7. Upload the project files. The easiest way is through the browser:
   on the new repository's page click **uploading an existing file**, drag in
   `bot.py`, `requirements.txt`, `README.md` and `.gitignore`, then click **Commit changes**.
   Add the workflow file separately (see the note below).

   > The browser sometimes won't upload the `.github` folder because it is "hidden". If so, click
   > **Add file → Create new file**, type `.github/workflows/bot.yml` in the name field
   > (the slashes create the folders automatically) and paste in the contents of `bot.yml`.

   **Don't** upload the `.venv` folder. It holds local libraries and isn't needed.

   (Or ask Claude to do it for you with `git`. It will ask for permission first.)

### Step 4. Add the secrets (token and chat ID)

GitHub stores secrets encrypted. Nobody can see them, even in a public repository.

1. In the repository, open **Settings** → **Secrets and variables** (left sidebar) → **Actions**.
2. Click **New repository secret** and add:
   - Name: `TELEGRAM_BOT_TOKEN`, Secret: your token from BotFather → **Add secret**.
3. Click **New repository secret** again:
   - Name: `TELEGRAM_CHAT_ID`, Secret: your chat ID → **Add secret**.
4. *(Optional)* `RSS_URL`: add this only if you want posts from an RSS feed instead of the website.

The names must be exactly these, in capital letters.

### Step 5. Enable Actions and run the bot for the first time

1. Open the **Actions** tab in the repository.
2. If GitHub shows a button like **I understand my workflows, go ahead and enable them**, click it.
3. Select **Embassy news bot** on the left.
4. On the right, click **Run workflow** → then the green **Run workflow** button.
5. After 10–30 seconds, refresh the page and a run appears. A yellow circle means it's running,
   a green check mark means it succeeded, and a red cross means it failed (click the run to see details).
6. You should get a **"✅ Бот запущено!"** ("Bot started!") message on Telegram, and a
   `sent_posts.json` file should appear in the repository.

Done! From now on the bot checks the website every 5 minutes and sends only new posts.

**Write permission.** If the "Save sent_posts.json" step fails with `Permission denied` / `403`:
go to **Settings → Actions → General → Workflow permissions**, select **Read and write permissions** and click **Save**.

---

## Troubleshooting

| Problem | What to do |
|---|---|
| `не задано TELEGRAM_BOT_TOKEN або TELEGRAM_CHAT_ID` (token or chat ID not set) | Check the secret names (step 4) |
| `Схоже, неправильний TELEGRAM_BOT_TOKEN` (wrong token) | Copy the token from BotFather again, in full |
| `chat not found` / `Перевірте TELEGRAM_CHAT_ID` (check chat ID) | Check the chat ID, and make sure you tapped **Start** in the chat with the bot |
| Yellow warning "джерело тимчасово недоступне" (source temporarily unavailable) | The website didn't respond, and the bot will retry in 5 minutes. If this keeps happening, the website is probably blocking GitHub's servers. Switch to RSS with `RSS_URL` |
| Runs happen less often than every 5 minutes | This is normal. GitHub delays scheduled runs by 5–20 minutes when it's busy |
| The schedule stopped | GitHub turns off schedules in repositories with no changes for 60 days. The bot commits once a month to prevent this, but if GitHub emails you, open **Actions** and click **Enable workflow** |

**To start from scratch:** delete `sent_posts.json` from the repository. The next run counts as the
"first" run again.

## Running locally (optional)

You need Python 3.10 or newer.

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt
python bot.py --dry-run         # shows the posts it finds, sends nothing
```

To test RSS mode (PowerShell):

```powershell
$env:RSS_URL = "https://link-to-the-feed"; python bot.py --dry-run
```
