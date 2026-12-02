// Nerdvana sync: keeps one person's watched, saved and progress data so it follows them to other browsers.
// The site signs in with a password (the SYNC_PASSWORD secret) and gets a token derived from it;
// changing the password signs every browser out. Each key is stored with the time it last changed
// and the newer write wins, so one browser can't overwrite fresher data from another.
const KEYS = new Set(["seen", "read", "later", "readLater", "progress", "ytonly", "theme", "cc", "autoplay"]);
const MAX_BODY = 4 << 20;           // 4 MB is far more than a few thousand ids
const LOCKOUT = { tries: 10, ms: 15 * 60 * 1000 };   // failed sign-ins allowed per 15 minutes
const enc = new TextEncoder();

const allowed = origin => origin === "https://geenccmustafa.github.io" || /^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(origin || "");

async function tokenFor(password) {
  const key = await crypto.subtle.importKey("raw", enc.encode(password), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sig = await crypto.subtle.sign("HMAC", key, enc.encode("nerdvana-sync-v1"));
  return [...new Uint8Array(sig)].map(b => b.toString(16).padStart(2, "0")).join("");
}
function same(a, b) {   // constant-time compare of two hex strings
  if (typeof a !== "string" || a.length !== b.length) return false;
  let d = 0; for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return d === 0;
}

let ready = null;
const setup = db => ready ||= db.batch([
  db.prepare("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL, ts INTEGER NOT NULL)"),
  db.prepare("CREATE TABLE IF NOT EXISTS fails (at INTEGER NOT NULL)"),
]).catch(e => { ready = null; throw e; });

export default {
  async fetch(req, env) {
    const origin = req.headers.get("Origin");
    const cors = allowed(origin) ? { "Access-Control-Allow-Origin": origin, "Vary": "Origin" } : {};
    const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { ...cors, "Content-Type": "application/json", "Cache-Control": "no-store" } });
    if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: { ...cors,
      "Access-Control-Allow-Methods": "GET, POST", "Access-Control-Allow-Headers": "Authorization, Content-Type", "Access-Control-Max-Age": "86400" } });
    if (!env.SYNC_PASSWORD) return json({ error: "SYNC_PASSWORD is not set" }, 500);
    if (origin && !allowed(origin)) return json({ error: "origin not allowed" }, 403);
    await setup(env.DB);
    const path = new URL(req.url).pathname, now = Date.now(), real = await tokenFor(env.SYNC_PASSWORD);

    if (path === "/login" && req.method === "POST") {
      await env.DB.prepare("DELETE FROM fails WHERE at < ?").bind(now - LOCKOUT.ms).run();
      const { n } = await env.DB.prepare("SELECT COUNT(*) AS n FROM fails").first();
      if (n >= LOCKOUT.tries) return json({ error: "Too many tries, wait 15 minutes" }, 429);
      const { password } = await req.json().catch(() => ({}));
      if (typeof password === "string" && same(await tokenFor(password), real)) return json({ token: real });
      await env.DB.prepare("INSERT INTO fails (at) VALUES (?)").bind(now).run();
      return json({ error: "Wrong password" }, 401);
    }

    const auth = req.headers.get("Authorization") || "";
    if (!same(auth.replace(/^Bearer /, ""), real)) return json({ error: "Signed out" }, 401);

    if (path === "/state" && req.method === "GET") {
      const { results } = await env.DB.prepare("SELECT k, v, ts FROM kv").all();
      return json({ data: Object.fromEntries(results.map(r => [r.k, { v: JSON.parse(r.v), ts: r.ts }])) });
    }
    if (path === "/state" && req.method === "POST") {
      if (+req.headers.get("Content-Length") > MAX_BODY) return json({ error: "Too large" }, 413);
      const { data } = await req.json().catch(() => ({}));
      if (!data || typeof data !== "object") return json({ error: "Bad body" }, 400);
      const put = env.DB.prepare(`INSERT INTO kv (k, v, ts) VALUES (?, ?, ?)
        ON CONFLICT(k) DO UPDATE SET v = excluded.v, ts = excluded.ts WHERE excluded.ts > kv.ts`);
      const rows = Object.entries(data).filter(([k, x]) => KEYS.has(k) && x && Number.isFinite(x.ts) && x.ts <= now + 60000)
        .map(([k, x]) => put.bind(k, JSON.stringify(x.v ?? null), Math.floor(x.ts)));
      if (rows.length) await env.DB.batch(rows);
      return json({ ok: true, saved: rows.length });
    }
    return json({ error: "Not found" }, 404);
  },
};
