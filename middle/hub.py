"""VisionCore middle-layer hub: unified entry for desktop/meeting/browser/office/dev/phone/data layers.
Core (Envelope/EventBus/Registry/API) written by GPT-6.3 Astra; modules integrated by till.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import sys
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

Handler = Callable[[str, dict], dict]
Subscriber = Callable[[dict], None]


@dataclass(slots=True)
class Envelope:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts_mono: float = field(default_factory=time.monotonic)
    ts_wall: float = field(default_factory=time.time)
    source: str = "hub"
    target: str = ""
    action: str = ""
    params: dict[str, Any] = field(default_factory=dict)


class EventBus:
    def __init__(self, path="visioncore.jsonl", capacity=1000):
        self.path = path
        self._lock = threading.RLock()
        self._subs = defaultdict(list)
        self._events = deque(maxlen=capacity)

    def subscribe(self, topic: str, callback: Subscriber):
        with self._lock:
            self._subs[topic].append(callback)
        return lambda: self.unsubscribe(topic, callback)

    def unsubscribe(self, topic: str, callback: Subscriber):
        with self._lock:
            if callback in self._subs[topic]:
                self._subs[topic].remove(callback)

    def publish(self, topic: str, env: Envelope):
        event = {"topic": topic, **asdict(env)}
        line = json.dumps(event, ensure_ascii=False, allow_nan=False)
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            self._events.append(event)
            callbacks = self._subs[topic][:] + self._subs["*"][:]

        for callback in callbacks:
            try:
                callback(json.loads(line))
            except Exception as exc:
                print(f"subscriber error: {exc}", file=sys.stderr)
        return env.id

    def recent(self, limit=100, topic=None):
        with self._lock:
            events = list(self._events)
        if topic:
            events = [e for e in events if e["topic"] == topic]
        return events[-max(1, min(limit, 1000)):]


class ModuleRegistry:
    def __init__(self):
        self._lock = threading.RLock()
        self._modules = {}

    def register(self, name: str, handler: Handler, enabled=True):
        if not name or not callable(handler):
            raise ValueError("invalid module")
        with self._lock:
            if name in self._modules:
                raise ValueError("module already registered")
            self._modules[name] = (handler, bool(enabled))

    def list(self):
        with self._lock:
            return [
                {"name": name, "enabled": enabled}
                for name, (_, enabled) in self._modules.items()
            ]

    def enable(self, name: str, enabled: bool):
        with self._lock:
            handler, _ = self._modules[name]
            self._modules[name] = (handler, enabled)

    def invoke(self, env: Envelope) -> dict:
        with self._lock:
            handler, enabled = self._modules[env.target]
        if not enabled:
            raise PermissionError("module disabled")
        result = handler(env.action, env.params)
        if not isinstance(result, dict):
            raise TypeError("handler must return dict")
        return result


class Hub:
    def __init__(self, token: str, log_path="visioncore.jsonl"):
        if not token:
            raise ValueError("token required")
        self._token = token.encode()
        self.bus = EventBus(log_path)
        self.modules = ModuleRegistry()
        self.started = time.monotonic()

    def authorize(self, header: str) -> bool:
        scheme, _, token = header.partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(
            token.encode(), self._token
        )

    def invoke(self, env: Envelope):
        self.bus.publish("invoke.start", env)
        try:
            result = self.modules.invoke(env)
        except Exception as exc:
            self.bus.publish("invoke.error", Envelope(
                trace_id=env.trace_id, target=env.target,
                action=env.action,
                params={"request_id": env.id, "error": type(exc).__name__},
            ))
            raise

        self.bus.publish("invoke.done", Envelope(
            trace_id=env.trace_id, source=env.target,
            target=env.source, action=env.action,
            params={"request_id": env.id},
        ))
        return {"id": env.id, "trace_id": env.trace_id, "result": result}


class API(BaseHTTPRequestHandler):
    server_version = "VisionCore/1.0"
    MAX_BODY = 1024 * 1024

    @property
    def hub(self) -> Hub:
        return self.server.hub

    def reply(self, status: int, data: dict):
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= self.MAX_BODY:
            raise ValueError("invalid body size")
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise ValueError("JSON object required")
        return data

    def dispatch(self):
        url = urlsplit(self.path)
        path, method = url.path, self.command
        hub = self.hub

        if method == "GET" and path == "/health":
            return self.reply(200, {
                "ok": True,
                "uptime": round(time.monotonic() - hub.started, 3),
            })

        if not hub.authorize(self.headers.get("Authorization", "")):
            return self.reply(401, {"error": "unauthorized"})

        if method == "GET" and path == "/modules":
            return self.reply(200, {"modules": hub.modules.list()})

        if method == "GET" and path == "/events":
            query = parse_qs(url.query)
            limit = int(query.get("limit", ["100"])[0])
            topic = query.get("topic", [None])[0]
            return self.reply(200, {"events": hub.bus.recent(limit, topic)})

        if method == "POST" and path == "/modules":
            data = self.read_json()
            name, enabled = data.get("name"), data.get("enabled")
            if not isinstance(name, str) or not isinstance(enabled, bool):
                raise ValueError("name and enabled required")
            hub.modules.enable(name, enabled)
            hub.bus.publish("module.toggle", Envelope(
                target=name, action="enable", params={"enabled": enabled},
            ))
            return self.reply(200, {"name": name, "enabled": enabled})

        if method == "POST" and path == "/v1/invoke":
            data = self.read_json()
            target, action = data.get("target"), data.get("action")
            params = data.get("params", {})
            if not all(isinstance(s, str) and s for s in (target, action)):
                raise ValueError("target and action required")
            if not isinstance(params, dict):
                raise ValueError("params must be an object")
            env = Envelope(
                source="http", target=target, action=action, params=params,
            )
            return self.reply(200, hub.invoke(env))

        self.reply(404, {"error": "route not found"})

    def do_GET(self):
        try:
            self.dispatch()
        except ValueError:
            self.reply(400, {"error": "invalid request"})
        except KeyError:
            self.reply(404, {"error": "module not found"})
        except PermissionError:
            self.reply(403, {"error": "access denied"})
        except Exception as exc:
            self.log_error("internal error: %s", exc)
            self.reply(500, {"error": "internal server error"})

    do_POST = do_GET



# ---- VisionCore middle-layer modules (till integration, Astra design) ----
import csv, io, sqlite3, subprocess, urllib.request, urllib.error
from html.parser import HTMLParser
from pathlib import Path

def _get(url, timeout=10, headers=None):
    req=urllib.request.Request(url, headers=headers or {"User-Agent":"VisionCore/2.1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()

def desktop_handler(action, params):
    base="http://127.0.0.1:8765"
    routes={"health":"/health","windows":"/windows","screen_text":"/screen/text","elements":"/elements","snapshot":"/snapshot"}
    if action in routes:
        st,body=_get(base+routes[action])
        return {"status":st,"data":json.loads(body)}
    if action=="capture_health":
        tok=os.getenv("VISIONCORE_TOKEN","")
        st,body=_get("http://127.0.0.1:8766/health",headers={"Authorization":"Bearer "+tok})
        return {"status":st,"data":json.loads(body)}
    raise ValueError("unsupported action: "+action)

def meeting_handler(action, params):
    base="http://127.0.0.1:8767"          # voice pipeline
    agent="http://127.0.0.1:8769"         # meeting agent (one-key speak/chat/auto)
    if action=="health":
        st,body=_get(base+"/health"); return {"status":st,"data":json.loads(body)}
    if action=="events":
        st,body=_get(base+"/events"); return {"status":st,"data":json.loads(body)}
    if action in ("say","listen"):
        data=json.dumps(params).encode()
        req=urllib.request.Request(base+"/"+action,data=data,headers={"Content-Type":"application/json"})
        with urllib.request.urlopen(req,timeout=30) as r:
            return {"status":r.status,"data":json.loads(r.read())}
    if action in ("status","scripts","recognize"):
        st,body=_get(agent+"/"+action); return {"status":st,"data":json.loads(body)}
    if action in ("prepare","speak","chat","auto","heard","record","abort","reply","state_sync"):
        data=json.dumps(params).encode()
        req=urllib.request.Request(agent+"/"+action,data=data,headers={"Content-Type":"application/json"})
        with urllib.request.urlopen(req,timeout=120) as r:
            return {"status":r.status,"data":json.loads(r.read())}
    raise ValueError("unsupported action: "+action)

class _Page(HTMLParser):
    def __init__(self):
        super().__init__(); self.title=""; self.links=[]; self.inputs=[]; self.buttons=[]; self.text=[]; self._t=None
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=="title": self._t="title"
        elif tag=="a" and a.get("href"): self.links.append({"href":a["href"],"text":""})
        elif tag=="input": self.inputs.append({k:a.get(k) for k in ("name","type","placeholder","value")})
        elif tag=="button": self._t="button"; self.buttons.append("")
    def handle_data(self,d):
        d=d.strip()
        if not d: return
        if self._t=="title": self.title+=d
        elif self._t=="button" and self.buttons: self.buttons[-1]+=d
        if len(self.text)<200: self.text.append(d)
    def handle_endtag(self,tag):
        if tag in ("title","button"): self._t=None

def browser_handler(action, params):
    if action=="fetch":
        url=params["url"]
        if not url.startswith(("http://","https://")): raise ValueError("http(s) only")
        st,body=_get(url,timeout=15)
        p=_Page(); p.feed(body.decode("utf-8","replace"))
        return {"status":st,"title":p.title,"links":p.links[:100],"inputs":p.inputs,"buttons":p.buttons,
                "text":" ".join(p.text)[:4000]}
    if action=="chrome_status":
        r=subprocess.run(["pgrep","-a","chrome"],capture_output=True,text=True)
        return {"running":r.returncode==0,"processes":len(r.stdout.splitlines())}
    raise ValueError("unsupported action: "+action)

SAFE_ROOT=Path(os.getenv("VISIONCORE_FILES",str(Path.home()))).resolve()
def _safe(p):
    q=(SAFE_ROOT/p).resolve() if not os.path.isabs(p) else Path(p).resolve()
    if SAFE_ROOT not in q.parents and q!=SAFE_ROOT: raise PermissionError("outside safe root")
    return q

def office_handler(action, params):
    if action=="read_text":
        q=_safe(params["path"]); return {"path":str(q),"text":q.read_text("utf-8","replace")[:20000]}
    if action=="write_text":
        q=_safe(params["path"]); q.parent.mkdir(parents=True,exist_ok=True)
        q.write_text(params["text"],"utf-8"); return {"path":str(q),"bytes":q.stat().st_size}
    if action=="read_csv":
        q=_safe(params["path"])
        rows=list(csv.reader(io.StringIO(q.read_text("utf-8","replace"))))
        return {"rows":rows[:200],"total_rows":len(rows)}
    if action=="write_csv":
        q=_safe(params["path"]); q.parent.mkdir(parents=True,exist_ok=True)
        with q.open("w",newline="",encoding="utf-8") as f: csv.writer(f).writerows(params["rows"])
        return {"path":str(q),"rows":len(params["rows"])}
    if action=="list_dir":
        q=_safe(params.get("path","."))
        return {"entries":[{"name":e.name,"dir":e.is_dir(),"size":e.stat().st_size} for e in sorted(q.iterdir())[:200]]}
    raise ValueError("unsupported action: "+action)

DEV_ALLOW={"git_status":["git","status","--short"],"git_log":["git","log","--oneline","-5"],
           "ls":["ls","-la"],"pwd":["pwd"],"python_version":["python3","-V"]}
def dev_handler(action, params):
    if action=="run":
        name=params["command"]
        if name not in DEV_ALLOW: raise PermissionError("command not in allowlist: "+name)
        cwd=str(_safe(params.get("cwd",".")))
        r=subprocess.run(DEV_ALLOW[name],cwd=cwd,capture_output=True,text=True,timeout=30)
        return {"command":name,"exit":r.returncode,"stdout":r.stdout[:8000],"stderr":r.stderr[:2000]}
    if action=="read_file":
        return office_handler("read_text",params)
    raise ValueError("unsupported action: "+action)

def phone_handler(action, params):
    if action=="status":
        import shutil
        adb=shutil.which("adb")
        if not adb: return {"available":False,"reason":"adb not installed; design: adb/USB or wireless debugging, accessibility service for UI tree, scrcpy for mirroring"}
        r=subprocess.run([adb,"devices"],capture_output=True,text=True,timeout=10)
        return {"available":True,"devices":r.stdout}
    raise ValueError("unsupported action: "+action)

def data_handler(action, params):
    if action=="sqlite_query":
        q=_safe(params["path"]); sql=params["sql"].strip()
        if not sql.lower().startswith(("select","pragma")): raise PermissionError("read-only SELECT/PRAGMA")
        con=sqlite3.connect(f"file:{q}?mode=ro",uri=True); con.row_factory=sqlite3.Row
        rows=[dict(r) for r in con.execute(sql).fetchmany(200)]; con.close()
        return {"rows":rows,"count":len(rows)}
    if action=="search_files":
        root=_safe(params.get("path",".")); pat=params["pattern"].lower(); hits=[]
        for p in root.rglob("*"):
            if len(hits)>=100: break
            if p.is_file() and pat in p.name.lower(): hits.append(str(p))
        return {"hits":hits}
    raise ValueError("unsupported action: "+action)

_cache={}
CACHE_TTL=5.0
CACHEABLE={("desktop","windows"),("desktop","screen_text"),("browser","fetch"),("office","list_dir")}
WRITE_ACTIONS={("office","write_text"),("office","write_csv"),("meeting","say"),("meeting","listen"),("meeting","speak"),("meeting","chat"),("meeting","auto"),("meeting","record"),("meeting","reply"),("meeting","state_sync"),("dev","run")}
import concurrent.futures as _cf
_pool=_cf.ThreadPoolExecutor(max_workers=8)
def _wrap(name,h):
    def wrapped(action,params):
        if os.getenv("VISIONCORE_HUB_READONLY")=="1" and (name,action) in WRITE_ACTIONS:
            raise PermissionError("read-only mode: "+name+"."+action)
        key=(name,action,json.dumps(params,sort_keys=True))
        now=time.monotonic()
        if (name,action) in CACHEABLE and key in _cache and now-_cache[key][0]<CACHE_TTL:
            return dict(_cache[key][1], _cached=True)
        fut=_pool.submit(h,action,params)
        result=fut.result(timeout=float(os.getenv("VISIONCORE_INVOKE_TIMEOUT","30")))
        if (name,action) in CACHEABLE: _cache[key]=(now,result)
        return result
    return wrapped
MODULES={"desktop":desktop_handler,"meeting":meeting_handler,"browser":browser_handler,
         "office":office_handler,"dev":dev_handler,"phone":phone_handler,"data":data_handler}

if __name__ == "__main__":
    token=os.getenv("VISIONCORE_HUB_TOKEN","")
    if not token: raise SystemExit("VISIONCORE_HUB_TOKEN required")
    hub=Hub(token, os.getenv("VISIONCORE_LOG", str(Path.home()/"visioncore-hub.jsonl")))
    for name,h in MODULES.items(): hub.modules.register(name,_wrap(name,h))
    host=os.getenv("VISIONCORE_HUB_HOST","127.0.0.1")
    port=int(os.getenv("VISIONCORE_HUB_PORT","8768"))
    with ThreadingHTTPServer((host,port),API) as server:
        server.hub=hub
        print(f"VisionCore Hub listening on http://{host}:{port}",flush=True)
        server.serve_forever()
