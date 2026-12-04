import assert from "node:assert/strict";
import test from "node:test";
import {runPredictzBrowser, OPERATION, TRANSPORT} from "../src/predictz-browser.js";

const NOW = new Date("2026-12-04T06:00:00Z");
const URL = "https://www.predictz.com/predictions/20261204/";
const HTML = '<html>PredictZ<div class="pttr ptcnt"><div class="pttd ptgame"><a>Alpha v Bravo</a></div><div class="ptpredboxsml">Home 2-1</div></div></html>';
function setup({status=200, body=HTML, final=URL, limits={allowedBrowserAcquisitions: 1}, old=false} = {}) {
  const calls = []; let claimed = old; let handler;
  // Cloudflare's binding exposes fetch; limits is on the Puppeteer client.
  const env = {BROWSER: {fetch: async () => {throw new Error('unexpected binding fetch');}}, BROWSER_DIAGNOSTIC_KV: {
    get: async () => claimed, put: async () => { claimed = true; calls.push('claim'); },
  }};
  const client = {limits: async (binding) => {assert.equal(binding, env.BROWSER); return limits;},
    launch: async () => { calls.push('launch'); return {
    newPage: async () => ({setJavaScriptEnabled: async (enabled) => assert.equal(enabled, false), setRequestInterception: async () => {}, on: (_event, fn) => {handler = fn;},
      goto: async (url) => {assert.equal(url, URL); return {status: () => status};},
      url: () => final, content: async () => body}),
    close: async () => calls.push('close'),
  }; }};
  return {env, client, calls, getHandler: () => handler};
}

test('valid response has exact provenance, real status and bounded daily budget', async () => {
  const s = setup();
  const res = await runPredictzBrowser(s.env, s.client, {url: URL}, NOW);
  assert.equal(res.httpResponseStatus, 200);
  assert.equal(res.payload.operation, OPERATION); assert.equal(res.payload.transport, TRANSPORT);
  assert.equal(res.payload.source_url, URL); assert.equal(res.payload.final_url, URL);
  assert.equal(res.payload.status, 200); assert.equal(res.payload.body, HTML);
  assert.deepEqual(s.calls, ['claim', 'launch', 'close']);
  assert.equal((await runPredictzBrowser(s.env, s.client, {url: URL}, NOW)).payload.error, 'daily_budget_used');
});

test('rejects historical, alternate host and query before browser launch', async () => {
  for (const url of [URL+'?x=1', URL.replace('20261204','20261203'), URL.replace('www.predictz.com','evil.test')]) {
    const s=setup(); const r=await runPredictzBrowser(s.env,s.client,{url},NOW);
    assert.equal(r.httpResponseStatus,403); assert.deepEqual(s.calls,[]);
  }
});

test('blocks unsafe browser subrequests and redirects', async () => {
  const s=setup(); await runPredictzBrowser(s.env,s.client,{url:URL},NOW);
  let decision; const h=s.getHandler();
  const req=(url, nav=false)=>({url:()=>url,isNavigationRequest:()=>nav,continue:()=>{decision='allow';},abort:()=>{decision='deny';}});
  h(req(URL,true)); assert.equal(decision,'allow');
  h(req('https://evil.test/',false)); assert.equal(decision,'deny');
  h(req('http://127.0.0.1/',false)); assert.equal(decision,'deny');
  h(req('https://www.predictz.com/other',true)); assert.equal(decision,'deny');
});

test('fails closed for 403, redirected URL, challenge and oversized unicode', async () => {
  for (const opts of [{status:403}, {final:'https://evil.test/'}, {body:'<html>PredictZ challenge</html>'}, {body:HTML+'é'.repeat(600000)}]) {
    const s=setup(opts); const r=await runPredictzBrowser(s.env,s.client,{url:URL},NOW);
    assert.equal(r.httpResponseStatus,502); assert.equal(r.payload.body,undefined); assert.ok(s.calls.includes('close'));
  }
});

test('fails closed for quota and missing budget before launch', async () => {
  const s=setup({limits:{allowedBrowserAcquisitions:0}});
  assert.equal((await runPredictzBrowser(s.env,s.client,{url:URL},NOW)).httpResponseStatus,429);
  assert.deepEqual(s.calls,[]);
  assert.equal((await runPredictzBrowser({},s.client,{url:URL},NOW)).httpResponseStatus,503);
});

test('Worker refuses an unauthenticated browser request before bindings', async () => {
  const worker = (await import('../src/index.js')).default;
  const req = new Request('https://relay.example/', {method:'POST', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({token:'wrong', operation:OPERATION, url:URL})});
  const resp = await worker.fetch(req, {RELAY_TOKEN:'secret'});
  assert.equal(resp.status,403);
  assert.deepEqual(await resp.json(), {error:'auth'});
});

test('navigation exception returns no body and closes browser', async () => {
  const s = setup();
  s.client.launch = async () => ({newPage: async () => ({setJavaScriptEnabled: async () => {},
    setRequestInterception: async () => {}, on: () => {},
    goto: async () => {throw new Error('timeout secret');}}),
    close: async () => s.calls.push('close')});
  const r = await runPredictzBrowser(s.env,s.client,{url:URL},NOW);
  assert.equal(r.payload.error,'browser_fetch_failed');
  assert.equal(r.payload.body,undefined);
  assert.ok(!JSON.stringify(r).includes('secret'));
  assert.deepEqual(s.calls,['claim','close']);
});

test('uses actual Puppeteer limits API on fetch-only Cloudflare binding', async () => {
  const {default: puppeteer} = await import('@cloudflare/puppeteer');
  const s = setup();
  let endpoint = '';
  s.env.BROWSER = {fetch: async (url) => {
    endpoint = url;
    return new Response(JSON.stringify({allowedBrowserAcquisitions: 0}), {status: 200});
  }};
  const r = await runPredictzBrowser(s.env, puppeteer, {url: URL}, NOW);
  assert.equal(r.payload.error, 'browser_quota_exhausted');
  assert.ok(endpoint.endsWith('/v1/limits'));
  assert.deepEqual(s.calls, []);
});
