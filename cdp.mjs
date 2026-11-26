// Minimal CDP helper: node cdp.mjs <urlSubstring> <jsonRpcRequest>
// jsonRpcRequest: {"method":"Runtime.evaluate","params":{...}} or {"method":"...","params":{...}}
// Special: {"eval":"<js expression, may return Promise>"}
const [ , , filter, reqJson ] = process.argv;
const rpc = JSON.parse(reqJson);
const list = await (await fetch('http://127.0.0.1:9222/json')).json();
const t = list.find(x => x.type === 'page' && x.url.includes(filter));
if (!t) { console.error('target not found among:', list.filter(x=>x.type==='page').map(x=>x.url)); process.exit(2); }
const ws = new WebSocket(t.webSocketDebuggerUrl);
let reqId = 0;
const pend = new Map();
const send = (method, params={}) => new Promise((res, rej) => {
  const id = ++reqId; pend.set(id, {res, rej}); ws.send(JSON.stringify({id, method, params}));
});
ws.onmessage = (ev) => {
  const m = JSON.parse(ev.data);
  if (m.id && pend.has(m.id)) { const p = pend.get(m.id); pend.delete(m.id);
    m.error ? p.rej(new Error(JSON.stringify(m.error))) : p.res(m.result); }
};
await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error('ws error')); });
let out;
if (rpc.eval) {
  out = await send('Runtime.evaluate', {expression: rpc.eval, awaitPromise: true, returnByValue: true});
  if (out.exceptionDetails) out = {ERROR: out.exceptionDetails.exception?.description || out.exceptionDetails.text};
} else {
  out = await send(rpc.method, rpc.params || {});
}
console.log(typeof out === 'string' ? out : JSON.stringify(out, null, 1));
ws.close();
