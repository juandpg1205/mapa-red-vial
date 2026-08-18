"""
Reduce el peso de un export de qgis2web sin perder features.

Hace tres cosas:
  1. Redondea las coordenadas a N decimales (5 = ~1 m de precision)
  2. Simplifica geometrias con Douglas-Peucker (tolerancia en grados)
  3. Elimina propiedades vacias (null / "" / "NULL") de los features
  4. Parchea index.html: '!== null' -> '!= null' para que los popups
     toleren los campos eliminados (si no, muestran "undefined")

Uso, parado en la carpeta del export:

    python herramientas/reducir_datos.py

Opciones:
    --decimales N     decimales de coordenada     (por defecto 5, ~1 m)
    --tolerancia G    tolerancia en grados        (por defecto 0.00005, ~5.5 m)
    --sin-simplificar solo redondea, no simplifica
    --conservar-vacios no elimina propiedades vacias

Crea data_original/ como respaldo la primera vez. Si ya existe, lee de ahi
(para que puedas reintentar con otra tolerancia sin perder los datos crudos).

Referencia de tolerancias (1 grado ~ 111 km en el ecuador):
    0.00001  ->  ~1.1 m   conservador
    0.00005  ->  ~5.5 m   recomendado a escala nacional
    0.0001   ->  ~11 m    agresivo, visible al hacer mucho zoom
"""
import argparse
import glob
import gzip
import json
import os
import re
import shutil
import sys

HEADER_RE = re.compile(r"^\s*var\s+([A-Za-z0-9_]+)\s*=\s*", re.S)
VACIOS = (None, "", "NULL")


def dp_simplify(pts, tol):
    """Douglas-Peucker iterativo sobre una lista de [x, y]."""
    n = len(pts)
    if n < 3 or tol <= 0:
        return pts
    keep = [False] * n
    keep[0] = keep[n - 1] = True
    stack = [(0, n - 1)]
    tol2 = tol * tol
    while stack:
        first, last = stack.pop()
        if last <= first + 1:
            continue
        ax, ay = pts[first][0], pts[first][1]
        bx, by = pts[last][0], pts[last][1]
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        maxd2 = -1.0
        idx = -1
        for i in range(first + 1, last):
            px, py = pts[i][0], pts[i][1]
            if seg2 == 0.0:
                ex, ey = px - ax, py - ay
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / seg2
                t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
                ex = px - (ax + t * dx)
                ey = py - (ay + t * dy)
            d2 = ex * ex + ey * ey
            if d2 > maxd2:
                maxd2, idx = d2, i
        if maxd2 > tol2:
            keep[idx] = True
            stack.append((first, idx))
            stack.append((idx, last))
    return [pts[i] for i in range(n) if keep[i]]


def dedupe(pts):
    out = [pts[0]]
    for p in pts[1:]:
        if p[0] != out[-1][0] or p[1] != out[-1][1]:
            out.append(p)
    return out


def is_ring(node):
    return (
        isinstance(node, list)
        and node
        and isinstance(node[0], list)
        and len(node[0]) >= 2
        and isinstance(node[0][0], (int, float))
    )


def process_coords(node, nd, tol):
    if isinstance(node, list) and node and isinstance(node[0], (int, float)):
        return [round(node[0], nd), round(node[1], nd)]

    if is_ring(node):
        base = [[round(p[0], nd), round(p[1], nd)] for p in node]
        was_closed = len(base) > 2 and base[0] == base[-1]
        pts = dedupe(base)
        if tol > 0:
            pts = dp_simplify(pts, tol)
        if was_closed:
            if len(pts) < 3:            # un anillo necesita 3 puntos + cierre
                pts = dedupe(base)
            if pts[0] != pts[-1]:
                pts.append(pts[0])
        elif len(pts) < 2:              # una linea necesita 2 puntos
            pts = dedupe(base)
        return pts

    if isinstance(node, list):
        return [process_coords(c, nd, tol) for c in node]
    return node


def walk_geometry(geom, nd, tol):
    if not isinstance(geom, dict):
        return
    if geom.get("type") == "GeometryCollection":
        for g in geom.get("geometries", []):
            walk_geometry(g, nd, tol)
        return
    if geom.get("coordinates") is not None:
        geom["coordinates"] = process_coords(geom["coordinates"], nd, tol)


def count_vertices(node):
    if isinstance(node, list):
        if node and isinstance(node[0], (int, float)):
            return 1
        return sum(count_vertices(c) for c in node)
    return 0


def iter_features(text, start):
    """Extrae los objetos del array "features" por conteo de llaves."""
    depth, in_str, esc, begin, i, n = 0, False, False, None, start, len(text)
    while i < n:
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                begin = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                yield text[begin:i + 1]
        elif ch == "]" and depth == 0:
            return
        i += 1


def procesar(src, dst, nd, tol, quitar_vacios):
    raw = open(src, encoding="utf-8").read()
    m = HEADER_RE.match(raw)
    if not m:
        print("  ! %s: sin encabezado 'var ... =', se copia sin tocar" % os.path.basename(src))
        shutil.copy2(src, dst)
        return 0, 0
    var = m.group(1)
    body = raw[m.end():].strip().rstrip(";").strip()
    fidx = body.find('"features"')
    if fidx == -1:
        shutil.copy2(src, dst)
        return 0, 0
    arr = body.index("[", fidx)

    partes = [body[:arr].rstrip(), "["]
    primero = True
    nfeat = v_in = v_out = 0
    quitadas = 0

    for chunk in iter_features(body, arr + 1):
        feat = json.loads(chunk)
        geom = feat.get("geometry")
        if geom is not None:
            v_in += count_vertices(geom.get("coordinates"))
            walk_geometry(geom, nd, tol)
            v_out += count_vertices(geom.get("coordinates"))
        if quitar_vacios:
            props = feat.get("properties") or {}
            for k in [k for k, v in props.items() if v in VACIOS]:
                del props[k]
                quitadas += 1
        if not primero:
            partes.append(",")
        partes.append(json.dumps(feat, separators=(",", ":"), ensure_ascii=False))
        primero = False
        nfeat += 1

    partes.append("]}")
    salida = "var %s = %s" % (var, "".join(partes))
    with open(dst, "w", encoding="utf-8") as fh:
        fh.write(salida)

    antes = len(raw.encode("utf-8"))
    despues = len(salida.encode("utf-8"))
    print(
        "  %-44s %7.1f -> %6.1f MB  (-%2.0f%%)  features=%-6d vertices=%d -> %d"
        % (os.path.basename(src), antes / 1048576, despues / 1048576,
           100 * (1 - despues / antes) if antes else 0, nfeat, v_in, v_out)
    )
    return despues, quitadas


def parchear_index():
    """qgis2web genera '!== null'; con campos eliminados eso muestra 'undefined'."""
    if not os.path.exists("index.html"):
        return
    s = open("index.html", encoding="utf-8").read()
    n = s.count("!== null")
    if n == 0:
        print("\nindex.html ya estaba parcheado (0 comparaciones '!== null')")
        return
    if not os.path.exists("index.html.bak"):
        shutil.copy2("index.html", "index.html.bak")
    open("index.html", "w", encoding="utf-8").write(s.replace("!== null", "!= null"))
    print("\nindex.html: %d comparaciones '!== null' -> '!= null'" % n)


def main():
    ap = argparse.ArgumentParser(description="Reduce el peso de un export de qgis2web")
    ap.add_argument("--decimales", type=int, default=5)
    ap.add_argument("--tolerancia", type=float, default=0.00005)
    ap.add_argument("--sin-simplificar", action="store_true")
    ap.add_argument("--conservar-vacios", action="store_true")
    a = ap.parse_args()

    if not os.path.isdir("data"):
        sys.exit("Error: no existe la carpeta 'data'. Corre esto desde la raiz del export.")

    if not os.path.isdir("data_original"):
        shutil.copytree("data", "data_original")
        print("Respaldo creado en data_original/\n")
    else:
        print("Usando data_original/ como fuente (respaldo ya existente)\n")

    tol = 0.0 if a.sin_simplificar else a.tolerancia
    print("decimales=%d  tolerancia=%s grados (~%.1f m)  quitar vacios=%s\n"
          % (a.decimales, tol, tol * 111000, not a.conservar_vacios))

    total = quitadas = 0
    for f in sorted(glob.glob(os.path.join("data_original", "*.js"))):
        b, q = procesar(f, os.path.join("data", os.path.basename(f)),
                        a.decimales, tol, not a.conservar_vacios)
        total += b
        quitadas += q

    parchear_index()

    gz = sum(len(gzip.compress(open(f, "rb").read(), 6))
             for f in glob.glob(os.path.join("data", "*.js")))
    print("\npropiedades vacias eliminadas: %d" % quitadas)
    print("total en disco:    %.1f MB" % (total / 1048576))
    print("total transferido: %.2f MB (gzip, que es lo que descarga el visitante)"
          % (gz / 1048576))


if __name__ == "__main__":
    main()
