# Free source-relay failover

These relays fetch **public source endpoints on an exact allowlist** — Forebet's
JSON endpoint, the ScoutingStats API, and the plain-HTML prediction pages of
ProSoccer and SoccerVista. They are not prediction sources and cannot alter
source identity. The Python adapters require an exact echoed URL and then
validate provider JSON/schema (Forebet/ScoutingStats) or page markers
(ProSoccer/SoccerVista) before parsing a single byte.

## Security contract

- POST only; the shared token never appears in a URL.
- Exact host/path/query allowlist; neither deployment is an open proxy.
- No repository, provider, GitHub, Supabase, or notification credentials enter a relay.
- Responses are `no-store` and bounded to 12 MiB.
- Use one long random token in both relays and in GitHub Actions.

Generate a token locally or in a trusted shell:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

## Allowed source endpoints

| Host | Exact paths | Transport |
| --- | --- | --- |
| `www.forebet.com` | `/scripts/getrs.php?tp=1x2|uo|bts|ht&in=YYYY-MM-DD` | JSON |
| `scoutingstats.ai` | `/api/fixtures/YYYY-MM-DD`, `/api/odds?fixture_ids=…` | JSON |
| `www.prosoccer.gr` | `/en/football/predictions/`, `index.html`, `yesterday.html`, `tomorrow.html`, `{Monday..Sunday}.html` — no query string | HTML |
| `www.soccervista.com` | `/` only — no query string | HTML |
| `www.predictz.com` | `/predictions/YYYYMMDD/` only — no query string | HTML |
| `www.windrawwin.com` | `/predictions/today/`, `/predictions/tomorrow/` only — no query string | HTML |

The ProSoccer set covers exactly its rolling prediction week (the only surface
the adapter requests; the site's deep archive is offline). SoccerVista is
today-only because its day picker is JavaScript-driven with no plain-GET
archive URL. PredictZ is date-archive only; WinDrawWin is capture-forward only
for today/tomorrow.

## 1. Ordinary Cloudflare Worker relay

The commands below are an optional CLI route. A browser-only GitHub/Cloudflare
Dashboard route is documented in section 4 and does not require these commands.

From `relay/cloudflare-worker`:

```bash
npm install
npx wrangler login
npx wrangler secret put RELAY_TOKEN
npx wrangler deploy
```

Copy the resulting `https://...workers.dev` URL. The ordinary relay uses Worker
`fetch()` for ScoutingStats and the non-browser HTML sources. It is not a
browser and is not expected to pass Forebet's Cloudflare challenge. Forebet
Browser Run support is a separate, explicitly named `forebet_getrs` operation
that must be deployed with the Worker before any production probe can prove
Forebet rows. The older `forebet_browser_diagnostic` operation remains a
manual page-render diagnostic.

## 2. Google Apps Script relay (free Google account)

1. Open <https://script.google.com> and create a project.
2. Paste `google-apps-script/Code.gs` into `Code.gs`.
3. In **Project Settings → Script Properties**, add `RELAY_TOKEN` with the same
   random value used by the Worker.
4. **Deploy → New deployment → Web app**.
5. Execute as **Me**; access **Anyone**.
6. Authorize only external requests and copy the `/exec` URL.

Apps Script remains an independent ordinary-HTTP fallback for ScoutingStats,
ProSoccer, SoccerVista, PredictZ, and WinDrawWin. Its `UrlFetchApp` path was
already tested against six Forebet variants and received Cloudflare challenge
HTML/403 responses, so it is not a Browser Run substitute.

The source contains an `appsscript.json` manifest for users who prefer `clasp`,
but no Google credential belongs in this repository.

## 3. Configure GitHub Actions

Create these repository Actions secrets:

```text
EDGE_FACTORY_RELAY_URLS=https://WORKER.workers.dev,https://script.google.com/macros/s/DEPLOYMENT/exec
EDGE_FACTORY_RELAY_TOKEN=<same random token>
```

Order matters: the Worker is attempted first and Apps Script second. The daily workflow already maps both secrets into the pipeline environment. The
separate `Forebet Browser Run diagnostic` workflow is manual-only, has no schedule,
and never runs the normal pipeline.

## 4. Cloudflare Browser Run: Forebet challenge diagnostic

> **Status (2026-09-30, operator decision):** the earlier "phase-1 diagnostic-only /
> do-not-modify-forebet.py" limitation is **lifted**. The operator may now wire
> production extraction into `forebet.py`, relay endpoints, and pipeline scripts.
> The 2026-09-30 recovery pass adds a bounded production Browser Run operation
> for the Forebet `getrs.php` JSON endpoint while keeping this older diagnostic
> workflow available. The production operation is documented in section 5 and is
> allowlisted to exact `getrs.php` URLs; the diagnostic below remains a separate
> manual page-render probe.

Cloudflare renamed Browser Rendering to **Browser Run** in the current
2026 documentation. This repository uses the documented Workers binding and
Puppeteer-compatible API, not the REST API. The binding avoids putting an
account ID or Browser Rendering API token in the repository or in GitHub
secrets.

The current worker configuration declares:

```toml
[browser]
binding = "BROWSER"
```

The operation is deliberately bounded:

- POST authentication is still required.
- The caller sends only `{"token":"...","operation":"forebet_browser_diagnostic"}`.
- The Worker derives exactly one fixed URL: `https://www.forebet.com/en/football-tips-and-predictions-for-today`.
- Caller URLs, dates, query strings, cookies, headers, scripts, and arbitrary hosts
  are not accepted by this operation.
- It checks `BROWSER.limits()` before acquisition, launches at most one managed
  browser, performs one navigation with a 45-second timeout, and never retries.
- After `DOMContentLoaded`, it polls title, URL, and in-memory page markers every
  1.5 seconds while a normal Cloudflare challenge remains transitional. It stops
  immediately on concrete fixture evidence, CAPTCHA/Turnstile, denial, generic
  non-challenge content, or the hard deadline.
- The post-navigation observation window is at most 20 seconds and the overall
  deadline is 55 seconds, below the documented 60-second Browser Run inactivity
  timeout. `browser.close()` runs on success and failure.
- A free Workers KV namespace is used as a best-effort one-launch-per-UTC-day gate.
  The `get` followed by `put` is **not atomic**; this is not described as a lock.
  The diagnostic is authenticated and manual-only, so the operator must invoke it
  once. Ordinary relay traffic never reads or writes this namespace.

### Browser-only deployment through GitHub and Cloudflare dashboards

No terminal, npm, Wrangler, curl, jq, Codespaces, or always-on computer is
required for this route.

#### A. Merge the repository change in GitHub

1. Open the repository on GitHub.
2. Open the current source-recovery pull request / continuation branch (for this session: `arena/01a0f226-edge-factory`).
3. Review and merge it into the repository's production branch, normally `main`.
4. Do not run the normal daily workflow for this diagnostic.

If the workflow file cannot be pushed by the GitHub App because of missing
`workflows` permission, create `.github/workflows/forebet-browser-diagnostic.yml`
with the version in this commit using GitHub's **Add file → Create new file** web
editor, commit it to the production branch, and then continue. The workflow has
only `workflow_dispatch`, `contents: read`, a three-minute job timeout, one POST,
and no retry or artifact step.

#### B. Connect the existing Worker to Workers Builds

Cloudflare's current dashboard path is:

1. Open **Workers & Pages** and select the existing ordinary relay Worker.
2. Open **Settings → Builds → Connect**.
3. Authorize the public GitHub repository `6ixtyn9-sudo/Edge-Factory`.
4. Select the production branch (`main` after the merge).
5. Set **Root directory** to `relay/cloudflare-worker`.
6. Leave **Build command** blank; `package.json` dependencies are installed for
   the project and no compile step is required.
7. Set **Deploy command** to `npx wrangler deploy`.
8. Save the build settings and use **Deploy** or push the merged commit.

Workers Builds uses the repository's `wrangler.toml`, including the managed
Browser Run binding and `nodejs_compat_v2` flag. The Browser Run binding does not
need an API token. Cloudflare may generate and manage the build authorization
itself; do not paste a Cloudflare API token into the repository or GitHub Actions.

Official dashboard documentation:

- <https://developers.cloudflare.com/workers/ci-cd/builds/>
- <https://developers.cloudflare.com/workers/ci-cd/builds/git-integration/>
- <https://developers.cloudflare.com/workers/ci-cd/builds/configuration/>

#### C. Create and bind the free KV namespace in Cloudflare

1. In Cloudflare, open **Workers & Pages → KV**.
2. Select **Create namespace** and name it something like
   `edge-factory-browser-diagnostic`.
3. Open the relay Worker and go to **Settings → Variables and Secrets** or
   **Bindings**.
4. Add a **KV namespace binding** with variable name exactly
   `BROWSER_DIAGNOSTIC_KV`.
5. Select the namespace created above and save/deploy the binding.
6. Confirm the Worker also has the Browser Run binding named exactly `BROWSER`.
   It is declared in `wrangler.toml`; if the dashboard presents it under
   **Bindings**, add/select the managed Browser Run binding with that name.

If Workers Builds requires all bindings to be present in the Wrangler file, use
GitHub's web editor to uncomment the existing `[[kv_namespaces]]` block in
`relay/cloudflare-worker/wrangler.toml` and enter only the KV namespace ID shown
by the Cloudflare dashboard. This ID is not a secret, but do not paste account
IDs or tokens into source.

#### D. Preserve the existing relay secret

In the Worker dashboard's **Settings → Variables and Secrets**, confirm the
encrypted secret named `RELAY_TOKEN` still exists. If it does not, add the same
value already used by the existing relay. Do not reveal it in an issue, pull
request, workflow input, URL, or chat.

In the GitHub repository, confirm these existing encrypted Actions secrets are
present under **Settings → Secrets and variables → Actions**:

- `EDGE_FACTORY_RELAY_URLS`, with the Cloudflare Worker URL first;
- `EDGE_FACTORY_RELAY_TOKEN`, with the same relay token.

The diagnostic workflow reads these secrets only at runtime. It does not print
them, construct a URL containing the token, upload artifacts, or dump its
environment. ScoutingStats continues to use the ordinary relay path.

The free KV namespace is only for the diagnostic gate. Current Cloudflare KV
documentation lists 100,000 reads/day, 1,000 writes/day, 1 GB storage, and
resets at 00:00 UTC on the Workers Free plan. The diagnostic uses at most one
read and one write per attempted day. The get-then-put gate is not atomic, so
invoke the workflow only once and treat the Browser Run account limit as the
final quota backstop.

### One-URL smoke test without a terminal

Use the GitHub web UI rather than a third-party request tester:

1. Open the repository's **Actions** tab.
2. Select **Forebet Browser Run diagnostic**.
3. Select **Run workflow** on the production branch.
4. Do not enter any token or URL as an input; this workflow has no inputs.
5. Open the single job and read its one bounded JSON diagnostic output.
6. Do not click **Run workflow** a second time on the same UTC day, including after
   a configuration failure. Configuration checks now happen before the KV claim,
   but a launch or navigation failure consumes the attempt deliberately.

The workflow uses Python's standard library on the hosted runner. It performs
exactly one POST, has a 75-second HTTP timeout and a three-minute job timeout, and
never uses curl, jq, npm, Wrangler, a shell-expanded token, or an artifact. The
secret remains in the runner process environment and is never printed.

The response is a bounded JSON diagnostic, not page HTML. It includes upstream
HTTP status, final URL, content type, response byte count, title, challenge and
CAPTCHA/Turnstile flags, generic/candidate/concrete fixture evidence, observation
count and elapsed time, timeout state, classification, and launch/navigation counts.
It never returns cookies, headers, session IDs, or complete HTML.

Accept success only when all of these are true:

```text
classification = genuine_forebet_prediction_content
success = true
contains_cloudflare_challenge = false
contains_forebet_prediction_markup = true
candidate_prediction_content = true
concrete_fixture_row_evidence = true
final_url has host www.forebet.com
http_status is 2xx
observation_deadline_exceeded = false
```

This is only a page-access smoke test. It does **not** certify the JSON endpoint,
all three markets, target-date correctness, or production ingestion. The previous
hard prohibition on touching `forebet.py` is lifted (operator decision,
2026-09-30); any production Browser Run transport simply has to pass the same
boundedness and validation review as every other relay transport before it joins
the daily pipeline.

### Failure signatures and safe interpretation

- `unresolved_cloudflare_challenge`: challenge HTML or challenge scripts were
  returned (including when source-only Turnstile markers are present), upstream
  status is HTTP 200 or HTTP 403, and the challenge has not resolved.
- `captcha_or_turnstile_required`: a visible Turnstile iframe/container or visible
  human-verification instruction text is visibly rendered in the DOM (`interactive_human_verification_required = true`).
  The diagnostic never solves or bypasses Turnstile.
- `explicit_access_denial`: a non-challenge denial or access-denied response.
- `navigation_timeout`: navigation exceeded the hard timeout.
- `unresolved_cloudflare_challenge` with `observation_deadline_exceeded=true`:
  the challenge remained after the bounded post-navigation observation window.
- `quota_or_plan_error`: the KV daily claim, Browser Run acquisition limit, or
  free daily browser allowance prevented a run. Do not retry repeatedly; wait for
  the next UTC day after confirming the account's Browser Run usage.
- `browser_rendering_configuration_or_api_error`: missing `BROWSER` binding,
  missing `BROWSER_DIAGNOSTIC_KV`, or a Browser Run binding/API failure.
- `other`: malformed/unexpected content, an unexpected final host, or the bounded
  response-size guard. HTTP 200 alone is never success.

### Turnstile classification contract: source markers vs visible interaction

1. **Source-only Turnstile text is not proof of human interaction**:
   - `turnstile_source_marker`: Set to true when HTML source contains `turnstile`,
     `cf-turnstile`, or `challenges.cloudflare.com`. This is diagnostic evidence only
     and does not stop observation by itself.
   - Background challenge scripts in source do not imply an interactive human-verification
     widget is displayed to the user.
2. **Visible rendered widget/text is required for `captcha_or_turnstile_required`**:
   - `visible_turnstile_widget`: True only when a candidate Turnstile iframe or container
     is visibly rendered in the DOM (verified via computed style and a nonzero bounding rectangle).
     Generic visible challenge iframes are not treated as interactive Turnstile unless
     they are clearly Turnstile candidates.
   - `visible_turnstile_selector_categories`: Array containing matched candidate categories
     (e.g., `["turnstile_iframe"]`, `["turnstile_container"]`, `["sitekey_container"]`).
   - `visible_human_verification_text`: True only when rendered `document.body.innerText`
     contains explicit phrases such as “Verify you are human”, “human verification”,
     “complete the security check”, “click to verify”, or “press and hold to verify”.
   - `interactive_human_verification_required`: True only when `visible_turnstile_widget`
     or `visible_human_verification_text` is true. Only this condition produces
     `captcha_or_turnstile_required`.
3. **No CAPTCHA solving or evasion**:
   - The diagnostic never solves, interacts with, circumvents, or bypasses Turnstile or Cloudflare challenges.
   - DOM inspection uses `page.evaluate()` purely to check rendered element visibility and innerText.
   - It does not inject evasion code, alter browser fingerprints, or read/replay tokens, cookies, or session IDs.
4. **Diagnostic boundary (updated 2026-09-30)**:
   - The former "strictly Phase 1 / no production change allowed" clause is
     lifted by operator decision. `forebet.py`, the relay allowlists, source
     adapters, and pipeline scripts may now be modified for production
     integration (the ProSoccer/SoccerVista adapters and allowlist entries in
     this revision are exactly that).
   - The diagnostic itself stays manual, bounded, and standalone simply because
     its live result was an unresolved interactive challenge — that is the
     technical reason it is not a production transport, not a policy one.

The current diagnostic budget is one launch per UTC day. A claimed day is not
manually retried. If an operator must reset a test claim, use the Cloudflare KV
command with the operator's namespace ID and then perform at most one new smoke
test; do not put that ID or any secret in a commit.

### Verified free limits as of 2026-09-30

Cloudflare's official Browser Run limits page, last updated 2026-09-26, lists
these Workers Free limits:

- 10 minutes of browser time per day;
- three concurrent Browser Sessions per account;
- one new Browser Session every 20 seconds;
- 60 seconds of browser inactivity timeout;
- Quick Actions, if used, are separately limited to one request every 10 seconds.

This implementation uses one Browser Session, not Quick Actions or the REST API,
and its 45-second navigation timeout plus explicit close is below the service
limits. Browser Run is available on Free and Paid plans, but the Workers Paid
plan has a $5/month minimum and usage charges; it is not part of this design.
Workers Free itself includes 100,000 Worker requests/day. These limits are
account-level service limits, so the KV gate is an additional repository-side
safety limit, not a reason to increase them.

Official documentation:

- <https://developers.cloudflare.com/browser-run/get-started/>
- <https://developers.cloudflare.com/browser-run/puppeteer/>
- <https://developers.cloudflare.com/browser-run/reference/wrangler/>
- <https://developers.cloudflare.com/browser-run/limits/>
- <https://developers.cloudflare.com/browser-run/pricing/>
- <https://developers.cloudflare.com/kv/get-started/>
- <https://developers.cloudflare.com/kv/platform/limits/>
- <https://developers.cloudflare.com/kv/platform/pricing/>

### npm advisory audit for the pinned Puppeteer dependency

As of 2026-09-30, `npm audit --omit=dev --json` reports three high-severity
findings in the install dependency graph:

- Direct package: `@cloudflare/puppeteer@1.4.0`.
- Dependency path:
  `@cloudflare/puppeteer@1.4.0 → @puppeteer/browsers@2.2.4 → extract-zip@2.0.1`.
- `extract-zip` advisories:
  - `GHSA-jmr9-qjv8-65gv`, unvalidated symlink path traversal;
  - `GHSA-7pqw-9j4j-h8q3`, arbitrary file writes through symlink archive entries.

The flagged code belongs to Puppeteer's Node browser-download/archive path. The
Cloudflare package's Worker entry point imports `PuppeteerWorkers`, not the Node
launcher modules that use `@puppeteer/browsers`; the Wrangler dry-run bundle was
checked and contains no `extract-zip` or `@puppeteer/browsers` code. This is still
an install/build audit finding and should be monitored, but it is not an observed
runtime path for this Worker. Do not run `npm audit fix --force`: that would change
the Cloudflare-supported package graph without a tested compatible release.

`npm view @cloudflare/puppeteer` currently reports `1.4.0` as the latest release;
no newer compatible Cloudflare package was available during this review. Recheck
before any future dependency update.

## Rollback and temporary diagnostics

To roll back without touching the working ScoutingStats / ProSoccer /
SoccerVista paths, remove the `[browser]` binding and the optional
`[[kv_namespaces]]` block from the operator's Worker configuration, remove the
`forebet_browser_diagnostic` branch and its `browser-diagnostic.js`/Puppeteer
package, and redeploy the ordinary relay. The POST relay contract, exact
allowlists, and the Python adapters remain unchanged. Do not remove `BROWSER`
during a live diagnostic request; wait for it to finish.

After a failed smoke test or production probe, keep the bounded classification
in the operator's run notes and stop. On 2026-09-30 the operator-run page
diagnostic returned `unresolved_cloudflare_challenge` with page title
`Just a moment...`, so Browser Run still has not proven Forebet production
content. The same day's `forebet_getrs` probe returned a legacy generic-relay
shape (`http_response_status=502`, `relay_status=403`, `body_shape=non_json_body`)
before this follow-up added explicit operation/transport markers. Treat that as
a failed/undeployed production probe, not as proof of Browser Run rows.

## Existing relay smoke test

After configuring the ordinary relay secrets, dispatch `official_morning` or wait
for the next heavy run. Confirm all of the following rather than trusting a green
workflow:

- `edge_firing_tripwire.json` reports Forebet and ScoutingStats at target date;
- `forebet_YYYY-MM.csv.gz` and `scoutingstats_YYYY-MM.csv.gz` contain target-day rows;
- picks/research rows contain actual named source votes;
- runtime has not returned to the repeated-timeout failure mode.

A relay error must leave the day retryable. It must never be represented as a
valid empty provider payload.

## 5. 2026-09-30 production source-recovery changes

### Forebet Browser Run production operation

The Cloudflare Worker now supports a production Browser Run operation:

```json
{"token":"<relay token>","operation":"forebet_getrs","url":"https://www.forebet.com/scripts/getrs.php?ln=en&tp=1x2&in=2026-09-30&ord=0&tz=0&tzs=&tze=&output=1"}
```

Security invariants are unchanged:

- POST only.
- `RELAY_TOKEN` authentication is required.
- The browser path accepts only `https://www.forebet.com/scripts/getrs.php`.
- Query parameters are exact: `ln=en`, whitelisted `tp` (`1x2`, `uo`, `bts`, `ht`), ISO `in=YYYY-MM-DD`, `ord=0`, `tz=0`, blank `tzs` and `tze`, and optional `output=1` only.
- The Worker launches the existing `BROWSER` binding, extracts the rendered body text, validates Forebet's `[rows, meta]` JSON shape, and returns an identified Browser Run envelope: `operation=forebet_getrs`, `transport=cloudflare_browser_rendering`, `source_url`, `status`, `fetched_at`, `body_shape`, `row_count`, and `body`. Failure envelopes keep the same operation/transport markers but omit raw challenge HTML.
- Python re-validates the echoed URL and Forebet JSON shape before parsing rows.

`src/edgefactory/sources/forebet.py` uses this Browser Run operation above ordinary relays only for recent live dates in GitHub Actions auto mode. Operators can set `EDGE_FACTORY_FOREBET_BROWSER=off` to disable it or `=on` to force it for a targeted backfill. The bounded default avoids spending managed-browser launches on the intact historical Forebet archive.

If Browser Run is deployed and still fails a live challenge, `forebet.py` also contains an opt-in Actions-runner Playwright fallback. It is dormant unless `EDGE_FACTORY_FOREBET_PLAYWRIGHT=1` is present and the runner has installed Playwright/Chromium; only then does `forebet.py` try Playwright for recent live dates before falling back to ordinary relays. This keeps the fallback behind explicit operator sign-off and adds no paid solver. The [installed daily workflow](../.github/workflows/daily.yml) is the configuration authority; no copied proposal is maintained. Adapter capability is not collection permission: Forebet's production retirement and any separate diagnostic authorization remain bounded by the [source policy](../docs/operator/SOURCES.md).

To probe the production Browser Run path after Worker deployment, run the manual `Forebet Browser Run diagnostic` workflow with `probe=forebet_getrs`. The same workflow still supports the original fixed-page diagnostic with `probe=page_access`; the older standalone `.github/workflows/forebet-getrs-probe.yml` workflow has been deleted. A passing getrs receipt must show `classification=forebet_getrs_browser_rows`, `worker_supports_browser_getrs=true`, `operation=forebet_getrs`, `transport=cloudflare_browser_rendering`, `body_shape=forebet_getrs`, and `row_count > 0`. If the receipt says `legacy_generic_relay_or_worker_not_deployed`, the first relay URL is still serving the old generic fetch path or a non-updated deployment; deploy the Worker from this branch and rerun exactly once.

### New ordinary relay allowlists

The ordinary Worker and GAS relay allowlists now include:

- PredictZ: `https://www.predictz.com/predictions/YYYYMMDD/` only.
- WinDrawWin: `https://www.windrawwin.com/predictions/today/` and `/predictions/tomorrow/` only.

No event-detail pages, future WinDrawWin pages, arbitrary query strings, alternate hosts, or HTTP URLs are allowed.

### SoccerVista anti-shell escalation

SoccerVista remains homepage-only. The Python adapter now treats a branded but table-less page as a transport failure and escalates through urllib, curl_cffi, Worker, and GAS before raising. Worker and GAS requests include browser-like accept/language/referrer headers and non-auth consent hints. A page with an actual table but zero fixtures remains an honest empty slate.

### GAS redeploy required

`relay/google-apps-script/Code.gs` changed. Apps Script does not deploy from Git automatically, so after merge:

1. Open the existing Apps Script project.
2. Replace the whole `Code.gs` file with the repository version.
3. Confirm Script Property `RELAY_TOKEN` is still set.
4. Deploy a new Web App version with the same access settings as before.
5. Keep the `/exec` URL in `EDGE_FACTORY_RELAY_URLS` after the Worker URL.

### PredictZ Browser Run fallback (opt-in)

The Python adapter tries direct access and ordinary relays first. When
`EDGE_FACTORY_PREDICTZ_BROWSER=on`, it makes at most one additional request to
the **first** configured relay for the current Johannesburg date only. The
Worker must be deployed with the `predictz_browser` operation, `BROWSER` and
`BROWSER_DIAGNOSTIC_KV` bindings, and the existing `RELAY_TOKEN`. Set the
GitHub Actions workflow defaults this variable to `on`; set the repository
variable `EDGE_FACTORY_PREDICTZ_BROWSER` to `off` to disable it. The Python
adapter defaults to `off` outside that workflow. Review Browser Run pricing
and quota before deployment. Revert the Worker deployment separately if needed.
PredictZ's existing stored rows do not record per-fixture observation times,
so capture-time versus kickoff provenance remains unverified; enabling this
fallback does not by itself fix that limitation.

The authenticated operation checks its exact date URL, Browser Run limits and
an additional one-claim-per-SAST-day KV budget before launching. **KV is
not an atomic rate limiter and is eventually consistent**: concurrent callers
or regions can exceed one launch. The daily Actions concurrency group and
Cloudflare account limits provide separate bounds; do not expose or share the
relay token. A failed attempt consumes the day's claim. Browser navigation is
bounded; cross-host requests and redirects are blocked, page JavaScript is
disabled, only an HTTP 200 on the exact final URL can be returned, and Python
still validates actual prediction rows. It cannot solve an interactive
challenge and may still receive a 403. Do not assume live recovery until the
current-day capture produces usable rows through the deployed path.
