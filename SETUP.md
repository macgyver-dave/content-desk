# Cybrary content desk: setup guide

This takes about 45 minutes and costs nothing. You'll create three free accounts:

| Service | What it does | Free limit that matters |
|---|---|---|
| **Supabase** | Stores posts, drafts, approvals and finds; handles email sign-in | Pauses after 7 days with no activity (the Mon/Wed finder keeps it awake) |
| **Apify** | Searches LinkedIn posts (no LinkedIn login used) | $5 of searches a month. The default settings use about $4 |
| **GitHub** | Hosts the app, runs the finder on Mondays and Wednesdays and checks post engagement daily | Plenty |

Want to try it first? Open `demo.html`, a self-contained copy that needs no setup. Until `config.js` is filled in, the real app also runs in this **demo mode**, with your recent tracker rows and sample finds. The "Preview as" menu at the top lets you see it the way Chris, Nick or a MacGyver viewer would.

---

## 1. Supabase (database and sign-in), about 15 minutes

1. Go to **supabase.com** and sign up. Create a **New project**, name it `cybrary-content-desk`, pick the US East region, and save the database password somewhere safe (you won't need it day to day).
2. When the project is ready, open **SQL Editor** (left sidebar) and click **New query**. Run these files from the `supabase` folder, in order: open each one, paste its contents, and click **Run**:
   1. `schema.sql` sets up the tables and the access rules.
   2. `seed_history.sql` imports all 395 posts from your current tracker.
   3. `add_members.sql`: **edit the emails first** (yours, Chris's, Nick's), then run it.
3. Go to **Project Settings > API** and keep that tab open. You'll need:
   - **Project URL**
   - **anon public** key. This one is safe to publish; the access rules protect the data.
   - **service_role** key. This one is secret. It only goes into GitHub secrets (step 3), never into a file.

## 2. Apify (LinkedIn search), about 5 minutes

1. Sign up at **apify.com**. The free plan is fine, and no card is needed.
2. Go to **Settings > API & Integrations** and copy your **Personal API token**.
3. Optional but recommended: open the actor page `apify.com/data_pool/linkedin-post-scraper` and click **Try for free** once. That accepts its terms, so scheduled runs don't fail.

## 3. GitHub (hosting and schedule), about 20 minutes

1. Sign up at **github.com**, then click **New repository**. Name it `content-desk`, set it to **Public** (needed for free hosting), and tick **Add a README**.
2. Click **Add file > Upload files** and drag in **only these**:
   - `index.html`
   - `config.js`
   - the `finder` folder
   - the `.github` folder (it's hidden on Mac: press Cmd+Shift+. in Finder to show it)

   **Don't upload** the `supabase` folder or `demo-data.json`. They contain the tracker history, and the repo is public.
3. Add the secrets: **Settings > Secrets and variables > Actions > New repository secret**. Add all three:
   - `APIFY_TOKEN`: the Apify token from step 2
   - `SUPABASE_URL`: the Project URL
   - `SUPABASE_SERVICE_KEY`: the **service_role** key
4. Turn on hosting: **Settings > Pages > Build and deployment > Deploy from a branch**, choose `main` and `/ (root)`, and click Save. After a minute or two your app is live at `https://YOUR-USERNAME.github.io/content-desk/`.
5. Connect the app to Supabase: open `config.js` in GitHub, click the pencil icon, paste the **Project URL** and the **anon public** key between the quotes, and click **Commit changes**.
6. Back in Supabase, go to **Authentication > URL Configuration**. Set **Site URL** to your app's address, add the same address under **Redirect URLs**, and save.

## 4. First run

1. In GitHub, open **Actions > Find LinkedIn posts > Run workflow**. It takes 2 to 5 minutes. Open the run to see a summary such as *"chris: 150 posts searched, 18 kept. Skipped: low engagement 97, job posting 6, …"*.
2. Open your app, enter your email, and click the link Supabase sends you. Your finds and all your history should be there.
3. On the **Team** page, add MacGyver colleagues: **Viewer** to look around, **Writer** to cover for you.

> Supabase's built-in email only sends a few sign-in emails an hour. That's fine for a small team, but if people get stuck waiting for a link, ask them to try again later. You can also connect a free email service under Authentication > SMTP Settings.

---

## Using it day to day

- **This week** shows each exec's original post and response, and where each one is in the pipeline. **Plan next week** adds empty slots for the following week.
- **Finds** lists posts found on Mondays and Wednesdays. **Use for Chris** or **Use for Nick** creates the response in the next open week with the link, author and original text already filled in.
- **In a post:** write the draft right there (it saves as you type). Click **Send for approval** to mark it *In review* and get a ready-to-paste message with a direct link for Chris or Nick. They open it, read the draft next to the original post, and click **Approve** or **Request changes** with a note. You'll see the result live.
- When it's posted, click **Mark live**. The posted date fills in automatically, and you can paste in the live link.
- Week numbers and the old-style doc title (`Cybrary: Chris Murphy: LinkedIn Post (12-11-2026)`) are generated for you. **Copy title** is there if you still need it anywhere.

### Mirroring the Google Sheet while you test

Go to **All posts > Copy as sheet rows**, then paste into cell A1 of a new tab in the old tracker. The columns match the old sheet exactly. Use the search and filters first if you only want some rows. **Download CSV** gives you the same rows as a file.

### Changing what the finder looks for

Edit `finder/config.json` in GitHub (pencil icon):
- `min_reactions` / `min_comments`: the engagement threshold
- `search_keywords`: what gets searched for each exec. Each one costs credits, so keep about 6 per exec.
- `topics`: words that tag a post and decide whether it's on-topic
- `exclude`: competitors, promo words and job-ad phrases

**Budget:** 2 execs × 6 keywords × 25 posts × about 9 runs a month comes to roughly 2,700 posts, or about $4 at $1.50 per 1,000. `max_spend_per_run_usd` caps each run at $0.50. If you add keywords, lower `posts_per_keyword` to stay under $5.

### Tracking how posts perform

The **Performance** page shows reactions, comments, reposts, impressions and engagement rate for live posts, compared by exec, by original or response, and by topic.

- **Reactions, comments and reposts (automatic, free):** once a post is live, paste its link into **Live post link** (on LinkedIn: the ••• menu on the post > Copy link to post). The "Check post engagement" job (every morning, about 10 am Eastern) looks the post up about 1, 3 and 7 days after its post date and saves the numbers plus the top comments. It uses the same Apify token as the finder, through the `gio21/linkedin-post-scraper` actor (about $0.005 a post, so roughly $0.25 a month). Open that actor's page on Apify and click **Try for free** once, so scheduled runs don't fail.
- **The finder comes first:** before each run, the job checks this month's Apify usage and sets aside what the finder needs for its remaining Monday and Wednesday runs. If the rest doesn't cover the checks, they pause until the credit resets; when it's close, only the 7-day check runs. **Settings > Engagement tracking** has a pause switch and a spending limit (default $4.50), and shows the latest status.
- **Impressions (monthly, by hand):** signed in as Chris or Nick, open their profile's Analytics > Show all analytics > Post impressions, choose a date range that covers the month, and click **Export**. In the app, go to **Performance > Import LinkedIn export**, choose whose export it is, and pick the file. Posts are matched by their live link, or by post date when there's no link (the link is then saved too). Check the matches and click Save. A single post's export (View analytics > Export on the post) works the same way.
- **Scheduled posts:** a post can't be Live while its post date is still ahead; it stays Scheduled (the database enforces this too). On the post date, the morning job switches it to Live. If it has no live link yet, you get an email that morning listing it, and one more two days later if the link is still missing. **This week** also lists live posts that need their link. Choose who gets the email under **Settings > Engagement tracking**.
- **Comments that need a reply:** each check saves the post's comments. New ones show under **Comments waiting for a reply** on This week (for the exec, on their own posts) and on Performance, with Reply on LinkedIn, Mark replied and No reply needed. After each check, new comments are emailed to the exec, to you, or both (**Settings > Engagement tracking > Comment alerts go to**). If LinkedIn shows a reply from the exec, the comment is marked replied by itself.
- **What's working:** the Performance page compares average engagements by image, opening line length, post length, day, time of day (from single-post exports only) and original or response. Groups with fewer than 3 posts are greyed out; treat the results as hints.
- **Team heads-up:** add colleagues' email addresses under **Settings > Team heads-up**. When you paste the live link on a post that went out today, the app offers to email each of them (you can edit the message first), asking for a reaction or comment in the first hour. There's also a **Send team heads-up** button on live posts.
- The job's settings are in the `metrics` section of `finder/config.json`.

### If the finder stops working

These LinkedIn search services break from time to time. If a run fails or returns 0 posts, you can swap in another post-search actor on Apify by changing `apify_actor` in the config. The script reads all the common field names, but the new actor's search settings might use different names.
