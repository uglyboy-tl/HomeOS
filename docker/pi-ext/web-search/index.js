/* pi 扩展：search 与 fetch，只走 Exa（有 EXA_API_KEY 走官方 REST，没有走 mcp.exa.ai 的公开端点）。
   工具名与描述对齐 pi-web-access；搜索 4000 字、正文 8000 字。 */

const MCP_ENDPOINT = "https://mcp.exa.ai/mcp";
const REST_BASE = "https://api.exa.ai";
const TIMEOUT_MS = 20_000;
const SEARCH_CHARS = 4_000;
const FETCH_CHARS = 8_000;

const apiKey = () => (process.env.EXA_API_KEY || "").trim();

/* 超时与调用方的取消信号合并：用户按停止时别让请求继续跑 */
const deadline = (signal) =>
  signal ? AbortSignal.any([AbortSignal.timeout(TIMEOUT_MS), signal]) : AbortSignal.timeout(TIMEOUT_MS);

async function post(url, body, headers = {}, signal) {
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...headers },
    body: JSON.stringify(body),
    signal: deadline(signal),
  });
  const text = await resp.text();
  if (!resp.ok) throw new Error(`Exa ${resp.status}: ${text.slice(0, 160)}`);
  return text;
}

const transient = (err) => {
  if (err?.name === "TimeoutError" || err?.name === "AbortError") return false; // 超时就别再等一轮
  const status = /^Exa (\d{3})/.exec(err?.message ?? "");
  return status ? status[1] === "429" || Number(status[1]) >= 500 : true; // 无状态码 = 网络层
};

/* 只对限流/5xx/网络抖动重试一次：Exa 的公开端点偶尔 429，重发比让模型看到"查不到"好 */
async function postRetry(url, body, headers, signal) {
  try {
    return await post(url, body, headers, signal);
  } catch (err) {
    if (signal?.aborted || !transient(err)) throw err;
    await new Promise((r) => setTimeout(r, 400 + Math.random() * 200));
    return post(url, body, headers, signal);
  }
}

/* 两种合法回包都吃：普通 JSON（一次性）与 SSE（按空行分帧，data: 可多行、冒号后空格可选）。
   只看带 result/error 的帧：尾随的 notifications/progress 帧不能把结果盖掉。 */
function frames(text) {
  if (text.trimStart().startsWith("{")) {
    try {
      return [JSON.parse(text)];
    } catch {
      return [];
    }
  }
  const out = [];
  for (const block of text.split(/\r?\n\r?\n/)) {
    const data = block
      .split(/\r?\n/)
      .filter((line) => /^data:/.test(line))
      .map((line) => line.replace(/^data: ?/, ""));
    if (!data.length) continue;
    try {
      out.push(JSON.parse(data.join("\n")));
    } catch {
      /* 半截帧跳过，后面还有 */
    }
  }
  return out;
}

function fromSse(text) {
  const hits = frames(text).filter((msg) => msg.result || msg.error);
  const last = hits[hits.length - 1];
  if (!last) throw new Error("Exa 回包里没有结果帧");
  if (last.error) {
    throw new Error(typeof last.error === "string" ? last.error : last.error.message || "Exa 报错");
  }
  const body = (last.result?.content ?? [])
    .filter((part) => part.type === "text" && part.text)
    .map((part) => part.text)
    .join("\n");
  if (!body) throw new Error("Exa 返回空结果");
  return body;
}

async function mcpCall(name, args, signal) {
  return fromSse(await postRetry(MCP_ENDPOINT, {
    jsonrpc: "2.0",
    id: 1,
    method: "tools/call",
    params: { name, arguments: args },
  }, { Accept: "application/json, text/event-stream" }, signal));
}

function readJson(raw) {
  try {
    return JSON.parse(raw);
  } catch {
    throw new Error("Exa 返回的不是 JSON（可能被网关拦了）");
  }
}

async function searchOnce(query, numResults, maxChars, signal) {
  const key = apiKey();
  if (!key) return mcpCall("web_search_exa", { query, numResults }, signal);
  const raw = await postRetry(
    `${REST_BASE}/search`,
    { query, numResults, contents: { text: { maxCharacters: maxChars } } },
    { Authorization: `Bearer ${key}` },
    signal,
  );
  const results = readJson(raw).results ?? [];
  const body = results
    .map((r) => [r.title, r.url, r.text || r.summary || ""].filter(Boolean).join("\n"))
    .join("\n\n");
  if (!body.trim()) throw new Error("Exa 返回空结果");
  return body;
}

/* 局域网地址自己抓（Exa 在公网，进不了家里），其余走 Exa。
   只认 http/https、只发 GET、不跟带账号密码的 URL。 */
function isLan(host) {
  const name = host.replace(/^\[|\]$/g, ""); // URL 给 IPv6 带方括号
  if (name === "localhost" || name === "::1" || name === "0.0.0.0" || name === "127.0.0.1") return true;
  if (/\.(local|lan|home\.arpa)$/i.test(name) || !name.includes(".")) return true; // gotify、nas 这类短名
  const v4 = /^(\d{1,3})\.(\d{1,3})\.\d{1,3}\.\d{1,3}$/.exec(name);
  if (!v4) return false;
  const [a, b] = [Number(v4[1]), Number(v4[2])];
  return a === 10 || a === 127 || (a === 192 && b === 168) || (a === 172 && b >= 16 && b <= 31);
}

/* HTML → 纯文本：只做两件事（去脚本样式、去标签），够模型读就行 */
const asText = (html) =>
  html
    .replace(/<(script|style)[^>]*>[\s\S]*?<\/\1>/gi, " ")
    .replace(/<[^>]+>/g, " ")
    .replace(/\s+/g, " ")
    .trim();

const LOCAL_MAX_BYTES = 2_000_000;

async function fetchLocal(url, signal) {
  const resp = await fetch(url, {
    signal: deadline(signal),
    redirect: "follow",
    headers: { "User-Agent": "homeos-agent" },
  });
  const type = resp.headers.get("content-type") || "";
  const size = Number(resp.headers.get("content-length") || 0);
  if (!resp.ok) throw new Error(`本地 ${resp.status}: ${(await resp.text()).slice(0, 160)}`);
  if (size > LOCAL_MAX_BYTES) throw new Error(`本地响应太大（${size} 字节），先换个地址`);
  if (!/^(text\/|application\/(json|xml|xhtml))/i.test(type)) {
    throw new Error(`本地返回的不是文本（${type || "未知类型"}）`);
  }
  const text = await resp.text();
  return /html/i.test(type) ? asText(text) : text;
}

async function fetchPage(url, signal) {
  const parsed = new URL(url);
  if (parsed.username || parsed.password) throw new Error("网址里不要带账号密码");
  if (isLan(parsed.hostname)) return fetchLocal(url, signal);
  const key = apiKey();
  if (!key) return mcpCall("web_fetch_exa", { urls: [url], maxCharacters: FETCH_CHARS }, signal);
  const raw = await postRetry(
    `${REST_BASE}/contents`,
    { urls: [url], text: { maxCharacters: FETCH_CHARS } },
    { Authorization: `Bearer ${key}` },
    signal,
  );
  const results = readJson(raw).results ?? [];
  const body = results.map((r) => r.text || r.title || "").join("\n\n");
  if (!body.trim()) throw new Error("Exa 返回空结果");
  return body;
}

function tool(name, label, description, parameters, handler, maxChars) {
  return {
    name,
    label,
    description,
    parameters,
    async execute(_id, params, signal) {
      const full = await handler(params, signal);
      const cut = full.length > maxChars;
      const text = cut ? `${full.slice(0, maxChars)}\n\n[已截断]` : full;
      return { content: [{ type: "text", text }], details: cut ? { truncated: true } : {} };
    },
  };
}

export default function (pi) {
  pi.registerTool(
    tool(
      "search",
      "Web Search",
      "Search the web for sources or answers. Prefer 2-3 varied queries.",
      {
        type: "object",
        properties: {
          query: { type: "string", description: "Single query; use queries for several angles" },
          queries: {
            type: "array",
            items: { type: "string" },
            description: "Run concurrently (up to three); vary the angle",
          },
          numResults: { type: "integer", minimum: 1, maximum: 20, description: "Default 3" },
        },
        anyOf: [{ required: ["query"] }, { required: ["queries"] }],
      },
      async (args, signal) => {
        const list = (args.queries?.length ? args.queries : [args.query]).filter(Boolean).slice(0, 3);
        if (!list.length) throw new Error("给 query 或 queries");
        const numResults = Math.min(10, Math.max(1, Math.round(Number(args.numResults) || 3)));
        // 先按条数分配预算：否则第一条长结果吃满上限，后面的查询整段被截掉
        const each = Math.max(600, Math.floor(SEARCH_CHARS / list.length));
        const found = await Promise.allSettled(
          list.map((query) => searchOnce(query, numResults, each, signal)),
        );
        const text = found
          .map((r) =>
            r.status === "fulfilled" ? r.value.slice(0, each) : `搜索失败：${r.reason?.message ?? r.reason}`,
          )
          .join("\n\n");
        if (found.every((r) => r.status === "rejected")) throw new Error(text);
        return text;
      },
      SEARCH_CHARS,
    ),
  );

  pi.registerTool(
    tool(
      "fetch",
      "Fetch Content",
      "Fetch a web page as readable text. Use after search when the snippet is not enough. " +
        "局域网地址（127.0.0.1、192.168.*、*.local）在本机直抓，其余走 Exa。",
      {
        type: "object",
        properties: {
          url: { type: "string", description: "Full http/https URL" },
        },
        required: ["url"],
      },
      async (args, signal) => {
        if (!/^https?:\/\//i.test(args.url)) throw new Error("只接受 http/https 网址");
        return fetchPage(args.url, signal);
      },
      FETCH_CHARS,
    ),
  );
}
