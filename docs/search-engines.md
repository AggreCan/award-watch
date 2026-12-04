# Search engines and traffic counts

Three things tell the operator how people find and use the site, and none of
them adds a cookie or a script to the pages:

1. Google Search Console and Bing Webmaster Tools: which searches show the
   site, how often people click, and which pages the engines have indexed.
   Each needs one DNS record to prove the domain is ours.
2. IndexNow, which tells the engines that take it (Bing and others, not
   Google) which pages changed. The nightly run submits them itself after
   each deploy (section 5); Cloudflare's Crawler Hints can stay on beside it.
3. The Worker's own counts in Workers Analytics Engine (`site/src/views.ts`):
   one data point per response, holding the route template, the page
   language, the country code Cloudflare's edge attaches, the referring
   site's host name, the status code, whether the request came from a bot
   or a person, and for a person the device class and a daily visitor code
   (a hash that changes every UTC day), plus, for an Atom feed, the file and
   the subscriber count a feed reader states. No IP address, user agent,
   cookie, full referrer or raw path is written. The Data page says so in
   both languages. The nightly run keeps a daily roll-up, Search Console's
   daily figures and a monthly report in R2 (section 6).

Before any of that, two settings a new zone lacks: without them plain HTTP
is served without a redirect, and `www.awardwatch.ca` serves a full copy of
the site instead of redirecting to `awardwatch.ca`. Search engines treat the
copies as duplicates, and the canonical tags (which always name
`https://awardwatch.ca`) only partly make up for it.

Everything below is done in the Cloudflare dashboard, signed in as the
project's Cloudflare account, or in accounts made for the project. The
workflow's API token cannot edit DNS or zone settings, by design, so none of
this can be scripted from the repository.

## 1. Always Use HTTPS

1. Cloudflare dashboard, the `awardwatch.ca` zone, SSL/TLS, Edge
   Certificates.
2. Turn on Always Use HTTPS. Every `http://` request now gets a 301 to the
   same `https://` address at the edge, before the Worker runs, so the
   redirect costs no Worker request.
3. Leave HSTS off for now. Once the redirect has run for a few weeks without
   trouble, HSTS can be turned on from the same page; it is hard to undo,
   because browsers remember it for its full max-age.

Check: `curl -sI http://awardwatch.ca/` from a terminal answers `301` with
`Location: https://awardwatch.ca/`.

## 2. Redirect www to the apex

`www.awardwatch.ca` is a Worker custom domain (`site/wrangler.jsonc`), so it
has a DNS record and a certificate. Keep both, and send its traffic to the
apex with a redirect rule, which runs at the edge before the Worker.

1. The `awardwatch.ca` zone, Rules, Overview, Create rule, Redirect Rule. The
   template "Redirect from WWW to root" fills in most of it.
2. Rule name: `www to apex`.
3. When incoming requests match: custom filter expression, field Hostname,
   operator equals, value `www.awardwatch.ca`.
4. Then: URL redirect, type Dynamic, expression
   `concat("https://awardwatch.ca", http.request.uri.path)`, status code 301,
   Preserve query string on.
5. Deploy. The Free plan allows ten redirect rules; this uses one.

Check: `curl -sI "https://www.awardwatch.ca/tenders?lang=fr"` answers `301`
with `Location: https://awardwatch.ca/tenders?lang=fr`.

## 3. Google Search Console

Google needs a Google account. Make one for the project, in the project's
browser profile, never signed in alongside a personal Google account. At the
sign-up page choose "Use your existing email" and give the project's
plus-alias address, so no Gmail mailbox is created. Google may ask for a
phone number. The account name can be `Award Watch`; it is not shown on the
site or in search results.

1. Open `search.google.com/search-console`, Add property, choose Domain (not
   URL prefix), enter `awardwatch.ca`. A domain property covers `http`,
   `https` and `www` at once.
2. Google shows a TXT record that starts `google-site-verification=`. Copy
   the whole value.
3. If Google offers to configure the record for you through Cloudflare,
   decline: that sign-in would grant Google access to the Cloudflare
   account. Add it by hand instead.
4. Cloudflare dashboard, the zone, DNS, Records, Add record: type TXT, name
   `@`, content the copied value, TTL Auto. Save.
5. Back in Search Console, Verify. DNS changes on Cloudflare usually show
   within minutes; if the check fails, wait an hour and try again.
6. Leave the TXT record in place for good. Removing it unverifies the
   property.
7. Sitemaps, in the left menu: enter `sitemap.xml` and Submit. The file is
   the index of the per-part sitemaps the nightly run writes;
   `robots.txt` names it too.

Search Console keeps 16 months of search data. The Worker's own counts last
three months in Analytics Engine and are kept after that by the nightly
roll-up (section 6).

## 4. Bing Webmaster Tools

Bing's index also serves DuckDuckGo, Ecosia and Yahoo.

1. Open `bing.com/webmasters` and sign in with the project's Google account
   from step 3 (Bing accepts Google, Microsoft and Facebook sign-ins), so no
   further account is needed.
2. Once the Google property is verified, choose Import from Google Search
   Console. Bing reads the verified property and its sitemap and needs no
   DNS record of its own. This is the quickest path.
3. Without the import: Add a site, `https://awardwatch.ca/`, and choose the
   DNS method. Bing shows a CNAME record (a name made of letters and digits,
   pointing to `verify.bing.com`). Add it in the Cloudflare zone with proxy
   status DNS only (the grey cloud): a proxied record answers with
   Cloudflare's addresses and the check fails. Verify, then leave the record
   in place.
4. Sitemaps: Submit sitemap, `https://awardwatch.ca/sitemap.xml`.

## 5. IndexNow

Bing reads the sitemap, but with tens of thousands of organization and
notice pages its crawl takes weeks to come back to a page that changed. IndexNow lets the site name the
changed pages itself, and Bing and the other engines that share the protocol
take that as a cue to crawl them. Google does not take IndexNow and is
unaffected.

### What the nightly run sends

After a deploy that worked and that the smoke test did not find broken, the
workflow step "Tell IndexNow which pages changed" runs

```
python -m awardwatch_pipeline.nightly indexnow --db data/awardwatch.sqlite --since <run start> \
  --site-url https://awardwatch.ca
```

(`pipeline/awardwatch_pipeline/indexnow.py`). It selects, in this order:

- every tender notice open on the data date with a version first seen during
  the run (a new notice or an amendment), the sitemap's first part;
- the fixed pages in `FIXED_PAGES` (the home page and the list pages that
  follow the nightly data, the monthly record's index among them), each
  province's and territory's page right after their index (`/provinces`,
  since 2026-11-22), then the monthly record's newest month (`/monthly/<YYYY-MM>`), the one a late
  notice moves most;
- the other notices with a version first seen during the run (closed on the
  data date), and the category pages all those notices fall in;
- every buyer and organization page whose row changed during the run.
  `--since` is the time in `data/out/run_started.txt`, written as the
  pipeline step starts. The organizations stage rewrites
  `organizations.updated_at` only when a value on the profile changed, and a
  new organization row carries the time it was first written. Since
  2026-11-22 an organization is sent only when its last record
  (`organizations.last_seen`) falls in the 24 months to the data date
  (`export_static.active_since`): the site marks any other profile
  `noindex`, and a page that asks not to be indexed is not announced.

At most 20,000 URLs a night, in that order, the most recently changed first
within each kind, so the open notices go first whatever the night's size. A
night with more (a change to the name rules re-keys every organization)
leaves the rest to the sitemap, which lists every profile with its `lastmod`. The list
goes to the shared endpoint, which passes it to every participating engine,
in batches of at most 10,000 URLs:

```
POST https://api.indexnow.org/indexnow
Content-Type: application/json; charset=utf-8
User-Agent: AwardWatch/<version> (+https://awardwatch.ca; https://awardwatch.ca/corrections)

{"host": "awardwatch.ca", "key": "<key>", "keyLocation": "https://awardwatch.ca/<key>.txt",
 "urlList": ["https://awardwatch.ca/", "https://awardwatch.ca/tenders", ...]}
```

The step's log gives the counts. On the runner the list sent is in
`data/out/indexnow/urls.txt`, and `--dry-run` writes that list without
sending anything.

### The key

The key is the 32-character text in `INDEXNOW_KEY`
(`pipeline/awardwatch_pipeline/indexnow.py`). The site serves it at
`https://awardwatch.ca/<key>.txt` from `site/public/<key>.txt`, a file whose
entire content is the key, with no newline. An engine fetches that file to
check that a submission comes from the site. The key is public by design, so
there is no secret to set, and a pipeline test fails when the code and the
file disagree.

To change the key: 32 new lowercase hex characters, the file renamed and its
content replaced, and `INDEXNOW_KEY` changed, all in one commit. The new key
is in use from the next nightly run, whose deploy publishes the new file.

### Outcomes

The outcome goes to the run status as `indexnow` and to `LAST_RUN.md` as
"IndexNow: <outcome>".

| Outcome | Meaning |
|---|---|
| `submitted <n> URLs` | every batch answered 200 (submitted) or 202 (received, the key check still pending) |
| `not verified (403)`, `not verified (422)` | the endpoint refused the key while the site serves the key file correctly (the run fetches it to check). Seen on the first night of a new key, before the endpoint had fetched and verified it; the same request was accepted a few hours later. Nothing to fix; the next night tries again |
| `rejected (400)`, `rejected (403)`, `rejected (422)` | 400: the request was malformed. 403 or 422 with a key file that does not answer 200 with the key as its content: the file is missing or wrong. Nothing more is sent that night, and the step exits 1 so it shows red |
| `rate limited` | 429, too many requests. Nothing more is sent that night |
| `failed` | no answer, or a 500 to 599, on the first try and on the retry 10 seconds later; or the step could not run (no start time, no database) |
| `off` | the repository variable `INDEXNOW_ENABLED` is `false` |
| `not run` | the step did not run: the deploy failed or the smoke test found it broken |

Only a rejection is an item needing attention ("IndexNow: rejected; check
the key file"). A rate limit or a failure clears by itself, and the pages
stay in the sitemap meanwhile. No outcome stops the run. Pages a night did
not get through are not queued for the next; the sitemap carries them.

### When it reads rejected

The engines could not match the request with the key file, so the key file
is the first thing to check:

1. Open `https://awardwatch.ca/<key>.txt`, with the key from `INDEXNOW_KEY`.
   It must answer 200 with the key as its entire content.
2. A 404: the file is missing from `site/public` or the last deploy did not
   carry it. Check that it is committed and that the deploy step succeeded.
3. A 403 or a challenge page: a rule in the zone refuses the request. The
   file must be open to crawlers like any page.
4. Another text: the file and `INDEXNOW_KEY` disagree. The pipeline test
   catches this before a push; fix whichever one changed.
5. A 422 with a good key file: the URLs name a host other than the one
   serving the file, usually the repository variable `SITE_URL` (the step
   falls back to `https://awardwatch.ca` only when the variable is empty).

The next nightly run submits again once the cause is fixed.

### Turning it off

GitHub, the repository, Settings, Secrets and variables, Actions, Variables:
set `INDEXNOW_ENABLED` to `false`. Any other value, or no variable, leaves it
on. While it is off the step writes `off` and sends nothing.

### Cloudflare's Crawler Hints (optional)

1. The zone, Caching, Configuration, Crawler Hints: On.
2. Cloudflare then sends IndexNow notices of its own when content it serves
   changes, handling its side of the protocol itself. It costs nothing.

The operator can leave it on beside the nightly submission; neither depends
on the other.

## 6. Reading the counts

The counts are read day to day and kept as a lasting record of the site's
audience. Cloudflare's dashboards show a window and keep nothing, so the
nightly run keeps three files in R2: the daily roll-up of the Worker's own
counts, Search Console's daily figures (with each day's top pages and
queries, and a nightly index sample), and a report per month. Since
2026-10-30 every count separates people from crawlers, and since 2026-11-19
browser-shaped requests from hosting networks and the closed response form
are counted apart from both. Beside them, for the
operator only, it keeps the account funnel's daily figures (below).

### What one data point holds

| Column | Holds | Example |
|---|---|---|
| `index1` | the route template (the sampling key) | `/organizations/:id` |
| `blob1` | the route template | `/organizations/:id` |
| `blob2` | the kind: `page`, `api`, `download`, `form`, `feed`, `hook`, `file` or `other` | `page` |
| `blob3` | the page language | `fr` |
| `blob4` | the country code from Cloudflare's edge, empty when absent (`T1` is Tor) | `CA` |
| `blob5` | the referring site's host name, empty when none | `news.google.com` |
| `blob6` | the request method | `GET` |
| `blob7` | feeds only: the feed file, empty when no file was served (empty on every other point) | `feeds/canada/tenders.xml` |
| `blob8` | the class: `bot` or `human` (from 2026-10-30), `hosted` or `closed` (from 2026-11-19; below) | `human` |
| `blob9` | `desktop`, `mobile` or `tablet`, read from the user agent; empty for a bot | `mobile` |
| `blob10` | people only (`human`): the daily visitor code, 16 hex characters; empty for every other class and while `VIEWS_SALT_KEY` is not set | `79b509108f501ba3` |
| `blob11` | the verified-bot category Cloudflare's edge gave the request, empty when it gave none (from 2026-11-14) | `Search Engine Crawler` |
| `blob12` | the version of the rule that set `blob8` (`AGENT_RULE`): `2` from 2026-11-19 | `2` |
| `double1` | the status code | `200` |
| `double2` | feeds only: the subscriber count the feed reader stated, 0 when none | `12` |

The positions never move: the roll-up reads older days with the same
columns, and a point written before 2026-10-30 reads back with empty strings
in `blob7` to `blob10`, one before 2026-11-14 with an empty `blob11`, one
before 2026-11-19 with an empty `blob12`.

The category is how the Worker tells a search engine's own crawler from a
request that only writes its name. Googlebot and Bingbot, verified under
"Search Engine Crawler" and named in the user agent, are never held to the
per-address page cap (`searchEngine` in `site/src/limits.ts`): Google reads
no `Crawl-delay` and slows its crawl of a whole host when it meets 429s,
and Bing's group in `robots.txt` carries no delay. The edge gives the same
category to some crawlers of AI indexes (KeenableBot, ExaSearchBot and
OAI-SearchBot on 2026-11-14), so the name is required too, and those keep
the budget of *AI crawlers* below.

A path that matches no route is stored as `other`, never as written, since a
mistyped or pasted address could hold anything. Downloads keep their file
name (the list is fixed). The dataset is `awardwatch_views`.

Every route the Worker serves has its template (`routeTemplate`). From
2026-11-19 these are counted by name where they were `other` before: the
plans page `/pro` and the briefing sample `/pro/briefing-sample` (its framed
message `/pro/briefing-sample/message/:scheme`, kind `file`, part of that
page); a published contract `/contracts/:dept/:reference`; the record tables
`/organizations/:id/records`, `/buyers/:id/records` and their `.csv` files;
a radar window's `/expiring/:window/rows.csv`; the contract sitemaps
`/sitemap-contracts-:n.xml` and each of the pipeline's sitemap parts
(`/sitemap-open-tenders-:n.xml`, `/sitemap-pages-:n.xml`,
`/sitemap-active-organizations-:n.xml`; until 2026-11-21 also
`/sitemap-other-organizations-:n.xml`, now no route and counted `other`,
so the counts say which part a search engine reads; the index, the guides'
part and an older numbered part stay `/sitemap.xml`); `/interest/stop`; the
directory's old address
`/organizations/directory` (a redirect, counted before as a profile); the
operator's console as `/admin` and `/admin/:rest` (kind `other`, so the
operator's own work is never a reader's page view); and the account's
addresses by section, never by an id or a secret: `/account`,
`/account/<section>` and `/account/<section>/:rest` for the sections the
accounts' routes file lists (`sign-in`, `check`, `stop`, `billing`,
`searches`, `watches` and the others), `/account/<section>/:file.csv`,
`/account/calendar/:id.ics` (kind `download`), the dashboard's three reads as
`/account/dashboard/:read` (kind `file`, fetched by its script), and the
payment service's notices as `/account/billing/webhook` (kind `hook`).
The monthly record is counted as `/monthly`, `/monthly/:month` (kind
`page`), and its tables' files as `/monthly/:month/:table.csv` and
`/monthly/months.csv` (kind `download`).
`other` now holds only paths that match no route: probes such as
`/wp-login.php`, mistyped addresses, an unknown section under `/account`.

**Bot or human** (`site/src/views.ts`, `agentClass`). A request is a bot when
Cloudflare's edge gives it a verified-bot category (`request.cf.verifiedBotCategory`,
any value: search engines, monitors, feed fetchers), when the user agent is
missing or not shaped like a browser's (every browser starts `Mozilla/` or,
for old Opera, `Opera/`), when the user agent holds one of the crawler words
(bot, crawl, spider, slurp, fetch, python-requests, curl, wget, headless,
the site's own `awardwatch`, and a few more listed in the code), when a
browser-shaped user agent comes with none of the Fetch Metadata headers
(`Sec-Fetch-Mode`, `Sec-Fetch-Dest`, `Sec-Fetch-Site`) that every current
browser sends, and always for a feed poll. The payment hook counts as a bot
by its sender's user agent, which is not shaped like a browser's; nothing
forces it by its kind. Browsers
older than Chrome 76, Firefox 90 and Safari 16.4 send none of those headers,
so the few still in use count as bots. Everything else is human: a person's
browser, or a crawler that copies a browser's headers as well, which no
header can tell apart. "bot" is not matched inside "Cubot", a phone maker
whose model names appear in ordinary Android user agents.

**Hosted and closed** (`audienceClass`, from 2026-11-19). A request the rule
above would count as a person's is counted as `hosted` when Cloudflare's edge
says it came from one of the largest hosting and cloud networks
(`request.cf.asn` in `HOSTED_ASNS`), and as `closed` when it opens the
response form `/organizations/:id/respond`, which `robots.txt` closes to
every crawler, by GET or HEAD from anywhere but that organization's page (or
the form itself). Neither is counted as a person or as a bot; each has its
own count, and the point keeps the class alone, never the network's number
or name.

Why: from 2026-11-13 a crawler pool with browser-shaped user agents and
Fetch Metadata headers was counted as people, about 82,000 page views on
2026-11-14, all "desktop", from the US and Hong Kong, reading organization
pages, contract history pages and the response form (2,890 times in one
day). People browse from home, office and mobile networks; programs run in
data centres. A browser on a page of the site sends that page as `Referer`
(the site's policy keeps the path on its own pages), so a person reaches the
form from the profile's link, while a crawler that ignores `robots.txt` asks
for it directly. `hosted` is decided first, so `closed` counts the form's
requests the network list does not catch.

The list (`HOSTED_ASNS` in `site/src/views.ts`, dated by
`HOSTED_ASNS_LISTED`, 2026-11-19): Amazon Web Services 16509 and 14618,
Microsoft 8075, Google 15169 and Google Cloud 396982, Oracle Cloud 31898,
Alibaba Cloud 45102 and 37963, Tencent 132203 and 45090, Huawei Cloud 136907
and 55990, DigitalOcean 14061, Akamai Connected Cloud (Linode) 63949, Vultr
20473, OVH 16276, Hetzner 24940, Contabo 51167, Scaleway 12876, Zenlayer
21859; holders as the regional registries (ARIN, RIPE NCC, APNIC) record
them. Left out on purpose because people's own browsing passes through them:
Cloudflare 13335 (the WARP app), Akamai 20940 and 36183 and Fastly 54113
(Apple's iCloud Private Relay), and the commercial VPN hosts M247 9009 and
Datacamp 60068. To change the list, edit the constant and its date; a test
holds the left-out networks out.

What it costs a real reader: a person at an office whose traffic leaves
through a cloud desktop or a cloud proxy on one of those networks (Microsoft
and Google included) is counted as `hosted`, and a browser or extension that
drops `Referer` on the site's own pages counts the form as `closed`. A
person on a home connection, a phone on a mobile network, Private Relay or
WARP is unaffected. A crawler pool on residential addresses is not caught by
the list; its form requests still are. The cost on the Worker is a set
lookup a request and, for the form alone, one parse of `Referer`; no
statement (`test/cpu-budget.test.ts` holds a counted page to its bound).

**Device** (`deviceClass`): tablet for iPad, Kindle, Silk, PlayBook,
"Tablet", or Android without "Mobile"; mobile for "Mobi", iPhone, iPod,
Windows Phone, BlackBerry, Opera Mini, or the client hint
`Sec-CH-UA-Mobile: ?1`; desktop otherwise. iPadOS asks for desktop pages and
says "Macintosh", so most iPads count as desktop.

**The visitor code** (`visitorHash`): SHA-256 of the day's salt, the client
address (`cf-connecting-ip`) and the user agent, separated by newlines, cut
to 16 hex characters. The day's salt is HMAC-SHA-256 of the UTC date
(`YYYY-MM-DD`) under the Worker secret `VIEWS_SALT_KEY`. The address and the
user agent are hashed and dropped; the code changes at midnight UTC; without
the secret no one can compute a code from an address. Whoever holds the
secret could recompute a past day's salt and test a known address against
the codes still in Analytics Engine (three months), so the secret lives only
in the Worker. The roll-up only ever asks for how many distinct codes there
are (`count(DISTINCT blob10)`, or for engaged visitors an inner query that
groups by code inside Analytics Engine and answers with the number of
groups), so no code reaches R2. The Data page says all this in both
languages.

The Atom feeds are the one static file counted. `site/wrangler.jsonc` runs
the Worker first for `/data/feeds/*` (`run_worker_first`), and the Worker
serves the file from the assets binding with the same headers, a five-minute
cache and the reader's conditional request passed on (a reader that has the
file gets a 304). Every feed poll is one point under the template
`/data/feeds/:file` with kind `feed`. Readers that poll for many people say
how many in their user agent, for example
`Feedly/1.0 (+https://feedly.com/poller.html; 12 subscribers; like FeedFetcher-Google)`
or `inoreader.com; 9 subscribers`. The Worker keeps only that number, in
`double2`; the user agent itself is never written. The file name goes in
`blob7` only when the file was served (200 or 304), so a typed path that
found nothing is never stored. Other static files under `/data/`,
`/fonts/` and `/figures/` (the guides' images) never reach the Worker and are
not counted, and neither is a request
the per-address limits answer with 429. Feed polls have their own cap in the
Worker (`FEED_LIMIT`, 600 a minute per address, `site/src/limits.ts`), so a
feed service polling many feeds from one address is not refused.

Limits: data points written match the Worker's requests; 10,000 read queries
a day; data kept for three months.

### The visitor code's secret

Without `VIEWS_SALT_KEY` the Worker writes an empty code and the roll-up
leaves the visitor columns blank; everything else is counted. To set it,
from `site/` on the project account's machine:

```
openssl rand -hex 32
npx wrangler secret put VIEWS_SALT_KEY
```

Paste the 64 hex characters when Wrangler asks. The secret survives every
deploy. Keep no copy: nothing ever needs it outside the Worker, and a lost
secret only means a new one (that day's visitors are then counted under two
salts, so set or change it close to midnight UTC; the roll-up blanks the
visitor columns of any day on which a person's request carried no code).

### The token

The workflow's `CLOUDFLARE_API_TOKEN` cannot read analytics and is not given
that permission. The nightly roll-up reads with a second token that can do
nothing else:

1. Cloudflare dashboard, signed in as the project account: My Profile, API
   Tokens, Create Token, Custom token.
2. Name `analytics read`. Permissions: Account, Account Analytics, Read.
   Account resources: the project account only. No zone permissions, no
   other account permissions. No IP filtering (the GitHub runners' addresses
   change).
3. GitHub, the repository, Settings, Secrets and variables, Actions, New
   repository secret: name `CLOUDFLARE_ANALYTICS_TOKEN`, the token as the
   value.

Until the secret exists, the step logs "no analytics token; nothing rolled
up" and the run status reads `views_rollup: no token`. The first night with
the secret rolls up every day Analytics Engine still holds.

### What the nightly run keeps in R2

The workflow step "Roll up the audience counts" runs
`python -m awardwatch_pipeline.nightly rollup-views` (`pipeline/awardwatch_pipeline/views_rollup.py`).
It asks the SQL API for every finished UTC day after the newest one in the
summary (normally only yesterday; on the first night, the last 90 days), so
a night that fails is caught up by the next. A day with no data points at all
is not written and is asked again the next night. Each day costs one query,
six more when it has data points (counts, feeds, page views by bot flag,
people's page views by route, distinct visitor codes, distinct codes with a
page view), one more when every page view carries the bot flag (page views
without the rule's version, `blob12`) and, for a day with none, one more
(the `hosted` class's routes), and three or four more when every person's
request that day carried a code (engaged visitors, people's referring hosts,
visitors from search when a search engine referred anyone, visitors on a
phone or tablet).
Files in the `awardwatch-data` bucket:

| Key | What it is |
|---|---|
| `views/YYYY-MM-DD.csv` | one file per day, written once and replaced only if that day is rolled up again |
| `views/summary.csv` | one row per day, every day kept so far |
| `views/search_console.csv` | one row per day of Search Console figures (below) |
| `views/search_pages.csv`, `views/search_queries.csv` | each final day's top 250 pages and top 250 queries in Search Console (below) |
| `views/index_sample.csv` | each night's index sample, one row per page inspected (below) |
| `views/report-YYYY-MM.md` | the monthly report (below) |
| `views/funnel.csv` | the account funnel, one row per day (below); private |
| `views/funnel_line.txt` | the last finished day's line for the operator's email (below); private |

No route on the site reads the `views/` prefix: the download route reads only
`downloads/` and `mirror/`.

The summary is downloaded, extended and uploaded again each night. A download
that fails for any reason other than "does not exist" stops the step, and a
summary that cannot be read (empty, an unknown column, a row without a date)
fails the roll-up, so a shorter file never replaces it. It can always be
rebuilt from the day files. A summary written before a column existed reads
with that column blank.

A day file, header
`date,section,route,kind,lang,country,referrer,status,feed,responses,subscribers,agent,device`
(files written before 2026-10-30 lack the last two), has five kinds of row,
named by `section`:

| `section` | Columns filled | Meaning |
|---|---|---|
| `total` | `responses` | every response the Worker counted that day |
| `kind` | `kind`, `responses` | the day's responses of one kind |
| `count` | `route` to `status`, `responses` | responses for one combination of route template, kind, language, country, referring host and status |
| `feed` | `feed`, `responses`, `subscribers` | one feed file: the day's polls, and the largest subscriber count any reader stated (0 when none did); `feed` is empty for polls of a feed path with no file |
| `audience` | `agent`, `country`, `device`, `lang`, `responses` | page views below status 400 for one combination of class (`bot`, `human`, and from 2026-11-19 `hosted`, `closed`), country, device and language; `agent` is empty for points written before the flag |

`status` is the HTTP status code; `country` and `referrer` are empty when the
request carried none. Counts come from `SUM(_sample_interval)`, so they are
exact while Analytics Engine does not sample and estimates when it does; the
distinct counts of visitor codes would undercount if it ever sampled (this
site's volume is far below where it starts).

The summary, header
`date,responses,pages,api,downloads,forms,feeds,other,feed_subscribers,top_routes,human_pages,bot_pages,unique_visitors,human_visits,human_by_country,human_by_device,human_by_lang,human_by_route,organizations,records,engaged_visitors,search_visitors,phone_visitors,hosted_pages,closed_pages,hosted_by_country,hosted_by_route,plans_pages,sign_in_pages`
(a summary written before a column existed reads with it blank, and the next
night writes it back under the whole header, every older value kept):

| Column | Meaning |
|---|---|
| `date` | the UTC day |
| `responses` | every response counted, people and bots |
| `pages`, `api`, `downloads`, `forms`, `feeds` | responses of kind `page`, `api`, `download`, `form`, `feed` |
| `other` | everything else: the payment hook, `robots.txt`, the sitemaps, the feed index, paths that match no route |
| `feed_subscribers` | the sum over feed files of each file's largest stated subscriber count; a person who follows two feeds counts twice, and a feed read through two services counts only the larger figure |
| `top_routes` | the five route templates with the most responses below status 400, people and bots together, as `route count` pairs separated by semicolons |
| `human_pages` | page views (kind `page`, status below 400) marked human |
| `bot_pages` | page views marked bot |
| `unique_visitors` | distinct visitor codes among people's requests of any kind |
| `human_visits` | distinct visitor codes with at least one page view (any status); approximate, since a code lasts the whole day |
| `human_by_country` | people's page views by country as compact JSON, largest first: the top ten, then `other` for the rest; `unknown` when the edge gave none |
| `human_by_device` | people's page views by `desktop`, `mobile`, `tablet` |
| `human_by_lang` | people's page views by `en`, `fr` |
| `human_by_route` | people's page views by route template, every route |
| `organizations`, `records` | the site's counts from tonight's `stats.json` (organizations; records: award notices, contract history records, published contracts, grant agreements and lobbying communications, the five counts added), on the row for the day before |
| `engaged_visitors` | distinct visitor codes with two or more page views below status 400 (from 2026-11-11, and earlier days by the catch-up below) |
| `search_visitors` | distinct visitor codes with a page view below status 400 whose referring host is a search engine's |
| `phone_visitors` | distinct visitor codes with a page view below status 400 from a device read as `mobile` or `tablet` |
| `hosted_pages` | page views below status 400 of the `hosted` class (from 2026-11-19) |
| `closed_pages` | page views below status 400 of the `closed` class: the response form opened from anywhere but its profile |
| `hosted_by_country` | the `hosted` class's page views by country, compact JSON, the top ten then `other` |
| `hosted_by_route` | the `hosted` class's page views by route template, the top ten then `other` |
| `plans_pages` | people's page views of `/pro` |
| `sign_in_pages` | people's page views of `/account/sign-in` |

The `human_*` columns and the visitor columns count the `human` class
alone: from 2026-11-19 neither `hosted` nor `closed` is in them. The last six
are blank on any day on which a page view carries no rule version (every day
before 2026-11-19, and the deploy's own day), and a 0 there means none. Rows
rolled up before are never rewritten: from 2026-11-13 until the rule, their
people's figures hold the crawler pool (`pool_days` in `views_rollup.py`,
from `POOL_FIRST_DAY` 2026-11-13: every day with people counted and the
class columns blank), and the monthly report and the funnel line say so.

Blanks are deliberate and never mean zero. The eleven people and bot columns
are blank on any day on which a page view carries no bot flag (every day
before 2026-10-30, and the day itself, which mixes points from before and
after the deploy). `unique_visitors`, `human_visits` and the last three
columns are also blank on any day on which a person's request carried no
visitor code (no `VIEWS_SALT_KEY`, or the secret set part way through the
day), and any one of the last three is blank when its answer could not be
read. `search_visitors` is blank on a day whose referring hosts filled a
whole answer (10,000 rows) or named more than 200 search hosts, since a short
list would undercount. The organization and record readings are taken on the
night, so a day rolled up again keeps the reading it had.

**Reading the visitor columns.** `human` means a request with a browser's
headers, and automated browsers that copy those headers pass (from
2026-11-19 not from a listed hosting network, which takes out a pool in data
centres; a pool on residential addresses still passes). In the week to
2026-11-10 such a pool made up most of `unique_visitors`: nearly every code a
single page view, from many countries a day, in bursts at 02:00 UTC. So
`unique_visitors` and `human_visits` count every browser-shaped client, and
the last three columns are the ones to read as people. Each undercounts in
its own way: `engaged_visitors` leaves out everyone who read one page,
`search_visitors` everyone who came by a link, a bookmark or a typed address
(and every browser that sends no referrer), `phone_visitors` everyone on a
desktop. A pool that loads two pages per code, or forges a search engine as
its referrer, or a phone's user agent, would inflate one of them; no header
check can rule that out.

**Search engines** (`SEARCH_ENGINES` in `views_rollup.py`): Google and Yandex
by name with a country or generic ending (`google.ca`, `www.google.co.uk`,
`www.google.com.hk`; not `news.google.com`, not `notgoogle.example`), and
`bing.com`, `duckduckgo.com`, `search.yahoo.com`, `ecosia.org`,
`search.brave.com`, `startpage.com`, `qwant.com` and `baidu.com` with the
hosts under them (`www.bing.com`; not `notbing.com`). The SQL API takes no
backslash in a string, so the pattern cannot run in SQL: the roll-up asks for
the day's referring hosts of people's page views, picks the engines in
Python, and names them in the count's `blob5 IN (...)`. With none, the column
is 0 without a further query.

**The catch-up.** Days rolled up before 2026-11-11 hold blanks in the last
three columns. On a night that rolls up a day (not with `--day`), the roll-up
also fills them on up to 30 such days, newest first: days still inside the
90 days, with all three blank and both `unique_visitors` and `human_visits`
filled. For each it first asks again for the distinct codes with a page view
and goes on only when the answer equals the row's `human_visits`, so a day
Analytics Engine has begun to drop is left blank rather than filled with an
undercount; then the three counts. That is at most five queries a day, 150 a
night. A filled day is never asked again. A query that fails ends the
catch-up for the night and leaves that day as it was; the roll-up's outcome
is unchanged, and the next night goes on. Only the summary row changes; the
day file is not written again.

Nothing in either file identifies a visitor: the queries can read only what
the Worker writes, never ask for a visitor code itself, and the roll-up
blanks any value that does not have the shape the Worker writes before it
is stored.

Outcomes in the run status, as `views_rollup`: `rolled up`, `no data` (no
day had a data point), `no token`, or `failed` (the SQL API failed, the
summary could not be downloaded or read, or an upload failed). Only `failed`
is an attention item. The step never stops the run.

To read the files: Cloudflare dashboard, R2, `awardwatch-data`, folder
`views`, or from `site/` on the project account's machine,
`npx wrangler r2 object get --remote awardwatch-data/views/summary.csv --file summary.csv`
(without `--remote`, Wrangler reads a local simulated bucket). The weekly
backup pull on the operator's PC keeps `views/summary.csv`; add
`views/search_console.csv` and the reports to it if a copy off the account is
wanted.

Nothing needs doing by hand. To look at one day from a machine anyway (within
the 90 days, with `CLOUDFLARE_ANALYTICS_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`
set in the shell), `python -m awardwatch_pipeline.nightly rollup-views --day YYYY-MM-DD`
writes its file to `data/out/views/`.

### Search Console's figures

Search Console keeps 16 months. The workflow step "Import the Search Console
figures" runs `python -m awardwatch_pipeline.nightly import-search-console`
(`pipeline/awardwatch_pipeline/search_console.py`) and appends to
`views/search_console.csv` one row per day after the newest one it holds
(on the first night, everything Search Console still has), header
`date,clicks,impressions,ctr,position,top_queries`:

| Column | Meaning |
|---|---|
| `date` | the day (Search Console's days are Pacific time, as in its own reports) |
| `clicks`, `impressions` | web search totals for the property |
| `ctr` | clicks over impressions, as Search Console gives it |
| `position` | the average position, weighted by impressions |
| `top_queries` | the day's 50 queries with the most clicks, as JSON: `[[query, clicks, impressions, position], ...]` |

Only final data is asked for (`dataState: final`), so a stored day never
changes; the newest two or three days arrive on later nights. A day with no
impressions has no row. At most 120 days are fetched a night, and the next
night goes on. Google leaves out queries made by very few people, and the
file is not published.

Signing in: Google exchanges a JWT signed with the service account's RSA key
for a read-only access token (scope `webmasters.readonly`). The key is loaded
and the JWT signed with the `cryptography` package (a pipeline dependency,
installed by the workflow's `pip install -e ./pipeline`): PKCS #1 v1.5
padding over SHA-256. The key is read from the secret and never written or
logged.

Outcomes, as `search_console` in the run status and "Search Console:" in
LAST_RUN.md: `imported <n> days`, `up to date`, `no credentials` (the secret
is not set; nothing is asked), or `failed` (an attention item and a watchdog
email; the next night catches up, and the file is never replaced by a shorter
one).

**By page and by query** (`search_detail.py`, from 2026-11-19). The totals
cannot say which pages lost the clicks that fell on 2026-11-14, so the same
command then appends, for each final day after the newest one both files
hold, its top 250 pages to `views/search_pages.csv` (header
`date,page,clicks,impressions,position`) and its top 250 queries to
`views/search_queries.csv` (`date,query,clicks,impressions,position`). On the
first night neither file exists and the import starts at 2026-11-01. Each
day costs two requests to the same Search Analytics endpoint (body
`{"type": "web", "dataState": "final", "startDate": D, "endDate": D,
"dimensions": ["page"] or ["query"], "rowLimit": 25000}`) after one date
request for the range, at most 60 days a night. Google sorts by clicks, and
on a day of a few clicks most rows have none, so the rows are ranked here by
clicks, then impressions, then the text. A page on another host is left out;
a query that reads as a person's name (the pipeline's person test) is kept as
one withheld row. Outcomes, as `search_console_detail` in the run status and
"Search Console by page and query:" in LAST_RUN.md: `imported <n> days`, `up
to date`, `no credentials` or `failed` (a notice; the next night catches up).

**The index sample** (`index_sample.py`, from 2026-11-19). Each night the
same command asks Search Console's URL Inspection API about a small fixed
sample of the site's own pages and appends one row per page to
`views/index_sample.csv`, header
`date,kind,path,verdict,coverage,robots,indexing,fetch,last_crawl,google_canonical`:
Google's verdict (`PASS` is indexed), its coverage state (the reason given
when a page is not indexed, for example "Crawled - currently not indexed" or
"URL is unknown to Google"), the robots, indexing and fetch states, the last
crawl's date, and Google's canonical (its path, or "another host"). The
sample is 44 pages: 12 open tender notices published in the 7 days to the
data date (`tenders/open.json`), 12 organizations with an award notice in
the 30 days to it (`awards/recent.json`), 6 of the list pages that follow
the data (with the guides' index and the monthly record's months), 4
guides (their addresses as `site/src/guides.ts` writes them), 6
buyers with an open tender notice (`buyers/index.json`), whose pages list
those notices since 2026-11-21, and 4 of the thirteen provinces' and
territories' pages (`provinces/index.json`), added with those pages on
2026-11-22. Until 2026-11-22 the fifth kind was 6
published contracts; `robots.txt` closes their pages since 2026-11-21, so
Google has nothing to say of them. Each kind is ranked by SHA-256 of a fixed
seed, the kind and the page's path, lowest first. The same pages come back night
after night while they stay in their windows, so the sample rolls slowly.
The kinds are asked in turn, one page of each a round, so a night the time
limit cuts short has still asked about every kind (the first night asked
kind by kind and reached 25 pages and none of the last kind). The addresses are the
ones the sitemaps list.

One request per page, `POST https://searchconsole.googleapis.com/v1/urlInspection/index:inspect`
with `{"inspectionUrl": "https://awardwatch.ca/<path>", "siteUrl":
"sc-domain:awardwatch.ca", "languageCode": "en-US"}`, one at a time, a
second apart, none after seven minutes, and nothing on a night already
sampled. Google's limits are 2,000 inspections a day and 600 a minute for a
property, so the sample is 2% of the day's allowance. The token is the
import's (scope `webmasters.readonly`, which the method accepts). An answer
of 403 stops the sample at once (`not permitted`), 429 stops it (`rate
limited`), and any other failure skips that page. Outcomes, as
`index_sample` in the run status and "Index sample:" in LAST_RUN.md:
`inspected <n>`, `up to date`, `no sample` (the export or the database was
not there), `no credentials`, `not permitted`, `rate limited`, `failed`; the
last three are notices, never an item needing attention, and the night goes
on.

If the index sample reads `not permitted`: Search Console, the property,
Settings, Users and permissions, the service account's address, permission
Full. Restricted is expected to be enough for an inspection, which changes
nothing; the step's log names Google's own message beside the 403.

#### Setting up the service account

Use the project's Google account (section 3), in the project's browser
profile.

1. Open `console.cloud.google.com` and create a project, for example
   `award-watch-audience`. No billing account is needed.
2. APIs & Services, Library: find "Google Search Console API" and Enable it.
3. IAM & Admin, Service Accounts, Create service account: name
   `search-console-reader`. Skip the optional role and user steps; the
   account needs no Cloud permissions.
4. Open the new account, Keys, Add key, Create new key, JSON. A file
   downloads.
5. Search Console, the `awardwatch.ca` property, Settings, Users and
   permissions, Add user: the service account's address (it ends in
   `.iam.gserviceaccount.com`), permission Restricted. Restricted can read
   every report and change nothing.
6. GitHub, the repository, Settings, Secrets and variables, Actions, New
   repository secret: name `GSC_SERVICE_ACCOUNT_JSON`, the whole content of
   the downloaded file as the value. Then delete the file.
7. Only if the property is a URL-prefix property rather than the domain
   property: a repository variable `GSC_SITE` with its address, for example
   `https://awardwatch.ca/`. The default is `sc-domain:awardwatch.ca`.

The next run imports the 16 months Search Console holds. A key does not
expire; to replace one, add a new key, update the secret, and delete the old
key in the Cloud console. An answer of 403 means the account is not a user
of the property (step 5).

### The monthly report

The workflow step "Write the monthly audience report" runs
`python -m awardwatch_pipeline.nightly views-report` (`pipeline/awardwatch_pipeline/views_report.py`)
on the first run of each UTC month: every night it asks R2 whether
`views/report-<last month>.md` exists, and writes it when it does not, from
the summary and the Search Console file as R2 holds them. It waits up to a
week for the month's last day to be rolled up (outcome `waiting`), then
writes with the days there are.

The report is plain markdown: a table of the month and the three before it
(days counted, page views by people, unique visitors summed by day, visits,
engaged visitors, visitors from search and visitors on a phone or tablet
summed over the days that have all three, Canada's share, the device split;
from 2026-11-19 the page views of the `hosted` and `closed` classes and
people's views of the plans page and the sign-in page, then the account
steps from the funnel's record: sign-in codes asked for, accounts made,
accounts with a first saved search or watch; search clicks, impressions and
position, feed subscribers, organizations and records), a note under the
table naming the days that counted the crawler pool as people (from
2026-11-13, until the classes were counted apart; those rows stay as they
were counted), a paragraph on what each visitor figure can tell (as in
"Reading the visitor columns" above), the month's top ten pages by people, a
Search block (clicks and impressions by day for the 28 days to the newest
final day of the month; the ten pages and the ten queries that lost the most
clicks over its last 7 days against the 7 before; the month's last index
sample by kind of page, with the share indexed and Google's reasons for the
rest), and the definitions of each figure. A figure that was not counted
reads `n/a`. Unique visitors are summed over the month's days
("visitor-days"), since the code changes daily: a person who came on three
days counts three times.

LAST_RUN.md, which the nightly commits to the public repository, gets one
line on the run that wrote the report, with no figure:
`Audience report: 2026-10 written to R2 as views/report-2026-10.md`. The
month's figures go to the operator instead. The step writes them as one
private line (`month_line.txt`): page views by people; engaged visitor-days,
from search and on a phone or tablet; visitor-days and visits; search clicks
and impressions; Canada's share; the report's key. `nightly figures-line`
joins it to the line the funnel step left that night (see the account
funnel below), and the step puts the result in R2 as `views/funnel_line.txt`
again, so the next morning's email carries the month once. Neither line is
printed, and Wrangler's answers to the uploads go to `/dev/null`. A line
that cannot be joined or saved leaves the email without the month; the
report is in R2 either way, and the outcome stays `written`.

Outcomes, as `views_report`: `written`, `not due` (the report
exists), `waiting`, `no data` (the summary holds no day of the month), or
`failed` (an attention item and a watchdog email; the next run tries again).
To write one by hand from downloaded files:
`python -m awardwatch_pipeline.nightly views-report --month 2026-11 --summary summary.csv --search search_console.csv --funnel funnel.csv --search-pages search_pages.csv --search-queries search_queries.csv --index-sample index_sample.csv --out .`
(every file but the summary is optional; one left out reads `n/a`). The
workflow passes the funnel's record the funnel step left on the runner,
`data/out/funnel/funnel.csv`, and downloads the other files.

### The account funnel (operator only)

The accounts database (`awardwatch-accounts`) is read by the site alone, so
the nightly counts its funnel for the operator
(`pipeline/awardwatch_pipeline/funnel.py`). Two workflow steps after "Count
the alert sign-ups":

1. "Count the account funnel" writes the last finished UTC day to `day.txt`,
   prints one statement with `nightly funnel-sql --day`, and sends it with
   `wrangler d1 execute awardwatch-accounts --remote --json --command`, the
   deploy token, three tries, the answer to a file. The statement selects
   counts and nothing else, so no address, id or row leaves D1.
2. "Save the account funnel to R2 (private)" downloads `views/funnel.csv`
   (a download that fails for any reason but "does not exist" stops the
   step, so a shorter record never replaces it), runs `nightly funnel`, and
   uploads `views/funnel.csv` and `views/funnel_line.txt`.

`views/funnel.csv`, header
`date,accounts,accounts_new,codes_requested,sign_ins,pro,saved_searches,watches,first_saves`
(a record written before `first_saves` reads with it blank):

| Column | Meaning |
|---|---|
| `date` | the UTC day |
| `accounts_new` | accounts made that day (`users.created_at`, any status, so one deleted since still counts) |
| `codes_requested` | sign-in codes asked for that day (`audit` event `code_requested`) |
| `sign_ins` | sign-ins that day (`audit` event `signed_in`) |
| `accounts` | active accounts, read when the nightly ran (the day after `date`) |
| `pro` | accounts on Pro, read then, counted as the operator console counts them (`admin_ops.ts`, overview: of each active account's live entitlements, the latest by `created_at` then `id`, when its plan is `pro`) |
| `saved_searches`, `watches` | rows of each table, read then |
| `first_saves` | accounts whose first saved search or watch (among those they still hold) was made that day (from 2026-11-19) |

The audit trail keeps 90 days, so a day's codes and sign-ins can be counted
again only within them. A count that cannot be read is blank; a retry the
same day replaces the day's row, keeping any count it could not read.

`views/funnel_line.txt` is one line for the last finished day: the seven
counts, then that day's `human_pages`, `engaged_visitors`, `search_visitors`
and `phone_visitors` from the summary the roll-up step left on the runner;
from 2026-11-19 then the steps from a visit to an account in their order
(people's views of the plans page and of the sign-in page, the codes asked
for, the accounts made, the first saved searches or watches), the page views
counted apart from people (`hosted`, and `closed form` for the response
form), and while they are recent (28 days after the last of them, or when
the line's own day is one) the days that counted the crawler pool as people;
`n/a` for anything not read. For example
`2026-11-21 (UTC): accounts 12 (new 2), sign-in codes asked for 3, sign-ins 2, Pro 1, saved searches 4, watches 7; page views by people 120, engaged visitors 7, from search 9, on a phone or tablet 6; to an account: plans page 9, sign-in page 5, codes 3, accounts 2, first save 1; not people: hosted 70,412, closed form 2,890; crawler pool counted as people 2026-11-13 to 2026-11-19 (7 days)`
(the figures here are made up). When a line would pass 600 characters after
its date, its parts after the people's figures go from the end until it
fits.

On the night the monthly report is written, the report step puts the line
again with the month's figures after ` | `, for example
`... on a phone or tablet 6 | month 2026-11: page views by people 3,400; engaged visitor-days 210, from search 160, on a phone or tablet 95; visitor-days 5,100, visits 4,800; search clicks 140, impressions 9,800; Canada 81.2%; report views/report-2026-11.md`
(made up as well). The daily check accepts at most 600 characters after the
date, so when the whole would not fit, the month's parts are dropped from
the end (the report's key first, the page views by people last); the day's
figures are never cut (`funnel.with_month`). When the funnel step left no
line that night, the joined line is dated as that step dates it and reads
"the day's figures were not written tonight" before the month. A retry the
same day finds the report written and puts the day's line alone, so the
month is then in the report only.

The Worker's daily check (`site/src/watchdog.ts`, 06:00 UTC) reads the line
from R2 and adds it to the operator's email under "The last finished day
(private figures from the nightly run)". A morning with the line and no
alert or notice still sends one, subject `Award Watch: figures for
<date>`, so the email now comes every morning the nightly has run. A line
whose date is more than two days before the check's is left out, never an
alert.

Where the figures never go: no route on the site reads `views/`; the run
status gets only the outcome word (`funnel`: `saved`, `failed` or `not run`),
because the run prints the status in its public log and its notices go to
LAST_RUN.md; LAST_RUN.md gets nothing; and neither step prints a figure,
nor does the report step when it joins the month. A failed save is a
notice, never an item needing attention. To look at the
record:
`npx wrangler r2 object get --remote awardwatch-data/views/funnel.csv --file funnel.csv`
from `site/`.

### The dashboard

Workers & Pages, `award-watch`, Metrics shows requests, errors and CPU time
for the Worker with no setup. The per-route, per-language and per-referrer
counts are only in Analytics Engine, read through the SQL API below or from
the files above.

### The SQL API

Every query goes to one address, with the account id (Workers & Pages,
right-hand column) and the token from above:

```
curl "https://api.cloudflare.com/client/v4/accounts/<ACCOUNT_ID>/analytics_engine/sql" \
  --header "Authorization: Bearer <ANALYTICS_TOKEN>" \
  --data "<SQL>"
```

Analytics Engine samples at high volume, so count with
`SUM(_sample_interval)`, never `COUNT()`.

Page views a day, last 30 days:

```
SELECT toStartOfInterval(timestamp, INTERVAL '1' DAY) AS day, SUM(_sample_interval) AS views
FROM awardwatch_views
WHERE blob2 = 'page' AND double1 < 400 AND timestamp > NOW() - INTERVAL '30' DAY
GROUP BY day ORDER BY day
```

People and bots a day, with distinct visitors, last 7 days (from 2026-10-30):

```
SELECT toStartOfInterval(timestamp, INTERVAL '1' DAY) AS day, blob8 AS agent,
  SUM(_sample_interval) AS views, count(DISTINCT blob10) AS codes
FROM awardwatch_views
WHERE blob2 = 'page' AND double1 < 400 AND timestamp > NOW() - INTERVAL '7' DAY
GROUP BY day, agent ORDER BY day, agent
```

(A row of `bot`, `hosted` or `closed` shows `codes` 1: every such point
carries the same empty code.)

Most viewed routes and the language split, last 7 days:

```
SELECT blob1 AS route, blob3 AS lang, SUM(_sample_interval) AS views
FROM awardwatch_views
WHERE (blob2 = 'page' OR blob2 = 'download') AND timestamp > NOW() - INTERVAL '7' DAY
GROUP BY route, lang ORDER BY views DESC LIMIT 30
```

Other sites that send visitors, last 30 days:

```
SELECT blob5 AS referrer, SUM(_sample_interval) AS views
FROM awardwatch_views
WHERE blob5 != '' AND blob5 != 'awardwatch.ca' AND timestamp > NOW() - INTERVAL '30' DAY
GROUP BY referrer ORDER BY views DESC LIMIT 25
```

Countries, last 30 days:

```
SELECT blob4 AS country, SUM(_sample_interval) AS views
FROM awardwatch_views
WHERE blob2 = 'page' AND timestamp > NOW() - INTERVAL '30' DAY
GROUP BY country ORDER BY views DESC LIMIT 25
```

Feed polls and the largest stated subscriber count per feed, last 7 days:

```
SELECT blob7 AS feed, SUM(_sample_interval) AS polls, MAX(double2) AS subscribers
FROM awardwatch_views
WHERE blob2 = 'feed' AND timestamp > NOW() - INTERVAL '7' DAY
GROUP BY feed ORDER BY polls DESC
```

Server errors, last 7 days (should be empty):

```
SELECT blob1 AS route, double1 AS status, SUM(_sample_interval) AS n
FROM awardwatch_views
WHERE double1 >= 500 AND timestamp > NOW() - INTERVAL '7' DAY
GROUP BY route, status ORDER BY n DESC
```

The answer is JSON (`data` holds the rows). Add `FORMAT TabSeparated` at the
end of a query for plain text.

A later option: the newer Analytics SQL binding would let the Worker run the
same queries with no token at all. It needs Wrangler 4.145 or later; the site
pins 4.105 for its test pool.

## 7. Crawl budget

Tens of thousands of organization and notice pages share each engine's crawl
allowance. The site keeps crawlers off URLs that repeat another page, links
every profile from an A to Z directory, and lets a crawler that already has
a page skip it when nothing changed.

### Sitemaps

`/sitemap.xml`, which `robots.txt` names, is an index of parts in the order a
search engine should read them. A site a few weeks old with no inbound links
gets few fetches a day (Google's crawl fell to 60 to 80 pages a day on
2026-11-13 and stayed there), so the parts that come first hold the pages
readers arrive on from a search: tender notices while they are open, and
organizations, found by their names.

| Order | Part | Holds | A page's `lastmod` |
|---|---|---|---|
| 1 | `/sitemap-open-tenders-<n>.xml` | every tender notice open on the data date, newest first | the night its newest version (the notice, or its latest amendment) first appeared on the site |
| 2 | `/sitemap-pages-<n>.xml` | the home page, the overview, the lists, the rankings, the monthly record's index, the buyers, the segments, the thirteen provinces and territories, the award years, the radar's three windows, the directory pages, the standing offers and supply arrangements, each month of the monthly record | below |
| 3 | `/sitemap-guides.xml` | the guides' index and each guide | the day the guide was last checked against its sources |
| 4 | `/sitemap-active-organizations-<n>.xml` | the organizations with an award notice, a PSPC contract history record or a published contract dated within 24 months of the data date, the most recent record first | the night a figure on the profile last changed |

Until 2026-11-21 a fifth part, `/sitemap-other-organizations-<n>.xml`, named
every other organization. It is retired: those profiles say `noindex`
(`docs/seo.md`, *Fewer pages offered to a search engine*), the export no
longer writes the part, its address is the site's 404, and the index as
served drops any entry whose file the site does not serve
(`withServedParts` in `site/src/sitemaps.ts`).

**Which profiles say `noindex`.** `dormantProfile` in `site/src/seo.ts`: the
organization's `last_seen` and its matching block's `newest` both fall before
`activeSince(data date)` (`ACTIVE_MONTHS`, 24, the arithmetic of
`export_static.active_since`), and the profile's `expiring` rows are empty.
It is false without a data date or when the file carries no `last_seen`.
`ACTIVE_MONTHS` is held equal in `site/src/seo.ts` and
`pipeline/awardwatch_pipeline/export_static.py` by
`pipeline/tests/test_sitemaps.py` and `site/test/seo-dormant.test.ts`. To
undo the three changes of 2026-11-21: take the five lines out of each group
of `site/public/robots.txt`; set `CONTRACT_SITEMAPS_SERVED` (and
`CONTRACT_SITEMAPS_LISTED` to name the parts again); return `false` from
`dormantProfile`; and put `other-organizations` back in `SITEMAP_PARTS` and
`PIPELINE_PARTS`.

The nightly export writes parts 1, 2 and 4 and the index
(`pipeline/awardwatch_pipeline/export_static.py`, `sitemap_parts`); the
Worker adds part 3 after the last of part 2 (`site/src/sitemaps.ts`). A
notice that closes leaves part 1 the next night; its page stays. An
organization's record date is the newest one its profile counts for
matching notices: an award notice's or a history record's award date (its
publication date when the award date falls after the data date), a published
contract's date; grants and lobbying reports do not count. A
supplier withheld as a person has no page and is in no part.

**Dates.** A `lastmod` is the date on which the page last changed, so a night
that leaves a page as it was leaves its date as it was. Each list page, each
segment, each province, each award year, each window of the radar and the standing offers'
list carries the data date on which the export files holding what it shows
last changed: the database's `page_dates` table keeps a hash of those files
for each page and the date the hash last moved (the data date a file carries
is left out of the hash; every page shows it in its frame). A month of the
monthly record (`/monthly/<YYYY-MM>`) is dated by its own file, which holds
its figures and nothing of the night but the data date, so a finished month
keeps its date until a late notice or a correction moves one of its figures;
the record's index by its index file, which changes when a month's headline
figures move or the night a month completes and joins it. The pages that
list the night's runs (the home page, the overview, the Data page), the day's
new notices and the radar, whose rows count their days left, change every
night and carry each night's date. A buyer carries the night its figures last
changed, a directory page the night its rows last changed, a standing offer
the publication date of the last file that held it. Pages that change only
with the code (the methodology, the terms) carry none. The index dates each
part by the night its file last changed, from the same table.

**Published contracts.** Their pages are not listed, and since 2026-11-21
they are closed to every crawler with the award notices' and the contract
history's own pages (`robots.txt`: `Disallow: /contracts/`, `/history/`,
`/awards/`, with `Allow: /awards/20` and `Allow: /awards/erroneous` for the
award notices' lists). The 128 parts `/sitemap-contracts-1.xml` to
`/sitemap-contracts-128.xml` held about 2.7 million addresses with French,
four fifths of what the index offered, while Google had indexed about 10,500
of the 3.25 million addresses it knew and readers from search landed on
organization and tender pages. The pages are unchanged for readers:
reachable and linked from organization and buyer pages. The parts are the
site's 404, since a sitemap must not offer what the robots file closes. Two
constants in `site/src/sitemaps.ts` hold this: `CONTRACT_SITEMAPS_SERVED`
answers the parts again and `CONTRACT_SITEMAPS_LISTED` names them in the
index after every other part (it does nothing while the parts are not
served); open the pages in `robots.txt` first. Constants rather than Worker
variables: a variable changed in the dashboard is replaced by the value in
`wrangler.jsonc` at the next deploy, so either takes a commit.

**Languages.** Each part lists every page twice, its English address and its
French one (`?lang=fr`), each entry naming both and `x-default` as alternates
(`xhtml:link`), the same three the page's own head names. That is the form
Google documents for pages in several languages: every version its own
entry, each listing all of them. A part holds 25,000 pages, 50,000 addresses.

**Provinces and territories** (since 2026-11-22). `/provinces` lists the
thirteen with the open tender notices placed in each, and
`/provinces/<slug>` (the province's English name, `british-columbia`, in
both languages) lists one province's notices, the soonest to close first,
with the buyers that have the most of them and the UNSPSC segments they
carry. A reader who searches for federal tenders in a province had no page
to land on: the tender list filtered to a province is a query address, and
`robots.txt` closes query addresses to crawlers. The export writes
`provinces/index.json` and one file per province
(`export_static.write_provinces`); a notice is placed by a stated or a
derived province, the same reading as the province filter with the notices
that name no province left out, so the list a page links
(`/tenders?province=XX&national=0`) holds exactly its count. All fourteen
pages are in the pages part, each dated by its own file. Every page links
the index twice, from the rail's Browse group (Provinces, after Segments)
and from the footer, which stands in for the rail on a phone; a notice's
page links the provinces its regions of delivery state. The slugs are one table on each side
(`export_static.PROVINCE_SLUGS`, `site/src/constants.ts PROVINCE_SLUGS`),
held equal by `site/test/provinces.test.ts`.

**Award notices, history records.** Their pages (`/awards/<reference>`,
`/history/<reference>`) were never in a sitemap and are not now; the lists,
profiles and buyer pages link them.

The nightly's check before a deploy refuses an export whose index names a
part with no file (`nightly.check_export`), and the export's line in the run
status starts with the counts: `sitemap_files`, `sitemap_urls` (pages, each
listed once more in French by the Worker) and the pages of each part.

### robots.txt

Each group that closes `/analytics?` closes `/analytics/build` too, the
analytics builder (`docs/analytics.md`, *The builder*), whether or not the
builder's switch is on: the line is in the file, so the file is served by
the assets layer as before and never passes through the Worker.

`site/public/robots.txt` gives every crawler the `User-agent: *` group (with
`Crawl-delay: 5`) and Bingbot a group of its own with the same rules and no
delay (Bing honours the delay, and five seconds would cap it far below the
number of pages). Both groups keep crawlers off the payment webhook
(`/hooks/`), the JSON API (`/api/`) and the response form
(`/organizations/*/respond`), and carry four pairs of rules for pages whose
query forms name the plain page as their canonical URL:

| Rules | Kept off | Open |
|---|---|---|
| `Disallow: /tenders?`, `Allow: /tenders?lang=fr$` | the open notices filtered or sorted | `/tenders`, `/tenders?lang=fr` |
| `Disallow: /tenders/new?`, `Allow: /tenders/new?lang=fr$` | a day of new notices chosen by query | `/tenders/new`, `/tenders/new?lang=fr` |
| `Disallow: /rankings?`, `Allow: /rankings?lang=fr$` | a ranking paged or filtered | `/rankings`, `/rankings?lang=fr` |
| `Disallow: /corrections?`, `Allow: /corrections?lang=fr$` | the correction form opened from a profile (`?organization=<id>`) | `/corrections`, `/corrections?lang=fr` |

Google and Bing apply the longest matching rule, so the `Allow` line, anchored
at the end by `$`, opens the French page and nothing else under the same
`Disallow`. A last group shuts out the crawlers that gather pages for AI
training or bulk scraping; the data is downloadable from the Data page. The
robots test in `site/test/seo.test.ts` checks the groups against these
paths.

### AI crawlers

The crawlers that build an AI search index or an answer engine (Applebot,
Claude-SearchBot, OAI-SearchBot, PerplexityBot, KeenableBot, ExaSearchBot and
the others its group names) have a group of their own between Bingbot's and
the last one. It repeats the general rules, closes the pages of single
records to them (`/contracts/`, `/awards/`, `/history/`: 1.3 million
published contracts, the award notices and the contract history, each one a
row of the bulk files) and asks for ten seconds between requests
(`Crawl-delay: 10`). The organization, notice, buyer and segment pages, the
lists and the guides stay open to them.

Why: in November 2026 Applebot went from 8,000 requests a day to 270,000 in
two days, mostly single record pages, and with KeenableBot and
Claude-SearchBot made most of the site's requests. Every page is rendered by
the Worker, so each request is one of the account's monthly Worker requests
(10 million included on the paid plan, then billed by the million); a static
file under `/data/` is not.

What each crawler does with the file, from its own documentation: all of them
keep to `Disallow`; Anthropic's crawlers keep to `Crawl-delay`; Apple's
"does not follow crawl-delay" and "adjusts automatically when a site slows
down or returns errors"; KeenableBot and ExaSearchBot say nothing of the
delay. So the Worker holds the same crawlers to a budget of its own
(`site/src/limits.ts`, `AI_CRAWLERS` and `CRAWLER_LIMIT` in
`site/wrangler.jsonc`): ten requests a minute for each crawler, counted by
the crawler's name across all its addresses, at each Cloudflare location.
Past it the answer is 429 with `Retry-After: 60`, before anything is read
for the request; `/robots.txt`, `/llms.txt` and `/sitemap.xml` are never
refused.

That count is kept apart at each Cloudflare location and is approximate
(Cloudflare's page for the binding says its limits "are local to the
Cloudflare location" and that "requests can exceed your configured limit"),
so by itself it did not hold: on 2026-11-14, with the budget live, Applebot
arrived at four locations and was still served 124 pages a minute, about
half the Worker's CPU time. So these crawlers are also served only during
the first six seconds of each minute by the UTC clock (`CRAWLER_WINDOW_S`,
`crawlerWindow`): a tenth of the time, the same at every location, with no
shared count to keep. Outside it the answer is 429 with `Retry-After` set to
the seconds left in the minute, before the limiter is asked. A refusal costs
about 0.6 ms of CPU time where a rendered page costs about 9. A search engine's own crawler (Googlebot, Bingbot, Yandex) and an
assistant fetching one page for a person who asked (ChatGPT-User,
Claude-User, Perplexity-User) are not on the list. A test holds the list to
the crawlers `robots.txt` names (`site/test/limits.test.ts`).

A 429 still runs the Worker, so the budget bounds the work and tells a
crawler to slow; it does not stop a crawler that ignores both the file and
the answer from being counted. That takes a rule at Cloudflare's edge, set
in the dashboard: AI Crawl Control allows or blocks a crawler by name on
every plan, and a request blocked there never reaches the Worker.

### Links to organization pages

A profile's inbound links are its sitemap entry, the lists that name it (an
award, a buyer's or a category's top organizations, the rankings) and the
directory, which reaches every profile. The nightly export writes it
(`pipeline/awardwatch_pipeline/directory.py`): for each province and
territory, an A to Z list of every organization whose main address is there,
200 to a page, at `/organizations/directory/<code>` (page 1) and
`/organizations/directory/<code>/<n>`; `xx` holds the organizations whose
main address is outside Canada and `un` those whose records carry no usable
address. The province is the one seen most often on the organization's
records (`organizations.province`). Rows sort by the normalized name, from
which the organization id is made and which does not change night to night,
so a page's rows move only when an organization is added or leaves. Each
page links the previous and next page (in the pager and as
`<link rel="prev">` and `<link rel="next">` in the head) and every page of
its directory. The pages are indexable, carry their own canonical URL and
language alternates, and are in the sitemap; a directory with no
organization has no sitemap entry.

The sitemap dates each directory page by the night its rows last changed:
the database's `directory_pages` table keeps each page's hash and that date,
so a night that leaves a page as it was keeps its lastmod.

### ETag and 304

Every HTML page answered 200 to a GET or HEAD carries a weak ETag,
`W/"<SHA-1 of the body>"` (`site/src/conditional.ts`). A request whose
`If-None-Match` names that tag (compared weakly; lists and `*` are read) gets
a 304 with no body, carrying the ETag, Cache-Control, Vary and any Set-Cookie
of the full answer, plus the security headers every response gets. The tag
comes from the rendered body because one URL renders in English or in French
depending on the `lang` cookie, and a page reads several files and the forms
database. The Worker still renders the page to compute the tag, so a 304
saves the transfer and the crawler's time; the CPU cost is the same.

Other statuses, POSTs, the JSON API, downloads, sitemaps, robots.txt and the
Atom feeds (which pass the assets layer's own ETag through) are left as they
are. A 304 is counted in Analytics Engine with status 304, so the day files'
`status` column shows how often pages are revalidated.

Check after the first deploy: `curl -sI https://awardwatch.ca/methodology`
shows `etag: W/"..."`, and the same request with
`-H 'If-None-Match: W/"..."'` (the tag just shown) answers `304`. Cloudflare
removes weak ETags when the zone runs Email Obfuscation, Automatic HTTPS
Rewrites or Replace insecure JavaScript libraries, so if the tag is missing
at the edge while the site's tests pass, turn those off in the zone (the
pages carry no email address to hide).

Bot Fight Mode is on for the zone (seen 2026-12-04). It always brings
JavaScript Detections, and Cloudflare strips the ETag from every HTML
response that script is inserted into. On 2026-12-04 the check above
showed no tag, and a page fetched with plain curl or a browser's headers
carried `/cdn-cgi/challenge-platform/scripts/jsd/main.js` near its end, so
the check cannot pass while Bot Fight Mode is on. The smoke test tells that
script from a challenge page by `_cf_chl_opt` and the challenge's own
script under `/cdn-cgi/challenge-platform/h/<letter>/orchestrate/`, which
the zone's challenge page carried that day and its ordinary pages did not
(`resilience.CHALLENGE_MARKERS`, `resilience.CHALLENGE_SCRIPT_RE`).

## Sources (read 2026-10-18)

- Cloudflare and ETags (weak ETags kept unless Email Obfuscation, Automatic
  HTTPS Rewrites or Replace insecure JavaScript libraries is on), read
  2026-10-25: `developers.cloudflare.com/cache/reference/etag-headers/`

- Cloudflare JavaScript Detections (strips ETags from HTML responses where
  it is injected; always on, and not skippable by WAF custom rules, under Bot
  Fight Mode), read 2026-12-04:
  `developers.cloudflare.com/cloudflare-challenges/challenge-types/javascript-detections/`
  and `developers.cloudflare.com/bots/get-started/bot-fight-mode/`

- IndexNow protocol (the endpoint, the request body, 10,000 URLs a request,
  the key file at the root, the answers 200, 202, 400, 403, 422 and 429),
  read 2026-10-24: `indexnow.org/documentation`; no published daily limit,
  and only changed URLs to be sent: `indexnow.org/faq`

- Analytics Engine binding, SQL API and the Account Analytics Read
  permission: `developers.cloudflare.com/analytics/analytics-engine/get-started/`
- Limits (20 blobs, one index of 96 bytes, 250 points per invocation, three
  months' retention): `developers.cloudflare.com/analytics/analytics-engine/limits/`
- Free plan allowance (100,000 points written and 10,000 queries a day):
  `developers.cloudflare.com/analytics/analytics-engine/pricing/`
- SQL functions used by the roll-up (`toDateTime` with a unix timestamp,
  `max`, `sum`, `FORMAT JSON`), read 2026-10-22:
  `developers.cloudflare.com/analytics/analytics-engine/sql-reference/`
- `run_worker_first` with a list of patterns (`*` matches deeply, `!`
  excludes), read 2026-10-22:
  `developers.cloudflare.com/workers/static-assets/binding/`

## 8. Pointing crawlers at the bulk files

Nothing obliges a crawler to read the nightly CSVs instead of the profile
and notice pages, so the site makes the files easy to find for the ones that
look: `/llms.txt` (the convention AI crawlers and agents read first) names
every download and the Data page; every profile answers with a `Link` header
naming `/downloads/organizations.csv` as an alternate representation and
`/llms.txt` as help; robots.txt says the same in its opening comment and
carries Cloudflare's `Content-Signal` line (search yes, AI input yes, AI
training no). `/downloads/` stays open to crawlers, protected by the
Worker's ten-a-minute cap per address.

The response form (`/organizations/<id>/respond`) is disallowed in
robots.txt, and a GET that carries neither `Sec-Fetch-Mode` nor a Referer
from the site gets a 403 with one line naming the organization's profile
(`site/src/pages/forms.tsx`): a browser sends one or the other whenever a
person follows a link to the form, from the site or from an emailed message,
and a scraper that ignores robots.txt usually sends neither. The corrections
page stays open to any client, since other sites link to it.
