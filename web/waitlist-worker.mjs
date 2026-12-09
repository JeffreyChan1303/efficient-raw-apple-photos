const MAX_FORM_BYTES = 2048;
const statuses = {
  joined: '<p class="status" role="status">You’re on the waitlist.</p>',
  invalid: '<p class="status status-error" role="alert">Enter a valid email address.</p>',
  retry: '<p class="status status-error" role="alert">We couldn’t save your email. Please try again.</p>',
};

export function normalizeEmail(value) {
  const email = value.trim();
  const separator = email.lastIndexOf("@");
  const local = email.slice(0, separator);
  const domain = email.slice(separator + 1).toLowerCase();
  const labels = domain.split(".");
  if (email.length > 254 || separator < 1
      || !/^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}$/.test(local)
      || local.startsWith(".") || local.endsWith(".") || local.includes("..")
      || labels.length < 2
      || !labels.every((label) => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label))) {
    return null;
  }
  return `${local}@${domain}`;
}

function respond(body, type, status = 200) {
  return new Response(body, {
    status,
    headers: {
      "Content-Type": type,
      "Content-Security-Policy": "default-src 'none'; style-src 'self'; img-src 'self'; script-src 'self'; form-action 'self'; frame-ancestors 'none'",
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

function signupResult(result) {
  return new Response(null, {
    status: 303,
    headers: { Location: `/?signup=${result}#beta`, "Cache-Control": "no-store" },
  });
}

async function readEmail(request) {
  const type = request.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase();
  if (type !== "application/x-www-form-urlencoded" || !request.body
      || Number(request.headers.get("Content-Length")) > MAX_FORM_BYTES) {
    return null;
  }
  const reader = request.body.getReader();
  const bytes = new Uint8Array(MAX_FORM_BYTES);
  let offset = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    if (offset + value.length > bytes.length) {
      await reader.cancel();
      return null;
    }
    bytes.set(value, offset);
    offset += value.length;
  }
  const fields = new URLSearchParams(new TextDecoder().decode(bytes.subarray(0, offset)));
  const emails = fields.getAll("email");
  return emails.length === 1 ? normalizeEmail(emails[0]) : null;
}

export function createWorker(assets) {
  return {
    async fetch(request, env) {
      const url = new URL(request.url);
      if (request.method === "POST" && url.pathname === "/waitlist") {
        if (request.headers.get("Origin") !== url.origin) {
          return respond("Forbidden", "text/plain; charset=utf-8", 403);
        }
        const email = await readEmail(request);
        if (!email) return signupResult("invalid");
        try {
          const result = await env.DB.prepare(
            "INSERT INTO beta_waitlist (email) VALUES (?) ON CONFLICT(email) DO NOTHING",
          ).bind(email).run();
          return signupResult(result.success ? "joined" : "retry");
        } catch {
          return signupResult("retry");
        }
      }
      if (request.method === "GET") {
        if (url.pathname === "/") {
          const status = statuses[url.searchParams.get("signup")];
          return respond(assets.index.replace("<!-- signup-status -->",
            typeof status === "string" ? status : ""), "text/html; charset=utf-8");
        }
        if (url.pathname === "/demo/" || url.pathname === "/demo") {
          return respond(assets.demo, "text/html; charset=utf-8");
        }
        if (url.pathname === "/sample/" || url.pathname === "/sample") {
          return respond(assets.sample, "text/html; charset=utf-8");
        }
        if (url.pathname === "/styles.css") {
          return respond(assets.styles, "text/css; charset=utf-8");
        }
        if (url.pathname === "/demo.js") {
          return respond(assets.calculator, "text/javascript; charset=utf-8");
        }
        if (url.pathname === "/sample.js") {
          return respond(assets.sampleScript, "text/javascript; charset=utf-8");
        }
        if (url.pathname === "/coastal-inlet.jpg") {
          return respond(Uint8Array.from(atob(assets.hero), (byte) => byte.charCodeAt(0)), "image/jpeg");
        }
      }
      return respond("Not found", "text/plain; charset=utf-8", 404);
    },
  };
}
