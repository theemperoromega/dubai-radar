# Dubai Cloud Radar — Setup Guide

Runs `scripts/cloud_radar.py` automatically every day at **08:00 AM Dubai (04:00 UTC)** via GitHub Actions and publishes the mobile dashboard (`index.html`) on **GitHub Pages**.

---

## 1. Create a GitHub Repository & Push

Create a new repository on GitHub (e.g., `dubai-radar` — **public** if you are on GitHub Free and want GitHub Pages, or **private** on GitHub Pro). Do **not** check "Add a README" or ".gitignore".

Run these commands in PowerShell inside `C:\Users\OMEGA\.gemini\antigravity\scratch\COMMAND_CENTER`:

```powershell
# 1. Initialize Git on the main branch
git init -b main

# 2. Verify your Git commit identity
git config user.name "Joshua Sagoe"
git config user.email "63563799+theemperoromega@users.noreply.github.com"

# 3. Inspect what will be staged (confirm no .env or secret files appear)
git status --short

# 4. Stage and commit
git add .
git commit -m "feat: initialize cloud Dubai radar with GitHub Actions and Pages"

# 5. Connect to your GitHub repo and push (replace <REPO_NAME>)
git remote add origin https://github.com/theemperoromega/<REPO_NAME>.git
git push -u origin main
```

*Expected output:* `branch 'main' set up to track 'origin/main'`.

> **Tip:** If you want to keep `GEMINI.md`, `MEMORY.md`, and `HANDOFF_PROMPT.md` private (instead of pushing them to a public GitHub Pages repo), copy only `.agents/`, `data/`, `digests/`, `scripts/`, `.github/`, `index.html`, `requirements.txt`, `.gitignore`, and `SETUP.md` into a dedicated folder first before running `git init`.

---

## 2. Add `GEMINI_API_KEY` Secret

1. Open your GitHub repository → **Settings** → **Secrets and variables** → **Actions**.
2. Under **Repository secrets**, click **New repository secret**.
3. Set:
   - **Name:** `GEMINI_API_KEY`
   - **Secret:** your Google AI Studio Gemini API key
4. Click **Add secret**.
5. *(Optional)* To override the default model (`gemini-helium`), add a **Repository variable** named `GEMINI_MODEL` under the **Variables** tab.
6. *(Optional — Free Telegram Alerts)* Create a bot with `@BotFather`, get your chat ID, and add two **Repository secrets**: `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. *(Optional Variables: `DASHBOARD_URL` to override the auto-derived GitHub Pages link, and `TELEGRAM_MIN_SCORE` to tune the score cutoff.)*

---

## 3. Confirm GitHub Actions Can Commit `data/state.json`

The workflow already declares `permissions: contents: write`, and to make sure repository defaults don't block it:

1. Go to **Settings** → **Actions** → **General**.
2. Under **Workflow permissions**, confirm **Read and write permissions** is selected and click **Save**.

---

## 4. Run Your First Scan Now

1. Open the **Actions** tab in your repository.
2. Select **Daily Dubai Radar** in the left sidebar.
3. Click **Run workflow** → leave `scout` on `all` → click **Run workflow**.
4. Wait ~1–2 minutes. When it finishes green, `data/state.json` will have a fresh commit from `github-actions[bot]`.

---

## 5. Enable GitHub Pages (Mobile Dashboard)

1. Go to **Settings** → **Pages**.
2. Under **Build and deployment** → **Source**, choose **Deploy from a branch**.
3. Select Branch: **`main`**, Folder: **`/ (root)`**, then click **Save**.
4. Wait ~1–2 minutes and open:
   ```text
   https://theemperoromega.github.io/<REPO_NAME>/
   ```
5. Bookmark or **Add to Home Screen** on your phone. Every time `daily_radar.yml` commits new listings to `data/state.json`, GitHub Pages refreshes automatically and `index.html` fetches with a `?t=<timestamp>` cache-buster.

---

## 6. Optional Local Test

```powershell
python -m pip install -r requirements.txt
python scripts/cloud_radar.py --dry-run
```
