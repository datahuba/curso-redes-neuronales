"""Convierte el enunciado de la prueba Noxis en el examen.json que sirve lab_grupos.py.

    python tools/build_examen.py
Lee  MATERIAL_DOCENTE/prueba_noxis/PRUEBA_NOXIS_enunciado.md
Deja MATERIAL_DOCENTE/prueba_noxis/web/ con examen.json + los dos archivos de la Parte B
(todo fuera del repo público: el servidor solo lo entrega cuando el docente abre cada parte).
"""
import json
import re
import shutil
from pathlib import Path

from markdown_it import MarkdownIt

RAIZ = Path(__file__).resolve().parent.parent / "MATERIAL_DOCENTE" / "prueba_noxis"
SALIDA = RAIZ / "web"
md = MarkdownIt("commonmark").enable("table")

texto = (RAIZ / "PRUEBA_NOXIS_enunciado.md").read_text(encoding="utf-8")
parte_a = texto.split("# PARTE A", 1)[1].split("# PARTE B", 1)[0]
parte_b = "# PARTE B" + texto.split("# PARTE B", 1)[1]

cuerpo = parte_a.split("\n", 1)[1]                 # sin el título «— Teoría y cálculo…»
intro, resto = cuerpo.split("\n## ", 1)
preguntas, seccion = [], ""
for trozo in re.split(r"\n(?=## |\*\*\d+\.)", "## " + resto):
    trozo = trozo.strip().rstrip("-").strip()
    if trozo.startswith("## "):
        seccion = trozo[3:].splitlines()[0].strip()
        trozo = trozo.split("\n", 1)[1].strip() if "\n" in trozo else ""
    m = re.match(r"\*\*(\d+)\.", trozo)
    if m:
        preguntas.append({"n": int(m.group(1)), "seccion": seccion, "html": md.render(trozo)})

assert [p["n"] for p in preguntas] == list(range(1, 21)), [p["n"] for p in preguntas]
SALIDA.mkdir(exist_ok=True)
(SALIDA / "examen.json").write_text(json.dumps(
    {"intro_a": md.render(intro.strip()), "preguntas": preguntas, "parte_b": md.render(parte_b)},
    ensure_ascii=False), encoding="utf-8")
for f in ("b1_red_xor.py", "b2_probar_mini_noxis.py"):
    shutil.copy(RAIZ / f, SALIDA / f)
print("ok:", len(preguntas), "preguntas ->", SALIDA)
