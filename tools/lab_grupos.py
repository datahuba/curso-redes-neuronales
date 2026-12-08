"""Servicio mínimo de registro y grupos para el laboratorio (lab.datahuba.com).

Los alumnos ponen su nombre; el docente pulsa «Armar grupos» y el servicio reparte
a todos en grupos de 2, de 3 y de 4 (mezclados distinto en cada tamaño).
Quien llega tarde entra solo al grupo más chico de cada tamaño.

Sin dependencias: solo la biblioteca estándar. Escucha en 127.0.0.1 y nginx le pasa /api/.
    LAB_CLAVE=...  LAB_DATOS=/var/lib/lab-grupos/salas.json  python3 lab_grupos.py 8766
Autoprueba del reparto:
    python3 lab_grupos.py --test
"""
import json
import math
import os
import random
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

CLAVE = os.environ.get("LAB_CLAVE", "")
DATOS = os.environ.get("LAB_DATOS", "salas.json")
TAMANOS = (2, 3, 4)
MAX_ALUMNOS = 200
LOCK = threading.Lock()
# Examen (prueba Noxis): examen.json y los archivos de la Parte B, fuera de la carpeta web.
EXAMEN_DIR = os.environ.get("LAB_EXAMEN", "examen")
ARCHIVOS_B = ("b1_red_xor.py", "b2_probar_mini_noxis.py")
ENTREGA_EXT = (".zip", ".py", ".sql", ".md", ".txt")
ENTREGA_MAX, ENTREGA_ARCHIVOS = 15 * 1024 * 1024, 15     # por archivo y por alumno
DUR_A, DESCANSO, DUR_B, GRACIA = 75 * 60, 10 * 60, 100 * 60, 20   # gracia: lo que estaba en camino al cerrar la A
# Cada examen guarda su horario en sala[k] y las respuestas de cada alumno en alumno[k].
# «obs» (Observatorio · HARNESS, LOOP y GRAPH): una sola sesión de 90 min con teoría (se corrige sola) y práctica
# (la califica el docente en el panel). clave.json = {"auto": {q: [resp, pts]}, "manual": {q: pts máx}}.
EXAMENES = {
    "noxis": {"k": "examen", "dir": EXAMEN_DIR, "dur": (DUR_A, DESCANSO, DUR_B), "nq": 20, "b": True},
    "obs": {"k": "examen_obs", "dir": os.path.join(EXAMEN_DIR, "observatorio"), "dur": (120 * 60, 0, 0), "nq": 33, "b": False},
}
# Horario fijo del Observatorio: martes 8/12/2026, 11:00 a 13:00 (Bolivia, UTC−4), y solo se puede ENTRAR hasta las 11:30.
# Empieza solo a las 11:00 aunque el docente no pulse nada. OBS_INICIO=<epoch> lo corre (para probar).
_INI = float(os.environ.get("OBS_INICIO") or 1796742000)      # 2026-12-08 11:00 -04:00
EXAMENES["obs"]["fijo"] = (_INI, _INI + 30 * 60, _INI + 120 * 60)   # inicio, ingreso hasta, fin


def horario_ef(sala, c, ahora):
    """El horario que manda: el que fijó el docente desde el panel o, si no tocó nada, el fijo (desde su inicio)."""
    h = sala.get(c["k"])
    if h or "fijo" not in c or ahora < c["fijo"][0]:
        return h
    ini, _, fin = c["fijo"]
    return {"a_inicio": ini, "a_fin": fin, "b_inicio": fin, "b_fin": fin}


def cfg_examen(ex):
    return EXAMENES.get(str(ex or "noxis"), EXAMENES["noxis"])


def nota_auto(resp, clave):
    """Puntaje de las preguntas autocorregibles: (obtenido, máximo)."""
    return sum(p for q, (r, p) in clave.items() if (resp or {}).get(q) == r), sum(p for r, p in clave.values())


# ---------------------------------------------------------------- reparto
def tamanos_grupos(n, k):
    """Tamaños de los grupos para n personas con grupos «de k».
    Grupos parejos (difieren en 1 como mucho) y lo más cerca posible de k:
    7 de a 4 → [4, 3]; 3 de a 4 → [3]; 10 de a 3 → [4, 3, 3].
    Nunca deja un grupo demasiado chico: el mínimo es max(2, k−1) si hay gente para eso."""
    if n <= 0:
        return []
    g = max(1, math.floor(n / k + 0.5))
    minimo = max(2, k - 1)
    while g > 1 and n // g < minimo:
        g -= 1
    base, resto = divmod(n, g)
    return [base + 1] * resto + [base] * (g - resto)


def armar(ids, k, rng):
    orden = ids[:]
    rng.shuffle(orden)
    grupos, i = [], 0
    for t in tamanos_grupos(len(orden), k):
        grupos.append(orden[i:i + t])
        i += t
    return grupos


# ---------------------------------------------------------------- datos
def cargar():
    try:
        with open(DATOS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def guardar(salas):
    tmp = DATOS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(salas, f, ensure_ascii=False)
    os.replace(tmp, DATOS)


def sala_nueva():
    return {"alumnos": [], "grupos": None, "armado": None}


def limpiar_nombre(s):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s[:40]


def limpiar_integ(g):
    """Señales de atención: salidas de la pestaña, texto pegado/copiado, extensiones, bloqueador."""
    if not isinstance(g, dict):
        return None
    n = lambda k: max(0, min(int(g.get(k) or 0), 10 ** 6))
    ext = g.get("ext") if isinstance(g.get("ext"), list) else []
    return {"salidas": n("salidas"), "fuera": n("fuera"), "pegados": n("pegados"), "copias": n("copias"),
            "ext": [re.sub(r"[^\w\-:.]", "", str(e))[:40] for e in ext[:8]], "adblock": bool(g.get("adblock")),
            "paneles": n("paneles"), "panelSeg": n("panelSeg")}


def limpiar_avance(b):
    """Solo se guarda lo que el panel necesita, con tamaños acotados."""
    corto = lambda s, n: re.sub(r"[^\w.\-]", "", str(s))[:n]
    hechos = b.get("hechos") if isinstance(b.get("hechos"), list) else []
    intentos = b.get("intentos") if isinstance(b.get("intentos"), dict) else {}
    grupo = b.get("grupo") if isinstance(b.get("grupo"), list) else []
    rep = b.get("repaso") if isinstance(b.get("repaso"), dict) else None
    if rep:   # el mejor intento del repaso, cuántas veces lo hizo y qué preguntas (nº en PREGUNTAS) falló
        fall = rep.get("falladas") if isinstance(rep.get("falladas"), list) else []
        rep = {"aciertos": int(rep.get("aciertos", 0)), "total": max(1, int(rep.get("total", 0))),
               "n": min(int(rep.get("n") or 1), 999),
               "falladas": sorted({q for q in fall[:60] if isinstance(q, int) and 0 < q < 100})}
    return {
        "hechos": sorted({corto(h, 6) for h in hechos[:60]}),
        "grupo": sorted({corto(h, 6) for h in grupo[:60]}),
        "intentos": {corto(k, 6): min(int(v), 99) for k, v in list(intentos.items())[:60]
                     if isinstance(v, (int, float))},
        "bloque": corto(b.get("bloque") or "", 10),
        "repaso": rep,
        "abierta": re.sub(r"\s+", " ", str(b.get("abierta") or "")).strip()[:500],   # 4.3; el panel la escapa
        "integ": limpiar_integ(b.get("integ")),
        "v": re.sub(r"\D", "", str(b.get("v") or ""))[:14],
        "t": time.time(),
    }


def resueltos_grupo(sala, yo):
    """Para cada tamaño (2, 3, 4): qué ejercicios ya resolvió alguien de MI grupo y quién.
    La página marca esos ejercicios como resueltos también para mí (en la fase de ese tamaño)."""
    if not yo or not sala["grupos"]:
        return None
    por_id = {a["id"]: a for a in sala["alumnos"]}
    out = {}
    for k, gs in sala["grupos"].items():
        mio = next((g for g in gs if yo in g), None)
        hechos = {}
        for i in mio or []:
            a = por_id.get(i)
            if i == yo or not a:
                continue
            av = a.get("avance") or {}
            for h in av.get("hechos", []):
                if h not in av.get("grupo", []):   # se atribuye a quien lo resolvió, no a quien lo recibió
                    hechos.setdefault(h, a["nombre"])
        out[k] = hechos
    return out


def vista(sala):
    nombres = {a["id"]: a["nombre"] for a in sala["alumnos"]}
    grupos = None
    if sala["grupos"]:
        grupos = {k: [[{"id": i, "nombre": nombres.get(i, "?")} for i in g] for g in gs]
                  for k, gs in sala["grupos"].items()}
    return {"alumnos": [{"id": a["id"], "nombre": a["nombre"]} for a in sala["alumnos"]],
            "grupos": grupos, "armado": sala["armado"]}


# ---------------------------------------------------------------- examen
def fase_examen(h, ahora):
    """espera → A → descanso → B → fin, según el horario que fija el docente desde el panel."""
    if not h:
        return "espera"
    for f, hasta in (("A", "a_fin"), ("descanso", "b_inicio"), ("B", "b_fin")):
        if ahora < h[hasta]:
            return f
    return "fin"


def control_examen(h, accion, ahora, dur=(DUR_A, DESCANSO, DUR_B), fin_fijo=0):
    if accion == "empezar":                          # abre la Parte A ahora (Noxis: 75 min + 10 de descanso + 100 de B)
        da, dd, db = dur
        a_fin = fin_fijo if fin_fijo > ahora + 600 else ahora + da   # Observatorio: termina igual a la hora fijada
        return {"a_inicio": ahora, "a_fin": a_fin, "b_inicio": a_fin + dd, "b_fin": a_fin + dd + db}
    if not h:
        raise ValueError("Primero empieza la Parte A.")
    h = dict(h)
    if accion in ("mas5", "menos5"):                 # corre lo que falta del horario, no lo ya pasado
        d = 300 if accion == "mas5" else -300
        for k in ("a_fin", "b_inicio", "b_fin"):
            if h[k] > ahora:
                h[k] = max(ahora, h[k] + d)
    elif accion == "abrir_b":                        # salta el resto de la A y el descanso
        h["a_fin"] = min(h["a_fin"], ahora)
        h["b_inicio"], h["b_fin"] = ahora, max(h["b_fin"], ahora + 30 * 60)
    elif accion == "terminar":
        for k in ("a_fin", "b_inicio", "b_fin"):
            h[k] = min(h[k], ahora)
    else:
        raise ValueError("acción desconocida")
    return h


def leer_examen(c=None, nombre="examen.json"):
    with open(os.path.join((c or EXAMENES["noxis"])["dir"], nombre), encoding="utf-8") as f:
        return json.load(f)


def dir_entregas(sid, aid):
    return os.path.join(os.path.dirname(os.path.abspath(DATOS)), "entregas", sid, re.sub(r"[^a-f0-9]", "", aid))


def nombre_archivo(n):
    """Nombre seguro y con extensión permitida, o None."""
    n = os.path.basename(str(n or "").replace("\\", "/")).strip()
    n = re.sub(r"[^\w.\-]", "_", n)[:80].lstrip(".")
    return n if n.lower().endswith(ENTREGA_EXT) else None


def limpiar_respuesta(b, nq=20):
    q = int(b.get("q"))
    if not 1 <= q <= nq:
        raise ValueError
    return str(q), str(b.get("texto") or "")[:6000]     # la práctica pide escribir archivos enteros


def limpiar_puntaje(b, manual):
    """Docente: puntaje de una pregunta de corrección manual (0 a su máximo, de a medio punto). None = borrar."""
    q = str(int(b.get("q")))
    if q not in manual:
        raise ValueError
    if b.get("pts") in (None, ""):
        return q, None
    pts = round(float(b.get("pts")) * 2) / 2
    if not 0 <= pts <= manual[q]:
        raise ValueError
    return q, pts


# ---------------------------------------------------------------- HTTP
class H(BaseHTTPRequestHandler):
    server_version = "lab-grupos"

    def log_message(self, *a):
        pass

    def responder(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def sala_id(self, valor):
        s = re.sub(r"[^a-z0-9-]", "", str(valor or "general").lower())[:30]
        return s or "general"

    def do_GET(self):
        if self.path.startswith("/api/examen"):
            return self.get_examen()
        if not self.path.startswith("/api/sala"):
            return self.responder(404, {"error": "no existe"})
        q = dict(p.split("=", 1) for p in self.path.partition("?")[2].split("&") if "=" in p)
        sid = self.sala_id(q.get("sala"))
        with LOCK:
            sala = cargar().get(sid) or sala_nueva()
        self.responder(200, {**vista(sala), "grupo": resueltos_grupo(sala, q.get("id", ""))})

    def get_examen(self):
        ruta, _, qs = self.path.partition("?")
        q = {k: v[0] for k, v in parse_qs(qs).items()}
        ahora = time.time()
        c = cfg_examen(q.get("ex"))
        sid = self.sala_id(q.get("sala"))
        with LOCK:
            salas = cargar()
            sala = salas.get(sid) or sala_nueva()
            h = horario_ef(sala, c, ahora)
            f = fase_examen(h, ahora)
            yo = next((a for a in sala["alumnos"] if a["id"] == q.get("id")), None)
            if f == "A" and yo and "fijo" in c and not yo.get(c["k"]):
                if ahora > c["fijo"][1]:            # no entró a tiempo: ya no puede empezar
                    return self.responder(200, {"fase": "cerrado", "horario": h, "ahora": ahora, "ingreso": c["fijo"][1],
                                                "resp": {}, "entrega": {}})
                yo[c["k"]] = {"resp": {}, "entro": ahora}
                guardar(salas)
        if ruta == "/api/examen/archivo" and c["b"]:
            nombre = q.get("n", "")
            if nombre not in ARCHIVOS_B:
                return self.responder(404, {"error": "no existe"})
            if f not in ("B", "fin"):
                return self.responder(403, {"error": "La Parte B todavía no empezó."})
            with open(os.path.join(EXAMEN_DIR, nombre), "rb") as fh:
                b = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/x-python; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{nombre}"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            return self.wfile.write(b)
        mio = (yo or {}).get(c["k"]) or {}
        out = {"fase": f, "horario": h, "ahora": ahora, "resp": mio.get("resp", {}), "entrega": mio.get("entrega", {})}
        if "fijo" in c:
            out["inicio"], out["ingreso"] = c["fijo"][0], c["fijo"][1]
        if f == "A":
            ex = leer_examen(c)
            out.update(intro_a=ex["intro_a"], preguntas=ex["preguntas"], caso_b=ex.get("caso_b"))
        elif f in ("B", "fin") and c["b"]:
            out.update(parte_b=leer_examen()["parte_b"], archivos=ARCHIVOS_B)
        elif f == "fin" and mio.get("resp"):   # sin la B: al terminar, el alumno ve su puntaje automático
            cl = leer_examen(c, "clave.json")
            out["nota"] = nota_auto(mio["resp"], cl["auto"])
            man = mio.get("man") or {}
            if set(man) >= set(cl["manual"]):     # la práctica se muestra cuando está calificada entera
                out["practica"] = [sum(man.values()), sum(cl["manual"].values())]
        self.responder(200, out)

    def post_entrega(self):
        """Parte B: el alumno sube un archivo (cuerpo crudo; sala, id y nombre en cabeceras)."""
        from urllib.parse import unquote
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if not 0 < n <= ENTREGA_MAX:
            return self.responder(413, {"error": "El archivo está vacío o pasa de 15 MB."})
        datos = self.rfile.read(n)
        nombre = nombre_archivo(unquote(self.headers.get("X-Archivo") or ""))
        if not nombre:
            return self.responder(400, {"error": "Solo se aceptan .zip, .py, .sql, .md o .txt."})
        sid, aid = self.sala_id(self.headers.get("X-Sala")), str(self.headers.get("X-Id") or "")
        with LOCK:
            salas = cargar()
            sala = salas.get(sid) or sala_nueva()
            yo = next((a for a in sala["alumnos"] if a["id"] == aid), None)
            if not yo:
                return self.responder(404, {"error": "no registrado"})
            h = sala.get("examen")
            if "B" not in (fase_examen(h, time.time()), fase_examen(h, time.time() - 10 * 60)):
                return self.responder(409, {"error": "La entrega se abre con la Parte B y cierra 10 min después del final."})
            ex = yo.setdefault("examen", {"resp": {}})
            lista = ex.setdefault("entrega", {})
            if nombre not in lista and len(lista) >= ENTREGA_ARCHIVOS:
                return self.responder(409, {"error": "Máximo 15 archivos: mejor súbelos en un .zip."})
            d = dir_entregas(sid, aid)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, nombre), "wb") as f:
                f.write(datos)
            lista[nombre] = {"bytes": n, "t": time.time()}
            guardar(salas)
            return self.responder(200, {"entrega": lista})

    def do_POST(self):
        if self.path.split("?")[0] == "/api/examen/entrega":
            return self.post_entrega()
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 32768:                           # una respuesta de la práctica: hasta 6000 letras
                return self.responder(413, {"error": "demasiado grande"})
            body = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, TypeError):
            return self.responder(400, {"error": "json inválido"})
        sid = self.sala_id(body.get("sala"))
        ruta = self.path.split("?")[0]
        docente = ruta in ("/api/armar", "/api/reiniciar", "/api/quitar", "/api/panel",
                           "/api/examen/control", "/api/examen/panel", "/api/examen/bajar", "/api/examen/calificar",
                           "/api/examen/permitir")
        if docente and (not CLAVE or body.get("clave") != CLAVE):
            return self.responder(403, {"error": "clave incorrecta"})
        with LOCK:
            salas = cargar()
            if sid not in salas and len(salas) >= 50:
                return self.responder(409, {"error": "Demasiadas salas abiertas."})
            sala = salas.setdefault(sid, sala_nueva())
            if ruta == "/api/panel":                # docente: lista + avance de cada alumno
                return self.responder(200, {**vista(sala), "avance": {a["id"]: a.get("avance") for a in sala["alumnos"]},
                                            "ahora": time.time()})
            c = cfg_examen(body.get("ex"))
            if ruta == "/api/examen/panel":         # docente: horario + respuestas de cada uno
                ahora = time.time()
                h = horario_ef(sala, c, ahora)
                out = {"fase": fase_examen(h, ahora), "horario": h, "ahora": ahora, "ingreso": c.get("fijo", (0, 0))[1] or None,
                       "nq": c["nq"], "b": c["b"],
                       "alumnos": [{"id": a["id"], "nombre": a["nombre"], "examen": a.get(c["k"])} for a in sala["alumnos"]]}
                if not c["b"]:                      # autocorregido: la clave va solo al docente
                    out["clave"] = leer_examen(c, "clave.json")
                    for a in out["alumnos"]:
                        if a["examen"]:
                            a["nota"] = nota_auto(a["examen"].get("resp"), out["clave"]["auto"])
                return self.responder(200, out)
            if ruta == "/api/examen/permitir":      # docente: deja entrar a alguien que llegó después del cierre del ingreso
                yo = next((a for a in sala["alumnos"] if a["id"] == str(body.get("id") or "")), None)
                if not yo or c["b"]:
                    return self.responder(404, {"error": "no existe"})
                if not yo.get(c["k"]):
                    yo[c["k"]] = {"resp": {}, "entro": time.time(), "tarde": True}
                    guardar(salas)
                return self.responder(200, {"ok": True})
            if ruta == "/api/examen/calificar":     # docente: puntaje de una pregunta de práctica
                yo = next((a for a in sala["alumnos"] if a["id"] == str(body.get("id") or "")), None)
                if not yo or c["b"]:
                    return self.responder(404, {"error": "no existe"})
                try:
                    q, pts = limpiar_puntaje(body, leer_examen(c, "clave.json")["manual"])
                except (ValueError, TypeError, OverflowError):
                    return self.responder(400, {"error": "puntaje inválido"})
                man = yo.setdefault(c["k"], {"resp": {}}).setdefault("man", {})
                if pts is None:
                    man.pop(q, None)
                else:
                    man[q] = pts
                guardar(salas)
                return self.responder(200, {"man": man})
            if ruta == "/api/examen/bajar":         # docente: un archivo entregado
                nombre = nombre_archivo(body.get("archivo"))
                aid = str(body.get("id") or "")
                yo = next((a for a in sala["alumnos"] if a["id"] == aid), None)
                if not (yo and nombre and nombre in ((yo.get("examen") or {}).get("entrega") or {})):
                    return self.responder(404, {"error": "no existe"})
                with open(os.path.join(dir_entregas(sid, aid), nombre), "rb") as fh:
                    b = fh.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                return self.wfile.write(b)
            if ruta == "/api/examen/control":
                try:
                    if body.get("accion") == "abrir_b" and not c["b"]:
                        raise ValueError("Este examen no tiene Parte B.")
                    sala[c["k"]] = control_examen(horario_ef(sala, c, time.time()), body.get("accion"), time.time(),
                                                  c["dur"], c.get("fijo", (0, 0, 0))[2])
                except ValueError as e:
                    return self.responder(400, {"error": str(e)})
                guardar(salas)
                return self.responder(200, {"fase": fase_examen(sala[c["k"]], time.time()), "horario": sala[c["k"]]})
            if ruta == "/api/examen/guardar":       # alumno: una respuesta de la Parte A (solo con la A abierta)
                yo = next((a for a in sala["alumnos"] if a["id"] == str(body.get("id") or "")), None)
                if not yo:
                    return self.responder(404, {"error": "no registrado"})
                h = horario_ef(sala, c, time.time())
                if "fijo" in c and not yo.get(c["k"]):
                    return self.responder(409, {"error": "No entraste al examen a tiempo."})
                if fase_examen(h, time.time() - GRACIA) != "A" and fase_examen(h, time.time()) != "A":
                    return self.responder(409, {"error": "La Parte A está cerrada: ya no se guardan cambios."})
                try:
                    k, texto = limpiar_respuesta(body, c["nq"])
                    integ = limpiar_integ(body.get("integ"))
                except (ValueError, TypeError, OverflowError):
                    return self.responder(400, {"error": "respuesta inválida"})
                ex = yo.setdefault(c["k"], {"resp": {}})
                ex["resp"][k] = texto
                ex["integ"] = integ or ex.get("integ")
                ex["t"] = time.time()
                guardar(salas)
                return self.responder(200, {"ok": True})
            if ruta == "/api/avance":               # alumno: manda lo que lleva resuelto
                yo = next((a for a in sala["alumnos"] if a["id"] == str(body.get("id") or "")), None)
                if not yo:
                    return self.responder(404, {"error": "no registrado"})
                try:
                    yo["avance"] = limpiar_avance(body)
                except (ValueError, TypeError, OverflowError, AttributeError):
                    return self.responder(400, {"error": "avance inválido"})
                guardar(salas)
                return self.responder(200, {"ok": True})
            if ruta == "/api/registro":
                nombre = limpiar_nombre(body.get("nombre"))
                if len(nombre) < 2:
                    return self.responder(400, {"error": "Escribe tu nombre (al menos 2 letras)."})
                previo = str(body.get("id") or "")
                for a in sala["alumnos"]:
                    if a["id"] == previo:          # ya registrado: solo actualiza el nombre
                        a["nombre"] = nombre
                        guardar(salas)
                        return self.responder(200, {"id": previo, **vista(sala)})
                if len(sala["alumnos"]) >= MAX_ALUMNOS:
                    return self.responder(409, {"error": "La sala está llena."})
                nuevo = uuid.uuid4().hex[:12]
                sala["alumnos"].append({"id": nuevo, "nombre": nombre, "t": time.time()})
                if sala["grupos"]:                  # llegó tarde: al grupo más chico de cada tamaño
                    for gs in sala["grupos"].values():
                        min(gs, key=len).append(nuevo)
                guardar(salas)
                return self.responder(200, {"id": nuevo, **vista(sala)})
            if ruta == "/api/armar":
                ids = [a["id"] for a in sala["alumnos"]]
                if not ids:
                    return self.responder(400, {"error": "Todavía no hay nadie registrado."})
                rng = random.Random()
                sala["grupos"] = {str(k): armar(ids, k, rng) for k in TAMANOS}
                sala["armado"] = time.time()
            elif ruta == "/api/quitar":
                quitar = str(body.get("id") or "")
                sala["alumnos"] = [a for a in sala["alumnos"] if a["id"] != quitar]
                if sala["grupos"]:
                    for k, gs in sala["grupos"].items():
                        sala["grupos"][k] = [g for g in ([i for i in g if i != quitar] for g in gs) if g]
            elif ruta == "/api/reiniciar":
                salas[sid] = sala = sala_nueva()
            else:
                return self.responder(404, {"error": "no existe"})
            guardar(salas)
            return self.responder(200, vista(sala))


def _test():
    assert tamanos_grupos(7, 4) == [4, 3]
    assert tamanos_grupos(3, 4) == [3]
    assert tamanos_grupos(8, 4) == [4, 4]
    assert tamanos_grupos(5, 4) == [5]          # 3+2 dejaría un grupo de 2: mejor uno de 5
    assert tamanos_grupos(5, 2) == [3, 2]       # nadie queda solo en «pares»
    assert tamanos_grupos(1, 2) == [1]
    assert tamanos_grupos(10, 3) == [4, 3, 3]
    assert tamanos_grupos(30, 4) == [4] * 6 + [3] * 2
    for n in range(1, 120):
        for k in TAMANOS:
            t = tamanos_grupos(n, k)
            assert sum(t) == n and max(t) - min(t) <= 1, (n, k, t)
    av = limpiar_avance({"hechos": ["0.1", "<x>", "0.1"], "intentos": {"1.1": 3, "z": "no"},
                         "bloque": "b1", "repaso": {"aciertos": 5, "total": 12}})
    assert av["hechos"] == ["0.1", "x"] and av["intentos"] == {"1.1": 3} and av["repaso"]["total"] == 12
    av = limpiar_avance({"grupo": ["1.1"], "abierta": " a\n b " * 300,
                         "repaso": {"aciertos": 9, "total": 30, "n": 3, "falladas": [4, 4, "x", 500, 7]}})
    assert av["grupo"] == ["1.1"] and len(av["abierta"]) == 500 and av["repaso"]["falladas"] == [4, 7]
    s = {"alumnos": [{"id": "a", "nombre": "Ana", "avance": {"hechos": ["2.1"], "grupo": ["2.1"]}},
                     {"id": "b", "nombre": "Luis"}], "grupos": {"3": [["a", "b"]]}}
    assert resueltos_grupo(s, "b") == {"3": {}}   # Ana lo recibió de otro: no se le atribuye
    s = {"alumnos": [{"id": "a", "nombre": "Ana", "avance": {"hechos": ["1.1"]}}, {"id": "b", "nombre": "Luis"},
                     {"id": "c", "nombre": "Sara", "avance": {"hechos": ["1.2"]}}],
         "grupos": {"2": [["a", "b"], ["c"]], "4": [["a", "b", "c"]]}}
    assert resueltos_grupo(s, "b") == {"2": {"1.1": "Ana"}, "4": {"1.1": "Ana", "1.2": "Sara"}}
    assert resueltos_grupo(s, "") is None
    g = armar(list("abcdefg"), 4, random.Random(1))
    assert sorted(sum(g, [])) == list("abcdefg") and [len(x) for x in g] == [4, 3]
    # examen: horario y fases
    h = control_examen(None, "empezar", 1000)
    assert [fase_examen(h, t) for t in (0, 1000, 1000 + DUR_A, 1000 + DUR_A + DESCANSO, 10 ** 6)] == \
        ["A", "A", "descanso", "B", "fin"] and fase_examen(None, 5) == "espera"
    h2 = control_examen(h, "mas5", 2000)
    assert h2["a_fin"] == h["a_fin"] + 300 and h2["b_fin"] == h["b_fin"] + 300
    h3 = control_examen(h, "abrir_b", 2000)
    assert fase_examen(h3, 2000) == "B" and fase_examen(h3, 1999) == "A"
    assert fase_examen(control_examen(h, "terminar", 2000), 2000) == "fin"
    try:
        control_examen(None, "mas5", 0); assert False
    except ValueError:
        pass
    ho = control_examen(None, "empezar", 1000, EXAMENES["obs"]["dur"])
    assert [fase_examen(ho, t) for t in (1000, 1000 + 7199, 1000 + 7200)] == ["A", "A", "fin"]
    assert fase_examen(control_examen(ho, "mas5", 2000), 1000 + 7300) == "A"
    assert control_examen(None, "empezar", 1000, (7200, 0, 0), 5000)["a_fin"] == 5000     # termina a la hora fija
    assert control_examen(None, "empezar", 4900, (7200, 0, 0), 5000)["a_fin"] == 4900 + 7200   # ya casi pasó: dura completo
    ini, hasta, fin = EXAMENES["obs"]["fijo"]
    assert hasta - ini == 1800 and fin - ini == 7200
    co = EXAMENES["obs"]
    assert horario_ef({}, co, ini - 1) is None and fase_examen(horario_ef({}, co, ini), ini) == "A"
    assert fase_examen(horario_ef({}, co, fin), fin) == "fin"
    assert horario_ef({"examen_obs": ho}, co, ini) is ho and horario_ef({}, EXAMENES["noxis"], ini) is None
    import datetime as dt
    assert dt.datetime.fromtimestamp(ini, dt.timezone(dt.timedelta(hours=-4))).strftime("%Y-%m-%d %H:%M") == "2026-12-08 11:00"         or "OBS_INICIO" in os.environ
    assert nota_auto({"1": "a", "2": "V", "3": "x"}, {"1": ["a", 2], "2": ["F", 2], "3": ["b", 2]}) == (2, 6)
    assert nota_auto(None, {"1": ["a", 2]}) == (0, 2) and cfg_examen("raro") is EXAMENES["noxis"]
    assert limpiar_respuesta({"q": 33, "texto": "c"}, 33) == ("33", "c")
    assert len(limpiar_respuesta({"q": 1, "texto": "x" * 9000})[1]) == 6000
    assert limpiar_puntaje({"q": 26, "pts": "7.3"}, {"26": 15}) == ("26", 7.5)
    assert limpiar_puntaje({"q": "26", "pts": ""}, {"26": 15}) == ("26", None)
    for malo in ({"q": 26, "pts": 16}, {"q": 26, "pts": -1}, {"q": 1, "pts": 1}, {"q": 26, "pts": "x"}):
        try:
            limpiar_puntaje(malo, {"26": 15}); assert False
        except ValueError:
            pass
    assert nombre_archivo(r"C:\x\prueba kevin.ZIP") == "prueba_kevin.ZIP"
    assert nombre_archivo("../../etc/passwd") is None and nombre_archivo("a.exe") is None
    assert nombre_archivo("..main.py") == "main.py" and dir_entregas("general", "../ab").endswith("ab")
    assert limpiar_respuesta({"q": "7", "texto": "x" * 9000}) == ("7", "x" * 6000)
    for malo in ({"q": 0}, {"q": 21}, {"q": "a"}):
        try:
            limpiar_respuesta(malo); assert False
        except ValueError:
            pass
    print("ok")


if __name__ == "__main__":
    if "--test" in sys.argv:
        _test()
    else:
        puerto = int(sys.argv[1]) if len(sys.argv) > 1 else 8766
        ThreadingHTTPServer(("127.0.0.1", puerto), H).serve_forever()
