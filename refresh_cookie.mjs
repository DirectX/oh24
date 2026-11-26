// Read onlinehome24 session cookie from Chrome running with --remote-debugging-port=9222
// Prints "name=value; name=value" to stdout, exits 1 if unavailable.
try {
  const list = await (await fetch('http://127.0.0.1:9222/json')).json();
  const t = list.find(x => x.type === 'page' && x.url.includes('onlinehome24'))
        || list.find(x => x.type === 'page');
  if (!t) { console.error('no debug page'); process.exit(1); }
  const ws = new WebSocket(t.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error('ws err')); });
  ws.onmessage = e => {
    const m = JSON.parse(e.data);
    if (m.id === 1) {
      const cs = (m.result.cookies || []).map(c => `${c.name}=${c.value}`).join('; ');
      if (!cs) process.exit(1);
      console.log(cs);
      ws.close();
    }
  };
  ws.send(JSON.stringify({ id: 1, method: 'Network.getCookies', params: { urls: ['https://onlinehome24.com/'] } }));
} catch (e) { console.error(String(e && e.message || e)); process.exit(1); }
