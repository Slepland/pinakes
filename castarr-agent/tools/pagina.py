#!/usr/bin/env python3
"""pagina.py URL -> testo e link principali di una pagina web (max ~6000 caratteri). Sola lettura, solo GET http(s)."""
import sys,os,re,urllib.request
sys.path.insert(0,os.path.dirname(os.path.abspath(__file__)))
import netguard
from html.parser import HTMLParser
u=sys.argv[1]
if not netguard.public(u): print("ERRORE indirizzo non consentito (solo siti pubblici http/https)"); sys.exit(0)
try: raw=netguard.opener().open(urllib.request.Request(u,headers={"User-Agent":"Mozilla/5.0"}),timeout=25).read(600000).decode("utf-8","ignore")
except Exception as e: print("ERRORE",e); sys.exit(0)
class P(HTMLParser):
    def __init__(s): super().__init__(); s.o=[]; s.skip=0; s.href=None
    def handle_starttag(s,t,a):
        if t in("script","style","noscript"): s.skip+=1
        if t=="a": s.href=dict(a).get("href")
        if t in("br","tr","li","div","p","h1","h2","h3"): s.o.append("\n")
    def handle_endtag(s,t):
        if t in("script","style","noscript"): s.skip=max(0,s.skip-1)
        if t=="a": s.href=None
    def handle_data(s,d):
        if s.skip: return
        d=d.strip()
        if d: s.o.append(d+(f" <{s.href}>" if s.href and "/" in s.href else "")+" ")
p=P(); p.feed(raw); t=re.sub(r"\n\s*\n+","\n","".join(p.o)); print(t[:6000])
