"""Remote control from a phone (or any browser) on the same network.

Macro Studio serves one small web page: the macro with the running line highlighted, the live log, the variables,
and Play / Pause / Stop / Play-from-line buttons. Nothing to install on the phone - open the link (or scan the QR
code) from Playback > Remote control, and "Add to Home screen" to open it like an app.

Only requests that carry the secret key are answered (the key is in the link). The server runs on its own thread
and never touches the UI: the main window pushes its state in with the set_* / add_log methods, and commands go
back through the `command` signal, which Qt delivers on the main thread.
"""
from __future__ import annotations

import collections
import hmac
import json
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from PySide6.QtCore import QObject, Signal

DEFAULT_PORT = 8765
COMMANDS = ("play", "pause", "stop", "play_from")


def new_key() -> str:
    return secrets.token_urlsafe(12)


def lan_addresses() -> list[str]:
    """This PC's addresses on the local network (best guess first)."""
    out = []
    try:        # the address used to reach the internet - no packet is sent for a UDP "connect"
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        out.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for a in socket.gethostbyname_ex(socket.gethostname())[2]:
            if a not in out:
                out.append(a)
    except OSError:
        pass
    return [a for a in out if not a.startswith("127.")] or ["127.0.0.1"]


class RemoteHub(QObject):
    command = Signal(str, int)          # play | pause | stop | play_from, line number (1-based, 0 = none)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._lock = threading.Lock()
        self._name = ""
        self._lines: list[str] = []
        self._ver = 0
        self._state = "idle"
        self._line = -1
        self._vars: dict = {}
        self._log = collections.deque(maxlen=500)
        self._log_id = 0
        self._server = None
        self._thread = None
        self.key = ""
        self.port = 0
        self.error = ""

    # ---- state pushed in by the main window (any thread) ---------------------------------
    def set_macro(self, name: str, lines: list[str]):
        with self._lock:
            if name != self._name or lines != self._lines:
                self._name, self._lines = name, list(lines)
                self._ver += 1

    def set_state(self, state: str):
        with self._lock:
            self._state = state

    def set_line(self, i: int):
        with self._lock:
            self._line = int(i)

    def set_vars(self, d: dict):
        with self._lock:
            self._vars = {str(k): (v if isinstance(v, (int, float, str, bool)) or v is None else str(v))
                          for k, v in d.items()}

    def add_log(self, level: str, msg: str):
        with self._lock:
            self._log_id += 1
            self._log.append((self._log_id, time.strftime("%H:%M:%S"), level, msg))

    def snapshot(self, since: int = 0, ver: int = -1) -> dict:
        with self._lock:
            d = dict(name=self._name, state=self._state, line=self._line, ver=self._ver, vars=self._vars,
                     log=[dict(id=i, t=t, level=lv, msg=m) for i, t, lv, m in self._log if i > since],
                     log_id=self._log_id)
            if ver != self._ver:
                d["lines"] = self._lines
            return d

    # ---- server ---------------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._server is not None

    def start(self, port: int, key: str) -> bool:
        self.stop()
        self.key, self.port, self.error = key, int(port), ""
        hub = self

        class Handler(_Handler):
            pass
        Handler.hub = hub
        try:
            self._server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        except OSError as e:
            self._server = None
            self.error = (f"Port {self.port} is already in use - pick another one" if getattr(e, "errno", 0) in
                          (48, 98, 10048) else str(e))
            return False
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="remote", daemon=True)
        self._thread.start()
        return True

    def stop(self):
        srv, self._server = self._server, None
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        self._thread = None

    def urls(self) -> list[str]:
        return [f"http://{a}:{self.port}/?key={self.key}" for a in lan_addresses()]

    def _authorized(self, key: str) -> bool:
        return bool(self.key) and hmac.compare_digest(str(key or ""), self.key)


class _Handler(BaseHTTPRequestHandler):
    hub: RemoteHub = None
    server_version = "MacroStudioRemote"

    def log_message(self, *a):          # no console spam
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _key_ok(self, q) -> bool:
        key = self.headers.get("X-Key") or (q.get("key") or [""])[0]
        return self.hub._authorized(key)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
        if u.path == "/manifest.json":
            return self._send(200, MANIFEST.encode(), "application/manifest+json")
        if u.path == "/api/state":
            if not self._key_ok(q):
                return self._json(403, {"error": "wrong key"})
            try:
                since, ver = int((q.get("since") or ["0"])[0]), int((q.get("ver") or ["-1"])[0])
            except ValueError:
                since, ver = 0, -1
            return self._json(200, self.hub.snapshot(since, ver))
        self._json(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path != "/api/cmd":
            return self._json(404, {"error": "not found"})
        if not self._key_ok(parse_qs(u.query)):
            return self._json(403, {"error": "wrong key"})
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 4096)
            d = json.loads(self.rfile.read(n) or b"{}")
            cmd, line = str(d.get("cmd", "")), int(d.get("line") or 0)
        except (ValueError, TypeError):
            return self._json(400, {"error": "bad request"})
        if cmd not in COMMANDS:
            return self._json(400, {"error": "unknown command"})
        self.hub.command.emit(cmd, max(0, line))
        self._json(200, {"ok": True})


MANIFEST = json.dumps({
    "name": "Macro Studio Remote", "short_name": "Macro Studio", "display": "standalone",
    "background_color": "#12151b", "theme_color": "#12151b", "start_url": "/",
})

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#12151b">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<link rel="manifest" href="/manifest.json">
<title>Macro Studio Remote</title>
<style>
:root{--bg:#12151b;--panel:#1a1f27;--line:#252b36;--text:#e6e9ef;--muted:#8a93a3;--accent:#5b8cff;
--green:#3ddc84;--yellow:#ffc94d;--red:#ff5c5c;--blue:#5cb8ff}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;height:100%;background:var(--bg);color:var(--text);
font:15px/1.35 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
body{display:flex;flex-direction:column;padding-top:env(safe-area-inset-top)}
header{padding:12px 14px 8px;background:var(--panel);border-bottom:1px solid var(--line)}
.row{display:flex;align-items:center;gap:8px}
#name{font-weight:650;font-size:17px;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pill{font-size:13px;padding:3px 10px;border-radius:99px;background:#252b36;white-space:nowrap}
.pill::before{content:"●";margin-right:5px}
.s-idle::before{color:var(--muted)}.s-playing::before{color:var(--green)}
.s-paused::before,.s-stepping::before{color:var(--yellow)}.s-recording::before{color:var(--red)}
.s-offline::before{color:var(--red)}
#cur{color:var(--muted);font-size:13px;margin-top:4px;min-height:17px;overflow:hidden;text-overflow:ellipsis;
white-space:nowrap}
.controls{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:10px}
button{font:inherit;border:0;border-radius:10px;padding:12px 6px;font-weight:650;color:#fff;background:#2a3140}
button:disabled{opacity:.35}
#b-play{background:#1f7a4a}#b-pause{background:#8a6a12}#b-stop{background:#8a2a2a}
nav{display:flex;background:var(--panel);border-bottom:1px solid var(--line)}
nav button{flex:1;border-radius:0;background:none;color:var(--muted);padding:10px 4px;font-weight:600;
border-bottom:2px solid transparent}
nav button.on{color:var(--text);border-bottom-color:var(--accent)}
main{flex:1;overflow:hidden;position:relative}
.view{position:absolute;inset:0;overflow:auto;display:none;-webkit-overflow-scrolling:touch}
.view.on{display:block}
#code{font:12.5px/1.55 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;padding:4px 0 90px}
.ln{display:flex;white-space:pre;padding:0 10px 0 0;min-width:max-content}
.ln .n{flex:0 0 44px;text-align:right;padding-right:10px;color:#4d5663;user-select:none}
.ln.cur{background:#1f3a2a}.ln.cur .n{color:var(--green)}
.ln.sel{outline:1px solid var(--accent);outline-offset:-1px}
.c-com{color:#6a7383}.c-lbl{color:#c792ea}.c-kw{color:#7fb4ff}
#log{padding:6px 10px 20px;font-size:13px}
.le{padding:3px 0;border-bottom:1px solid #1d222b;word-break:break-word}
.le .t{color:#4d5663;margin-right:6px;font-size:12px}
.l-ok{color:var(--green)}.l-warn{color:var(--yellow)}.l-error{color:var(--red)}.l-match{color:var(--blue)}
.l-info{color:#aab2bf}
#vars{width:100%;border-collapse:collapse;font-size:14px}
#vars td{padding:7px 12px;border-bottom:1px solid var(--line);word-break:break-all}
#vars td:first-child{color:var(--blue);white-space:nowrap;width:40%}
#bar{position:fixed;left:0;right:0;bottom:0;padding:10px 12px calc(10px + env(safe-area-inset-bottom));
background:var(--panel);border-top:1px solid var(--line);display:none;gap:8px}
#bar.on{display:flex}#bar button{flex:1}#b-from{background:var(--accent)}
#follow{position:fixed;right:12px;bottom:14px;padding:8px 12px;border-radius:99px;font-size:13px;
background:#2a3140;display:none}
#msg{padding:30px 20px;color:var(--muted);text-align:center;display:none}
.empty{color:var(--muted);padding:20px;text-align:center}
</style></head><body>
<header>
  <div class="row"><div id="name">Macro Studio</div><div id="state" class="pill s-offline">Connecting</div></div>
  <div id="cur"></div>
  <div class="controls">
    <button id="b-play">▶ Play</button><button id="b-pause">❚❚ Pause</button><button id="b-stop">■ Stop</button>
  </div>
</header>
<nav><button data-v="code" class="on">Macro</button><button data-v="log">Log</button>
<button data-v="vars">Variables</button></nav>
<div id="msg"></div>
<main>
  <div id="v-code" class="view on"><div id="code"></div></div>
  <div id="v-log" class="view"><div id="log"></div></div>
  <div id="v-vars" class="view"><table id="vars"></table></div>
</main>
<button id="follow">↓ Follow running line</button>
<div id="bar"><button id="b-cancel">Cancel</button><button id="b-from">▶ Play from line</button></div>
<script>
(function(){
const $=id=>document.getElementById(id);
let key=new URLSearchParams(location.search).get("key");
if(key){localStorage.setItem("msr_key",key);history.replaceState(null,"","/");}
key=localStorage.getItem("msr_key")||"";
let ver=-1,since=0,lines=[],state="offline",cur=-1,sel=-1,follow=true,view="code",busy=false,fails=0;
const NAMES={idle:"Idle",playing:"Playing",paused:"Paused",stepping:"Single-step",recording:"Recording",
  training:"Training",offline:"Not connected"};
function esc(s){return s.replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));}
function colour(l){
  const t=l.trim();
  if(t.startsWith("#"))return '<span class="c-com">'+esc(l)+'</span>';
  const m=l.match(/^(\s*)([A-Z][A-Z ]*?)(?=\s|$|:)/);
  if(!m)return esc(l);
  const cls=/^(LABEL|SUB|END SUB|WHEN|END WHEN)/.test(m[2])?"c-lbl":"c-kw";
  return esc(m[1])+'<span class="'+cls+'">'+esc(m[2])+'</span>'+esc(l.slice(m[0].length));
}
function renderCode(){
  const box=$("code");
  if(!lines.length){box.innerHTML='<div class="empty">No macro open</div>';return;}
  box.innerHTML=lines.map((l,i)=>'<div class="ln" data-i="'+i+'"><span class="n">'+(i+1)+'</span><span>'+
    (colour(l)||" ")+'</span></div>').join("");
  markCur();markSel();
}
function markCur(){
  document.querySelectorAll(".ln.cur").forEach(e=>e.classList.remove("cur"));
  const e=document.querySelector('.ln[data-i="'+cur+'"]');
  if(e){e.classList.add("cur");if(follow&&view=="code")e.scrollIntoView({block:"center"});}
}
function markSel(){
  document.querySelectorAll(".ln.sel").forEach(e=>e.classList.remove("sel"));
  const e=document.querySelector('.ln[data-i="'+sel+'"]');
  if(e)e.classList.add("sel");
  $("bar").classList.toggle("on",sel>=0);
  $("b-from").textContent=(state=="idle"?"▶ Play from line ":"■ Stop, then play from line ")+(sel+1);
  $("follow").style.display=(!follow&&view=="code"&&sel<0&&cur>=0)?"block":"none";
}
function setState(s){
  state=s;
  const p=$("state");p.className="pill s-"+s;p.textContent=NAMES[s]||s;
  const run=s=="playing",pau=s=="paused"||s=="stepping",off=s=="offline"||s=="recording"||s=="training";
  $("b-play").disabled=off||run;$("b-play").textContent=pau?"▶ Resume":"▶ Play";
  $("b-pause").disabled=!run;$("b-stop").disabled=off||s=="idle";
  $("b-from").disabled=off;
}
function addLog(items){
  if(!items.length)return;
  const box=$("log"),v=$("v-log");
  const atEnd=v.scrollHeight-v.scrollTop-v.clientHeight<40;
  box.insertAdjacentHTML("beforeend",items.map(e=>'<div class="le l-'+e.level+'"><span class="t">'+e.t+
    '</span>'+esc(e.msg)+'</div>').join(""));
  while(box.children.length>500)box.removeChild(box.firstChild);
  if(atEnd||view!="log")v.scrollTop=v.scrollHeight;
}
function renderVars(d){
  const k=Object.keys(d).sort();
  $("vars").innerHTML=k.length?k.map(n=>'<tr><td>$'+esc(n)+'</td><td>'+esc(typeof d[n]=="string"?
    JSON.stringify(d[n]):String(d[n]))+'</td></tr>').join(""):'<tr><td class="empty" colspan="2">No variables yet</td></tr>';
}
function showMsg(t){$("msg").style.display=t?"block":"none";$("msg").textContent=t||"";}
async function poll(){
  if(busy)return;busy=true;
  try{
    const r=await fetch("/api/state?since="+since+"&ver="+ver,{headers:{"X-Key":key},cache:"no-store"});
    if(r.status==403){setState("offline");showMsg("This link's key is wrong or out of date. Open the link again "+
      "from Macro Studio: Playback ▸ Remote control (phone).");return;}
    const d=await r.json();fails=0;showMsg("");
    if(d.log_id<since){since=0;$("log").innerHTML="";}
    $("name").textContent=d.name||"Macro Studio";
    if(d.lines){lines=d.lines;ver=d.ver;if(sel>=lines.length)sel=-1;renderCode();}
    setState(d.state);
    if(d.line!=cur){cur=d.line;markCur();}
    $("cur").textContent=cur>=0&&cur<lines.length?"Line "+(cur+1)+":  "+lines[cur].trim():"";
    addLog(d.log);if(d.log.length)since=d.log[d.log.length-1].id;
    renderVars(d.vars||{});markSel();
  }catch(e){if(++fails>2){setState("offline");showMsg("Can't reach Macro Studio. Is the PC on, Macro Studio "+
    "open, and this phone on the same Wi-Fi?");}}
  finally{busy=false;}
}
async function send(cmd,line){
  try{await fetch("/api/cmd",{method:"POST",headers:{"X-Key":key,"Content-Type":"application/json"},
    body:JSON.stringify({cmd:cmd,line:line||0})});}catch(e){}
  setTimeout(poll,150);
}
$("b-play").onclick=()=>send("play");
$("b-pause").onclick=()=>send("pause");
$("b-stop").onclick=()=>send("stop");
$("b-cancel").onclick=()=>{sel=-1;markSel();};
$("b-from").onclick=()=>{
  if(sel<0)return;
  if(state!="idle"&&!confirm("Stop the macro and play from line "+(sel+1)+"?"))return;
  send("play_from",sel+1);sel=-1;follow=true;markSel();
};
$("code").onclick=e=>{const l=e.target.closest(".ln");if(!l)return;const i=+l.dataset.i;sel=sel==i?-1:i;markSel();};
$("v-code").addEventListener("touchmove",()=>{follow=false;markSel();},{passive:true});
$("v-code").addEventListener("wheel",()=>{follow=false;markSel();},{passive:true});
$("follow").onclick=()=>{follow=true;markCur();markSel();};
document.querySelectorAll("nav button").forEach(b=>b.onclick=()=>{
  view=b.dataset.v;
  document.querySelectorAll("nav button").forEach(x=>x.classList.toggle("on",x==b));
  document.querySelectorAll(".view").forEach(x=>x.classList.toggle("on",x.id=="v-"+view));
  if(view=="log")$("v-log").scrollTop=$("v-log").scrollHeight;
  if(view=="code")markCur();
  markSel();
});
if(!key){setState("offline");showMsg("Open the link from Macro Studio (Playback ▸ Remote control (phone)) "+
  "or scan its QR code.");}
else{poll();}
setInterval(()=>{if(key&&(!document.hidden||Date.now()%3000<800))poll();},700);
document.addEventListener("visibilitychange",()=>{if(!document.hidden&&key)poll();});
})();
</script></body></html>
"""
