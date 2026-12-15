#!/usr/bin/env python3
"""cerca_web.py "query" -> primi risultati web (titolo | url) via Bing. Sola lettura.
Serve a verificare dati (titoli, uscite, editori) sul web."""
import sys, os, re, html, base64, urllib.parse, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import netguard
q = sys.argv[1]
u = "https://www.bing.com/search?" + urllib.parse.urlencode({"q": q, "setlang": "it", "count": 15})
try:
    raw = netguard.opener().open(urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"}), timeout=25).read(900000).decode("utf-8", "ignore")
except Exception as e:
    print("ERRORE", e); sys.exit(0)
def real(href):
    href = html.unescape(href)
    m = re.search(r"[?&]u=a1([A-Za-z0-9_\-]+)", href)
    if m:
        b = m.group(1); b += "=" * (-len(b) % 4)
        try: return base64.urlsafe_b64decode(b).decode()
        except Exception: return None
    return href if href.startswith("http") and "bing.com" not in href else None
n = 0
for blk in raw.split('class="b_algo"')[1:]:
    m = re.search(r'<h2[^>]*><a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
    if not m: continue
    url = real(m.group(1))
    if not url: continue
    title = re.sub(r"<[^>]+>", "", html.unescape(m.group(2))).strip()
    print(f"{title[:100]} | {url}"); n += 1
    if n >= 12: break
if not n: print("nessun risultato")
