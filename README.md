# Morning Digest

Every morning this reads your news sources, has Claude pick and arrange the stories, and publishes one page at **https://erickbrucker.github.io/morningdigest/**. You get a push notification with the top headlines; tapping it opens the page. Links open in a new tab, in your browser, where you're already signed in to your subscriptions.

**The page:**
- **Top left:** the 3 biggest stories in the country today, judged by how widely they're being reported. Linked to your paid sources first, then AP, The Guardian or NPR.
- **Top right:** the 3 biggest headlines from your interests, from free sources where possible.
- **From your subscriptions:** a roundup of the best from your paid sources.
- **Your interests:** a roundup by interest, with soccer scores and fixtures. Outlets that aren't on your list yet are marked "New source", so you can spot good free ones to add.

It runs on GitHub for free. The only cost is the Claude API, usually a few dollars a month.

## One-time setup (about 20 minutes)

### 1. Get a Claude API key
1. Go to **platform.claude.com** and create an account. This is separate from your regular Claude login, but you can sign up with the same email.
2. Open **Billing** and add a payment method plus a small amount of credit. $5 lasts a long time for this.
3. Open **API keys** and choose **Create key**. Name it "Morning Digest".
4. Copy the key right away (it starts with `sk-ant-`). It's only shown once. If you lose it, delete it and make a new one.

### 2. Turn on GitHub Pages
In this repo: **Settings → Pages**. Under **Build and deployment → Source**, choose **GitHub Actions**. That's it. The page appears after the first run.

Note: because this repo is public, the page is public too. It isn't listed anywhere and asks search engines not to index it, but anyone with the address can open it.

### 3. Set up push notifications (ntfy)
1. Install **ntfy** from the Google Play Store. On Windows, open **ntfy.sh/app** in Chrome and allow notifications.
2. Make up a long, hard-to-guess topic name, like `morning-read-7f3k9q2x`. Anyone who knows it could see your headlines, so don't use something obvious.
3. In the app, tap **+** and subscribe to that topic name. Do the same on Windows if you want notifications there too.

### 3b. Get a free Guardian key
The Guardian's feeds block automated readers, so the digest uses its free API instead.
1. Go to **open-platform.theguardian.com/access** and register for a free **developer key**.
2. The key arrives by email. Add it as a secret named `GUARDIAN_API_KEY` (next step).

### 4. Add your secrets to this repo
In this repo on GitHub: **Settings → Secrets and variables → Actions → New repository secret**. Add three:

| Name | Value |
|---|---|
| `ANTHROPIC_API_KEY` | your Claude API key |
| `NTFY_TOPIC` | your ntfy topic name |
| `GUARDIAN_API_KEY` | your free Guardian key |

### 5. Check your feeds
**Actions → Morning Digest → Run workflow**, choose **feed-check**, and run it. You'll get a notification saying how many feeds work. Tap it to see which ones are broken, then delete or fix those in `config.yaml`.

### 6. Get your first digest
**Actions → Morning Digest → Run workflow**, choose **digest**. The notification arrives in a minute or two. After that it runs by itself every morning.

**Tip:** bookmark **erickbrucker.github.io/morningdigest** or add it to your home screen. It's the same address every day.

## Changing things

Everything is in **`config.yaml`**. Open it on GitHub and tap the pencil to edit, or ask Claude.

- **Add an interest:** add a line under `interests`.
- **Add a source:** add an entry under `sources` with its name, `type` (`paid` or `free`) and feed address. For a Substack, the feed is its address plus `/feed`.
- **Teams, things to avoid, your general taste** and the roundup sizes are in the same file.

## When it runs

Starts at about **4:40 am Central all year**, so it arrives by about 5. GitHub sometimes skips scheduled runs, so there are backup tries every half hour until 7:40; each one checks whether today's issue is already out and stops if it is. To change the times, edit the `cron` lines and the 4:30 check in `.github/workflows/digest.yml`, or ask Claude.

## What it can't do

It reads what your sources publish in their feeds: headlines and short descriptions. It doesn't log in, so paid articles are judged on that preview. The full article opens when you tap the link.
