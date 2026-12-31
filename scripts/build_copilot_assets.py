"""Regenerate the co-pilot page's generated assets from the website's sources.

The co-pilot page (src/civ_mcp/copilot/static/) shares the site's imagery:
civ symbols, leader portraits, civ colours and lucide line icons. This script
copies them out of web/ so the page needs no build step and no network:

    static/civs.json          civ and leader lookup (names, colours, image file
                              names), from web/src/lib/civ-registry.ts
    static/icons.js           the lucide icons the page uses, as path data

The artwork itself (leader portraits, civ symbols) is not copied: it is not
ours to package. The daemon serves it from web/public/images of a checkout,
or from CIV_MCP_COPILOT_IMAGES; civs.json only names the files.

Run it from the repository root after the registry, the images or the icon
list change:

    uv run python scripts/build_copilot_assets.py

Icons are read from web/node_modules/lucide-react (run the site's install
first), or from the directory given with --lucide.
"""

from __future__ import annotations

import argparse
import json
import re
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
STATIC = ROOT / "src" / "civ_mcp" / "copilot" / "static"

# Every lucide icon the page draws. Names are lucide's own file names.
ICONS = (
    "hourglass",  # before you can end the turn
    "swords",  # hostile units
    "building-2",  # cities
    "hammer",  # production
    "flask-conical",  # research
    "palette",  # civics
    "coins",  # trade
    "landmark",  # empire warnings
    "handshake",  # diplomacy
    "trophy",  # victory watch
    "heart-crack",  # loyalty
    "pin",  # pinned advice
    "message-square-text",  # a panel from the co-pilot
    "map-pin",  # a marked tile
    "compass",  # scouts
    "pickaxe",  # builders
    "square-x",  # closing popups
    "skip-forward",  # ending the turn
    "check",  # nothing needed
    "triangle-alert",  # could not be read
    "circle-dashed",  # not built yet
    "eye-off",  # fog note
    "users",  # other players are moving; population
    "flame",  # faith
    "globe",  # diplomatic favour; empire at a glance
)


def normalize(name: str) -> str:
    """The site's lookup key (web/src/lib/civ-registry.ts ``normalize``)."""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"^(LEADER_|CIVILIZATION_)", "", s, flags=re.I)
    s = re.sub(r"\s*\(.*?\)\s*$", "", s)
    return s.replace("_", " ").lower().strip()


def _objects(array_text: str) -> list[str]:
    """Top-level ``{...}`` literals of a TypeScript array body."""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(array_text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                out.append(array_text[start : i + 1])
    return out


def _to_json(ts_object: str) -> dict:
    s = re.sub(r"//[^\n]*", "", ts_object)
    s = re.sub(r"([{,]\s*)([A-Za-z_]\w*)\s*:", r'\1"\2":', s)
    s = re.sub(r",(\s*[}\]])", r"\1", s)
    return json.loads(s)


def read_registry() -> list[dict]:
    text = (WEB / "src" / "lib" / "civ-registry.ts").read_text(encoding="utf-8")
    start = text.index("export const CIV_REGISTRY")
    start = text.index("[", text.index("=", start))
    end = text.index("\n];", start)
    return [_to_json(obj) for obj in _objects(text[start + 1 : end])]


def build_civs() -> tuple[dict, set[str], set[str]]:
    civs: dict[str, dict] = {}
    leaders: dict[str, dict] = {}
    symbols: set[str] = set()
    portraits: set[str] = set()
    for civ in read_registry():
        entry = {
            "name": civ["name"],
            "symbol": civ.get("symbol"),
            "colors": [civ["colors"]["primary"], civ["colors"]["secondary"]],
        }
        if civ.get("symbol"):
            symbols.add(civ["symbol"])
        for key in [civ["name"], *civ.get("aliases", [])]:
            civs[normalize(key)] = entry
        for leader in civ["leaders"]:
            if leader.get("portrait"):
                portraits.add(leader["portrait"])
            info = {"name": leader["name"], "portrait": leader.get("portrait")}
            if leader.get("colors"):
                info["colors"] = [
                    leader["colors"]["primary"],
                    leader["colors"]["secondary"],
                ]
            for key in [leader["name"], *leader.get("aliases", [])]:
                # A leader of two civs (Eleanor, Kublai Khan) keys by civ too.
                leaders.setdefault(normalize(key), info)
                leaders[f"{normalize(key)}|{normalize(civ['name'])}"] = info
    return {"civs": civs, "leaders": leaders}, symbols, portraits


_NODE = re.compile(r'\[\s*"(\w+)",\s*\{(.*?)\}\s*\]', re.S)
_ATTR = re.compile(r'(\w+):\s*"([^"]*)"')


def build_icons(lucide: Path) -> str:
    version = json.loads((lucide / "package.json").read_text(encoding="utf-8"))[
        "version"
    ]
    icons: dict[str, list] = {}
    for name in ICONS:
        directory = lucide / "dist" / "esm" / "icons"
        path = directory / f"{name}.mjs"
        if not path.exists():
            path = path.with_suffix(".js")
        text = path.read_text(encoding="utf-8")
        alias = re.match(r"export \{ default \} from '\./([\w-]+\.mjs)'", text)
        if alias:
            text = (directory / alias[1]).read_text(encoding="utf-8")
        # Lucide 1.x stores the paths in __iconData.node, older versions
        # assign the same array directly to __iconNode.
        marker = "node: [" if "__iconData =" in text else "__iconNode = ["
        body = text[text.index(marker) :]
        nodes = []
        for tag, attrs in _NODE.findall(body):
            found = {k: v for k, v in _ATTR.findall(attrs) if k != "key"}
            nodes.append([tag, found])
        if not nodes:
            raise SystemExit(f"no path data found for lucide icon {name!r}")
        icons[name] = nodes
    licence = (lucide / "LICENSE").read_text(encoding="utf-8").strip()
    header = "\n".join(f"// {line}".rstrip() for line in licence.splitlines())
    return (
        f"// Icons from lucide-react {version} (https://lucide.dev), drawn on a\n"
        "// 24 x 24 grid with a 2px round stroke. Generated by\n"
        "// scripts/build_copilot_assets.py; do not edit by hand.\n//\n"
        f"{header}\n"
        '"use strict";\n'
        f"const ICONS = {json.dumps(icons, separators=(',', ':'))};\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--lucide",
        type=Path,
        default=WEB / "node_modules" / "lucide-react",
        help="path to an installed lucide-react package",
    )
    args = parser.parse_args()

    icons = build_icons(args.lucide)
    data, symbols, portraits = build_civs()
    (STATIC / "civs.json").write_text(
        json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    images = WEB / "public" / "images"
    missing = [n for n in symbols if not (images / "civs" / n).is_file()]
    missing += [n for n in portraits if not (images / "leaders" / n).is_file()]
    if missing:
        raise SystemExit(f"the registry names images that are not in web/: {missing}")
    (STATIC / "icons.js").write_text(icons, encoding="utf-8", newline="\n")
    print(
        f"{len(symbols)} civ symbols and {len(portraits)} leader portraits named, "
        f"{len(ICONS)} icons"
    )


if __name__ == "__main__":
    main()
