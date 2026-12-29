# ASC Football Transfer-Portal Monitor

A personal tracker for American Southwest Conference football players who announce a transfer-portal entry on X. A GitHub Action runs every morning, finds new posts, and publishes a one-row-per-player tracker page on GitHub Pages.

## How it finds players
1. **Rosters** (`build_watchlist.py`): scrapes all six ASC football rosters into `data/watchlist.csv`. The Action refreshes it on Mondays.
2. **X search** (`x_search.py`): portal wording plus school names or team accounts, and portal wording from known player accounts. Most players never name their school in the post; it's only in their bio, which X search ignores.
3. **Teammate reposts** (`teammate_scan.py`): reads recent posts and reposts from every known player account. Keeps portal-style posts whose author is on a roster. This catches image-only posts like "Recruitment 110% open" when a teammate reposts them.
4. **Tracker** (`build_tracker.py`): groups posts by player, writes `data/tracker.csv` and `docs/index.html`.

Status on the tracker:
- **In portal**: the player's post uses portal wording.
- **Likely**: only recruiting wording ("recruitment open", "years of eligibility"). Worth a quick look.

## The tracker page
One row per player, newest first. Click a row for the full portal post, the season's stats and any all-conference, all-region or All-America honors.
- **Tiles** at the top (In portal, Likely, Committed, Played this season, Honored, Total) are also quick filters.
- **Filters:** search (name, school, handle, offer school), status, school, position group (QB, RB, WR, TE, OL, DL, LB, DB, K/P), "Played this season", "Honored" (all-conference, all-region or All-America) and "Has offers".
- **Sorting:** click a column header, or use the sort menu (newest, name, most games, most honored first, position, school).
- The filters are kept in the page address, so a filtered view can be bookmarked or shared.

## Season stats and honors
- `player_stats.py` reads each school's season stats page (Sidearm's `/sports/football/stats/<season>`; Schreiner's Presto team page) into `data/player_stats.json`: games played for everyone who appeared, plus passing, rushing, receiving, defense, returns, and for kickers and punters field goals (with distance breakdown), extra points, kickoffs (yards, average, touchbacks, out of bounds) and punting (average, long, inside the 20, fair catches, touchbacks). Schreiner's Presto page has no kickoff table, so its kickers show field goals, extra points and punting only. Players who didn't appear in a game aren't on those pages, so they show "–". Linemen usually have games played but no stats.
- `all_conference.py` reads the ASC's yearly all-conference announcement (2023–2026 so far) into `data/all_conference.csv`: first, second and third team, honorable mention, and the Player of the Year awards. A tracker player is matched by name and school, or by name alone when he was honored at another ASC school and only one player has that name.
- Both run in the Action on Mondays (and whenever **Refresh rosters** is ticked). They cost nothing. When the ASC posts a new year's teams, add it: `py all_conference.py --year 2027 --url <the ASC story link>`, or add the link to `PAGES` in `all_conference.py`.
- `data/d3_all_region.csv` holds the ASC players on D3football.com's All-Region 3 teams (2021–2026; Region 3 is the ASC's region since the 2021 realignment), including the Region 3 Players of the Year. They're matched to tracker players the same way and shown with an "All-Region" label. D3football.com turns away scripted requests, so this file isn't refreshed by the Action. When a new year's teams come out (usually mid-December, at `d3football.com/awards/all-region/<year>/<year>-d3football-all-region-3`), copy the ASC rows in by hand, or ask Claude to read the page in a browser and add them.
- `data/d3_all_america.csv` holds the ASC players on D3football.com's All-America teams (first through fourth team, plus the national Players of the Year), kept by hand the same way. It covers 2023–2025 so far. The 2026 team is usually announced around Dec. 21 at `d3football.com/awards/all-americans/<year>`. An All-American's badge takes priority on the page.

## Your part: `data/overrides.csv`
Edit this file on GitHub to correct the tracker or add players the search can't find:

| status | effect |
|---|---|
| `confirmed` | marks a "Likely" player In portal, or adds a missing player (fill in `url`) |
| `not_portal` | hides a false positive |
| `committed` | marks a player committed elsewhere; put the new school in `note` |

## Daily email
When a scan finds new players, or a Likely player posts with portal wording, the workflow opens an issue titled "New portal entries YYYY-MM-DD" that @-mentions you. GitHub emails it to you. No issue is opened on quiet days. Close each issue once you've read it. If emails don't arrive, check github.com/settings/notifications: "Participating, @mentions and custom" should have Email turned on.

## Adding a player's handle
Handles are what find players who never name their school. Two ways to add one:
- **From your phone or browser:** Issues → New issue → **Add player handle**. Pick the school, enter the name and @handle, and optionally paste their portal post link. A workflow adds the handle to `data/handles_manual.csv`, puts the player on the tracker if you gave a link, rebuilds the page, and closes the issue with a comment. Only issues you open trigger it.
- **Locally:** `py add_handle.py etbu "John Doe" @johndoe [post_url]`, then commit and push.

## Set up on GitHub (one time)
1. Create a new repository on GitHub and push this folder to it. It can be **public**: Actions and Pages are free for public repos, and `.env` is never committed. Phone numbers and emails are removed from saved posts.
2. **Settings → Secrets and variables → Actions → New repository secret**: name `X_BEARER_TOKEN`, value = your bearer token.
3. **Settings → Pages**: Source = *Deploy from a branch*, Branch = `main`, folder = `/docs`.
4. **Actions → Daily portal scan → Run workflow** to test it now. After that it runs every day at 13:00 UTC.

## Cost
X bills per post read (about $0.005 each, as reported). A daily run reads posts newer than the last run, so a quiet day costs pennies. Busy portal weeks cost more, but never past the caps: `--max-posts 200` for the X search (about $1) and `--max-per-user 30` per player account in the teammate scan. When a cap stops a search or an account early, the rest is saved as a backlog (`_backlog` in `x_state.json`, `backlog` in `teammate_state.json`) and read first on the next run, so busy days are spread over the following days instead of skipped. X search only reaches back 7 days, so a backlog older than that is dropped (the log says so; `x_search.py --archive` can recover it). Check usage in the X Developer Console. To spend less in the off-season, change the cron in `.github/workflows/daily.yml` to weekly (`0 13 * * 1`).

## Run locally
Put `X_BEARER_TOKEN=...` in a `.env` file in this folder, then:
```
py build_watchlist.py
py x_search.py --max-posts 100
py teammate_scan.py --max-per-user 30
py player_stats.py
py all_conference.py
py build_tracker.py
```
Useful extras:
- `x_search.py --dry-run` prints the queries without making any API calls.
- `x_search.py --archive --start YYYY-MM-DD` searches older posts.
- `discover_handles.py` finds handles through reposts: `--retweeters POST_ID`, `--reposts-of HANDLE`, `--portal-scan POST_ID --since YYYY-MM-DD`, plus `--save` to keep what it finds.

## Files
| File | What it is |
|---|---|
| `schools.json` | ASC football schools: roster URL, site platform, name aliases, official X accounts. Edit when membership changes. |
| `data/watchlist.csv` | One row per rostered player, including X/Instagram handles when known. |
| `data/roster_prev.csv` | Last season's roster entries for players missing from this season's page (Sidearm schools). The tracker uses it only for position and class, shown as e.g. "Jr. on 2025 roster"; the X scans don't read these players. |
| `data/handles_manual.csv` | Handles found by hand or automatically. Merged on every run. |
| `data/x_posts.jsonl` | Every portal-style post found (phones and emails removed). |
| `data/overrides.csv` | Your corrections and additions. |
| `data/player_stats.json` | Season stats and games played from each school's stats page. |
| `data/all_conference.csv` | ASC all-conference teams and awards, by year. |
| `data/d3_all_region.csv` | D3football.com All-Region 3 picks from ASC schools, by year (kept by hand). |
| `data/d3_all_america.csv` | D3football.com All-America picks from ASC schools, by year (kept by hand). |
| `tracker_template.html` | The tracker page's layout, styles and script; `build_tracker.py` fills in the data. |
| `data/tracker.csv`, `docs/index.html` | The tracker output. |
| `recruits.py`, `recruits_template.html` | The UMHB recruiting search and its page. |
| `data/recruits.json`, `docs/recruits.html` | Recruits, their UMHB offer or commitment, and their other offers; the recruiting page. |
| `high_school.py`, `uil_schools.py`, `data/uil_football.csv` | Finds a recruit's high school; builds the list of UIL football classes and divisions. |
| `data/colleges.csv` | College names, X accounts and other spellings, used for offers on both pages. |
| `data/recruit_state.json` | Where the recruiting search left off. |
| `data/x_state.json`, `data/teammate_state.json` | Where each search left off, so runs only read new posts. |

## News aggregators
`data/aggregators.csv` lists news, edits and agency accounts that post portal news (e.g. @AGEDITS32, @CollegeFBPortal). Each day's search looks for their posts that say "portal" and name an ASC school. Search returns only matching posts, so a busy national account costs only its ASC posts. Posts are credited to the player they name or @-tag. A post about a player we don't know yet shows up as "@theirhandle" (add their name in `handles_manual.csv`). To follow another account, add a line to the file on GitHub.

## Offers and commitments
The daily teammate scan already reads every known player's new posts, so it also picks out offers ("Blessed to receive an offer from…", walk-on offers) and commitments ("Committed to…", "COMMITTED!!! @team", "decided to commit to…", "transferring to…", "Signed! @team") from each player's own posts, at no extra cost. They're saved in `data/player_updates.jsonl`. The tracker has an Offers column listing each school (linked to the post, marked walk-on where it applies), and a commitment changes the status to **Committed** with the school and a link; the daily email lists new commitments and offers. The school is read from the post ("offer from X", "committed to X", capitals tidied). If the post doesn't name it, the attached graphic is read with OCR for a college name (e.g. "SUL ROSS STATE UNIVERSITY"), skipping the player's own school. Failing both, the account the post tags is shown as @handle. `school_from` in `player_updates.jsonl` records which one was used (post, image or tag). Phrases like "uncommitted" or "committed to the process" don't count. A `committed` row in `overrides.csv` still sets the status by hand. Only players with a known X handle are covered, and only posts from this season. A player the X search finds by their own portal post is added to `handles_manual.csv` automatically, so their later posts are read too. To pick up offers posted before this feature existed, run the workflow with `rescan_since` (e.g. `2026-11-15`). A cheaper way for portal players is `catch_up_since`: it searches their own posts since that date for commitment and offer wording and pays only for matches (at most 400 posts, about $2).

## UMHB recruiting tracker
`recruits.py` builds a second page, `docs/recruits.html` (linked from the tracker), of players who post an offer from or a commitment to Mary Hardin-Baylor, high-school recruits and transfers alike.

- **Schedule.** It has its own workflow, **Actions → UMHB recruiting scan** (`recruiting.yml`), daily at 13:30 UTC, 30 minutes after the portal scan. The two never overlap: if one is running, the other waits. A failed X search turns the run red, but whatever was found is still saved.
- **Daily search.** X posts from the last 7 days with offer or commitment wording ("offer", "committed", "PWO"…) that name UMHB ("UMHB", "Mary Hardin-Baylor", "Cru Football", "Cru Nation"), tag @CruFootball or @CruSports, or tag a known UMHB coach. Reposts and the team's own posts are skipped. So are UMHB's own players, ASC team accounts, news aggregators, and posts congratulating someone else ("Congrats @kid…", "Huge for…") or written by a coach. When an aggregator or promoter (e.g. @FarrellPromo) announces a named player's UMHB offer, the player is saved instead, if one of the accounts tagged in the post matches the name; otherwise the offer is only listed in the email. A post counts when the school it names is UMHB (the same rules as portal offers). When the words don't say which school, the graphic is read with OCR.
- **Look back.** The daily search only sees the last 7 days. To find older UMHB offers, run the workflow by hand with a **since** date. It reads newest to oldest, up to its own cap (1,000 posts, about $5). If it hits the cap, run it again with the same date and it continues where it stopped. New recruits' other offers are then looked up 200 posts per run, so a big look back can take a few daily runs to fill in.
- **Other offers.** The first time a recruit is found, their own offer and commitment posts from the last two years are searched once (`from:handle` on X's full-archive search, up to 40 posts). Each offer's school comes from the post, then the graphic, then the tagged account; ASC team accounts are shown as the school's name. Their X bio gives position and recruiting class ("WR/DB", "Class of 2027"). Recruits who haven't committed are rechecked weekly for newer posts only.
- **Statuses.** Offered, Committed (to UMHB) and Committed elsewhere. A player also on the portal tracker gets a Portal tag; anyone else whose bio says transfer or JUCO gets a Transfer tag.
- **Hudl.** Each recruit's Hudl profile is linked on the page. It comes from their X profile, or else from a Hudl link in their own posts if the Hudl page has their name. Recruits without one are searched at most once a month (up to 5¢ each, 50 posts per run).
- **High school.** Each recruit's high school comes from their Hudl page, or else their X bio, at no X cost. Texas public schools also show their UIL football class and division (e.g. "5A D2") from `data/uil_football.csv`. 6A has no division because the UIL splits it only for the playoffs. Private and out-of-state schools show the name only. The list covers the 2026 and 2027 seasons; when the UIL posts the next alignment (early 2028), update the file names in `uil_schools.py` and run it.
- **"Opportunity" posts.** "Blessed to have the opportunity to play at UMHB" counts as an offer even without the word. Posts looking back, and camps or visits, do not.
- **School names.** `data/colleges.csv` gives each college one name, plus its X accounts and other spellings, so a school appears once however the player writes it. When a post says "offer from @account" and the account isn't listed, the scan looks up its profile once (about 1¢) and adds it. To fix a name, edit that file; the page picks it up on the next run.
- **Football only.** A post counts when it, the player's X bio or their Hudl page points to football. Posts about other sports are skipped. If the sport isn't clear, the post is listed in the email but not added to the page.
- **Coaches.** Recruits often tag the coach instead of the team. Add coach X handles to `"coach_x"` under UMHB in `schools.json`. A coach account is also added to the search by itself once recruits from 3 different high schools have tagged it in UMHB offer posts; that keeps their own high-school coaches out.
- **Email.** New UMHB offers and commitments, recruits' new offers, and recruits committing elsewhere are emailed in their own issue, titled "UMHB recruiting YYYY-MM-DD". Quiet days send nothing.
- **Cost.** About $0.005 per post read. The daily search is capped at 100 posts and the per-recruit lookups at 200 (`--max-posts`, `--max-research` in `recruiting.yml`, or set them when you run it by hand), so a run costs at most about $1.50; a new recruit usually costs 2–20¢. Recruits waiting when the cap is reached are looked up on the next run.
- **Gaps.** Offers that aren't posted publicly, private accounts, and posts that only tag a coach we don't know yet. Phone numbers and emails are removed from saved posts and bios. Most recruits are high-school students: the page shows only what they posted publicly.
- **Other schools.** The code takes `--school`, but the page and workflow are set up for UMHB only; another school would need its own page file.

## Image OCR
Many announcements are just a graphic. The Action installs Tesseract (free OCR), and `teammate_scan.py` reads the photos on posts that have no portal wording, but only when the author is a rostered player or names the school in their bio. Hits show `+ocr` in `found_via`. A screenshot of a player's NCAA Transfer Portal record ("Transfer Portal" with fields like Date Entered, Status, Institution) counts as a portal entry and shows `+screenshot`. When an account only shares a roster player's name, the photos are read too: the school or a matching position in the image confirms him, and another school's name (e.g. a Campbell player with the same name) rules him out. To re-check older reposts, go to **Actions → Daily portal scan → Run workflow** and set `rescan_since` (e.g. `2026-11-01`) and optionally `school` (e.g. `umhb`). A rescan re-reads up to 30 posts per account, about $0.15 per account.

## Known gaps
- Image-only posts are found only if a known teammate reposts them (or the player is a known account), and OCR can miss heavily stylized lettering.
- Howard Payne and Schreiner have no known player accounts yet. Add handles to `handles_manual.csv` to cover them.
