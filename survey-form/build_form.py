"""Собирает самодостаточную страницу анкеты из template.html и опроса (JSON).
  python build_form.py [--api URL] [--survey it-services-2026.json] [--out survey-it-services-2026.html]
URL можно потом поменять и прямо в готовом файле: переменная API_URL в начале скрипта."""
import argparse
import json
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

ap = argparse.ArgumentParser()
ap.add_argument("--api", default="https://cmjr.whitesquarepartners.com:8181/survey/api/submit/it-services-2026")
ap.add_argument("--survey", default="it-services-2026.json")
ap.add_argument("--out", default="survey-it-services-2026.html")
a = ap.parse_args()
here = Path(__file__).parent
s = json.loads((here / a.survey).read_text(encoding="utf-8"))
flat = []                                    # the same numbering as the server (server/surveys.py: flatten)
for sec in s["sections"]:
    for q in sec["questions"]:
        q["num"] = len(flat) + 1
        flat.append(q)
guides = {}                                  # the windows with a guide (a question with "guide": {"file": ...}): HTML fragments next to the template
for q in flat:
    if q.get("guide"):
        guides[q["guide"]["file"]] = (here / q["guide"]["file"]).read_text(encoding="utf-8")
js = {"id": s["id"], "thanks": s["thanks"], "questions": flat}   # what the page script needs
html = Environment(loader=FileSystemLoader(here), autoescape=True).get_template("template.html").render(s=s, js=js, guides=guides)
html = html.replace("__API_URL__", a.api)
(here / a.out).write_text(html, encoding="utf-8")
print("готово:", a.out, len(html), "байт")
