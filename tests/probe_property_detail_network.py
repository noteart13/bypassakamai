"""Quick probe: discover the network endpoints that property.com.au uses to load sale history."""
import json
import time
from seleniumbase import SB

URL = "https://www.property.com.au/vic/caulfield-south-3162/pearce-st/17-pid-3817658"

with SB(uc=True, headless=True, headless1=False) as sb:
    # Intercept ALL network requests
    sb.execute_script(r"""
        window.__cap = {all: [], graphql: []};
        const oF = window.fetch.bind(window);
        window.fetch = async function(...a) {
            const url = typeof a[0]==='string'?a[0]:(a[0]&&a[0].url)||'';
            const init = a[1]||{};
            const method = (init.method||'GET').toUpperCase();
            window.__cap.all.push({url:url.slice(0,200), method, ts:Date.now()});
            try {
                const r = await oF(...a);
                const c = r.clone();
                const t = await c.text();
                let parsed=null; try{parsed=JSON.parse(t);}catch(e){}
                if (url.includes('graphql')) {
                    window.__cap.graphql.push({url, method, status:r.status, parsed});
                }
                return r;
            } catch(e) { throw e; }
        };
        const oO = XMLHttpRequest.prototype.open;
        const oS = XMLHttpRequest.prototype.send;
        XMLHttpRequest.prototype.open = function(m, u, ...r){ this.__u=u; this.__m=m; return oO.call(this,m,u,...r); };
        XMLHttpRequest.prototype.send = function(b){
            const u=this.__u||'';
            this.addEventListener('loadend', ()=>{
                window.__cap.all.push({url:u.slice(0,200), method:this.__m, ts:Date.now(), xhr:true});
                if (u.includes('graphql')) {
                    let p=null; try{p=JSON.parse(this.responseText||'');}catch(e){}
                    window.__cap.graphql.push({url:u, method:this.__m, status:this.status, parsed:p});
                }
            });
            return oS.call(this, b);
        };
    """)

    sb.open(URL)
    sb.wait_for_ready_state_complete(timeout=45)
    time.sleep(8)
    cap = sb.execute_script("return window.__cap;") or {"all": [], "graphql": []}

print("=" * 78)
print(f"Total network calls observed: {len(cap.get('all', []))}")
print(f"GraphQL calls: {len(cap.get('graphql', []))}")
print()
print("Unique URLs hit (deduped):")
seen = set()
for e in cap.get('all', []):
    u = e.get('url', '')
    if u and u not in seen:
        seen.add(u)
        print(f"  {e.get('method','?'):6s} {u}")
print()
print("GraphQL endpoints (if any):")
for g in cap.get('graphql', []):
    print(f"  {g.get('url')}")
    parsed = g.get('parsed') or {}
    if isinstance(parsed, dict):
        keys = list(parsed.get('data', {}).keys()) if 'data' in parsed else []
        print(f"    data keys: {keys}")
        # show first level of any data
        for k in keys:
            v = parsed['data'].get(k)
            if isinstance(v, dict):
                print(f"    data.{k} keys: {list(v.keys())[:10]}")
                # look for soldEvents or history keys
                for kk, vv in v.items():
                    if isinstance(vv, (list, dict)) and ('sold' in kk.lower() or 'history' in kk.lower() or 'event' in kk.lower() or 'sale' in kk.lower()):
                        print(f"    FOUND {k}.{kk}: {type(vv).__name__} len={len(vv) if isinstance(vv, list) else 'n/a'}")
