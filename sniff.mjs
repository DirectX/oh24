// CDP network sniffer: node sniff.mjs <urlSubstring> <seconds> [outfile.ndjson]
// Reloads the page, records all network requests + response bodies for JSON/media manifests.
const [ , , filter, secsArg, outArg ] = process.argv;
const secs = parseInt(secsArg || '12', 10);
const out = outArg || 'net.ndjson';
import { createWriteStream, writeFileSync } from 'node:fs';
const list = await (await fetch('http://127.0.0.1:9222/json')).json();
const t = list.find(x => x.type === 'page' && x.url.includes(filter));
if (!t) { console.error('target not found'); process.exit(2); }
const ws = new WebSocket(t.webSocketDebuggerUrl);
await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error('ws err')); });
let reqId = 0;
const send = (method, params={}) => ws.send(JSON.stringify({id: ++reqId, method, params}));
const stream = createWriteStream(out);
const bodies = new Map();
ws.onmessage = async (ev) => {
  const m = JSON.parse(ev.data);
  if (m.method === 'Network.requestWillBeSent') {
    const r = m.params.request;
    stream.write(JSON.stringify({e:'req', id:m.params.requestId, t:m.params.type, method:r.method, url:r.url, post:r.postData?.slice(0,500)}) + '\n');
  } else if (m.method === 'Network.responseReceived') {
    const r = m.params.response;
    stream.write(JSON.stringify({e:'res', id:m.params.requestId, status:r.status, mime:r.mimeType, url:r.url}) + '\n');
    if (/\.(m3u8|mpd|json)(\?|$)/i.test(r.url) || (r.mimeType||'').includes('json') || (r.mimeType||'').includes('mpegurl')) {
      bodies.set(m.params.requestId, r.url);
    }
  } else if (m.method === 'Network.loadingFinished') {
    if (bodies.has(m.params.requestId)) {
      const id = m.params.requestId, url = bodies.get(id); bodies.delete(id);
      const rid = ++reqId;
      const handler = (ev2) => { const m2 = JSON.parse(ev2.data);
        if (m2.id === rid) { ws.removeEventListener('message', handler);
          if (m2.result?.base64Encoded) writeFileSync('bodies/' + rid + '.b64', m2.result.body);
          else writeFileSync('bodies/' + rid + '.txt', (m2.result?.body || '').slice(0, 200000));
          writeFileSync('bodies/index.txt', url + ' -> ' + rid + '\n', {flag:'a'});
        }};
      ws.addEventListener('message', handler);
      send('Network.getResponseBody', {requestId: id});
    }
  }
};
import { mkdirSync } from 'node:fs';
mkdirSync('bodies', {recursive:true});
send('Network.enable', {maxTotalBufferSize: 100000000});
send('Page.enable');
send('Page.reload', {ignoreCache: true});
await new Promise(r => setTimeout(r, secs * 1000));
ws.close();
console.log('done ->', out);
