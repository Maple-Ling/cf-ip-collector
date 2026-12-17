/**
 * cf-worker-data — 优选 IP 数据 Worker + 自建测速端点 + DNS 自动更新
 * ------------------------------------------------------------------
 * 路由:
 *   GET  /test?bytes=N   自建测速端点（返回 N 字节不可压缩数据，无需 KV）
 *   GET  /api/status     自检 + 状态
 *   POST /api/update     从 NAS 写入 KV（需 X-Update-Key = UPDATE_KEY）
 *   GET  /api/best       读取 KV，返回 "IP:端口#备注" 纯文本（订阅用）
 *   GET  /api/dns        按 KV 内容【增量】更新 DNS（需 X-Update-Key）
 *   scheduled            Cloudflare Cron 触发时自动更新 DNS
 *
 * 必需绑定:   KV 命名空间 -> IP_KV
 * 环境变量:   UPDATE_KEY
 * DNS 额外:   CF_API_TOKEN, CF_ZONE_ID, 可选 RECORD_NAME
 *             (默认 cfyx.maple521.ggff.net)
 * ------------------------------------------------------------------
 */
const DEFAULT_RECORD_NAME = 'cfyx.maple521.ggff.net';
const IP_RE = /^(\d{1,3}(\.\d{1,3}){3})(?::(\d+))?(?:#.*)?$/;

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname;

    if (request.method === 'OPTIONS') return new Response(null, { headers: cors() });

    // ---------- 自建测速端点（不需要 KV）----------
    if (path === '/test') {
      let bytes = parseInt(url.searchParams.get('bytes') || '20000000', 10);
      if (!Number.isFinite(bytes) || bytes <= 0) bytes = 20000000;
      bytes = Math.min(bytes, 104857600);
      const buf = new Uint8Array(bytes);
      buf.fill(0xab);
      if (bytes > 1) { buf[0] = 0x42; buf[bytes - 1] = 0x24; }
      return new Response(buf, {
        headers: {
          'content-type': 'application/octet-stream',
          'cache-control': 'no-store, no-cache, must-revalidate, max-age=0',
          'content-encoding': 'identity',
          ...cors(),
        },
      });
    }

    // ---------- KV 绑定自检 ----------
    if (!env.IP_KV) {
      return json({
        ok: false,
        error: 'KV_BINDING_MISSING',
        hint: 'Worker -> 设置 -> 变量 -> KV 命名空间绑定：变量名必须填 IP_KV',
      }, 500);
    }

    // ---------- 状态 ----------
    if (path === '/api/status') {
      const problems = [];
      if (!env.UPDATE_KEY) problems.push('缺少环境变量 UPDATE_KEY');
      if (!env.CF_API_TOKEN) problems.push('缺少 CF_API_TOKEN（DNS 更新不可用）');
      if (!env.CF_ZONE_ID) problems.push('缺少 CF_ZONE_ID（DNS 更新不可用）');
      let data = '', updated = '', dnsUpdated = '';
      try {
        data = (await env.IP_KV.get('best')) || '';
        updated = (await env.IP_KV.get('updated_at')) || '';
        dnsUpdated = (await env.IP_KV.get('dns_updated_at')) || '';
      } catch (e) { problems.push('KV 读取失败: ' + e.message); }
      const count = data ? data.split('\n').filter(Boolean).length : 0;
      return json({
        ok: problems.length === 0,
        problems: problems.length ? problems : undefined,
        count,
        updated_at: updated || null,
        dns_updated_at: dnsUpdated || null,
        record_name: env.RECORD_NAME || DEFAULT_RECORD_NAME,
        preview: count ? data.split('\n').slice(0, 3) : [],
      }, problems.length ? 500 : 200);
    }

    // ---------- NAS 推送 ----------
    if (path === '/api/update') {
      if (request.method !== 'POST') return json({ ok: false, error: 'method not allowed' }, 405);
      const key = request.headers.get('X-Update-Key') || url.searchParams.get('key') || '';
      if (!env.UPDATE_KEY) return json({ ok: false, error: 'UPDATE_KEY_NOT_SET' }, 500);
      if (key !== env.UPDATE_KEY) return json({ ok: false, error: 'forbidden' }, 403);

      const body = (await request.text()).trim();
      if (!body) return json({ ok: false, error: 'empty body' }, 400);

      const lines = body.split('\n').map(l => l.trim()).filter(Boolean);
      const valid = lines.filter(l => IP_RE.test(l));
      if (valid.length === 0) return json({ ok: false, error: 'no valid ip lines' }, 400);

      const payload = valid.join('\n');
      const stamp = new Date().toISOString();
      await env.IP_KV.put('best', payload);
      await env.IP_KV.put('updated_at', stamp);
      return json({ ok: true, count: valid.length, bytes: payload.length, updated_at: stamp });
    }

    // ---------- 订阅读取 ----------
    if (path === '/api/best') {
      const data = (await env.IP_KV.get('best')) || '';
      const updated = (await env.IP_KV.get('updated_at')) || '';
      let lines = data.split('\n').filter(Boolean);
      const top = parseInt(url.searchParams.get('top') || '0', 10);
      if (top > 0) lines = lines.slice(0, top);
      return new Response(lines.length ? lines.join('\n') + '\n' : '', {
        headers: {
          'content-type': 'text/plain; charset=utf-8',
          'cache-control': 'no-store',
          'x-updated-at': updated,
          ...cors(),
        },
      });
    }

    // ---------- 手动触发 DNS 更新 ----------
    if (path === '/api/dns') {
      const key = request.headers.get('X-Update-Key') || url.searchParams.get('key') || '';
      if (!env.UPDATE_KEY) return json({ ok: false, error: 'UPDATE_KEY_NOT_SET' }, 500);
      if (key !== env.UPDATE_KEY) return json({ ok: false, error: 'forbidden' }, 403);
      try {
        const result = await updateDNS(env);
        return json({ ok: true, ...result });
      } catch (e) {
        return json({ ok: false, error: e.message }, 500);
      }
    }

    return json({ ok: false, error: 'not found',
      routes: ['GET /test?bytes=N', 'GET /api/status', 'POST /api/update',
               'GET /api/best', 'GET /api/dns'] }, 404);
  },

  // ---------- Cloudflare Cron 触发 ----------
  async scheduled(event, env, ctx) {
    try {
      const r = await updateDNS(env);
      console.log('DNS 更新完成: ' + JSON.stringify(r));
    } catch (e) {
      console.error('DNS 更新失败: ' + e.message);
    }
  },
};

/**
 * 增量同步 DNS A 记录：
 *   - 数据源 = KV 的 "best"（唯一真源）
 *   - 先删「KV 里没有的」→ 再补「DNS 里没有的」→ 最后清 AAAA/CNAME 残留
 *   - KV 为空时直接抛错中止，绝不删记录（防清空）
 */
async function updateDNS(env) {
  const token = env.CF_API_TOKEN;
  const zoneId = env.CF_ZONE_ID;
  const recordName = env.RECORD_NAME || DEFAULT_RECORD_NAME;
  if (!token || !zoneId) throw new Error('缺少 CF_API_TOKEN 或 CF_ZONE_ID');

  // 唯一数据源
  const data = (await env.IP_KV.get('best')) || '';
  const ips = data.split('\n').map(l => l.trim()).filter(Boolean)
    .map(l => (l.match(IP_RE) || [])[1]).filter(Boolean);

  if (ips.length === 0) throw new Error('KV 中没有可用 IP，已中止（避免清空 DNS）');

  const headers = { 'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json' };
  const base = 'https://api.cloudflare.com/client/v4/zones/' + zoneId + '/dns_records';
  const wantSet = new Set(ips);

  // 1) 现有 A 记录
  const listResp = await fetch(base + '?name=' + encodeURIComponent(recordName) + '&type=A&per_page=100',
    { headers });
  const listData = await listResp.json();
  if (!listData.success) {
    throw new Error('查询 DNS 失败: ' + JSON.stringify(listData.errors || listData));
  }
  const have = new Map((listData.result || []).map(r => [r.content, r.id]));

  const added = [], removed = [];

  // 2) 删除 KV 中已不存在的
  for (const [content, id] of have) {
    if (!wantSet.has(content)) {
      const r = await fetch(base + '/' + id, { method: 'DELETE', headers });
      if (r.ok) removed.push(content);
    }
  }

  // 3) 补齐 KV 中新增的（不重复创建）
  for (const ip of ips) {
    if (!have.has(ip)) {
      const r = await fetch(base, {
        method: 'POST', headers,
        body: JSON.stringify({ type: 'A', name: recordName, content: ip, ttl: 1, proxied: false }),
      });
      if (r.ok) added.push(ip);
    }
  }

  // 4) 清理历史遗留的 AAAA / CNAME
  const cleanup = [];
  for (const t of ['AAAA', 'CNAME']) {
    const r = await fetch(base + '?name=' + encodeURIComponent(recordName) + '&type=' + t + '&per_page=100',
      { headers });
    const d = await r.json();
    for (const rec of (d.result || [])) {
      const dr = await fetch(base + '/' + rec.id, { method: 'DELETE', headers });
      if (dr.ok) cleanup.push(rec.type + ' ' + rec.name);
    }
  }

  await env.IP_KV.put('dns_updated_at', new Date().toISOString());

  return { record: recordName, total: ips.length, added, removed, cleanup, ips };
}

function cors() {
  return {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type, X-Update-Key',
  };
}

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj, null, 2), {
    status,
    headers: { 'content-type': 'application/json; charset=utf-8', ...cors() },
  });
}
