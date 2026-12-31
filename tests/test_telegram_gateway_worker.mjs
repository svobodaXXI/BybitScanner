import test from "node:test";
import assert from "node:assert/strict";
import worker from "../deploy/telegram_gateway/worker.mjs";

const env = {GATEWAY_SHARED_SECRET:"x".repeat(48),TELEGRAM_BOT_TOKEN:"dummy",TELEGRAM_CHAT_ID:"12345"};
const req = (path, options = {}) =>
  new Request("https://gateway.example" + path, options);

test("health does not claim Telegram delivery", async () => {
  const response = await worker.fetch(req("/health"), {});
  assert.equal(response.status, 200);
  assert.equal((await response.json()).delivery_verified, false);
});

test("send is forbidden without owner authorization", async () => {
  const response = await worker.fetch(req("/v1/send", {
    method:"POST", headers:{"content-type":"application/json"},
    body:JSON.stringify({event_id:"example_12345",text:"hello"})
  }), env);
  assert.equal(response.status, 401);
});

test("send rejects invalid payload before Telegram network", async () => {
  const response = await worker.fetch(req("/v1/send", {
    method:"POST", headers:{
      "content-type":"application/json",
      authorization:"Bearer "+"x".repeat(48)
    }, body:JSON.stringify({event_id:"bad",text:"hello"})
  }), env);
  assert.equal(response.status, 400);
});

test("polling requires authorization", async () => {
  const response = await worker.fetch(req("/v1/get-updates", {
    method:"POST",headers:{"content-type":"application/json"},
    body:"{}"
  }), env);
  assert.equal(response.status, 401);
});

test("photo-card uploads UTF-8 caption and inline keyboard atomically", async () => {
  const originalFetch = globalThis.fetch;
  const outgoing = [];
  globalThis.fetch = async (url, options) => {
    outgoing.push({url, options});
    assert.ok(url.endsWith("/sendPhoto"));
    const sent = options.body;
    assert.equal(sent.get("caption"), "🪞 MIRROR · ALCHUSDT · 5m");
    assert.equal(JSON.parse(sent.get("reply_markup")).inline_keyboard[0][0].text, "К сигналу");
    assert.equal(sent.get("chat_id"), env.TELEGRAM_CHAT_ID);
    assert.ok(sent.get("photo") instanceof Blob);
    return new Response(JSON.stringify({ok:true,result:{message_id:42725}}), {
      status:200,headers:{"content-type":"application/json"}
    });
  };
  try {
    const form = new FormData();
    form.set("caption", "🪞 MIRROR · ALCHUSDT · 5m");
    form.set("reply_markup", JSON.stringify({inline_keyboard:[[{text:"К сигналу",callback_data:"signal:123"}]]}));
    form.set("photo",new Blob([new Uint8Array([137,80,78,71])],{type:"image/png"}),"chart.png");
    const response = await worker.fetch(req("/v1/photo-card", {
      method:"POST",headers:{authorization:"Bearer "+"x".repeat(48)},body:form
    }),env);
    assert.equal(response.status,200);
    assert.equal((await response.json()).result.message_id,42725);
    assert.equal(outgoing.length,1);
  } finally { globalThis.fetch = originalFetch; }
});

test("photo-card file-id repost carries caption and keyboard in one Telegram call", async () => {
  const originalFetch = globalThis.fetch;
  let sends = 0;
  globalThis.fetch = async (url, options) => {
    sends++;
    const payload = JSON.parse(options.body);
    assert.equal(payload.chat_id,"12345");
    assert.equal(payload.photo,"existing-file-id");
    assert.equal(payload.caption,"🔁 ДУБЛИРОВАНИЕ");
    assert.equal(payload.reply_markup.inline_keyboard[0][0].text,"К сигналу");
    return new Response(JSON.stringify({ok:true,result:{message_id:42726}}),{status:200});
  };
  try {
    const response = await worker.fetch(req("/v1/photo-card", {
      method:"POST",headers:{authorization:"Bearer "+"x".repeat(48),"content-type":"application/json"},
      body:JSON.stringify({file_id:"existing-file-id",caption:"🔁 ДУБЛИРОВАНИЕ",
        reply_markup:{inline_keyboard:[[{text:"К сигналу",callback_data:"signal:123"}]]}})
    }),env);
    assert.equal(response.status,200);
    assert.equal(sends,1);
  } finally { globalThis.fetch = originalFetch; }
});

test("photo-card rejects invalid keyboard before network", async () => {
  const response = await worker.fetch(req("/v1/photo-card", {
    method:"POST",headers:{authorization:"Bearer "+"x".repeat(48),"content-type":"application/json"},
    body:JSON.stringify({file_id:"existing-file-id",caption:"🪞 MIRROR",
      reply_markup:{inline_keyboard:[[{text:"unsafe",url:"http://example.com"}]]}})
  }),env);
  assert.equal(response.status,400);
});

test("photo-card denies unauthenticated photo", async () => {
  const response = await worker.fetch(req("/v1/photo-card",{
    method:"POST",headers:{"content-type":"application/json"},
    body:JSON.stringify({file_id:"existing-file-id",caption:"test"})
  }),env);
  assert.equal(response.status,401);
});

const authenticated = {authorization:"Bearer "+"x".repeat(48),"content-type":"application/json"};
const textRequest = () => req("/v1/send", {method:"POST",headers:authenticated,
  body:JSON.stringify({event_id:"diagnostic_12345",text:"test"})});
const photoRequest = () => req("/v1/photo-card", {method:"POST",headers:authenticated,
  body:JSON.stringify({file_id:"existing-file-id",caption:"test"})});

test("Telegram 429 is preserved for text and photo without leaking API descriptions", async () => {
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async () => {
    calls++;
    return new Response(JSON.stringify({ok:false,error_code:429,
      description:"sensitive token/chat data",parameters:{retry_after:42}}),{status:429});
  };
  try {
    for (const makeRequest of [textRequest,photoRequest]) {
      const response = await worker.fetch(makeRequest(),env);
      assert.equal(response.status,429);
      assert.equal(response.headers.get("retry-after"),"42");
      const result = await response.json();
      assert.equal(result.upstream_status,429);
      assert.equal(result.upstream_error_code,429);
      assert.equal(result.retry_after,42);
      assert.doesNotMatch(JSON.stringify(result),/sensitive|token\/chat/);
    }
    assert.equal(calls,2); // Worker never retries upstream on rejection.
  } finally { globalThis.fetch = originalFetch; }
});

test("Telegram permanent 4xx stays non-retryable and sanitized", async () => {
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async () => {
    calls++;
    return new Response(JSON.stringify({ok:false,error_code:403,
      description:"secret private chat identity"}),{status:403});
  };
  try {
    for (const makeRequest of [textRequest,photoRequest]) {
      const response = await worker.fetch(makeRequest(),env);
      assert.equal(response.status,403);
      assert.deepEqual(
        Object.keys(await response.json()).sort().filter(k=>k.startsWith("upstream_")),
        ["upstream_error_code","upstream_status"]);
    }
    assert.equal(calls,2);
  } finally { globalThis.fetch = originalFetch; }
});

test("Telegram 5xx remains a sanitized Gateway 502", async () => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => new Response(JSON.stringify({ok:false,error_code:500,
    description:"private upstream response"}),{status:500});
  try {
    for (const makeRequest of [textRequest,photoRequest]) {
      const response = await worker.fetch(makeRequest(),env);
      assert.equal(response.status,502);
      const result = await response.json();
      assert.equal(result.upstream_status,500);
      assert.equal(result.upstream_error_code,500);
      assert.equal(response.headers.get("retry-after"),null);
      assert.doesNotMatch(JSON.stringify(result),/private upstream response/);
    }
  } finally { globalThis.fetch = originalFetch; }
});


test("existing getUpdates signs only real private owner release callbacks", async () => {
  const { createPrivateKey, createPublicKey, verify } = await import("node:crypto");
  const seed = "ab".repeat(32);
  const privateKey = createPrivateKey({key:Buffer.from(
    "302e020100300506032b657004220420" + seed,"hex"),format:"der",type:"pkcs8"});
  const pub = createPublicKey(privateKey);
  const nonce = "c".repeat(32);
  const click = {update_id:42,callback_query:{data:"owner-release:yes:"+nonce,
    from:{id:12345,is_bot:false},message:{message_id:7,date:1800000000,
      from:{id:55555,is_bot:true},chat:{id:12345,type:"private"},text:"PAPER exact SHA"}}};
  const variants = [
    click,
    {...click,callback_query:{...click.callback_query,from:{id:12346,is_bot:false}}},
    {...click,callback_query:{...click.callback_query,message:{...click.callback_query.message,chat:{id:12345,type:"group"}}}},
    {...click,callback_query:{...click.callback_query,data:"robot:cmd:start"}},
  ];
  const prev = globalThis.fetch;
  try {
    globalThis.fetch = async url => {
      assert.match(url,/\/getUpdates\?/);
      return new Response(JSON.stringify({ok:true,result:variants}),{status:200});
    };
    const args = {method:"POST",headers:authenticated,body:"{}"};
    const configured = {...env,TELEGRAM_BOT_TOKEN:"55555:private",
      OWNER_RELEASE_CALLBACK_ENABLED:"1",OWNER_RELEASE_CALLBACK_SEED:seed};
    const response = await worker.fetch(req("/v1/get-updates",args),configured);
    const result = (await response.json()).result;
    const signed = result[0].owner_release_receipt;
    assert.equal(signed.payload.nonce,nonce);
    assert.equal(signed.payload.message_id,7);
    assert.equal(signed.payload.owner_id,"12345");
    assert.equal(signed.payload.decision,"yes");
    assert.ok(verify(null,Buffer.from("BybitScanner-Telegram-Release-Callback-v1\x00"+
      JSON.stringify(signed.payload)),pub,Buffer.from(signed.signature,"hex")));
    assert.ok(result.slice(1).every(update => !update.owner_release_receipt));
    const disabled = await worker.fetch(req("/v1/get-updates",args),{...configured,OWNER_RELEASE_CALLBACK_ENABLED:"0"});
    assert.ok((await disabled.json()).result.every(update => !update.owner_release_receipt));
    const injected = await worker.fetch(req("/v1/get-updates",{...args,
      body:JSON.stringify({callback_query:click.callback_query})}),configured);
    assert.equal(injected.status,400);
  } finally { globalThis.fetch = prev; }
});

test("successful authorized poll proves actual bot ID without token material", async () => {
  const {createHash} = await import("node:crypto");
  const previous = globalThis.fetch;
  try {
    globalThis.fetch = async () => new Response(JSON.stringify({
      ok:true,result:[],poller_identity:"forged"
    }),{status:200});
    const options = {method:"POST", headers:authenticated, body:"{}"};
    const identity = createHash("sha256").update("BybitScanner-Telegram-Bot-v1\x0012345").digest("hex");
    const configured = {...env,TELEGRAM_BOT_TOKEN:"12345:secret-fixture"};
    const reply = await worker.fetch(req("/v1/get-updates", options), configured);
    const data = await reply.json();
    assert.equal(data.poller_identity, identity);
    assert.doesNotMatch(JSON.stringify(data), /secret-fixture/);
    const rotated = await worker.fetch(req("/v1/get-updates",options),
      {...configured,TELEGRAM_BOT_TOKEN:"12345:different-secret"});
    assert.equal((await rotated.json()).poller_identity, identity);
    globalThis.fetch = async () => new Response(JSON.stringify({
      ok:false,error_code:409,poller_identity:identity
    }),{status:409});
    const conflict = await worker.fetch(req("/v1/get-updates",options), configured);
    assert.equal((await conflict.json()).poller_identity, undefined);
  } finally { globalThis.fetch = previous; }
});
