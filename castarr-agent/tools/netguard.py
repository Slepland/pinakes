"""Protezione comune: solo http(s) verso indirizzi pubblici (mai LAN, localhost, container vicini)."""
import ipaddress, socket, urllib.error, urllib.parse, urllib.request

def public(url):
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(i[4][0]).is_global for i in infos)

class _Redir(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public(newurl):
            raise urllib.error.URLError("redirect verso indirizzo non pubblico: bloccato")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def opener():
    return urllib.request.build_opener(_Redir)
