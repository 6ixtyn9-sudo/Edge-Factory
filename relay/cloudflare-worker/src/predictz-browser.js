// Explicit, authenticated, current-day PredictZ browser fallback. Disabled in
// the Python caller unless an operator opts in. No challenge solving or cookies.
export const OPERATION = "predictz_browser";
export const TRANSPORT = "cloudflare_browser_rendering";
const MAX_BYTES = 1024 * 1024;
const NAV_MS = 20_000;
const TTL = 172_800;

async function bounded(promise, milliseconds) {
  let timer;
  try {
    return await Promise.race([promise, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error("timeout")), milliseconds);
    })]);
  } finally { clearTimeout(timer); }
}

function result(error, httpResponseStatus = 502, extra = {}) {
  return {httpResponseStatus, payload: {operation: OPERATION, transport: TRANSPORT, error, ...extra}};
}

export async function runPredictzBrowser(env, client, input = {}, now = new Date()) {
  // The caller must supply today's exact SAST URL; no arbitrary navigation.
  const today = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Africa/Johannesburg", year: "numeric", month: "2-digit", day: "2-digit",
  }).format(now).replaceAll("-", "");
  const url = `https://www.predictz.com/predictions/${today}/`;
  if (input.url !== url) return result("source_not_allowed", 403);
  if (!env?.BROWSER || !env?.BROWSER_DIAGNOSTIC_KV) return result("missing_binding", 503);
  try {
    const limits = await bounded(client.limits(env.BROWSER), 3000);
    if (limits?.allowedBrowserAcquisitions === 0 ||
        (Number(limits?.maxConcurrentSessions) > 0 && Array.isArray(limits?.activeSessions) &&
         limits.activeSessions.length >= Number(limits.maxConcurrentSessions))) {
      return result("browser_quota_exhausted", 429);
    }
    const key = `predictz-browser:${today}`;
    if (await bounded(env.BROWSER_DIAGNOSTIC_KV.get(key), 3000)) return result("daily_budget_used", 429);
    // KV is eventually consistent and not an atomic lock. The serial daily
    // workflow and the account's Browser Run limit are additional bounds.
    await bounded(env.BROWSER_DIAGNOSTIC_KV.put(key, "claimed", {expirationTtl: TTL}), 3000);
  } catch {
    return result("budget_check_failed", 503);
  }

  let browser;
  try {
    let abandoned = false;
    const launch = client.launch(env.BROWSER).then(async (opened) => {
      if (abandoned) { try { await opened.close(); } catch {} }
      return opened;
    });
    try { browser = await bounded(launch, 10_000); }
    catch (error) { abandoned = true; throw error; }
    const page = await bounded(browser.newPage(), 3000);
    // Static predictions only. Never execute untrusted page scripts or solve
    // interactive challenges; protected pages fail closed and stay retryable.
    await bounded(page.setJavaScriptEnabled(false), 3000);
    // Prevent redirects and subrequests to unrelated hosts, private services,
    // or non-HTTPS URLs. Third-party scripts are not needed to read static tips.
    await bounded(page.setRequestInterception(true), 3000);
    page.on("request", (request) => {
      let safe = false;
      try {
        const target = new URL(request.url());
        safe = target.protocol === "https:" && target.hostname === "www.predictz.com" &&
          !target.port && !target.username && !target.password;
        if (request.isNavigationRequest()) safe = safe && target.toString() === url;
      } catch { /* refuse */ }
      const action = safe ? request.continue() : request.abort();
      if (action?.catch) action.catch(() => {});
    });
    const response = await bounded(
      page.goto(url, {waitUntil: "domcontentloaded", timeout: NAV_MS}), NAV_MS + 1000,
    );
    const status = response?.status?.() ?? 0;
    // Never manufacture a success status or attribute a redirected page to
    // the requested source. A 200 challenge is still rejected by the client.
    if (status !== 200 || page.url() !== url) return result("navigation_rejected", 502, {source_url: url, status});
    const body = await bounded(page.content(), 3000);
    if (typeof body !== "string" || new TextEncoder().encode(body).byteLength > MAX_BYTES) {
      return result("invalid_or_oversized_body", 502, {source_url: url, status});
    }
    if (!body.toLowerCase().includes("predictz") || !body.includes('class="pttd ptgame"') ||
        !body.includes('ptpredboxsml')) {
      return result("no_prediction_markup", 502, {source_url: url, status});
    }
    return {httpResponseStatus: 200, payload: {
      operation: OPERATION, transport: TRANSPORT, source_url: url, final_url: page.url(),
      status, fetched_at: new Date().toISOString(), body,
    }};
  } catch {
    return result("browser_fetch_failed", 502, {source_url: url});
  } finally {
    if (browser) { try { await bounded(browser.close(), 3000); } catch {} }
  }
}
