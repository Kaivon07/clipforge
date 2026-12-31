# API, Hosting & Credential Setup Guide

## 1. YouTube Data API v3 + YouTube Analytics API v2

1. Create a Google Cloud project and configure **Google Auth Platform**:
   - **Audience**: External, then click **Publish app** -> **In production** (avoids the 7-day OAuth refresh token expiry in `Testing` mode).
   - **Branding**: Point Homepage / Privacy Policy / Terms URLs to your deployed `privacy_site/` URL.
2. Under **APIs & Services -> Library**, enable:
   - **YouTube Data API v3** (`youtube.googleapis.com`)
   - **YouTube Analytics API** (`youtubeanalytics.googleapis.com`)
3. Under **Google Auth Platform -> Data Access**, include:
   - `https://www.googleapis.com/auth/youtube.upload`
   - `https://www.googleapis.com/auth/youtube.readonly`
   - `https://www.googleapis.com/auth/yt-analytics.readonly`
4. Create an **OAuth Client ID -> Desktop app**, download the JSON to `secrets/client_secret.json`, keep `YOUTUBE_PRIVACY=private` in `.env` while testing (change to `public` only once you explicitly decide to publish publicly and have confirmed reuse rights), and run:
   ```bash
   python clipforge.py auth --reauth
   ```
   *(Note: `videos.insert` uses a separate 100 uploads/day bucket at 1 unit/call for public uploads; no API compliance audit is needed for standard personal channel public uploads.)*

## 2. Instagram Graph API (`Never`-Expiring System User Token)

1. Convert your Instagram account to **Professional (Creator or Business)** and link it to a Facebook Page inside your Meta Business Portfolio.
2. In **Meta Business Settings -> Users -> System Users**, create a System User (`Employee` or `Admin`) and assign Full Access to both your **Facebook Page** and your **Meta App** (with Instagram Graph API added):
   - **Option A (Strict Isolation):** Assign only this single Facebook Page and single Meta App to the System User.
   - **Option B (Shared Portfolio):** Assign or reuse one System User across multiple Pages/Apps if you manage several channels under the same Business Portfolio.
3. Click **Generate new token** with Expiration = **`Never`** and select all 7 permissions:
   - `instagram_content_publish`
   - `instagram_basic`
   - `instagram_manage_insights` *(required for `views`, `reach`, `saved`, `shares`, `total_interactions`)*
   - `pages_show_list`
   - `instagram_manage_comments`
   - `business_management`
   - `pages_read_engagement`
4. Save `IG_USER_ID` and `IG_ACCESS_TOKEN` in `.env`.

## 3. Public HTTPS Staging on Netlify ($0/mo, 0 Deploy Credits)

Meta's Instagram Reels API pulls videos from a public HTTPS URL.
1. Create a Netlify site (`NETLIFY_SITE_ID`, `NETLIFY_PUBLIC_BASE_URL`, `NETLIFY_AUTH_TOKEN`), deploy `privacy_site/` **to production once** (new Netlify credit-based sites stay private until first production publish), and confirm there is no password or SSO team login gate so Meta's servers can fetch your video URL.
2. `autopost.py` stages temporary MP4 clips using **`?draft=true` deploy previews** (`0` deploy credits instead of `15` per production deploy) and deletes the temporary draft deploy right after Instagram finishes ingesting the Reel.
