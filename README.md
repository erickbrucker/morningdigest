# Morning Digest

Every morning this reads your news sources, has Claude pick the stories that match your interests (as niche as you like), and publishes one private page. You get a push notification with the three biggest headlines, and tapping it opens the page. Links open in your browser, where you're already signed in to your subscriptions.

It runs on GitHub for free. The only cost is the Claude API, usually a few dollars a month.

## One-time setup (about 20 minutes)

### 1. Get a Claude API key
1. Go to **platform.claude.com** and create an account. This is separate from your regular Claude login, but you can sign up with the same email.
2. Open **Billing** and add a payment method plus a small amount of credit. $5 lasts a long time for this.
3. Open **API keys** and choose **Create key**. Name it "Morning Digest".
4. Copy the key right away (it starts with `sk-ant-`). It's only shown once. If you lose it, delete it and make a new one.

### 2. Make a GitHub token for the page
The digest lives in a *secret gist*: a private page on GitHub that only people with the link can see.
1. On github.com, tap your profile picture → **Settings** → **Developer settings** → **Personal access tokens** → **Fine-grained tokens** → **Generate new token**.
2. Name it "Morning Digest" and set the expiration to the longest option (or no expiration).
3. Under **Permissions → Account permissions**, set **Gists** to **Read and write**. Leave everything else alone.
4. Generate it and copy it.

### 3. Set up push notifications (ntfy)
1. Install **ntfy** from the Google Play Store. On Windows, open **ntfy.sh/app** in Chrome and allow notifications.
2. Make up a long, hard-to-guess topic name, like `morning-read-7f3k9q2x`. Anyone who knows it could see your headlines, so don't use something obvious.
3. In the app, tap **+** and subscribe to that topic name. Do the same on Windows if you want notifications there too.

### 4. Add your secrets to this repo
In this repo on GitHub: **Settings → Secrets and variables → Actions → New repository secret**. Add three:

| Name | Value |
|---|---|
| `ANTHROPIC_API_KEY` | your Claude API key |
| `GIST_TOKEN` | your GitHub token |
| `NTFY_TOPIC` | your ntfy topic name |

### 5. Check your feeds
**Actions → Morning Digest → Run workflow**, choose **feed-check**, and run it. You'll get a notification saying how many feeds work. Tap it to see which ones are broken, then delete or fix those in `config.yaml`.

### 6. Get your first digest
**Actions → Morning Digest → Run workflow**, choose **digest**. The notification arrives in a minute or two. After that it runs by itself every morning.

**Tip:** bookmark the page, or add it to your home screen. It's the same address every day.

## Changing things

Everything is in **`config.yaml`**. Open it on GitHub and tap the pencil to edit.

- **Add an interest:** add a line under `topics`. Set `search: true` to also search the whole web for it, which is best for niche topics like "Rural health care".
- **Add a source:** add an entry under `sources` with its feed address. For a Substack, the feed is its address plus `/feed`.
- **Teams, things to avoid, your general taste,** and how many stories you get are all in the same file.

## What you get

- **Top of the morning:** the three biggest stories of the day for you, each from a different section.
- **Sections:** everything else worth reading, grouped by topic.
- **Your subscriptions:** links to all of them at the bottom.

## When it runs

Starts at **4:40 am Central all year** (GitHub sometimes runs a few minutes late), so it arrives by about 5. To change it, edit the two `cron` lines in `.github/workflows/digest.yml` and the matching times in the "Pick today's run" step, or ask Claude.

## What it can't do

It reads what your sources publish in their feeds: headlines and short descriptions. It doesn't log in, so paid articles are judged on that preview. The full article opens when you tap the link.
