#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Spotlight per Fedora XFCE: app, file, cartelle e calcolatrice in un'unica finestra.

Ordine dei risultati (sempre rispettato):
  0. il risultato del calcolo, se scrivi un'operazione (riga gialla)
  1. applicazioni (con la loro icona)
  2. file e cartelle "normali" (con l'icona del tipo di file)
  3. file nascosti / di configurazione / temporanei

Indicizza per intero "/srv/archivio/Archivio LB" + la tua home + i dischi montati.
La ricerca ignora maiuscole e minuscole. L'indice sta in ~/.cache/spotlight.

Calcolatrice:  + - * / (divisione)  // (divisione intera)  % (resto)  ^ (potenza)
               rd(...) radice quadrata,  parentesi ( ) [ ] { } equivalenti
               Invio sulla riga gialla = copia il risultato negli appunti.

Uso:
    spotlight.py            avvisa il demone e mostra/nasconde la finestra (Ctrl+Spazio)
    spotlight.py --demone   avvia il processo residente (lo fa da solo al primo Ctrl+Spazio)
    spotlight.py --autostart  lo fa partire a ogni accesso (eseguilo una volta)
    spotlight.py --reindex  ricostruisce l'indice dei file
    spotlight.py --rofi     versione di ripiego con rofi (senza calcolatrice)
"""

import sys

if __name__ == "__main__" and len(sys.argv) == 1:
    # Percorso veloce per Ctrl+Spazio: avvisa il demone senza caricare il resto dello script.
    # Deve restare uguale a _percorso_socket() più sotto.
    import os as _os
    import socket as _socket

    _cache = _os.environ.get("XDG_CACHE_HOME") or _os.path.join(_os.path.expanduser("~"), ".cache")
    _sock = _os.path.join(_os.environ.get("XDG_RUNTIME_DIR") or _os.path.join(_cache, "spotlight"), "spotlight.sock")
    if len(_sock) > 100:
        _sock = "/tmp/spotlight-%d.sock" % _os.getuid()
    _s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    _s.settimeout(0.5)
    try:
        _s.connect(_sock)
        _s.sendall(b"toggle\n")
        _s.close()
        sys.exit(0)
    except OSError:
        _s.close()  # demone assente: continuo con l'avvio normale

import fcntl
import heapq
import html
import math
import os
import re
import shlex
import shutil
import signal
import socket
import atexit
import subprocess
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path

# ═══════════════════════════ CONFIGURAZIONE ═══════════════════════════

ARCHIVIO = "/srv/archivio/Archivio LB"   # indicizzato per intero, senza limiti

# "tipo"   = ogni file ha l'icona del suo tipo (PDF, immagine, video...)
# "thunar" = il logo di Thunar su tutti i file (le cartelle restano cartelle)
ICONA_FILE = "tipo"

ICON_THEME = ""         # es. "Papirus-Dark". Vuoto = tema icone del desktop
RINNOVA_OGNI = 300      # secondi dopo i quali l'indice viene aggiornato in background
MAX_VOCI = 500_000      # tetto di sicurezza sul numero di file indicizzati
MAX_RISULTATI = 60      # risultati mostrati al massimo (scorri con le frecce)
MOSTRA_APP_SE_VUOTO = True   # a campo vuoto mostra l'elenco delle app

# Calcolatrice
#   False = senza parentesi i calcoli vanno nell'ordine in cui li scrivi: 2+3*4 = 20
#   True  = precedenza matematica classica (prima ^, poi * / // %, poi + -): 2+3*4 = 14
# Le parentesi hanno sempre la precedenza, in tutti e due i casi.
PRECEDENZA_OPERATORI = False
NOTIFICA_COPIA = True        # notifica "Copiato negli appunti" dopo l'Invio

LARGHEZZA = 720         # larghezza finestra in pixel
ALTEZZA_LISTA = 470     # altezza massima della lista prima dello scorrimento

# ═════════════════════════════════════════════════════════════════════

HOME = Path.home()
UTENTE = os.environ.get("USER") or HOME.name
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or HOME / ".cache") / "spotlight"
INDICE = CACHE / "indice.tsv"
TEMA = CACHE / "tema.rasi"

# Cartelle pesanti o inutili da non indicizzare nella home
ESCLUDI_HOME = {
    ".cache", ".git", "node_modules", "__pycache__", ".venv", ".npm", ".cargo",
    ".rustup", ".var", ".mozilla", ".thunderbird", ".steam", ".wine", "flatpak",
    "Trash", ".Trash", "Cache", "GPUCache", "Code Cache", "CacheStorage",
}

# profondita: livelli massimi (None = illimitato)
# nascosti:   livelli massimi dentro cartelle nascoste/di configurazione (None = illimitato)
# etichetta:  come mostrare il percorso nel ripiego rofi (None = percorso assoluto)
RADICI = [
    {"path": ARCHIVIO, "etichetta": "", "profondita": None, "nascosti": None, "escludi": set()},
    {"path": str(HOME), "etichetta": "~", "profondita": 8, "nascosti": 4, "escludi": ESCLUDI_HOME},
    {"path": f"/run/media/{UTENTE}", "etichetta": None, "profondita": 5, "nascosti": 3, "escludi": set()},
    {"path": f"/media/{UTENTE}", "etichetta": None, "profondita": 5, "nascosti": 3, "escludi": set()},
    {"path": "/mnt", "etichetta": None, "profondita": 5, "nascosti": 3, "escludi": set()},
]

# ═══════════════════════════════ UTILITÀ ════════════════════════════════

CTRL = re.compile(r"[\x00-\x1f\x7f]")


def esc(testo):
    return html.escape(testo, quote=False)


def stacca(cmd):
    """Avvia un processo completamente staccato da questo script."""
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def notifica(titolo, testo=""):
    if shutil.which("notify-send"):
        stacca(["notify-send", "-i", "system-search", titolo, testo])


def avvia_reindex():
    cmd = [sys.executable, os.path.abspath(__file__), "--reindex"]
    if shutil.which("ionice"):
        cmd = ["ionice", "-c3"] + cmd
    stacca(cmd)


# ═══════════════════════════════ CALCOLATRICE ═══════════════════════════

class ErroreCalcolo(Exception):
    pass


_TOKEN = re.compile(
    r"\s*(?:(\d+(?:[.,]\d*)?|[.,]\d+)|(//|[-+*/%^])|([(\[{])|([)\]}])|([A-Za-z]+))"
)
_CHIUSURA = {"(": ")", "[": "]", "{": "}"}
_PRECEDENZA = {"+": 1, "-": 1, "*": 2, "/": 2, "//": 2, "%": 2, "^": 3}


def _tokenizza(testo):
    tok, pos, fine = [], 0, len(testo.rstrip())
    while pos < fine:
        m = _TOKEN.match(testo, pos)
        if not m or m.end() == pos:
            raise ErroreCalcolo("carattere non valido")
        num, op, apre, chiude, nome = m.groups()
        if num is not None:
            s = num.replace(",", ".")
            tok.append(("num", float(s) if "." in s else int(s)))
        elif op:
            tok.append(("op", op))
        elif apre:
            tok.append(("apri", apre))
        elif chiude:
            tok.append(("chiudi", chiude))
        else:
            if nome.lower() != "rd":
                raise ErroreCalcolo("funzione sconosciuta")
            tok.append(("fn", "rd"))
        pos = m.end()
    return tok


def _potenza(a, b):
    if isinstance(a, int) and isinstance(b, int) and b >= 0:
        if abs(a) > 1 and b * math.log2(abs(a)) > 12_000:
            raise ErroreCalcolo("numero troppo grande")
        return a ** b
    try:
        r = float(a) ** float(b)
    except ZeroDivisionError:
        raise ErroreCalcolo("divisione per zero")
    if isinstance(r, complex):
        raise ErroreCalcolo("risultato non reale")
    return r


def _radice(v):
    if v < 0:
        raise ErroreCalcolo("radice di un numero negativo")
    if isinstance(v, int):
        r = math.isqrt(v)
        if r * r == v:
            return r
    return math.sqrt(v)


def _applica(op, a, b):
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op == "*":
        return a * b
    if b == 0 and op in ("/", "//", "%"):
        raise ErroreCalcolo("divisione per zero")
    if op == "/":
        if isinstance(a, int) and isinstance(b, int) and a % b == 0:
            return a // b
        return a / b
    if op == "//":
        return a // b
    if op == "%":
        return a % b
    return _potenza(a, b)


class _Parser:
    """Valuta mentre legge. Con precedenza=False tutti gli operatori hanno lo stesso
    peso e vanno da sinistra a destra; le parentesi (di ogni tipo) si risolvono prima."""

    def __init__(self, tok, precedenza):
        self.t, self.i, self.prec, self.operazioni = tok, 0, precedenza, 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def prendi(self):
        if self.i >= len(self.t):
            raise ErroreCalcolo("espressione incompleta")
        self.i += 1
        return self.t[self.i - 1]

    def espressione(self, minimo=1):
        sinistra = self.operando()
        while True:
            t = self.peek()
            if t is None or t[0] != "op":
                break
            op = t[1]
            p = _PRECEDENZA[op] if self.prec else 1
            if p < minimo:
                break
            self.i += 1
            destra = self.espressione(p if (self.prec and op == "^") else p + 1)
            sinistra = _applica(op, sinistra, destra)
            self.operazioni += 1
        return sinistra

    def operando(self):
        t = self.prendi()
        tipo = t[0]
        if tipo == "num":
            return t[1]
        if tipo == "op" and t[1] in ("+", "-"):
            v = self.espressione(_PRECEDENZA["^"]) if self.prec else self.operando()
            return -v if t[1] == "-" else v
        if tipo == "apri":
            v = self.espressione(1)
            chiusa = self.peek()
            if chiusa is None:      # parentesi lasciata aperta: la chiudo io, così il
                return v            # risultato si aggiorna anche mentre stai scrivendo
            if chiusa == ("chiudi", _CHIUSURA[t[1]]):
                self.i += 1
                return v
            raise ErroreCalcolo("parentesi non corrispondente")
        if tipo == "fn":
            v = _radice(self.operando())
            self.operazioni += 1
            return v
        raise ErroreCalcolo("elemento inatteso")


def formatta_numero(v):
    if isinstance(v, float):
        if v.is_integer() and abs(v) < 1e15:
            v = int(v)
        else:
            return f"{v:.12g}"
    s = str(v)
    if len(s) > 30:
        mantissa, esp = f"{Decimal(v):.11e}".split("e")
        mantissa = mantissa.rstrip("0").rstrip(".")
        return f"{mantissa}e{int(esp):+d}"
    return s


def calcola(testo):
    """Restituisce il risultato (stringa) se il testo è un calcolo completo, altrimenti None."""
    testo = testo.strip()
    if not testo or len(testo) > 300 or not re.search(r"[-+*/%^]|rd", testo, re.I):
        return None
    try:
        p = _Parser(_tokenizza(testo), PRECEDENZA_OPERATORI)
        v = p.espressione(1)
        if p.peek() is not None or p.operazioni == 0:
            return None
        if isinstance(v, float) and not math.isfinite(v):
            return None
        return formatta_numero(v)
    except (ErroreCalcolo, ArithmeticError, ValueError, RecursionError):
        return None


# ═══════════════════════════════ APPLICAZIONI ═══════════════════════════


def cartelle_dati():
    dirs = [Path(os.environ.get("XDG_DATA_HOME") or HOME / ".local/share")]
    dirs += [
        Path(d)
        for d in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
        if d
    ]
    for extra in (HOME / ".local/share/flatpak/exports/share", Path("/var/lib/flatpak/exports/share")):
        if extra not in dirs:
            dirs.append(extra)
    return dirs


def leggi_desktop(percorso):
    d, dentro = {}, False
    try:
        with open(percorso, encoding="utf-8", errors="replace") as f:
            for linea in f:
                linea = linea.strip()
                if not linea or linea.startswith("#"):
                    continue
                if linea.startswith("["):
                    if dentro:
                        break
                    dentro = linea == "[Desktop Entry]"
                    continue
                if dentro and "=" in linea:
                    k, v = linea.split("=", 1)
                    d[k.strip()] = v.strip()
    except OSError:
        return None
    return d


def lingue_utente():
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        v = os.environ.get(var)
        if v and v != "C":
            base = v.split(".")[0].split("@")[0]
            return [base, base.split("_")[0]]
    return []


def carica_app():
    lingue = lingue_utente()

    def loc(d, chiave):
        for lg in lingue:
            v = d.get(f"{chiave}[{lg}]")
            if v:
                return v
        return d.get(chiave, "")

    visti, apps = set(), []
    for base in cartelle_dati():
        appdir = base / "applications"
        if not appdir.is_dir():
            continue
        for p in sorted(appdir.rglob("*.desktop")):
            id_app = p.relative_to(appdir).as_posix().replace("/", "-")
            if id_app in visti:
                continue
            visti.add(id_app)  # una voce nascosta in una cartella prioritaria oscura le altre
            d = leggi_desktop(p)
            if not d or d.get("Type") != "Application":
                continue
            if d.get("NoDisplay", "").lower() == "true" or d.get("Hidden", "").lower() == "true":
                continue
            solo = d.get("OnlyShowIn")
            if solo and "XFCE" not in solo.split(";"):
                continue
            if "XFCE" in d.get("NotShowIn", "").split(";"):
                continue
            tryexec = d.get("TryExec")
            if tryexec and not shutil.which(tryexec):
                continue
            nome = loc(d, "Name")
            if not nome:
                continue
            comando = d.get("Exec", "")
            primo = os.path.basename(comando.split()[0]) if comando.split() else ""
            generico = loc(d, "GenericName")
            meta = " ".join(
                x for x in (generico, loc(d, "Keywords").replace(";", " "), primo) if x
            )
            apps.append(
                {
                    "nome": nome,
                    "icona": d.get("Icon") or "application-x-executable",
                    "file": str(p),
                    "id": id_app,
                    "terminal": d.get("Terminal", "").lower() == "true",
                    "exec": comando,
                    "meta": CTRL.sub(" ", meta),
                    "generico": CTRL.sub(" ", generico or loc(d, "Comment")),
                }
            )
    apps.sort(key=lambda a: a["nome"].casefold())
    return apps


def avvia_app(app):
    if app["terminal"]:
        term = shutil.which("xfce4-terminal")
        if term:
            try:
                cmd = shlex.split(re.sub(r"%[a-zA-Z]", "", app["exec"]))
                if cmd:
                    return stacca([term, "-x"] + cmd)
            except ValueError:
                pass
    if shutil.which("gio"):
        stacca(["gio", "launch", app["file"]])
    else:
        stacca(["gtk-launch", app["id"]])


# ═══════════════════════════════ FILE ═══════════════════════════════════

_ICONE = {
    "image-x-generic": "jpg jpeg png gif webp bmp tif tiff svg heic heif avif ico raw cr2 cr3 nef arw dng raf orf rw2 psd xcf afphoto afdesign",
    "video-x-generic": "mp4 mkv mov avi webm m4v mts m2ts mxf wmv flv mpg mpeg 3gp braw drp",
    "audio-x-generic": "mp3 wav flac ogg oga m4a aac opus wma aif aiff mid midi",
    "application-pdf": "pdf",
    "x-office-document": "doc docx odt rtf pages",
    "x-office-spreadsheet": "xls xlsx ods csv numbers",
    "x-office-presentation": "ppt pptx odp key",
    "package-x-generic": "zip 7z rar tar gz tgz xz bz2 zst deb rpm",
    "media-optical": "iso img",
    "text-x-script": "sh py js ts rb pl php lua c h cpp java rs go json xml html css yml yaml toml conf cfg ini",
    "text-x-generic": "txt md log tex srt",
}
ICONE_PER_ESTENSIONE = {ext: icona for icona, exts in _ICONE.items() for ext in exts.split()}

NOMI_STRANI = {
    "thumbs.db", "desktop.ini", "lost+found", "__macosx", "$recycle.bin",
    "system volume information", "@eadir", "#recycle", "__pycache__", "node_modules",
}
SUFFISSI_STRANI = (
    ".tmp", ".temp", ".bak", ".swp", ".swo", ".lock", ".part", ".crdownload",
    ".pyc", ".pyo", ".orig", ".rej", ".dmp", "~",
)


def e_strano(nome_cf):
    """Nascosto, di configurazione, temporaneo o di sistema."""
    return (
        nome_cf.startswith(".")
        or nome_cf.startswith("~$")
        or nome_cf in NOMI_STRANI
        or nome_cf.endswith(SUFFISSI_STRANI)
    )


def icona_file(nome, e_cartella):
    """Nome d'icona per il ripiego rofi."""
    if e_cartella:
        return "folder"
    if ICONA_FILE == "thunar":
        return "org.xfce.thunar"
    ext = nome.rsplit(".", 1)[-1].casefold() if "." in nome else ""
    return ICONE_PER_ESTENSIONE.get(ext, "text-x-generic")


def scansiona(spec, voci):
    radice = spec["path"]
    if not os.path.isdir(radice):
        return
    max_prof, max_nasc = spec["profondita"], spec["nascosti"]
    escludi, et = spec["escludi"], spec["etichetta"]
    pila = [(radice, 1, 0, "")]  # cartella, profondità dei figli, livelli "strani", percorso relativo
    while pila and len(voci) < MAX_VOCI:
        cartella, prof, h, rel = pila.pop()
        if et is None:
            padre = cartella
        elif rel:
            padre = f"{et}/{rel}" if et else rel
        else:
            padre = et
        try:
            with os.scandir(cartella) as it:
                elenco = list(it)
        except OSError:
            continue
        for e in elenco:
            nome = e.name
            if nome in escludi or CTRL.search(nome):
                continue
            try:
                nome.encode("utf-8")
            except UnicodeEncodeError:
                continue
            ncf = nome.casefold()
            strano = h > 0 or e_strano(ncf)
            try:
                e_cartella = e.is_dir()
            except OSError:
                e_cartella = False
            voci.append((1 if strano else 0, prof, ncf, nome, padre, e.path, e_cartella))
            if not e_cartella or e.is_symlink():
                continue
            if max_prof is not None and prof >= max_prof:
                continue
            nh = h + 1 if strano else 0
            if strano and max_nasc is not None and nh >= max_nasc:
                continue
            pila.append((e.path, prof + 1, nh, f"{rel}/{nome}" if rel else nome))


def costruisci_indice():
    voci, radici_viste = [], []
    for spec in RADICI:
        rp = os.path.realpath(spec["path"])
        if any(rp == v or rp.startswith(v + os.sep) for v in radici_viste):
            continue
        radici_viste.append(rp)
        scansiona(spec, voci)
    # prima i normali, poi gli "strani"; dentro ciascun gruppo le cartelle più
    # vicine alla radice, poi ordine alfabetico senza distinguere maiuscole
    voci.sort(key=lambda v: (v[0], v[1], v[2], v[4]))
    return voci


def reindicizza(bassa_priorita=True):
    CACHE.mkdir(parents=True, exist_ok=True)
    with open(CACHE / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # un'altra indicizzazione è già in corso
        if bassa_priorita:
            try:
                os.nice(15)
            except OSError:
                pass
        voci = costruisci_indice()
        tmp = INDICE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            for g, prof, ncf, nome, padre, path, e_dir in voci:
                f.write("\t".join((str(g), str(prof), ncf, nome, padre, path, "1" if e_dir else "0")))
                f.write("\n")
        os.replace(tmp, INDICE)


def carica_voci():
    """Legge l'indice dal disco: lista di tuple (strano, profondità, nome_cf, nome, cartella, percorso, è_cartella)."""
    try:
        blob = INDICE.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    voci = []
    for linea in blob.split("\n"):
        p = linea.split("\t")
        if len(p) == 7:
            voci.append((int(p[0]), int(p[1]), p[2], p[3], p[4], p[5], p[6] == "1"))
    return voci


def indice_vecchio():
    try:
        return time.time() - INDICE.stat().st_mtime > RINNOVA_OGNI
    except OSError:
        return True


def apri_percorso(p):
    if os.path.isdir(p):
        thunar = shutil.which("thunar")
        stacca([thunar, p] if thunar else ["xdg-open", p])
    elif os.path.exists(p):
        stacca(["xdg-open", p])
    else:
        notifica("Spotlight", f"Non esiste più (disco scollegato?):\n{p}")


def mostra_cartella(path):
    """Cartella che contiene il file, in forma leggibile."""
    d = os.path.dirname(path)
    if d == ARCHIVIO or d.startswith(ARCHIVIO + os.sep):
        return "Archivio LB" + d[len(ARCHIVIO):]
    h = str(HOME)
    if d == h or d.startswith(h + os.sep):
        return "~" + d[len(h):]
    return d


# ═══════════════════════════════ RICERCA ════════════════════════════════


class Motore:
    """Ricerca su app e file. Ogni parola scritta deve comparire nel nome (o nel percorso),
    senza distinguere maiuscole/minuscole. Ordine: app, file normali, file di configurazione;
    dentro ogni gruppo prima i nomi che iniziano con quanto scritto, poi quelli che lo contengono,
    poi quelli trovati solo nel percorso, e a parità i più vicini alla cartella radice."""

    def __init__(self, apps):
        self.apps = apps
        self.app_nome = [a["nome"].casefold() for a in apps]
        self.app_hay = [(a["nome"] + "\x1f" + a["meta"]).casefold() for a in apps]
        self.imposta_voci([])

    def imposta_app(self, apps):
        self.apps = apps
        self.app_nome = [a["nome"].casefold() for a in apps]
        self.app_hay = [(a["nome"] + "\x1f" + a["meta"]).casefold() for a in apps]
    def imposta_voci(self, voci):
        self.voci = voci
        self.nome = [v[2] for v in voci]
        self.hay = [v[2] + "\x1f" + v[4].casefold() for v in voci]
        self._ultima = None

    @staticmethod
    def _rango(nome, toks):
        if nome.startswith(toks[0]):
            return 0
        if all(t in nome for t in toks):
            return 1
        return 2

    def cerca(self, testo):
        """Elenco di (tipo, indice) con tipo in 'app' | 'file' | 'cfg'."""
        q = testo.casefold()
        toks = q.split()
        if not toks:
            if MOSTRA_APP_SE_VUOTO:
                return [("app", i) for i in range(min(len(self.apps), 100))]
            return []

        # app
        sel = [i for i, h in enumerate(self.app_hay) if all(t in h for t in toks)]
        sel.sort(key=lambda i: (self._rango(self.app_nome[i], toks), self.app_nome[i]))
        out = [("app", i) for i in sel[:MAX_RISULTATI]]

        # file: se hai solo aggiunto lettere, parto dai risultati precedenti
        if self._ultima and q.startswith(self._ultima[0]):
            cand = self._ultima[1]
        else:
            cand = range(len(self.hay))
        hay = self.hay
        if len(toks) == 1:
            t0 = toks[0]
            m = [i for i in cand if t0 in hay[i]]
        else:
            m = [i for i in cand if all(t in hay[i] for t in toks)]
        self._ultima = (q, m)

        restanti = MAX_RISULTATI - len(out)
        if restanti > 0 and m:
            voci, nome, rango = self.voci, self.nome, self._rango
            migliori = heapq.nsmallest(
                restanti, m, key=lambda i: (voci[i][0], rango(nome[i], toks), i)
            )
            out += [("cfg" if voci[i][0] else "file", i) for i in migliori]
        return out


# ═══════════════════════════ FINESTRA GTK ═══════════════════════════════

Gtk = Gdk = GLib = Gio = Pango = None

CSS_GTK = """
window, window.background { background-color: @FINESTRA@; }
.cornice {
    background-color: @SFONDO@;
    border: 1px solid rgba(139, 92, 246, 0.55);
    border-radius: @RAGGIO@px;
    padding: 14px;
}
.barra { background-color: rgba(255, 255, 255, 0.08); border-radius: 14px; padding: 4px 18px; }
.lente { color: #8b5cf6; font-size: 26px; font-weight: bold; }
entry.ricerca, entry.ricerca:focus {
    background-image: none; background-color: transparent;
    border: none; box-shadow: none; outline: none;
    color: #ece8f7; caret-color: #a78bfa;
    font-size: 20px; min-height: 38px; padding: 0;
}
entry.ricerca selection { background-color: #8b5cf6; color: #ffffff; }
scrolledwindow, viewport, list { background-color: transparent; background-image: none; }
scrollbar { background-color: transparent; }
scrollbar slider { background-color: rgba(167, 139, 250, 0.45); border-radius: 4px; min-width: 6px; min-height: 30px; border: none; }

list row {
    padding: 0; margin: 2px 0; border-radius: 12px;
    background-color: rgba(255, 255, 255, 0.04);
    border-left: 4px solid transparent;
}
list row label { color: #ece8f7; }
list row label.titolo { font-size: 14px; }
list row label.sotto { color: rgba(236, 232, 247, 0.55); font-size: 11px; }
list row:selected { background-color: #a78bfa; border-left-color: #ffffff; }
list row:selected label { color: #1a1030; }
list row:selected label.sotto { color: rgba(26, 16, 48, 0.72); }

list row.calc { background-color: #fde68a; }
list row.calc label { color: #3b2f00; }
list row.calc label.sotto { color: rgba(59, 47, 0, 0.72); }
list row.calc label.segno { font-size: 28px; font-weight: bold; }
list row.calc label.risultato { font-size: 22px; font-weight: bold; }
list row.calc:selected { background-color: #fcd34d; border-left-color: #ffffff; }
list row.calc:selected label { color: #2a2000; }

label.sezione { color: rgba(167, 139, 250, 0.95); font-size: 11px; font-weight: bold; padding: 8px 12px 3px 12px; }
label.stato { color: rgba(236, 232, 247, 0.55); padding: 6px 12px; }
"""

SEZIONI = {"app": "Applicazioni", "file": "File e cartelle", "cfg": "Nascosti e di configurazione"}


def _percorso_socket():
    """Dove il demone ascolta. Un socket Unix ha un limite di ~108 caratteri sul percorso."""
    p = Path(os.environ.get("XDG_RUNTIME_DIR") or CACHE) / "spotlight.sock"
    if len(str(p)) > 100:
        p = Path("/tmp") / f"spotlight-{os.getuid()}.sock"
    return p


SOCKET = _percorso_socket()             # il demone ascolta qui
BLOCCO_DEMONE = CACHE / "demone.lock"   # un solo demone alla volta


def _carica_gtk():
    """Importa GTK solo nel demone. True se la finestra si può aprire."""
    global Gtk, Gdk, GLib, Gio, Pango
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        from gi.repository import Gtk as _Gtk, Gdk as _Gdk, GLib as _GLib, Gio as _Gio, Pango as _Pango
    except Exception:
        return False
    Gtk, Gdk, GLib, Gio, Pango = _Gtk, _Gdk, _GLib, _Gio, _Pango
    ok = Gtk.init_check()
    return bool(ok[0] if isinstance(ok, tuple) else ok)


def _invia(comando):
    """Manda un comando al demone. False se il demone non risponde."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(str(SOCKET))
        s.sendall(comando.encode("ascii") + b"\n")
        return True
    except OSError:
        return False
    finally:
        s.close()


def invia_comando(comando="toggle"):
    """Ciò che succede a Ctrl+Spazio: avvisa il demone, che è già in memoria e risponde subito.
    Se il demone non c'è, lo avvia e aspetta che risponda."""
    if _invia(comando):
        return
    stacca([sys.executable, os.path.abspath(__file__), "--demone"])
    for _ in range(160):  # fino a 4 secondi
        time.sleep(0.025)
        if _invia(comando):
            return
    notifica("Spotlight", "Il demone non parte: uso la versione rofi.")
    main_rofi()


def _pulisci_socket():
    try:
        SOCKET.unlink()
    except OSError:
        pass


def demone():
    """Processo residente: tiene la finestra nascosta, l'indice e la lista app in memoria.
    Ctrl+Spazio gli manda 'toggle' sul socket e la finestra compare subito."""
    CACHE.mkdir(parents=True, exist_ok=True)
    blocco = open(BLOCCO_DEMONE, "w")
    try:
        fcntl.flock(blocco, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # un demone c'è già
    if not _carica_gtk():
        notifica("Spotlight", "Finestra GTK non disponibile: sudo dnf install python3-gobject gtk3")
        return

    fin = Finestra(Motore(carica_app()))
    fin.avvia_indicizzazione()

    _pulisci_socket()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(SOCKET))
    srv.listen(8)
    atexit.register(_pulisci_socket)

    def arrivo(_fd, _cond):
        try:
            conn, _ = srv.accept()
        except OSError:
            return True
        with conn:
            conn.settimeout(0.5)
            try:
                cmd = conn.recv(64).decode("ascii", "replace").strip()
            except OSError:
                cmd = ""
        fin.comando(cmd)
        return True

    GLib.io_add_watch(srv.fileno(), GLib.IO_IN, arrivo)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, lambda: (Gtk.main_quit(), False)[1])
    GLib.timeout_add_seconds(60, fin.manutenzione)
    Gtk.main()


def evidenzia(testo, toks):
    """Markup Pango con le parti trovate in grassetto e sottolineate."""
    basso = testo.lower()
    if len(basso) != len(testo):
        return esc(testo)
    spans = []
    for t in toks:
        t = t.lower()
        pos = basso.find(t)
        while t and pos >= 0:
            spans.append((pos, pos + len(t)))
            pos = basso.find(t, pos + len(t))
    if not spans:
        return esc(testo)
    spans.sort()
    uniti = [list(spans[0])]
    for a, b in spans[1:]:
        if a <= uniti[-1][1]:
            uniti[-1][1] = max(uniti[-1][1], b)
        else:
            uniti.append([a, b])
    out, pos = [], 0
    for a, b in uniti:
        out.append(esc(testo[pos:a]))
        out.append(f"<b><u>{esc(testo[a:b])}</u></b>")
        pos = b
    out.append(esc(testo[pos:]))
    return "".join(out)


class Finestra:
    def __init__(self, motore):
        self.motore = motore
        self.indice_ok = False
        self.caricamento = False
        self.mtime_indice = None
        self.visibile = False
        self._timer = 0
        self._visto_attivo = False
        self._cache_icone = {}
        self.ultimo_reindex = 0.0
        self.ultimo_app = time.time()

        if ICON_THEME:
            Gtk.Settings.get_default().set_property("gtk-icon-theme-name", ICON_THEME)

        win = self.win = Gtk.Window()
        win.set_title("Spotlight")
        win.set_decorated(False)
        win.set_resizable(False)
        win.set_skip_taskbar_hint(True)
        win.set_skip_pager_hint(True)
        win.set_keep_above(True)
        win.set_type_hint(Gdk.WindowTypeHint.DIALOG)
        win.set_app_paintable(True)
        schermo = win.get_screen()
        visual = schermo.get_rgba_visual()
        trasparente = bool(visual) and schermo.is_composited()
        if trasparente:
            win.set_visual(visual)
        css = (
            CSS_GTK.replace("@FINESTRA@", "transparent" if trasparente else "#14101d")
            .replace("@SFONDO@", "rgba(20, 16, 29, 0.96)" if trasparente else "#14101d")
            .replace("@RAGGIO@", "22" if trasparente else "0")
        )
        prov = Gtk.CssProvider()
        prov.load_from_data(css.encode("utf-8"))
        Gtk.StyleContext.add_provider_for_screen(schermo, prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        cornice = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        cornice.get_style_context().add_class("cornice")
        cornice.set_size_request(LARGHEZZA, -1)

        barra = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        barra.get_style_context().add_class("barra")
        lente = Gtk.Label(label="⌕")
        lente.get_style_context().add_class("lente")
        self.entry = Gtk.Entry()
        self.entry.set_has_frame(False)
        self.entry.set_hexpand(True)
        self.entry.set_placeholder_text("Cerca app, file e cartelle… oppure calcola")
        self.entry.get_style_context().add_class("ricerca")
        barra.pack_start(lente, False, False, 0)
        barra.pack_start(self.entry, True, True, 0)

        self.lista = Gtk.ListBox()
        self.lista.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.lista.set_activate_on_single_click(True)
        self.lista.set_header_func(self._intestazione)
        self.sw = Gtk.ScrolledWindow()
        self.sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.sw.set_propagate_natural_height(True)
        self.sw.set_max_content_height(ALTEZZA_LISTA)
        self.sw.add(self.lista)

        self.stato = Gtk.Label(label="", xalign=0)
        self.stato.get_style_context().add_class("stato")

        cornice.pack_start(barra, False, False, 0)
        cornice.pack_start(self.sw, False, False, 0)
        cornice.pack_start(self.stato, False, False, 0)
        win.add(cornice)

        win.connect("key-press-event", self.tasto)
        win.connect("notify::is-active", self.attivita)
        win.connect("delete-event", self._chiudi_evento)
        self.entry.connect("changed", self.testo_cambiato)
        self.lista.connect("row-activated", lambda _l, riga: self.attiva(riga))

    # ── ciclo di vita ─────────────────────────────────────────────────

    def comando(self, cmd):
        if os.environ.get("SPOTLIGHT_DEBUG"):
            print(f"comando: {cmd}", file=sys.stderr, flush=True)
        if cmd == "toggle":
            if self.visibile:
                self.nascondi()
            else:
                self.mostra()
        elif cmd == "show":
            self.mostra()
        elif cmd == "hide":
            self.nascondi()
        elif cmd == "quit":
            Gtk.main_quit()

    def mostra(self):
        t0 = time.monotonic()
        self.controlla_indice()
        self._visto_attivo = False
        self.entry.set_text("")
        self.aggiorna()
        self._posiziona()
        self.win.show_all()
        self.win.present_with_time(Gdk.CURRENT_TIME)
        self.entry.grab_focus()
        self.visibile = True
        if os.environ.get("SPOTLIGHT_DEBUG"):
            ms = (time.monotonic() - t0) * 1000
            print(f"mostrata in {ms:.1f} ms", file=sys.stderr, flush=True)

    def nascondi(self):
        if not self.visibile:
            return
        self.visibile = False
        self.win.hide()

    def _chiudi_evento(self, *_):
        self.nascondi()
        return True  # non distruggo la finestra: resta pronta per la prossima volta

    def _posiziona(self):
        try:
            display = Gdk.Display.get_default()
            _, x, y = display.get_default_seat().get_pointer().get_position()
            area = display.get_monitor_at_point(x, y).get_workarea()
            self.win.move(area.x + (area.width - LARGHEZZA) // 2, area.y + int(area.height * 0.2))
        except Exception:
            self.win.set_position(Gtk.WindowPosition.CENTER)

    def attivita(self, win, _param):
        if win.is_active():
            self._visto_attivo = True
        elif self._visto_attivo and self.visibile:
            # un cambio di focus lampo non deve chiudere la finestra: ricontrollo dopo un attimo
            GLib.timeout_add(250, self._nascondi_se_fuori)

    def _nascondi_se_fuori(self):
        if self.visibile and not self.win.is_active():
            self.nascondi()  # hai cliccato fuori
        return False

    # ── indice e manutenzione ─────────────────────────────────────────

    def avvia_indicizzazione(self):
        try:
            self.mtime_indice = INDICE.stat().st_mtime
        except OSError:
            self.mtime_indice = None
        self._lancia_caricamento(reindex=not INDICE.exists())

    def controlla_indice(self):
        """Ad ogni apertura: se il file dell'indice è cambiato, lo ricarico in background."""
        try:
            m = INDICE.stat().st_mtime
        except OSError:
            return
        if m != self.mtime_indice and not self.caricamento:
            self.mtime_indice = m
            self._lancia_caricamento(reindex=False)

    def _lancia_caricamento(self, reindex):
        self.caricamento = True
        threading.Thread(target=self._carica_bg, args=(reindex,), daemon=True).start()

    def _carica_bg(self, reindex):
        voci = None
        try:
            if reindex:
                reindicizza(bassa_priorita=False)
            voci = carica_voci()
        except Exception:
            pass
        GLib.idle_add(self._indice_pronto, voci)

    def _indice_pronto(self, voci):
        if voci is not None:
            self.motore.imposta_voci(voci)
            self.indice_ok = True
        self.caricamento = False
        if self.visibile:
            self.aggiorna()
        return False

    def manutenzione(self):
        """Ogni minuto: se l'indice è vecchio lo rigenero in background (a bassa priorità).
        Ogni 10 minuti ricarico la lista delle app, se la finestra è chiusa."""
        if indice_vecchio() and time.time() - self.ultimo_reindex > 120:
            self.ultimo_reindex = time.time()
            avvia_reindex()
        if not self.visibile and time.time() - self.ultimo_app > 600:
            self.ultimo_app = time.time()
            self.motore.imposta_app(carica_app())
        return True

    # ── tastiera ──────────────────────────────────────────────────────

    def tasto(self, _win, ev):
        k = ev.keyval
        ctrl = bool(ev.state & Gdk.ModifierType.CONTROL_MASK)
        if k == Gdk.KEY_Escape:
            self.nascondi()
            return True
        if k in (Gdk.KEY_Down, Gdk.KEY_KP_Down, Gdk.KEY_Tab) or (ctrl and k in (Gdk.KEY_j, Gdk.KEY_n)):
            self.muovi(1)
            return True
        if k in (Gdk.KEY_Up, Gdk.KEY_KP_Up, Gdk.KEY_ISO_Left_Tab) or (ctrl and k in (Gdk.KEY_k, Gdk.KEY_p)):
            self.muovi(-1)
            return True
        if k in (Gdk.KEY_Page_Down, Gdk.KEY_KP_Page_Down):
            self.muovi(6)
            return True
        if k in (Gdk.KEY_Page_Up, Gdk.KEY_KP_Page_Up):
            self.muovi(-6)
            return True
        if k in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_ISO_Enter):
            self.attiva(self.lista.get_selected_row())
            return True
        return False

    def muovi(self, delta):
        righe = self.lista.get_children()
        if not righe:
            return
        sel = self.lista.get_selected_row()
        idx = righe.index(sel) if sel in righe else -1
        riga = righe[max(0, min(len(righe) - 1, idx + delta))]
        self.lista.select_row(riga)
        self.scorri_a(riga)

    def scorri_a(self, riga):
        adj = self.sw.get_vadjustment()
        a = riga.get_allocation()
        if a.height <= 1:  # non ancora disposta: riprovo quando GTK ha calcolato il layout
            GLib.idle_add(lambda: (self.scorri_a(riga), False)[1])
            return
        if a.y < adj.get_value():
            adj.set_value(max(0, a.y - 30 if riga.get_index() else 0))
        elif a.y + a.height > adj.get_value() + adj.get_page_size():
            adj.set_value(a.y + a.height - adj.get_page_size() + 4)

    # ── azioni ────────────────────────────────────────────────────────

    def attiva(self, riga):
        if riga is None:
            return
        tipo, dato = riga.azione
        self.nascondi()
        if tipo == "calc":
            self.copia(dato)
        elif tipo == "app":
            avvia_app(dato)
        else:
            apri_percorso(dato)

    def copia(self, testo):
        clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clip.set_text(testo, -1)
        clip.store()  # il demone resta vivo: gli appunti restano anche dopo la chiusura
        if NOTIFICA_COPIA:
            notifica("Copiato negli appunti", testo)

    # ── ricerca ───────────────────────────────────────────────────────

    def testo_cambiato(self, _entry):
        if self._timer:
            GLib.source_remove(self._timer)
        self._timer = GLib.timeout_add(30, self.aggiorna)

    def aggiorna(self):
        self._timer = 0
        testo = self.entry.get_text()
        self.popola(testo, calcola(testo), self.motore.cerca(testo))
        return False

    def popola(self, testo, calc, risultati):
        toks = testo.casefold().split()
        for r in self.lista.get_children():
            self.lista.remove(r)
        righe = []
        if calc is not None:
            righe.append(self._riga_calc(calc, testo))
        for tipo, i in risultati:
            righe.append(self._riga_app(i, toks) if tipo == "app" else self._riga_file(tipo, i, toks))
        for r in righe:
            self.lista.add(r)
        if righe:
            self.lista.select_row(righe[0])
        self.sw.get_vadjustment().set_value(0)

        msg = ""
        if testo.strip() and not self.indice_ok:
            msg = "Indicizzazione dei file in corso…"
        elif testo.strip() and not righe:
            msg = "Nessun risultato"
        self.stato.set_text(msg)
        self.stato.set_visible(bool(msg))
        self.sw.set_visible(bool(righe))

    # ── righe ─────────────────────────────────────────────────────────

    def _intestazione(self, riga, prima):
        try:
            nome = SEZIONI.get(riga.tipo)
            if nome and (prima is None or prima.tipo != riga.tipo):
                lbl = Gtk.Label(label=nome, xalign=0)
                lbl.get_style_context().add_class("sezione")
                lbl.show()
                riga.set_header(lbl)
            else:
                riga.set_header(None)
        except Exception:
            pass

    def _crea_riga(self, tipo, azione, icona, titolo, sotto, classe=None):
        riga = Gtk.ListBoxRow()
        riga.tipo, riga.azione = tipo, azione
        if classe:
            riga.get_style_context().add_class(classe)
        h = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        h.set_border_width(8)
        icona.set_valign(Gtk.Align.CENTER)
        v = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        v.set_valign(Gtk.Align.CENTER)
        v.set_hexpand(True)
        t = Gtk.Label(xalign=0)
        t.set_markup(titolo)
        t.set_ellipsize(Pango.EllipsizeMode.END)
        t.get_style_context().add_class("risultato" if tipo == "calc" else "titolo")
        v.pack_start(t, False, False, 0)
        if sotto:
            s = Gtk.Label(label=sotto, xalign=0)
            s.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            s.get_style_context().add_class("sotto")
            v.pack_start(s, False, False, 0)
        h.pack_start(icona, False, False, 0)
        h.pack_start(v, True, True, 0)
        riga.add(h)
        riga.show_all()
        return riga

    def _immagine(self, gicon):
        img = Gtk.Image.new_from_gicon(gicon, Gtk.IconSize.DIALOG)
        img.set_pixel_size(34)
        return img

    def _riga_calc(self, risultato, testo):
        segno = Gtk.Label(label="=")
        segno.set_size_request(34, 34)
        segno.get_style_context().add_class("segno")
        return self._crea_riga(
            "calc", ("calc", risultato), segno, esc(risultato),
            f"{testo.strip()}   ·   Invio per copiare", "calc",
        )

    def _riga_app(self, i, toks):
        a = self.motore.apps[i]
        nome_icona = a["icona"]
        if os.path.isabs(nome_icona):
            g = Gio.FileIcon.new(Gio.File.new_for_path(nome_icona))
        else:
            g = Gio.ThemedIcon.new_from_names([nome_icona, "application-x-executable"])
        return self._crea_riga(
            "app", ("app", a), self._immagine(g), evidenzia(a["nome"], toks), a["generico"],
        )

    def _gicon_file(self, nome, e_dir):
        if e_dir:
            chiave = "\0dir"
        elif ICONA_FILE == "thunar":
            chiave = "\0thunar"
        else:
            chiave = nome.rsplit(".", 1)[-1].lower() if "." in nome else nome
        g = self._cache_icone.get(chiave)
        if g is None:
            if e_dir:
                g = Gio.ThemedIcon.new_from_names(["folder", "inode-directory"])
            elif ICONA_FILE == "thunar":
                g = Gio.ThemedIcon.new_from_names(["org.xfce.thunar", "thunar", "system-file-manager"])
            else:
                ct, _incerto = Gio.content_type_guess(nome, None)
                g = Gio.content_type_get_icon(ct)
            self._cache_icone[chiave] = g
        return g

    def _riga_file(self, tipo, i, toks):
        _g, _p, _ncf, nome, _padre, path, e_dir = self.motore.voci[i]
        titolo = evidenzia(nome, toks)
        if tipo == "cfg":
            titolo = f'<span alpha="65%">{titolo}</span>'
        return self._crea_riga(
            tipo, ("file", path), self._immagine(self._gicon_file(nome, e_dir)), titolo, mostra_cartella(path),
        )


def installa_autostart():
    """Avvia il demone a ogni accesso: così Ctrl+Spazio è sempre pronto."""
    cartella = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "autostart"
    cartella.mkdir(parents=True, exist_ok=True)
    file = cartella / "spotlight.desktop"
    file.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Spotlight\n"
        f'Exec="{sys.executable}" "{os.path.abspath(__file__)}" --demone\n'
        "NoDisplay=true\n"
        "X-GNOME-Autostart-enabled=true\n",
        encoding="utf-8",
    )
    print(f"Avvio automatico installato: {file}")


# ═══════════════════════ RIPIEGO: VERSIONE ROFI ═════════════════════════

TEMA_RASI = r"""
/* Spotlight - tema viola per rofi.
   Colore d'accento: #8b5cf6 (se lo cambi, cambia anche il gradiente piu' sotto). */
* {
    accent:      #8b5cf6;
    bg:          #14101dF2;
    campo:       #ffffff14;
    fg:          #ece8f7;
    fg-dim:      #8f85ad;

    font: "Sans 13";
    background-color: transparent;
    text-color: @fg;
    margin: 0;
    padding: 0;
    spacing: 0;
}

window {
    location: center;
    anchor: center;
    y-offset: -120px;
    width: 720px;
    background-color: @bg;
    border: 1px;
    border-color: #8b5cf680;
    border-radius: 22px;
}

mainbox {
    padding: 14px;
    spacing: 12px;
    children: [ "inputbar", "listview" ];
}

inputbar {
    padding: 14px 18px;
    spacing: 14px;
    background-color: @campo;
    border-radius: 14px;
    children: [ "prompt", "entry" ];
}

prompt {
    expand: false;
    vertical-align: 0.5;
    text-color: @accent;
    font: "DejaVu Sans Bold 20";
}

entry {
    expand: true;
    vertical-align: 0.5;
    font: "Sans 16";
    placeholder: "Cerca app, file e cartelle…";
    placeholder-color: @fg-dim;
}

listview {
    lines: 8;
    columns: 1;
    spacing: 4px;
    scrollbar: false;
    fixed-height: false;
    dynamic: true;
    cycle: false;
}

element {
    padding: 8px 12px;
    spacing: 14px;
    border-radius: 12px;
    orientation: horizontal;
}

element normal.normal,
element alternate.normal,
element normal.active,
element normal.urgent {
    background-color: #ffffff0a;
}

element selected.normal,
element selected.active,
element selected.urgent {
    background-color: #a78bfa;
    text-color: #1a1030;
    border: 0px 0px 0px 4px;
    border-color: #ffffff;
}

element-icon {
    size: 34px;
    vertical-align: 0.5;
}

element-text {
    vertical-align: 0.5;
    text-color: inherit;
    highlight: bold underline;
}
"""


def riga_rofi(testo, icona, meta=None):
    """Riga in formato dmenu di rofi: testo + icona (+ parole chiave nascoste)."""
    s = f"{testo}\0icon\x1f{icona}"
    if meta:
        s += f"\x1fmeta\x1f{meta}"
    return s.encode("utf-8")


def riga_voce(v):
    strano, _prof, _ncf, nome, padre, _path, e_cartella = v
    testo = esc(nome)
    if strano:
        testo = f'<span alpha="70%">{testo}</span>'
    if padre:
        testo += f'  <span alpha="50%" size="small">{esc(padre)}</span>'
    return riga_rofi(testo, icona_file(nome, e_cartella))


def scrivi_tema():
    CACHE.mkdir(parents=True, exist_ok=True)
    try:
        if TEMA.read_text(encoding="utf-8") == TEMA_RASI:
            return
    except OSError:
        pass
    TEMA.write_text(TEMA_RASI, encoding="utf-8")


def main_rofi():
    scrivi_tema()
    apps = carica_app()
    if not INDICE.exists():
        notifica("Spotlight", "Prima indicizzazione dei file in corso…")
        reindicizza(bassa_priorita=False)
    elif indice_vecchio():
        avvia_reindex()
    voci = carica_voci()
    righe_file = [riga_voce(v) for v in voci]
    percorsi = [v[5] for v in voci]

    righe = [riga_rofi(esc(a["nome"]), a["icona"], a["meta"]) for a in apps] + righe_file
    dati = b"\n".join(righe) + b"\n"

    cmd = [
        "rofi", "-dmenu",
        "-i",                      # ignora maiuscole/minuscole
        "-matching", "normal",
        "-no-sort",                # mantiene la gerarchia app > file > config
        "-no-custom",
        "-format", "i",            # restituisce l'indice della riga scelta
        "-markup-rows",
        "-show-icons",
        "-p", "⌕",
        "-theme", str(TEMA),
        # rofi non ha la selezione del testo: Ctrl+A svuota il campo, così
        # puoi riscrivere subito. Il cursore a inizio riga passa su Ctrl+Home
        # (Home è già usato da rofi per la lista).
        "-kb-move-front", "Control+Home",
        "-kb-clear-line", "Control+a,Control+w",
    ]
    if ICON_THEME:
        cmd += ["-icon-theme", ICON_THEME]

    try:
        res = subprocess.run(cmd, input=dati, stdout=subprocess.PIPE)
    except FileNotFoundError:
        notifica("Spotlight", "rofi non è installato: sudo dnf install rofi")
        return
    if res.returncode != 0:
        return
    try:
        i = int(res.stdout.strip())
    except ValueError:
        return
    if i < 0:
        return
    if i < len(apps):
        avvia_app(apps[i])
    else:
        apri_percorso(percorsi[i - len(apps)])


# ═══════════════════════════════ MAIN ═══════════════════════════════════


def main():
    argv = sys.argv
    if "--reindex" in argv:
        return reindicizza()
    if "--rofi" in argv:
        return main_rofi()
    if "--demone" in argv:
        return demone()
    if "--autostart" in argv:
        return installa_autostart()
    return invia_comando("toggle")


if __name__ == "__main__":
    main()
