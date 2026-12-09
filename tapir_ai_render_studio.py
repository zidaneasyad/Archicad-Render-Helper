"""
Archicad Render Helper (Tapir AI Render Studio) v0.8.2
====================================================
Turns a saved Archicad 3D view into a ready-to-send AI render job: a shaded picture, a colour-coded
picture, a legend of what each colour is, and a written prompt for Google Flow (or any image-edit model).

Runs from the Tapir Palette (add this GitHub repo as a script source) or:
    python tapir_ai_render_studio.py [--port 19723]
Finds Archicad + Tapir on 127.0.0.1:19723..19743 by itself. No AI calls, no API keys: Flow is used
in your own browser. Standard library (tkinter); Pillow is optional (JPG previews, material sheet).

Six steps: Connect -> View -> Capture -> Legend -> Render -> Results.  See README.md.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, List, Optional

DEFAULT_PORT = 19723
PORT_SCAN_RANGE = range(19723, 19744)
FLOW_URL = "https://labs.google/fx/tools/flow"
JOBS_ROOT = Path.home() / "Documents" / "AI Render Jobs"

RULE_GROUP = "AI Render"
ID_COMBINATION = "AI-ID Pass"
BASE_COMBINATION = "AI Base Pass"  # copy of the source view's overrides; lets the app see the AI-Base view is open
STYLE_ID = "AI-ID"
STYLE_BASE = "AI-Base"
SKY_RGB = "#A0E0FF"
GROUND_RGB = "#808000"
STYLE_MAT = "AI-Mat"

# element type -> (ID colour, Tapir GO element types, legend words)
ID_TYPES: Dict[str, Dict[str, Any]] = {
    "Wall":    {"rgb": "#FF00FF", "go": ["Wall"], "words": "walls"},
    "Beam":    {"rgb": "#00FFFF", "go": ["Beam"], "words": "beams (incl. coffered roof grids and trusses)"},
    "Column":  {"rgb": "#FFFF00", "go": ["Column"], "words": "columns and cores"},
    "Slab":    {"rgb": "#FF8000", "go": ["Slab"], "words": "slabs and floors"},
    "Stair":   {"rgb": "#0040FF", "go": ["Stair"], "words": "stairs"},
    "Roof":    {"rgb": "#8000FF", "go": ["Roof", "Shell"], "words": "roofs and shells"},
    "Mesh":    {"rgb": "#00A0A0", "go": ["Mesh"], "words": "terrain"},
    "Object":  {"rgb": "#FF0060", "go": ["Object", "Lamp", "Morph"], "words": "objects, vehicles, furniture"},
    "Railing": {"rgb": "#60FF00", "go": ["Railing"], "words": "balustrades / railings"},
    "Opening": {"rgb": "#0000A0", "go": ["Window", "Door", "CurtainWall", "Skylight"], "words": "glazing and doors"},
}
MEASURED_TYPES = ["Wall", "Slab", "Roof", "Column", "Beam", "Mesh", "Stair", "Railing"]  # objects skipped: heavy (crash risk)

DEFAULT_PRESET: Dict[str, Any] = {
    "name": "Default architectural photo",
    "task": ("Turn the attached image into a photorealistic architectural photograph. It is an Archicad model view; "
             "keep its camera, perspective, framing and every piece of geometry exactly as drawn. Do not add, remove, "
             "move or resize any beam, column, stair, wall, slab, railing or opening."),
    "generic_structural_means": "Concrete - Structural",
    "materials": {},
    "style": ("Keep the light and shadow pattern of the input image. Real material weathering, natural bounce light, "
              "atmospheric depth in the distance."),
    "photo": ("Looks like a real photograph: crisp focus front to back, natural exposure, corrected verticals, "
              "subtle film grain, true-to-life colours, no CGI look."),
    "add": "",
    "avoid": ("extra floors, extra beams, added windows, changed stair count, distorted perspective, new or changed text, "
              "people, clutter, cartoon look, oversaturated colours."),
}


def hex_to_rgb01(h: str) -> Dict[str, float]:
    h = h.lstrip("#")
    return {"red": int(h[0:2], 16) / 255, "green": int(h[2:4], 16) / 255, "blue": int(h[4:6], 16) / 255}


# --------------------------------------------------------------------------------------------- Tapir client
class TapirClient:
    def __init__(self, port: int = DEFAULT_PORT) -> None:
        self.port = port

    def _post(self, body: Dict[str, Any], timeout: float = 300) -> Dict[str, Any]:
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}", json.dumps(body).encode("utf-8"),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)

    def tapir(self, command: str, params: Optional[Dict[str, Any]] = None, timeout: float = 300) -> Dict[str, Any]:
        r = self._post({"command": "API.ExecuteAddOnCommand",
                        "parameters": {"addOnCommandId": {"commandNamespace": "TapirCommand", "commandName": command},
                                       "addOnCommandParameters": params or {}}}, timeout)
        if not r.get("succeeded"):
            raise RuntimeError(f"{command}: {json.dumps(r.get('error', r))[:400]}")
        resp = r["result"]["addOnCommandResponse"]
        if isinstance(resp, dict) and resp.get("success") is False:
            raise RuntimeError(f"{command}: {json.dumps(resp)[:400]}")
        return resp

    @staticmethod
    def scan() -> List[int]:
        found = []
        for p in PORT_SCAN_RANGE:
            try:
                c = TapirClient(p)
                if c._post({"command": "API.IsAlive", "parameters": {}}, timeout=0.6).get("succeeded"):
                    found.append(p)
            except Exception:
                pass
        return found


def check_results(resp: Dict[str, Any], what: str) -> None:
    for i, r in enumerate(resp.get("executionResults", [])):
        if not r.get("success", True):
            raise RuntimeError(f"{what} item {i}: {json.dumps(r)[:300]}")


# --------------------------------------------------------------------------------------------- Archicad steps
def list_3d_views(c: TapirClient) -> List[Dict[str, Any]]:
    """All perspective / axonometric saved views of the View Map with their folder."""
    tree = c.tapir("GetNavigatorItemTree", {"navigatorMapId": "PublicViewMap"})["navigatorItemTree"]
    out: List[Dict[str, Any]] = []

    def walk(node: Dict[str, Any], path: List[str], parent: Optional[Dict[str, Any]]) -> None:
        name = node.get("name", "")
        if node.get("type") in ("PerspectiveItem", "AxonometryItem"):
            out.append({"name": name, "path": "/".join(path + [name]), "id": node["navigatorItemId"],
                        "parent": parent["navigatorItemId"] if parent else None})
        for ch in node.get("children", []) or []:
            walk(ch.get("navigatorItem", ch), path + ([name] if name and name != "???" else []), node)

    walk(tree, [], None)
    return out


def ensure_id_surfaces(c: TapirClient) -> None:
    data = [{"name": f"AI-ID {t}", "materialType": "Matte", "ambientReflection": 100, "diffuseReflection": 0,
             "specularReflection": 0, "surfaceColor": hex_to_rgb01(v["rgb"]), "emissionColor": hex_to_rgb01(v["rgb"])}
            for t, v in ID_TYPES.items()]
    c.tapir("CreateSurfaces", {"surfaceDataArray": data, "overwriteExisting": True})


def surface_ids_by_name(c: TapirClient) -> Dict[str, Dict[str, str]]:
    return {a["name"]: a["attributeId"] for a in c.tapir("GetAttributesByType", {"attributeType": "Surface"})["attributes"]}


def ensure_go(c: TapirClient, log) -> None:
    groups = c.tapir("GetGraphicOverrideRuleGroups", {})["graphicOverrideRuleGroups"]
    grp = next((g for g in groups if g["name"] == RULE_GROUP), None)
    if grp and grp.get("graphicOverrideRuleIds"):
        log(f"GO group '{RULE_GROUP}' exists with {len(grp['graphicOverrideRuleIds'])} rules: reused.")
    else:
        sids = surface_ids_by_name(c)
        rules = []
        for t, v in ID_TYPES.items():
            crit = ({"elementType": v["go"][0]} if len(v["go"]) == 1
                    else {"or": [{"elementType": g} for g in v["go"]]})
            rules.append({"name": f"AI-ID {t}", "ruleGroupName": RULE_GROUP, "criterion": crit,
                          "style": {"surface": sids[f"AI-ID {t}"],
                                    "surfaceAppliesTo": {"cutSurface": True, "uncutSurface": True}}})
        check_results(c.tapir("CreateGraphicOverrideRules", {"graphicOverrideRules": rules}), "CreateGraphicOverrideRules")
        log(f"Created {len(rules)} GO rules in '{RULE_GROUP}'.")
        groups = c.tapir("GetGraphicOverrideRuleGroups", {})["graphicOverrideRuleGroups"]
        grp = next(g for g in groups if g["name"] == RULE_GROUP)
    combos = c.tapir("GetGraphicOverrideCombinations", {})["graphicOverrideCombinations"]
    if any(x["name"] == ID_COMBINATION for x in combos):
        log(f"Combination '{ID_COMBINATION}' exists: reused.")
    else:
        check_results(c.tapir("CreateGraphicOverrideCombinations", {"graphicOverrideCombinations": [
            {"name": ID_COMBINATION, "graphicOverrideRuleIds": grp["graphicOverrideRuleIds"]}]}),
            "CreateGraphicOverrideCombinations")
        log(f"Created combination '{ID_COMBINATION}'.")


def ensure_3d_styles(c: TapirClient, log) -> None:
    existing = set(c.tapir("Get3DStyles", {}).get("styleNames", []))
    styles = [
        {"name": STYLE_ID, "transparency": False, "backgroundAsInRendering": False, "chainBackgroundColors": False,
         "backgroundSkyColor": hex_to_rgb01(SKY_RGB), "backgroundColor": hex_to_rgb01(GROUND_RGB),
         "shadingContours": 0, "vectorialSunShadow": 0, "castShadowPercent": 0, "shadingPercent": 0},
        {"name": STYLE_BASE, "transparency": False, "shadingContours": 0, "vectorialSunShadow": 1,
         "castShadowPercent": 70, "shadingPercent": 60},
        # material ID pass: Internal engine (engineId 0) draws no textures; Tapir cannot remove a Surface texture
        {"name": STYLE_MAT, "engineId": 0, "transparency": False, "monochromeEnabled": False, "vectorialHatching": False,
         "backgroundAsInRendering": False, "chainBackgroundColors": False,
         "backgroundSkyColor": hex_to_rgb01(SKY_RGB), "backgroundColor": hex_to_rgb01(GROUND_RGB),
         "shadingContours": 0, "vectorialSunShadow": 0, "castShadowPercent": 0, "shadingPercent": 0},
    ]
    new = [s for s in styles if s["name"] not in existing]
    old = [s for s in styles if s["name"] in existing]
    if new:
        check_results(c.tapir("Create3DStyles", {"styles": new}), "Create3DStyles")
        log("Created 3D styles: " + ", ".join(s["name"] for s in new))
    if old:
        check_results(c.tapir("Change3DStyles", {"styles": old}), "Change3DStyles")
        log("Updated 3D styles: " + ", ".join(s["name"] for s in old))


AI_MVO = "AI Render - No Opening Lines"
OPLINE_FLAGS = ("bDoor3DOpLine", "bWindow3DOpLine", "bCWDoor3DOpLine", "bCWWindow3DOpLine", "S_showBOpLine3D")


def ai_mvo_status(c: TapirClient) -> Dict[str, Any]:
    """The API cannot create or edit a Model View Options combination, so the user makes 'AI Render - No
    Opening Lines' once (Door/Window/Skylight options: 3D opening lines off). Returns whether it exists and
    which 3D opening-line switches are still on in it."""
    d = c.tapir("GetModelViewOptionDetails", {})
    combos = next((v for v in d.values() if isinstance(v, list)), [])
    cb = next((x for x in combos if x.get("name") == AI_MVO), None)
    if not cb:
        return {"exists": False, "on": []}
    found: Dict[str, Any] = {}

    def walk(o):
        if isinstance(o, dict):
            if o.get("name") in OPLINE_FLAGS and "value" in o:
                found[o["name"]] = o["value"]
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(cb)
    return {"exists": True, "on": [k for k, v in found.items() if v]}


MVO_HOWTO = (f"To hide door / window / skylight opening lines, make a Model View Options combination named “{AI_MVO}” "
             "once: Document › Model View › Model View Options, select the view's combination, Duplicate, rename it, "
             "then in Door Options, Window Options, Skylight Options and Curtain Wall Options switch off "
             "the 3D opening-line setting. Press Prepare again: the AI views will use it.")


def ensure_companion_views(c: TapirClient, view: Dict[str, Any], log, mode: str = "type") -> Dict[str, Dict[str, str]]:
    """mode 'type': AI-ID view uses the element-type GO. mode 'material': AI-Mat view keeps the source GO
    (surfaces are swapped to flat ID colours at capture time instead)."""
    src = c.tapir("GetViewSettings", {"navigatorItemIds": [{"navigatorItemId": view["id"]}]})["viewSettings"][0]
    mvo = ai_mvo_status(c)
    if mvo["exists"]:
        src = {**src, "modelViewOptions": AI_MVO}
        log(f"AI views use Model View Options “{AI_MVO}” (no 3D opening lines)." if not mvo["on"] else
            f"WARNING: “{AI_MVO}” still shows 3D opening lines: {', '.join(mvo['on'])}.")
    else:
        log("Opening lines stay visible. " + MVO_HOWTO)
    all_views = {v["name"]: v for v in list_3d_views(c)}
    # AI-Base gets its own combination with the same rules as the source view, so it looks the same
    # but can be recognised in the 3D window (no API tells which saved view is open).
    combos = c.tapir("GetGraphicOverrideCombinations", {})["graphicOverrideCombinations"]
    src_go = src.get("graphicOverrideCombination") or "No Overrides"
    if src_go == BASE_COMBINATION:
        src_go = "No Overrides"
    rule_ids = next((x["graphicOverrideRuleIds"] for x in combos if x["name"] == src_go), [])
    base_combo = next((x for x in combos if x["name"] == BASE_COMBINATION), None)
    if base_combo:
        check_results(c.tapir("ModifyGraphicOverrideCombinations", {"graphicOverrideCombinations": [
            {"graphicOverrideCombinationId": base_combo["graphicOverrideCombinationId"],
             "graphicOverrideRuleIds": rule_ids}]}), "ModifyGraphicOverrideCombinations")
    else:
        check_results(c.tapir("CreateGraphicOverrideCombinations", {"graphicOverrideCombinations": [
            {"name": BASE_COMBINATION, "graphicOverrideRuleIds": rule_ids}]}), "CreateGraphicOverrideCombinations")
    log(f"Combination '{BASE_COMBINATION}' = rules of '{src_go}' ({len(rule_ids)}).")
    out = {}
    for suffix, style, go in (("AI-Base", STYLE_BASE, BASE_COMBINATION),
                              (("AI-Mat", STYLE_MAT, src.get("graphicOverrideCombination") or "No Overrides")
                               if mode == "material" else
                               ("AI-ID", STYLE_ID, CLOWN_COMBINATION if mode == "group" else ID_COMBINATION))):
        name = f"{view['name']} - {suffix}"
        if name in all_views:
            vid = all_views[name]["id"]
            log(f"View '{name}' exists: settings refreshed.")
        else:
            if not view.get("parent"):
                raise RuntimeError("Source view has no View Map folder; move it into a folder first.")
            vid = c.tapir("CreateViewsInViewMap", {"viewsData": [
                {"navigatorItemId": view["id"], "parentNavigatorItemId": view["parent"], "name": name}]})["navigatorItems"][0]["navigatorItemId"]
            log(f"Created view '{name}'.")
        # never inherit photo rendering: opening such a view starts a render and can lock Archicad
        settings = {"graphicOverrideCombination": go, "d3styleName": style, "usePhotoRendering": False}
        for k in ("layerCombination", "modelViewOptions", "penSetName"):
            if src.get(k):
                settings[k] = src[k]
        check_results(c.tapir("SetViewSettings", {"navigatorItemIdsWithViewSettings": [
            {"navigatorItemId": vid, "viewSettings": settings}]}), "SetViewSettings")
        out[suffix] = vid
    return out


def capture_3d_window(c: TapirClient, out_path: Path) -> Dict[str, int]:
    res = c.tapir("GetCurrentViewImage", {"source": "3DWindow", "format": "png"})
    key = max((k for k, v in res.items() if isinstance(v, str)), key=lambda k: len(res[k]))
    data = res[key].split(",", 1)[1] if res[key].startswith("data:") else res[key]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(base64.b64decode(data))
    return {"width": res.get("width"), "height": res.get("height")}


def measure_materials(c: TapirClient, log) -> Dict[str, List[Dict[str, Any]]]:
    names = {}
    for t in ("Surface", "BuildingMaterial"):
        for a in c.tapir("GetAttributesByType", {"attributeType": t})["attributes"]:
            names[a["attributeId"]["guid"]] = a.get("name", "?")
    out: Dict[str, List[Dict[str, Any]]] = {}
    for t in MEASURED_TYPES:
        els = c.tapir("GetElementsByType", {"elementType": t}).get("elements", [])
        acc: Dict[tuple, float] = {}
        for i in range(0, len(els), 50):
            res = c.tapir("GetSurfaceQuantitiesOfElements", {"elements": els[i:i + 50], "coverElements": []})
            for item in res.get("surfaceQuantitiesOfElements", []):
                for s in item.get("surfaces", []) or []:
                    k = (names.get(s["surfaceId"]["attributeId"]["guid"], "?"),
                         names.get(s["buildingMaterialId"]["attributeId"]["guid"], "?"))
                    acc[k] = acc.get(k, 0.0) + float(s.get("exposedArea", 0) or 0)
        tot = sum(acc.values()) or 1.0
        out[t] = [{"surface": k[0], "buildingMaterial": k[1], "share": round(a / tot, 3)}
                  for k, a in sorted(acc.items(), key=lambda x: -x[1]) if a / tot >= 0.03]
        log(f"  {t}: {len(els)} elements, {len(out[t])} main materials")
    return out


# --------------------------------------------------------------------------------------------- prompt compiler
def material_word(row: Dict[str, Any], preset: Dict[str, Any]) -> str:
    s, b, m = row["surface"], row["buildingMaterial"], preset.get("materials", {})
    key = b if (s.startswith("Paint") or s.startswith("GENERIC")) else s
    if key.startswith("GENERIC - STRUCTURAL"):
        key = preset.get("generic_structural_means", key)
    return m.get(key) or m.get(s) or m.get(b) or key.lower()


def default_description(etype: str, rows: List[Dict[str, Any]], preset: Dict[str, Any]) -> str:
    shares: Dict[str, float] = {}
    for r in rows:
        w = material_word(r, preset)
        shares[w] = shares.get(w, 0) + r["share"]
    mats = ", ".join(f"{w} (~{round(s * 100)}%)" for w, s in sorted(shares.items(), key=lambda x: -x[1]))
    return f"{ID_TYPES[etype]['words']}: {mats}" if mats else ID_TYPES[etype]["words"]


CAMERA_LOCK = ("Camera is locked to the input image: same viewpoint, height, direction, lens width, framing and "
               "vanishing points. Do not move, rotate, crop, zoom, widen or reframe; every edge stays where it is.")
CAMERA_WORDS = ("angle", "aerial", "bird", "drone", "close-up", "closeup", "zoom", "wide shot", "panorama", "mm lens",
                " mm ", "eye level", "eye-level", "worm", "top view", "overhead", "tilt", "fisheye", "telephoto")


def camera_conflicts(text: str) -> List[str]:
    t = f" {text.lower()} "
    return [w.strip() for w in CAMERA_WORDS if w in t]


MODELS = [  # editable in the UI: type exactly what Flow's model menu shows
    "Nano Banana 3 — newest, best quality",
    "Nano Banana 2.1 — best quality (limited on free plan)",
    "Nano Banana 2.0 — good quality",
    "Nano Banana — faster, cheaper (good for drafts)",
]
IMG_EXT = (".png", ".jpg", ".jpeg", ".webp")
# Private library folder: script launchers (Tapir uses a uv-managed Python) refuse normal pip installs.
LIBS = Path.home() / ".archicad_render_helper" / f"py{sys.version_info[0]}{sys.version_info[1]}"
if LIBS.is_dir() and str(LIBS) not in sys.path:
    sys.path.insert(0, str(LIBS))
try:  # optional: Pillow shows JPG/WebP thumbnails and reads sizes; the app works without it (PNG only)
    from PIL import Image, ImageTk  # type: ignore
except Exception:
    Image = ImageTk = None


def install_pillow(log) -> None:
    """pip install --user pillow with the Python running this script, then load it without a restart."""
    global Image, ImageTk
    py = Path(sys.executable)
    if py.name.lower() == "pythonw.exe" and (py.parent / "python.exe").exists():
        py = py.parent / "python.exe"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def pip(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([str(py), "-m", *args], capture_output=True, text=True, creationflags=flags,
                              timeout=600)
    log("Installing Pillow (one-time download, about 7 MB)…")
    LIBS.mkdir(parents=True, exist_ok=True)
    args = ("pip", "install", "--upgrade", "--target", str(LIBS), "--break-system-packages",
            "--no-warn-script-location", "pillow")
    r = pip(*args)
    if r.returncode and "No module named pip" in (r.stderr + r.stdout):
        log("pip is missing: installing it first…")
        pip("ensurepip")
        r = pip(*args)
    if r.returncode:
        tail = (r.stderr or r.stdout).strip().splitlines()[-3:]
        raise RuntimeError("Pillow could not be installed:\n" + "\n".join(tail) +
                           f"\n\nTry in a terminal:\n\"{py}\" -m pip install --target \"{LIBS}\" pillow")
    import importlib
    if str(LIBS) not in sys.path:
        sys.path.insert(0, str(LIBS))
    importlib.invalidate_caches()
    from PIL import Image as _I, ImageTk as _T  # type: ignore
    Image, ImageTk = _I, _T
    log("Pillow installed and loaded.")


# ---------------------------------------------------------------------------------------------------------------
# Google Flow automation: the app drives its own Chrome window (own profile, signed in once) through Chrome's
# remote-control protocol (CDP). Standard library only: a tiny websocket client is included below.
# No API keys and no AI calls from this script: it clicks Flow's page like a person would.
# ---------------------------------------------------------------------------------------------------------------
APP_DIR = Path.home() / ".archicad_render_helper"
FLOW_PROFILE = APP_DIR / "chrome-profile"
FLOW_PORT = 9334  # 9333 is used by the Antigravity flow-mcp driver
FLOW_HOME = "https://flow.google.com"
FLOW_PAGE_RE = r"flow\.google\.com|labs\.google/fx"
FLOW_LOGIN_RE = r"accounts\.google\.com|flow\.google\.com/about|/about(\?|$)"
FLOW_ASPECTS = {"16:9": 16 / 9, "4:3": 4 / 3, "1:1": 1.0, "3:4": 3 / 4, "9:16": 9 / 16}


def find_chrome() -> Optional[str]:
    env = os.environ
    for base in (env.get("PROGRAMFILES", r"C:\Program Files"), env.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                 env.get("LOCALAPPDATA", "")):
        for rel in (r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe"):
            p = Path(base) / rel
            if base and p.exists():
                return str(p)
    for name in ("chrome", "google-chrome", "chromium", "msedge"):
        p = shutil.which(name)
        if p:
            return p
    return None


def cdp_version(port: Optional[int] = None) -> Optional[Dict[str, Any]]:
    port = port or FLOW_PORT
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def launch_flow_chrome(headless: bool, url: str = FLOW_HOME) -> None:
    """Starts the app's own Chrome (own profile) with remote control on FLOW_PORT, unless it already runs."""
    v = cdp_version()
    if v:
        if headless or "Headless" not in v.get("User-Agent", ""):
            return
        try:  # a hidden instance runs but a visible window is wanted (to sign in): close it first
            c = CDP(v["webSocketDebuggerUrl"])
            c.send("Browser.close")
        except Exception:
            pass
        t0 = time.time()
        while cdp_version() and time.time() - t0 < 10:
            time.sleep(0.5)
    chrome = find_chrome()
    if not chrome:
        raise RuntimeError("Google Chrome (or Microsoft Edge) was not found. Install Chrome, then try again.")
    FLOW_PROFILE.mkdir(parents=True, exist_ok=True)
    args = [chrome, f"--remote-debugging-port={FLOW_PORT}", f"--user-data-dir={FLOW_PROFILE}",
            "--no-first-run", "--no-default-browser-check"]
    if headless:
        args += ["--headless=new", "--window-size=1440,1000"]
    args.append(url)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(args, creationflags=flags, close_fds=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t0 = time.time()
    while time.time() - t0 < 25:
        if cdp_version():
            return
        time.sleep(0.5)
    raise RuntimeError("Chrome started but did not answer. Close every Chrome window that uses the Render Helper "
                       "profile and try again.")


class CDP:
    """Minimal websocket + Chrome DevTools Protocol client."""

    def __init__(self, ws_url: str, timeout: float = 60):
        import socket
        u = urllib.parse.urlparse(ws_url)
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("Chrome closed the connection.")
            head += chunk
        head, self.buf = head.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise RuntimeError("Chrome refused the remote-control connection.")
        self.next_id = 0
        self.events: List[Dict[str, Any]] = []

    def _exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self.buf)))
            if not chunk:
                raise RuntimeError("Chrome closed the connection.")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send_frame(self, payload: bytes, opcode: int = 1) -> None:
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + n.to_bytes(2, "big")
        else:
            head += bytes([0x80 | 127]) + n.to_bytes(8, "big")
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _recv_msg(self) -> Dict[str, Any]:
        data = b""
        while True:
            b0, b1 = self._exact(2)
            op, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = int.from_bytes(self._exact(2), "big")
            elif n == 127:
                n = int.from_bytes(self._exact(8), "big")
            mask = self._exact(4) if b1 & 0x80 else None
            payload = self._exact(n)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if op == 8:
                raise RuntimeError("Chrome closed the connection.")
            if op == 9:
                self._send_frame(payload, 10)
                continue
            if op == 10:
                continue
            data += payload
            if b0 & 0x80:
                return json.loads(data.decode("utf-8"))

    def send(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 60) -> Dict[str, Any]:
        self.next_id += 1
        mid = self.next_id
        self.sock.settimeout(timeout)
        self._send_frame(json.dumps({"id": mid, "method": method, "params": params or {}}).encode("utf-8"))
        while True:
            msg = self._recv_msg()
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error'].get('message')}")
                return msg.get("result", {})
            if "method" in msg:
                self.events.append(msg)

    def wait_event(self, method: str, timeout: float = 15) -> Dict[str, Any]:
        t0 = time.time()
        while True:
            for i, ev in enumerate(self.events):
                if ev.get("method") == method:
                    return self.events.pop(i).get("params", {})
            left = timeout - (time.time() - t0)
            if left <= 0:
                raise TimeoutError(method)
            self.sock.settimeout(left)
            try:
                msg = self._recv_msg()
            except OSError:
                raise TimeoutError(method)
            if "method" in msg:
                self.events.append(msg)

    def js(self, expr: str, timeout: float = 60) -> Any:
        r = self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True,
                                           "userGesture": True}, timeout=timeout)
        if r.get("exceptionDetails"):
            d = r["exceptionDetails"]
            raise RuntimeError("Flow page script error: " + str(d.get("exception", {}).get("description") or d.get("text")))
        return r.get("result", {}).get("value")

    def key(self, name: str, code: int) -> None:
        for t in ("keyDown", "keyUp"):
            self.send("Input.dispatchKeyEvent", {"type": t, "key": name, "code": name, "windowsVirtualKeyCode": code})

    def close(self) -> None:
        try:
            self._send_frame(b"", 8)
            self.sock.close()
        except Exception:
            pass


# Helpers injected into the Flow page. Buttons are found by their accessible name (aria-label + text), in English
# or Indonesian, as Flow shows them.
_FLOW_JS = r"""
const __vis = el => !!el && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
const __all = () => [...document.querySelectorAll('button,[role=button],[role=menuitem],[role=menuitemradio],[role=option],[role=radio],[role=tab]')].filter(__vis);
const __name = el => ((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '')).replace(/\s+/g, ' ').trim();
const __find = (src, textOnly) => { const re = new RegExp(src, 'i');
  return __all().find(b => re.test(textOnly ? (b.innerText || '').trim() : __name(b))); };
const __media = () => [...document.querySelectorAll('img')].map(i => ({url: i.currentSrc || i.src || '',
  w: i.naturalWidth || 0, h: i.naturalHeight || 0})).filter(i => i.w > 200 &&
  /flow\.google\.com\/asb\/|storage\.googleapis\.com|lh3\.googleusercontent\.com|^blob:/i.test(i.url));
"""


class FlowDriver:
    """One render in Google Flow through the app's own Chrome. Every step logs what it does."""

    def __init__(self, log):
        self.log = log
        v = cdp_version()
        if not v:
            raise RuntimeError("Flow's Chrome is not running.")
        self.c = CDP(self._page_ws(), timeout=60)
        self.c.send("Page.enable")
        self.c.send("Runtime.enable")
        self.ready()

    def ready(self, timeout: float = 30) -> None:
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                if self.c.js("document.readyState") == "complete" and self.c.js("location.href") != "about:blank":
                    return
            except RuntimeError:
                pass
            time.sleep(0.5)

    def _page_ws(self) -> str:
        t0 = time.time()
        while time.time() - t0 < 10:  # a just-started Chrome lists its first tab after a moment
            with urllib.request.urlopen(f"http://127.0.0.1:{FLOW_PORT}/json/list", timeout=5) as r:
                pages = [p for p in json.loads(r.read().decode("utf-8")) if p.get("type") == "page"]
            for p in pages:
                if re.search(FLOW_PAGE_RE, p.get("url", ""), re.I):
                    return p["webSocketDebuggerUrl"]
            time.sleep(0.5)
        req = urllib.request.Request(f"http://127.0.0.1:{FLOW_PORT}/json/new?{FLOW_HOME}", method="PUT")
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8"))["webSocketDebuggerUrl"]

    def run(self, body: str, timeout: float = 60) -> Any:
        return self.c.js("(async () => {" + _FLOW_JS + body + "})()", timeout=timeout)

    def click(self, pattern: str, text_only: bool = False) -> bool:
        return bool(self.run(f"const b = __find({json.dumps(pattern)}, {str(text_only).lower()}); "
                             "if (!b) return false; b.scrollIntoView({block:'center'}); b.click(); return true;"))

    def visible(self, pattern: str, text_only: bool = False) -> bool:
        return bool(self.run(f"return !!__find({json.dumps(pattern)}, {str(text_only).lower()});"))

    def url(self) -> str:
        return self.c.js("location.href") or ""

    def wait(self, cond, timeout: float, what: str, step: float = 0.5):
        t0 = time.time()
        while time.time() - t0 < timeout:
            v = cond()
            if v:
                return v
            time.sleep(step)
        raise RuntimeError(f"Flow did not show {what} in time. Flow's page may have changed; "
                           "use “Save & open Flow” for this job.")

    def signed_in(self) -> bool:
        u = self.url()
        return bool(re.search(FLOW_PAGE_RE, u, re.I)) and not re.search(FLOW_LOGIN_RE, u, re.I)

    def open_project(self, project_url: str) -> str:
        if not self.signed_in() and not re.search(r"/project/", self.url()):
            self.c.send("Page.navigate", {"url": project_url or FLOW_HOME})
            time.sleep(2)
            self.ready()
        if re.search(FLOW_LOGIN_RE, self.url(), re.I):
            raise RuntimeError("Flow is not signed in. Press “Connect Flow” on the Connect step and sign in once.")
        if project_url and project_url not in self.url():
            self.log("Opening your render project in Flow…")
            self.c.send("Page.navigate", {"url": project_url})
            time.sleep(2)
            self.ready()
        if not re.search(r"/project/", self.url()):
            self.log("Making a new Flow project for renders…")
            self.wait(lambda: self.click("New project|Project baru|Proyek baru"), 20, "the New project button")
            self.wait(lambda: re.search(r"/project/", self.url()), 20, "a new project")
        self.wait(lambda: self.run("return !!document.querySelector('[role=textbox][contenteditable=true]');"),
                  25, "the prompt box")
        return self.url().split("?")[0]

    def settings(self, count: int, aspect: Optional[str], model: Optional[str]) -> None:
        radios = "return [...document.querySelectorAll('button[role=radio]')].filter(__vis).length;"
        try:
            if not self.run(radios):
                self.click("Pemicu setelan|Settings")
                self.wait(lambda: self.run(radios), 5, "the settings panel")
            self.click(r"^image$|^gambar$|^image\b", text_only=True)
            if aspect:
                self.click("^" + re.escape(aspect) + "$", text_only=True) or self.log(f"  (aspect {aspect} not offered)")
            if not self.click(f"^x{int(count)}$", text_only=True):
                self.log(f"  (could not set {count} outputs; Flow keeps its own setting)")
            if model:
                if self.click("Pilih rangkaian model|model"):
                    time.sleep(0.5)
                    if not self.click(re.escape(model)):
                        self.log(f"  (model “{model}” not in Flow's list; Flow keeps its own model)")
                        self.c.key("Escape", 27)
            time.sleep(0.3)
            if self.run(radios):
                self.c.key("Escape", 27)
                time.sleep(0.3)
        except RuntimeError as exc:
            self.log(f"  (settings skipped: {exc})")
            self.c.key("Escape", 27)

    def upload(self, files: List[Path]) -> None:
        chip = "^Bahan cancel$|^Ingredient cancel$|^Bahan close$|^Ingredient close$"
        for _ in range(10):
            if not self.click(chip):
                break
            self.log("Removed an old picture from Flow's prompt box.")
            time.sleep(0.4)
        self.c.send("Page.setInterceptFileChooserDialog", {"enabled": True})
        try:
            for f in files:
                self.log(f"Uploading {f.name} to Flow…")
                up = "Upload media|Unggah media"
                if not self.visible(up):
                    self.click("Tambahkan bahan ke kotak perintah|Add ingredients? to (the )?prompt|^Tambahkan bahan|^Add ingredient")
                    self.wait(lambda: self.visible(up), 6, "the Upload media button")
                self.c.events.clear()
                self.click(up)
                ev = self.c.wait_event("Page.fileChooserOpened", 10)
                self.c.send("DOM.setFileInputFiles", {"files": [str(f)], "backendNodeId": ev["backendNodeId"]})
                time.sleep(1.0)
                t0 = time.time()
                while time.time() - t0 < 60 and self.visible("Mengupload|Uploading"):
                    time.sleep(0.5)
                add = "Tambahkan ke perintah|Add to prompt"
                t0 = time.time()
                while time.time() - t0 < 10:
                    st = self.run(f"const b = __find({json.dumps(add)}); return b ? (b.disabled ? 'off' : 'on') : 'none';")
                    if st == "on":
                        self.click(add)
                        time.sleep(0.6)
                        break
                    if st == "none":
                        break
                    time.sleep(0.25)
            if self.visible("Upload media|Unggah media"):
                self.c.key("Escape", 27)
                time.sleep(0.3)
        finally:
            self.c.send("Page.setInterceptFileChooserDialog", {"enabled": False})

    def media_urls(self) -> List[str]:
        return [m["url"] for m in (self.run("return __media();") or [])]

    def stable_media(self) -> set:
        """Waits until the picture grid stops changing (the upload's own tile appears late)."""
        last, same, t0 = None, 0, time.time()
        while time.time() - t0 < 20:
            cur = set(self.media_urls())
            same = same + 1 if cur == last else 0
            if same >= 3:
                return cur
            last = cur
            time.sleep(1.0)
        return last or set()

    def generate(self, prompt: str, count: int, timeout: float, progress) -> List[str]:
        before = self.stable_media()
        self.run("const t = document.querySelector('[role=textbox][contenteditable=true]'); t.focus(); "
                 "document.execCommand('selectAll', false, null); document.execCommand('delete', false, null); "
                 "return true;")
        self.c.send("Input.insertText", {"text": prompt})
        time.sleep(0.4)
        if not self.click("Mulai pembuatan|^Generate|Buat$|Create$|arrow_forward"):
            raise RuntimeError("Flow's Generate button was not found. Flow's page may have changed; "
                               "use “Save & open Flow” for this job.")
        t0 = time.time()
        new: List[str] = []
        while time.time() - t0 < timeout:
            time.sleep(3)
            new = [u for u in self.media_urls() if u not in before]
            progress(int(time.time() - t0), len(new))
            if len(new) >= count:
                time.sleep(2)  # let the last tile finish loading
                new = [u for u in self.media_urls() if u not in before]
                break
        if not new:
            raise RuntimeError(f"Flow made no picture within {int(timeout)} s. Check Flow's Chrome (credits, "
                               "sign-in) or use “Save & open Flow”.")
        return new[:count]

    def download(self, url: str, dest_stem: Path) -> Path:
        cands = []
        if re.search(r"=s\d+(-[a-z]+)?$", url, re.I):
            cands.append(re.sub(r"=s\d+(-[a-z]+)?$", "=s0", url, flags=re.I))
        cands.append(url)
        for u in cands:
            res = self.run(f"""const r = await fetch({json.dumps(u)}, {{credentials: 'include'}});
                if (!r.ok) return null;
                const buf = new Uint8Array(await r.arrayBuffer()); let s = '';
                for (let i = 0; i < buf.length; i += 32768) s += String.fromCharCode(...buf.subarray(i, i + 32768));
                return {{mime: r.headers.get('content-type') || '', b64: btoa(s)}};""", timeout=120)
            if res and res.get("b64"):
                ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(
                    res["mime"].split(";")[0].strip().lower(), ".png")
                out = dest_stem.with_suffix(ext)
                out.write_bytes(base64.b64decode(res["b64"]))
                return out
        raise RuntimeError("A Flow picture could not be downloaded.")

    def close(self) -> None:
        self.c.close()


def closest_aspect(w: int, h: int) -> str:
    r = w / max(1, h)
    return min(FLOW_ASPECTS, key=lambda k: abs(FLOW_ASPECTS[k] - r))


def image_size(path: Path) -> Optional[tuple]:
    if Image:
        try:
            with Image.open(path) as im:
                return im.size
        except Exception:
            return None
    if path.suffix.lower() == ".png":
        with open(path, "rb") as f:
            head = f.read(24)
        return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
    return None


# ------------------------------------------------------------------------------- material ID pass
RESTORE_FILE = Path.home() / ".tapir_ai_render_restore.json"  # present only while Surfaces are swapped
MIN_SHARE = 0.0005  # colour clusters below 0.05 % of the image are treated as edge noise


def hue_sat(r: int, g: int, b: int) -> tuple:
    import colorsys
    h, s, _v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
    return h * 360, s


def hue_gap(a: float, b: float) -> float:
    d = abs(a - b) % 360
    return min(d, 360 - d)


def backup_surfaces(c: TapirClient) -> List[Dict[str, Any]]:
    attrs = c.tapir("GetAttributesByType", {"attributeType": "Surface"})["attributes"]
    ids = [{"attributeId": a["attributeId"]} for a in attrs]
    data = c.tapir("GetSurfaces", {"attributeIds": ids}, timeout=600)["surfaces"]
    return [{"guid": a["attributeId"]["guid"], "name": a["name"], "data": d} for a, d in zip(attrs, data)]


def restore_surfaces(c: TapirClient, backup: List[Dict[str, Any]], log) -> None:
    """Writes every Surface back from the backup and checks each field. Raises if anything differs."""
    log(f"Restoring {len(backup)} materials (Archicad may not respond for several minutes)…")
    arr = []
    for b in backup:
        d = dict(b["data"])
        d.pop("index", None)
        arr.append(d)
    c.tapir("CreateSurfaces", {"surfaceDataArray": arr, "overwriteExisting": True}, timeout=3600)
    now = c.tapir("GetSurfaces", {"attributeIds": [{"attributeId": {"guid": b["guid"]}} for b in backup]},
                  timeout=600)["surfaces"]
    bad = [b["name"] for b, s in zip(backup, now) if s != b["data"]]
    if bad:
        raise RuntimeError(f"{len(bad)} materials differ from the backup after restore: {', '.join(bad[:5])}. "
                           f"Backup kept in {RESTORE_FILE}.")
    log(f"Materials restored: {len(backup)}/{len(backup)} identical to the backup.")


def swap_to_hues(c: TapirClient, backup: List[Dict[str, Any]], hues: Dict[str, float], log) -> None:
    """Flat Constant colour per Surface: a distinct full-saturation hue for those in `hues`, neutral grey for the rest."""
    import colorsys
    arr = []
    for b in backup:
        h = hues.get(b["guid"])
        r, g, bl = colorsys.hsv_to_rgb(h / 360, 1, 1) if h is not None else (0.5, 0.5, 0.5)
        col = {"red": r, "green": g, "blue": bl}
        arr.append({"attributeId": {"guid": b["guid"]}, "name": b["name"], "materialType": "Constant",
                    "ambientReflection": 100, "diffuseReflection": 0, "specularReflection": 0, "transparency": 0,
                    "surfaceColor": col, "emissionColor": col})
    log(f"Colouring {len(hues)} materials by hue, {len(backup) - len(hues)} grey "
        "(Archicad may not respond for several minutes)…")
    c.tapir("CreateSurfaces", {"surfaceDataArray": arr, "overwriteExisting": True}, timeout=3600)


def spread_hues(guids: List[str]) -> Dict[str, float]:
    n = len(guids)
    order = sorted(range(n), key=lambda i: (i * 0.618033988749895) % 1)  # neighbours in the list land far apart
    return {guids[i]: rank * 360 / n for rank, i in enumerate(order)}


def read_hue_pass(png: Path, hues: Dict[str, float], names: Dict[str, str]) -> Dict[str, Any]:
    """Shading scales brightness and adds grey, but keeps hue: match every pixel by hue alone.
    Sky and ground are flat background colours, so they are matched exactly first."""
    if Image is None:
        raise RuntimeError("The material pass needs Pillow (pip install pillow) to read the picture.")
    im = Image.open(png).convert("RGB")
    w, h = im.size
    tot = w * h
    step = 360 / max(1, len(hues))
    tol = step * 0.42  # under half a step, so a pixel can match at most one material
    exact = {tuple(int(x[i:i + 2], 16) for i in (1, 3, 5)): k for k, x in (("Sky", SKY_RGB), ("Ground", GROUND_RGB))}
    counts: Dict[str, int] = {}
    grey = unmatched = 0
    items = list(hues.items())
    for n, px in im.getcolors(tot):
        if px in exact:
            counts[exact[px]] = counts.get(exact[px], 0) + n
            continue
        hd, sat = hue_sat(*px)
        if max(px) - min(px) < 20 or sat < 0.12:
            grey += n
            continue
        g, hv = min(items, key=lambda it: hue_gap(it[1], hd))
        if hue_gap(hv, hd) <= tol:
            counts[g] = counts.get(g, 0) + n
        else:
            unmatched += n
    return {"size": [w, h], "counts": counts, "grey": grey, "unmatched": unmatched, "total": tot, "step": step}


def candidate_guids(res: Dict[str, Any], hues: Dict[str, float], png: Path) -> List[str]:
    """Every Surface whose hue lies near a significant colour cluster of a first pass (a safe superset)."""
    im = Image.open(png).convert("RGB")
    tot = im.size[0] * im.size[1]
    seen = []
    for n, px in im.getcolors(tot):
        if n / tot >= MIN_SHARE and max(px) - min(px) >= 20 and hue_sat(*px)[1] >= 0.12:
            seen.append(hue_sat(*px)[0])
    win = 1.5 * res["step"]
    return [g for g, hv in hues.items() if any(hue_gap(hv, s) <= win for s in seen)]


def material_pass(c: TapirClient, job: Path, log) -> Dict[str, Any]:
    """Per-material clown pass of the open 3D window (open the '- AI-Mat' view first).
    Pass 1 colours every Surface by hue to find which can be in view; pass 2 spreads the hues over just those.
    Surfaces are always restored and checked against a backup, even when a step fails."""
    if Image is None:
        raise RuntimeError("The material pass needs Pillow (pip install pillow).")
    if RESTORE_FILE.exists():
        raise RuntimeError("A previous material pass was not restored. Press “Restore materials” first.")
    job.mkdir(parents=True, exist_ok=True)
    log("Backing up every material (Surface)…")
    backup = backup_surfaces(c)
    names = {b["guid"]: b["name"] for b in backup}
    folders = {b["guid"]: "/".join(b["data"].get("folderPath") or []) for b in backup}
    rec = {"port": c.port, "created": dt.datetime.now().isoformat(timespec="seconds"), "backup": backup}
    (job / "surfaces_backup.json").write_text(json.dumps(backup, indent=1), encoding="utf-8")
    RESTORE_FILE.write_text(json.dumps(rec), encoding="utf-8")
    try:
        hues = spread_hues([b["guid"] for b in backup])
        swap_to_hues(c, backup, hues, log)
        p1 = job / "material_pass1.png"
        size = capture_3d_window(c, p1)
        res = read_hue_pass(p1, hues, names)
        cand = candidate_guids(res, hues, p1)
        log(f"Pass 1: {len(cand)} of {len(backup)} materials can be in view.")
        final = job / "id.png"
        if 0 < len(cand) < len(backup):
            hues = spread_hues(cand)
            swap_to_hues(c, backup, hues, log)
            size = capture_3d_window(c, final)
            res = read_hue_pass(final, hues, names)
        else:
            final.write_bytes(p1.read_bytes())
    finally:
        restore_surfaces(c, backup, log)
        RESTORE_FILE.unlink(missing_ok=True)
    tot = res["total"]
    rows = sorted(((n / tot * 100, g) for g, n in res["counts"].items()), reverse=True)
    legend = []
    import colorsys
    for pct, g in rows:
        if pct < 0.1:
            continue
        if g in ("Sky", "Ground"):
            legend.append({"key": g, "rgb": SKY_RGB if g == "Sky" else GROUND_RGB, "percent": round(pct, 2),
                           "folder": "", "description": "sky" if g == "Sky" else "distant ground beyond the site"})
            continue
        r, gg, b = colorsys.hsv_to_rgb(hues[g] / 360, 1, 1)
        nm = names[g]
        legend.append({"key": nm, "rgb": "#%02X%02X%02X" % (round(r * 255), round(gg * 255), round(b * 255)),
                       "percent": round(pct, 2), "folder": folders[g], "surface_guid": g,
                       "description": material_phrase(nm)})
    out = {"mode": "material", "size": size, "hue_step": round(res["step"], 2),
           "grey_or_edge_percent": round(res["grey"] / tot * 100, 2),
           "unmatched_percent": round(res["unmatched"] / tot * 100, 2), "legend": legend}
    (job / "material_legend.json").write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")
    write_material_sheet(final, legend, job / "material_sheet.png")
    log(f"Material pass: {len(legend)} materials; edges/grey {out['grey_or_edge_percent']} %, "
        f"unmatched {out['unmatched_percent']} %.")
    return out


def material_phrase(name: str) -> str:
    """'Wood - Parquette (custom)' -> 'wood, parquette'; editable in the Legend step."""
    base = name.split("(")[0].strip()
    parts = [x.strip() for x in base.split(" - ") if x.strip()]
    parts = [x for x in parts if not x.replace(" ", "").isdigit()]
    return ", ".join(parts).lower() or name


def write_material_sheet(png: Path, legend: List[Dict[str, Any]], out: Path, title: str = "Material ID pass") -> None:
    if Image is None:  # Pillow not installed: skip the sheet, the job still works
        return
    from PIL import ImageDraw, ImageFont  # type: ignore
    im = Image.open(png).convert("RGB")
    w, h = im.size
    panel, rowh = 520, 32
    sheet = Image.new("RGB", (w + panel, max(h, 110 + rowh * len(legend))), "white")
    sheet.paste(im, (0, 0))
    dr = ImageDraw.Draw(sheet)
    try:
        f, fb = ImageFont.truetype("segoeui.ttf", 15), ImageFont.truetype("segoeuib.ttf", 20)
    except Exception:
        f = fb = ImageFont.load_default()
    dr.text((w + 22, 18), title, font=fb, fill="#1D1D1F")
    dr.text((w + 22, 48), f"{len(legend)} colours · share of image",
            font=f, fill="#6E6E73")
    for i, r in enumerate(legend):
        y = 84 + i * rowh
        dr.rounded_rectangle((w + 22, y, w + 48, y + 26), 7, fill=r["rgb"])
        dr.text((w + 60, y + 3), r["key"][:46], font=f, fill="#1D1D1F")
        dr.text((w + panel - 70, y + 3), f"{r['percent']:4.1f}%", font=f, fill="#6E6E73")
    sheet.save(out)


# ---------------------------------------------------------------------------------------------
# Element group clown pass: element type -> colour family; its biggest in-frame sub-groups
# (library part, building material or composite) get primary / secondary / tertiary shades.
# Only Graphic Override rules change: no element and no Surface is touched, so nothing to restore.
# ---------------------------------------------------------------------------------------------
CLOWN_GROUP = "AI Clown"
CLOWN_COMBINATION = "AI Clown Pass"
OUTLINE_PEN_DEFAULT = 1  # pen of every outline in the clown pass (pen 1 is black in Archicad's default pen sets)
# element type -> family hue (degrees); sky (197) and ground (60) are matched exactly, so they may sit near a family
CLOWN_FAMILIES: Dict[str, float] = {
    "Wall": 0, "Slab": 28, "Roof": 52, "Column": 80, "Beam": 105, "Object": 135, "Lamp": 160,
    "Door": 215, "Window": 240, "CurtainWall": 262, "Stair": 285, "Railing": 305, "Mesh": 325, "Morph": 345,
}
CLOWN_WORDS = {"Wall": "wall", "Slab": "floor / ceiling slab", "Roof": "roof", "Column": "column", "Beam": "beam",
               "Object": "furniture / object", "Lamp": "light fitting", "Door": "door", "Window": "window",
               "CurtainWall": "curtain wall glazing", "Stair": "stair", "Railing": "railing", "Mesh": "terrain",
               "Morph": "custom form"}
# shade: (hue offset, saturation, value). Shading changes brightness, not hue or saturation,
# so shades differ by hue and saturation only.
CLOWN_SHADES = [("primary", (0, 1.0, 1.0)), ("secondary", (10, 1.0, 1.0)), ("tertiary", (0, 0.5, 1.0))]
CLOWN_OTHER = (0, 0.22, 0.85)
CLOWN_GREY = (0.5, 0.5, 0.5)
# built-in property GUIDs of the criteria editor (General Parameters group), as Archicad stores them
_PROP_GROUP = "10EDC72A-FBFB-4E45-B475-264256AF12CD"
_PROP_GUID = {"lib": "B8CFC590-58A3-43CF-A159-1B23BD3E8596", "bm": "B9179DB7-97BC-4985-94DC-06C201F79EF4"}


def _xml_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _property_xml(kind: str, value: Any) -> str:
    variant = (f'<Variant Type="StringVariant"><Status>Normal</Status><Value>{_xml_escape(str(value))}</Value></Variant>'
               if kind == "lib" else
               f'<Variant Type="Property::AttributeIndexValue"><Status>Normal</Status><Value>{int(value)}</Value></Variant>')
    return ('<ClassGuid>58E4905F-AD57-45F5-8D26-0100000F60BF</ClassGuid><PropertyCriterion Mv="6" Sv="0">'
            '<VBEF::ConditionIO Mv="2" Sv="0"><PropertyDefinitionUserId Version="2"><PrimaryId>0</PrimaryId>'
            f'<HasGuidId>true</HasGuidId><Guid>{_PROP_GUID[kind]}</Guid><HasNameId>false</HasNameId><Name/>'
            '<PropertyDefinitionGroupUserId Version="2"><PrimaryId>0</PrimaryId><HasGuidId>true</HasGuidId>'
            f'<Guid>{_PROP_GROUP}</Guid><HasNameId>false</HasNameId><Name/></PropertyDefinitionGroupUserId>'
            '</PropertyDefinitionUserId><CriteriaOperatorEnum>0</CriteriaOperatorEnum>'
            f'<Value>{variant}</Value></VBEF::ConditionIO></PropertyCriterion>')


def clown_inventory(c: TapirClient, log) -> List[Dict[str, Any]]:
    """Every element shown in 3D, grouped by type + sub-group. Returns items (sub-groups and one
    'other' item per type) with their element counts."""
    attrs = {}
    for t in ("BuildingMaterial", "Composite"):
        for a in c.tapir("GetAttributesByType", {"attributeType": t})["attributes"]:
            attrs[a["attributeId"]["guid"]] = (a.get("name", "?"), a.get("index"))
    items: Dict[str, Dict[str, Any]] = {}
    for t in CLOWN_FAMILIES:
        els = c.tapir("GetElementsByCriteria", {"types": [t], "filters": ["IsVisibleIn3D"]}).get("elements") or []
        if not els:
            continue
        items[f"{t}|other"] = {"id": f"{t}|other", "type": t, "kind": "other", "name": "", "count": 0}
        for i in range(0, len(els), 50):
            for d in c.tapir("GetDetailsOfElements", {"elements": els[i:i + 50]}, timeout=180)["detailsOfElements"]:
                dd = d.get("details") or {}
                kind = name = value = None
                if dd.get("libPart", {}).get("name"):
                    kind, name = "lib", dd["libPart"]["name"]
                    value = name
                elif dd.get("buildingMaterialId") and dd["buildingMaterialId"]["guid"] in attrs:
                    kind = "bm"
                    name, value = attrs[dd["buildingMaterialId"]["guid"]]
                elif dd.get("compositeId") and dd["compositeId"]["guid"] in attrs:
                    kind = "comp"
                    name = value = attrs[dd["compositeId"]["guid"]][0]
                key = f"{t}|{kind}|{name}" if kind and value is not None else f"{t}|other"
                if key not in items:
                    items[key] = {"id": key, "type": t, "kind": kind, "name": name, "value": value, "count": 0}
                items[key]["count"] += 1
        log(f"  {t}: {len(els)} elements")
    out = sorted(items.values(), key=lambda x: (list(CLOWN_FAMILIES).index(x["type"]), x["kind"] == "other", -x["count"]))
    log(f"Inventory: {len(out)} groups in {len({x['type'] for x in out})} element types.")
    return out


def _clown_criterion(it: Dict[str, Any]) -> Dict[str, Any]:
    et = {"elementType": it["type"]}
    if it["kind"] == "comp":
        return {"and": [et, {"compositeStructure": it["value"]}]}
    if it["kind"] in ("lib", "bm"):
        return {"and": [et, {"criterionXML": _property_xml(it["kind"], it["value"])}]}
    return et


def _rgb01(rgb: tuple) -> Dict[str, float]:
    return {"red": rgb[0], "green": rgb[1], "blue": rgb[2]}


def hsv01(h: float, s: float, v: float) -> tuple:
    import colorsys
    return colorsys.hsv_to_rgb((h % 360) / 360, s, v)


def clown_apply(c: TapirClient, colours: List[tuple], pen: int, log) -> None:
    """colours: ordered (item, rgb01). Specific sub-groups must come before their type's 'other' rule
    (the upper rule wins). Replaces the rules of the AI Clown group and of the AI Clown Pass combination."""
    groups = c.tapir("GetGraphicOverrideRuleGroups", {})["graphicOverrideRuleGroups"]
    grp = next((g for g in groups if g["name"] == CLOWN_GROUP), None)
    if grp and grp.get("graphicOverrideRuleIds"):
        c.tapir("DeleteGraphicOverrideRules", {"graphicOverrideRuleIds": grp["graphicOverrideRuleIds"]}, timeout=120)
    rules, names = [], []
    for i, (it, rgb) in enumerate(colours):
        nm = f"{i:03d} {it['type']} {it['name'] or 'other'}"[:120]
        names.append(nm)
        rules.append({"name": nm, "ruleGroupName": CLOWN_GROUP, "criterion": _clown_criterion(it),
                      "style": {"surfaceColor": _rgb01(rgb), "surfaceAppliesTo": {"cutSurface": True, "uncutSurface": True},
                                "lineMarkerTextPen": int(pen), "overridePenColorAndThickness": False}})
    check_results(c.tapir("CreateGraphicOverrideRules", {"graphicOverrideRules": rules}, timeout=180),
                  "CreateGraphicOverrideRules")
    got = c.tapir("GetGraphicOverrideRulesByName", {"graphicOverrideRules": [
        {"name": n, "ruleGroupName": CLOWN_GROUP} for n in names]}, timeout=120)["graphicOverrideRules"]
    ids = [{"graphicOverrideRuleId": r["graphicOverrideRuleId"]} for r in got if r.get("graphicOverrideRuleId")]
    combos = c.tapir("GetGraphicOverrideCombinations", {})["graphicOverrideCombinations"]
    combo = next((x for x in combos if x["name"] == CLOWN_COMBINATION), None)
    if combo:
        check_results(c.tapir("ModifyGraphicOverrideCombinations", {"graphicOverrideCombinations": [
            {"graphicOverrideCombinationId": combo["graphicOverrideCombinationId"], "graphicOverrideRuleIds": ids}]}),
            "ModifyGraphicOverrideCombinations")
    else:
        check_results(c.tapir("CreateGraphicOverrideCombinations", {"graphicOverrideCombinations": [
            {"name": CLOWN_COMBINATION, "graphicOverrideRuleIds": ids}]}), "CreateGraphicOverrideCombinations")
    log(f"  {len(ids)} override rules applied.")


def ensure_clown_combination(c: TapirClient, log) -> None:
    combos = c.tapir("GetGraphicOverrideCombinations", {})["graphicOverrideCombinations"]
    if not any(x["name"] == CLOWN_COMBINATION for x in combos):
        clown_apply(c, [({"type": "Wall", "kind": "other", "name": ""}, CLOWN_GREY)], OUTLINE_PEN_DEFAULT, log)
        log(f"Created combination '{CLOWN_COMBINATION}' (filled at capture time).")


def read_final_colours(png: Path, legend_map: Dict[str, Dict[str, Any]]) -> Dict[str, float]:
    """Share (%) of each final colour in the picture. Outlines (dark) and greys are skipped."""
    im = Image.open(png).convert("RGB")
    tot = im.size[0] * im.size[1]
    pal = [(k, tuple(round(x * 255) for x in r["rgb"])) for k, r in legend_map.items()]
    pal += [("Sky", tuple(int(SKY_RGB[i:i + 2], 16) for i in (1, 3, 5))),
            ("Ground", tuple(int(GROUND_RGB[i:i + 2], 16) for i in (1, 3, 5)))]
    exact = {col: k for k, col in pal[-2:]}
    hs = [(k, hue_sat(*col)) for k, col in pal[:-2]]
    out: Dict[str, int] = {}

    def dist(a, b):
        return hue_gap(a[0], b[0]) / 10 + abs(a[1] - b[1]) / 0.25
    for n, px in im.getcolors(tot):
        if px in exact:
            out[exact[px]] = out.get(exact[px], 0) + n
            continue
        if max(px) < 45:  # outlines
            continue
        h = hue_sat(*px)
        if not hs:
            continue
        k, ref = min(hs, key=lambda kv: dist(kv[1], h))
        if dist(ref, h) <= 1.0:
            out[k] = out.get(k, 0) + n
    return {k: v / tot * 100 for k, v in out.items()}


def group_pass(c: TapirClient, job: Path, log, pen: int = OUTLINE_PEN_DEFAULT) -> Dict[str, Any]:
    """Clown pass of the open 3D window (combination “AI Clown Pass” applied to it). Pass 1 gives every group its own hue to find
    what is in frame, pass 2 measures those exactly, the final pass paints type families with
    primary / secondary / tertiary shades for each type's biggest in-frame groups."""
    if Image is None:
        raise RuntimeError("The colour pass needs Pillow: press “Install Pillow (1 click)” on the Connect step.")
    job.mkdir(parents=True, exist_ok=True)
    log("Listing the elements shown in 3D…")
    items = clown_inventory(c, log)
    by_id = {it["id"]: it for it in items}
    names = {it["id"]: it["id"] for it in items}

    def spread(ids: List[str], png: Path):
        hues = spread_hues(ids)
        order = [by_id[i] for i in ids if by_id[i]["kind"] != "other"] + [by_id[i] for i in ids if by_id[i]["kind"] == "other"]
        rest = [it for it in items if it["id"] not in hues]
        rest = [it for it in rest if it["kind"] != "other"] + [it for it in rest if it["kind"] == "other"]
        cols = [(it, hsv01(hues[it["id"]], 1, 1)) for it in order]
        cols = [x for x in cols if x[0]["kind"] != "other"] + [(it, CLOWN_GREY) for it in rest if it["kind"] != "other"] + \
               [x for x in cols if x[0]["kind"] == "other"] + [(it, CLOWN_GREY) for it in rest if it["kind"] == "other"]
        clown_apply(c, cols, pen, log)
        capture_3d_window(c, png)
        return hues, read_hue_pass(png, hues, names)

    log("Pass 1: one colour per group…")
    ids = [it["id"] for it in items]
    hues, res = spread(ids, job / "group_pass1.png")
    cand = candidate_guids(res, hues, job / "group_pass1.png")
    log(f"Pass 1: {len(cand)} of {len(ids)} groups can be in frame.")
    if 0 < len(cand) < len(ids):
        log("Pass 2: measuring the groups in frame…")
        hues, res = spread(cand, job / "group_pass2.png")
    tot = res["total"]
    share = {k: n / tot * 100 for k, n in res["counts"].items()}
    # final: per type, the three biggest in-frame groups get the family shades; the rest of the type is 'other'
    final: List[tuple] = []
    legend_map: Dict[str, Dict[str, Any]] = {}
    others: List[tuple] = []
    for t, fam in CLOWN_FAMILIES.items():
        groups = [it for it in items if it["type"] == t]
        if not groups:
            continue
        ranked = sorted((it for it in groups if it["kind"] != "other" and share.get(it["id"], 0) >= 0.1),
                        key=lambda it: -share.get(it["id"], 0))[:len(CLOWN_SHADES)]
        for (shade, (dh, s, v)), it in zip(CLOWN_SHADES, ranked):
            rgb = hsv01(fam + dh, s, v)
            final.append((it, rgb))
            legend_map[it["id"]] = {"type": t, "shade": shade, "name": it["name"], "rgb": rgb,
                                    "percent": share.get(it["id"], 0), "count": it["count"]}
        dh, s, v = CLOWN_OTHER
        rgb = hsv01(fam + dh, s, v)
        other_it = by_id[f"{t}|other"]
        others.append((other_it, rgb))
        rest = sum(share.get(it["id"], 0) for it in groups if it["id"] not in legend_map)
        if rest >= 0.1:
            names_rest = sorted({it["name"] for it in groups if it["id"] not in legend_map and it["name"]
                                 and share.get(it["id"], 0) >= 0.05}, key=lambda n: -max(
                share.get(x["id"], 0) for x in groups if x["name"] == n))
            legend_map[other_it["id"]] = {"type": t, "shade": "other", "name": ", ".join(names_rest[:4]),
                                          "rgb": rgb, "percent": rest, "count": 0}
    log("Final pass: colour families…")
    clown_apply(c, final + others, pen, log)
    final_png = job / "id.png"
    size = capture_3d_window(c, final_png)
    # the legend counts the final picture itself: flat colours, matched to the nearest final colour
    final_share = read_final_colours(final_png, legend_map)
    for k in list(legend_map):
        if final_share.get(k, 0) < 0.1:
            del legend_map[k]
        else:
            legend_map[k]["percent"] = final_share[k]
    share.update({g: final_share.get(g, 0) for g in ("Sky", "Ground")})
    legend = []
    for g in ("Sky", "Ground"):
        if share.get(g, 0) >= 0.1:
            legend.append({"key": g, "rgb": SKY_RGB if g == "Sky" else GROUND_RGB, "percent": round(share[g], 2),
                           "description": "sky" if g == "Sky" else "distant ground beyond the site"})
    for k, r in sorted(legend_map.items(), key=lambda kv: -kv[1]["percent"]):
        word = CLOWN_WORDS.get(r["type"], r["type"].lower())
        if r["shade"] == "other":
            key = f"{r['type']} (other)"
            desc = f"{word}s" + (f": {r['name']}" if r["name"] else "")
        else:
            key = f"{r['type']}: {r['name']}"
            desc = f"{word}: {material_phrase(r['name']) if by_id[k]['kind'] != 'lib' else r['name'].lower()}"
        legend.append({"key": key, "rgb": "#%02X%02X%02X" % tuple(round(x * 255) for x in r["rgb"]),
                       "percent": round(r["percent"], 2), "shade": r["shade"], "description": desc})
    legend.sort(key=lambda r: -r["percent"])
    out = {"mode": "group", "size": size, "groups_total": len(items), "groups_in_frame": len(cand),
           "outline_pen": pen, "unmatched_percent": round(res["unmatched"] / tot * 100, 2), "legend": legend}
    (job / "group_legend.json").write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")
    write_material_sheet(final_png, legend, job / "group_sheet.png", "Element group ID pass")
    log(f"Group pass: {len(legend)} legend rows; unmatched {out['unmatched_percent']} %.")
    return out


SETTINGS = Path.home() / ".tapir_ai_render_studio.json"


def load_settings() -> Dict[str, Any]:
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_settings(cfg: Dict[str, Any]) -> None:
    SETTINGS.write_text(json.dumps(cfg, indent=1), encoding="utf-8")


def compile_prompt(preset: Dict[str, Any], legend: List[Dict[str, Any]], send_id_pass: bool,
                   lock_camera: bool = True) -> str:
    lines = [preset["task"], ""]
    if lock_camera:
        lines += [CAMERA_LOCK, ""]
    if send_id_pass:
        lines.append("Image 2 is a colour ID map of the same camera, pixel-aligned. Colours mean:")
        lines += [f"- {r['rgb']}: {r['description']}" for r in legend if r.get("use", True)]
    elif any(r.get("use", True) and r["key"] not in ("Sky", "Ground") for r in legend):
        if any("percent" in r for r in legend):  # material mode: say where each one is in the Legend step
            lines.append("Materials visible in the image, from the BIM model:")
        else:
            lines.append("Materials, taken from the BIM model per element type:")
        lines += [f"- {r['description']}." for r in legend if r.get("use", True) and r["key"] not in ("Sky", "Ground")]
    for k, label in (("style", "Style"), ("photo", "Photo look" if lock_camera else "Camera"), ("add", "Also")):
        if preset.get(k, "").strip():
            lines += ["", f"{label}: {preset[k].strip()}"]
    if preset.get("avoid", "").strip():
        lines += ["", "Avoid: " + preset["avoid"].strip()]
    import re
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() + "\n"


# --------------------------------------------------------------------------------------------- UI
# ---- theme (Apple-like light)
import tkinter.font as tkfont

C = {
    "bg": "#F5F5F7", "side": "#ECECEF", "card": "#FFFFFF", "line": "#E3E3E8", "field": "#F2F2F5",
    "text": "#1D1D1F", "muted": "#6E6E73", "faint": "#A1A1A6",
    "blue": "#0071E3", "blue_h": "#0077ED", "blue_soft": "#E8F1FD",
    "green": "#34C759", "orange": "#FF9F0A", "red": "#FF3B30",
}
FAMILY = "Segoe UI Variable Display"


def F(size: int, weight: str = "normal") -> tuple:
    return (FAMILY, size, weight)


def squircle(cv: tk.Canvas, x1: float, y1: float, x2: float, y2: float, r: float, **kw) -> int:
    """Smooth rounded rectangle (squircle-like corners) as one smoothed polygon."""
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    k = r * 0.45  # extra control points give the continuous-curvature Apple look
    pts = [x1 + r, y1, x2 - r, y1, x2 - k, y1, x2, y1 + k, x2, y1 + r,
           x2, y2 - r, x2, y2 - k, x2 - k, y2, x2 - r, y2,
           x1 + r, y2, x1 + k, y2, x1, y2 - k, x1, y2 - r,
           x1, y1 + r, x1, y1 + k, x1 + k, y1]
    return cv.create_polygon(pts, smooth=True, splinesteps=24, **kw)


class Card(tk.Canvas):
    """White rounded card; put children into .body. Height follows content."""

    def __init__(self, parent, pad: int = 20, radius: int = 18, fill: str = C["card"], bg: str = C["bg"]) -> None:
        super().__init__(parent, bg=bg, highlightthickness=0, height=40)
        self.pad, self.radius, self.fill = pad, radius, fill
        self.body = tk.Frame(self, bg=fill)
        self._win = self.create_window(pad, pad, window=self.body, anchor="nw")
        self.bind("<Configure>", self._redraw)
        self.body.bind("<Configure>", self._fit)

    def _fit(self, _e=None) -> None:
        h = self.body.winfo_reqheight() + 2 * self.pad
        if int(self.cget("height")) != h:
            self.configure(height=h)

    def _redraw(self, e) -> None:
        self.after_idle(self._fit)  # pages built while hidden never got a body <Configure>
        self.delete("shape")
        squircle(self, 1, 1, e.width - 1, e.height - 1, self.radius, fill=self.fill, outline=C["line"], tags="shape")
        self.tag_lower("shape")
        self.itemconfigure(self._win, width=max(10, e.width - 2 * self.pad))


class Pill(tk.Canvas):
    """Rounded pill button. kind: primary | secondary."""

    def __init__(self, parent, text: str, command, kind: str = "primary", bg: str = C["card"], small: bool = False) -> None:
        self.font = tkfont.Font(family=FAMILY, size=10 if small else 11, weight="bold" if kind == "primary" else "normal")
        self.small = small
        w = self.font.measure(text) + (28 if small else 40)
        h = 30 if small else 44  # 44 px click target for full-size buttons
        super().__init__(parent, width=w, height=h, bg=bg, highlightthickness=0, cursor="hand2", takefocus=1)
        self.kind, self.text, self.command, self.w, self.h = kind, text, command, w, h
        self.enabled, self._hover, self._focus = True, False, False
        self._draw()
        self.bind("<Enter>", lambda _e: self._set(hover=True))
        self.bind("<Leave>", lambda _e: self._set(hover=False))
        self.bind("<FocusIn>", lambda _e: self._set(focus=True))
        self.bind("<FocusOut>", lambda _e: self._set(focus=False))
        self.bind("<Button-1>", lambda _e: self._fire())
        self.bind("<Return>", lambda _e: self._fire())
        self.bind("<space>", lambda _e: self._fire())

    def _fire(self) -> None:
        if self.enabled:
            self.command()

    def _set(self, hover: Optional[bool] = None, focus: Optional[bool] = None) -> None:
        if hover is not None:
            self._hover = hover
        if focus is not None:
            self._focus = focus
        self._draw()

    def set_text(self, text: str, command=None) -> None:
        self.text = text
        if command:
            self.command = command
        self.w = self.font.measure(text) + (28 if self.small else 40)
        self.configure(width=self.w)
        self._draw()

    def _draw(self, _hover: bool = False) -> None:
        self.delete("all")
        hover = self._hover and self.enabled
        if self.kind == "primary":
            fill = C["faint"] if not self.enabled else (C["blue_h"] if hover else C["blue"])
            fg = "#FFFFFF"
        else:
            fill, fg = ("#E8E8ED" if hover else C["field"]), C["blue"]
        if self._focus:  # visible keyboard focus ring
            squircle(self, 0, 0, self.w, self.h, self.h / 2, fill="", outline=C["blue"], width=2)
        squircle(self, 3, 3, self.w - 3, self.h - 3, (self.h - 6) / 2, fill=fill, outline="")
        self.create_text(self.w / 2, self.h / 2, text=self.text, fill=fg, font=self.font)


class Busy(tk.Frame):
    """Loading bar: rounded track, sliding blue segment, title + live detail; turns green/red when done."""

    def __init__(self, parent) -> None:
        super().__init__(parent, bg=C["bg"], height=40)
        self.active, self._x, self._job = False, 0.0, None
        top = tk.Frame(self, bg=C["bg"])
        top.pack(fill="x")
        self.title = label(top, "Ready", 9, "bold", color=C["faint"], bg=C["bg"])
        self.title.pack(side="left")
        self.info = label(top, "", 9, color=C["muted"], bg=C["bg"])
        self.info.pack(side="left", padx=8, fill="x", expand=True)
        self.cv = tk.Canvas(self, height=6, bg=C["bg"], highlightthickness=0)
        self.cv.pack(fill="x", pady=(4, 0))
        self.cv.bind("<Configure>", lambda _e: self._paint())

    def start(self, title: str) -> None:
        self.active = True
        self.title.config(text=title, fg=C["blue"])
        self.info.config(text="")
        self._tick()

    def detail(self, text: str) -> None:
        self.info.config(text=text[:140])

    def stop(self, ok: bool = True) -> None:
        self.active = False
        if self._job:
            self.after_cancel(self._job)
            self._job = None
        self.title.config(text="Done" if ok else "Failed", fg=C["green"] if ok else C["red"])
        self._paint(full=C["green"] if ok else C["red"])

    def _tick(self) -> None:
        self._x = (self._x + 0.018) % 1.35
        self._paint()
        self._job = self.after(16, self._tick)

    def _paint(self, full: Optional[str] = None) -> None:
        cv = self.cv
        cv.delete("all")
        w = max(cv.winfo_width(), 10)
        squircle(cv, 0, 0, w, 6, 3, fill="#E5E5EA", outline="")
        if full:
            squircle(cv, 0, 0, w, 6, 3, fill=full, outline="")
        elif self.active:
            seg = w * 0.28
            x1 = -seg + self._x * w
            squircle(cv, max(0, x1), 0, min(w, x1 + seg), 6, 3, fill=C["blue"], outline="")


def field(parent, height: int = 3, mono: bool = False, bg: str = C["card"]) -> tuple:
    """Rounded text field: returns (container, text widget)."""
    box = Card(parent, pad=10, radius=12, fill=C["field"], bg=bg)
    box.itemconfigure(box._win)
    t = tk.Text(box.body, height=height, wrap="word", bg=C["field"], fg=C["text"], relief="flat", bd=0,
                highlightthickness=0, insertbackground=C["blue"], selectbackground=C["blue_soft"],
                font=("Cascadia Mono", 10) if mono else F(10))
    t.pack(fill="both", expand=True)
    return box, t


def label(parent, text: str, size: int = 10, weight: str = "normal", color: str = C["text"], bg: str = C["card"], **kw) -> tk.Label:
    return tk.Label(parent, text=text, font=F(size, weight), fg=color, bg=bg, anchor="w", justify="left", **kw)


STEPS = [  # key, number, rail title, heading, one-line help
    ("start", "1", "Connect", "Connect Archicad and Flow", "Archicad must be open with Tapir; Flow is used in your browser."),
    ("setup", "2", "View", "Choose the view to render", "Pick a saved 3D view and how to colour-code it."),
    ("capture", "3", "Capture", "Take the two pictures", "A shaded picture to render and a colour-coded one that says what is what."),
    ("legend", "4", "Legend", "Check what each colour is", "One line per material. Fix any wording; the % is its share of the picture."),
    ("prompt", "5", "Render", "Write the instruction for Flow", "Set the mood, the model and the number of images."),
    ("results", "6", "Results", "Pick the best image", "Bring Flow's images in, compare them, keep the best at full resolution."),
]
RAIL_W = 176


class App(tk.Tk):
    def __init__(self, port: int) -> None:
        super().__init__()
        self.title("Archicad Render Helper v0.8.2")
        self.geometry("1260x820")
        self.minsize(1100, 720)
        self.configure(bg=C["bg"])
        self.client = TapirClient(port)
        self.views: List[Dict[str, Any]] = []
        self.preset: Dict[str, Any] = dict(DEFAULT_PRESET)
        self.materials: Dict[str, List[Dict[str, Any]]] = {}
        self.legend: List[Dict[str, Any]] = []
        self.job_dir: Optional[Path] = None
        self.captures: Dict[str, Dict[str, int]] = {}
        self._thumbs: Dict[str, tk.PhotoImage] = {}
        self.step_state = {k: "todo" for k, *_ in STEPS}
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure("Mac.TCombobox", fieldbackground=C["field"], background=C["field"], foreground=C["text"],
                    arrowcolor=C["blue"], bordercolor=C["field"], lightcolor=C["field"], darkcolor=C["field"], padding=8)
        s.map("Mac.TCombobox", fieldbackground=[("readonly", C["field"])], selectbackground=[("readonly", C["field"])],
              selectforeground=[("readonly", C["text"])])
        s.configure("Vertical.TScrollbar", background=C["bg"], troughcolor=C["card"], bordercolor=C["card"],
                    arrowcolor=C["faint"], lightcolor=C["bg"], darkcolor=C["bg"])
        self.option_add("*TCombobox*Listbox.font", F(10))
        self.option_add("*TCombobox*Listbox.selectBackground", C["blue"])
        self._build()
        self.show_step("start")
        self.after(200, lambda: self.run_bg(self.connect, "Connecting to Archicad"))

    # ------------------------------------------------------------------ layout
    def _build(self) -> None:
        # ---- top bar: title + where you are + status pills
        top = tk.Frame(self, bg=C["card"], height=52)
        top.pack(side="top", fill="x")
        top.pack_propagate(False)
        tk.Frame(self, bg=C["line"], height=1).pack(side="top", fill="x")
        label(top, "AI Render Studio", 12, "bold").pack(side="left", padx=(20, 8))
        self.crumb = label(top, "", 10, color=C["muted"])
        self.crumb.pack(side="left")
        self.flow_pill = self._status_pill(top, "Flow")
        self.flow_pill.pack(side="right", padx=(6, 20))
        self.ac_pill = self._status_pill(top, "Archicad")
        self.ac_pill.pack(side="right")
        self.ac_pill.bind("<Button-1>", lambda _e: self.run_bg(self.connect, "Connecting to Archicad"))

        # ---- bottom bar: step counter, Back, one primary action
        bottom = tk.Frame(self, bg=C["card"], height=68)
        bottom.pack(side="bottom", fill="x")
        bottom.pack_propagate(False)
        tk.Frame(self, bg=C["line"], height=1).pack(side="bottom", fill="x")
        self.step_lbl = label(bottom, "", 10, color=C["muted"])
        self.step_lbl.pack(side="left", padx=20)
        self.primary = Pill(bottom, "Continue", lambda: None)
        self.primary.pack(side="right", padx=(8, 20), pady=12)
        self.back_btn = Pill(bottom, "Back", self.go_back, kind="secondary")
        self.back_btn.pack(side="right", pady=12)

        # ---- left rail: numbered steps
        side = tk.Frame(self, bg=C["side"], width=RAIL_W)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        tk.Frame(side, bg=C["side"], height=14).pack()
        self.nav: Dict[str, tk.Canvas] = {}
        for key, *_ in STEPS:
            cv = tk.Canvas(side, height=44, bg=C["side"], highlightthickness=0, cursor="hand2", takefocus=1)
            cv.pack(fill="x", padx=8, pady=2)
            cv.bind("<Button-1>", lambda _e, k=key: self.show_step(k))
            cv.bind("<Return>", lambda _e, k=key: self.show_step(k))
            cv.bind("<FocusIn>", lambda _e: self.paint_nav())
            cv.bind("<FocusOut>", lambda _e: self.paint_nav())
            cv.bind("<Configure>", lambda _e: self.paint_nav())
            self.nav[key] = cv
        # hidden connection labels kept for set_conn (the pill shows the state)
        self.conn_dot = tk.Canvas(side, width=1, height=1, bg=C["side"], highlightthickness=0)
        self.conn_lbl = label(side, "", 8, color=C["muted"], bg=C["side"], wraplength=RAIL_W - 24)
        self.conn_lbl.pack(side="bottom", fill="x", padx=12, pady=12)

        main = tk.Frame(self, bg=C["bg"])
        main.pack(side="left", fill="both", expand=True, padx=28, pady=(20, 0))
        self.h1 = label(main, "", 18, "bold", bg=C["bg"])
        self.h1.pack(anchor="w")
        self.h1sub = label(main, "", 10, color=C["muted"], bg=C["bg"])
        self.h1sub.pack(anchor="w", pady=(2, 8))
        self.busy = Busy(main)
        self.busy.pack(fill="x", pady=(0, 12))
        self.stack = tk.Frame(main, bg=C["bg"])
        self.stack.pack(fill="both", expand=True)
        self.pages = {k: tk.Frame(self.stack, bg=C["bg"]) for k, *_ in STEPS}
        self._page_start(self.pages["start"])
        self._page_setup(self.pages["setup"])
        self._page_capture(self.pages["capture"])
        self._page_legend(self.pages["legend"])
        self._page_prompt(self.pages["prompt"])
        self._page_results(self.pages["results"])
        self._set_mode(self.mode.get())  # capture card text follows the saved mode
        self.toast = label(main, "", 9, color=C["muted"], bg=C["bg"])
        self.toast.pack(fill="x", pady=(10, 16))

    def _page_start(self, p: tk.Frame) -> None:
        cfg = load_settings()
        if Image is None:
            self.pil_bar = Card(p)
            self.pil_bar.pack(fill="x", pady=(0, 16))
            pb = tk.Frame(self.pil_bar.body, bg=C["card"])
            pb.pack(fill="x")
            label(pb, "Pillow is missing — the colour-coded picture and image previews need it.", 10, "bold",
                  color=C["orange"]).pack(side="left")
            Pill(pb, "Install Pillow (1 click)", self.offer_pillow, small=True).pack(side="right")
        row = tk.Frame(p, bg=C["bg"])
        row.pack(fill="x")
        row.columnconfigure(0, weight=1, uniform="s")
        row.columnconfigure(1, weight=1, uniform="s")
        flow = Card(row)
        flow.grid(row=0, column=0, sticky="nsew", padx=(0, 16))
        b = flow.body
        label(b, "1 · Connect Google Flow", 13, "bold").pack(anchor="w")
        label(b, "Flow makes the final picture. Press Connect Flow once: a Chrome window opens, you sign in to "
                 "Flow with your Google account, then the app renders in the background and shows the results here.",
              9, color=C["muted"],
              wraplength=370).pack(anchor="w", pady=(2, 12))
        st = tk.Frame(b, bg=C["card"])
        st.pack(fill="x", pady=(0, 12))
        self.flow_dot = tk.Canvas(st, width=10, height=10, bg=C["card"], highlightthickness=0)
        self.flow_dot.pack(side="left", padx=(0, 8))
        self.flow_lbl = label(st, "Not checked yet", 10, color=C["muted"])
        self.flow_lbl.pack(side="left")
        r = tk.Frame(b, bg=C["card"])
        r.pack(fill="x")
        Pill(r, "Connect Flow (one time)", self.connect_flow).pack(side="left")
        Pill(r, "Check connection", lambda: self.run_bg(self.check_flow, "Checking Google Flow"),
             kind="secondary").pack(side="left", padx=8)
        self.flow_ok = tk.BooleanVar(value=bool(cfg.get("flow_signed_in")))
        tk.Checkbutton(b, text="I'm signed in to Flow in my browser", variable=self.flow_ok, command=self._flow_flag,
                       bg=C["card"], fg=C["text"], selectcolor=C["card"], activebackground=C["card"], font=F(10),
                       bd=0, highlightthickness=0).pack(anchor="w", pady=(12, 0))
        label(b, "Tip: make a new Flow project just for renders, so other work never mixes in.", 9,
              color=C["faint"], wraplength=370).pack(anchor="w", pady=(6, 0))

        ac = Card(row)
        ac.grid(row=0, column=1, sticky="nsew")
        b = ac.body
        label(b, "2 · Check Archicad", 13, "bold").pack(anchor="w")
        label(b, "Archicad must be open with your project and the Tapir add-on loaded. The dot at the bottom "
                 "left turns green when the app finds it.", 9, color=C["muted"], wraplength=370).pack(anchor="w", pady=(2, 12))
        Pill(b, "Find Archicad again", lambda: self.run_bg(self.connect, "Connecting to Archicad"),
             kind="secondary").pack(anchor="w")

        how = Card(p)
        how.pack(fill="x", pady=16)
        b = how.body
        label(b, "How it works — first time", 13, "bold").pack(anchor="w", pady=(0, 10))
        for num, title, text in (
                ("1", "Setup", "Pick a saved 3D view. “Prepare” adds one override combination, no views."),
                ("2", "Capture", "Open that view in Archicad and press Capture both: a shaded picture and a colour-coded one."),
                ("3", "Legend", "The app reads your materials and writes one sentence per colour. Fix any wording."),
                ("4", "Prompt", "Set the mood, keep the camera locked, Build, Save job, Copy, then paste into Flow with base.png."),
                ("✓", "Result", "Save Flow's picture into the job's out folder. Same job folder = full record of what you sent.")):
            r = tk.Frame(b, bg=C["card"])
            r.pack(fill="x", pady=4)
            cv = tk.Canvas(r, width=26, height=26, bg=C["card"], highlightthickness=0)
            cv.create_oval(1, 1, 25, 25, fill=C["blue_soft"], outline="")
            cv.create_text(13, 13, text=num, font=F(10, "bold"), fill=C["blue"])
            cv.pack(side="left")
            label(r, title, 10, "bold", width=9).pack(side="left", padx=(10, 0))
            label(r, text, 10, color=C["muted"]).pack(side="left")
        self.after(300, self._paint_flow)

    def _flow_flag(self) -> None:
        cfg = load_settings()
        cfg["flow_signed_in"] = self.flow_ok.get()
        save_settings(cfg)
        self._paint_flow()
        if self.flow_ok.get():
            self.mark("start")

    def _paint_flow(self, reach: Optional[bool] = None) -> None:
        if reach is not None:
            self._flow_reach = reach
        reach = getattr(self, "_flow_reach", None)
        signed = bool(load_settings().get("flow_auto"))
        if reach is False:
            col, txt = C["red"], "Can't reach Flow — check internet"
        elif signed:
            col, txt = C["green"], "Connected — renders run in the background"
        else:
            col, txt = C["orange"], "Not connected yet — press Connect Flow (or just Render in Flow)"
        self.flow_dot.delete("all")
        self.flow_dot.create_oval(0, 0, 10, 10, fill=col, outline="")
        self.flow_lbl.config(text=txt, fg=C["text"] if col == C["green"] else C["muted"])
        self.set_pill(self.flow_pill, True if signed else (False if reach is False else None),
                      "connected" if signed else ("offline" if reach is False else "not connected"))
        if signed:
            self.mark("start")

    def check_flow(self) -> None:
        self.log("Contacting labs.google …")
        try:
            req = urllib.request.Request(FLOW_URL, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                ok = r.status < 500
        except urllib.error.HTTPError as e:
            ok = e.code < 500
        except Exception:
            ok = False
        self.after(0, lambda: self._paint_flow(ok))
        self.log("Flow is reachable." if ok else "Flow could not be reached.")
        if not ok:
            raise RuntimeError("Google Flow could not be reached. Check your internet connection.")

    def _page_setup(self, p: tk.Frame) -> None:
        card = Card(p)
        card.pack(fill="x")
        b = card.body
        label(b, "Camera to render", 13, "bold").pack(anchor="w")
        label(b, "Any saved 3D view (perspective or axonometric). It stays untouched.", 10, color=C["muted"]).pack(anchor="w", pady=(2, 12))
        self.view_var = tk.StringVar()
        self.view_box = ttk.Combobox(b, textvariable=self.view_var, state="readonly", style="Mac.TCombobox", font=F(11))
        self.view_box.pack(fill="x", pady=(0, 14))
        self.view_var.trace_add("write", lambda *_a: self._paint_crumb())
        label(b, "Colour-code by", 10, "bold").pack(anchor="w")
        saved = load_settings().get("mode", "group")
        self.mode = tk.StringVar(value="group" if saved == "type" else saved)
        mrow = tk.Frame(b, bg=C["card"])
        mrow.pack(anchor="w", pady=(6, 16))
        self.mode_btns: Dict[str, tk.Canvas] = {}
        for key, txt, tip in (("raw", "No colour pass", "raw 3D view only · seconds"),
                              ("group", "Element group", "type + sub-group shades · ~30 s"),
                              ("material", "Material (experimental)", "Archicad busy ~25 min")):
            fnt = tkfont.Font(family=FAMILY, size=10, weight="bold")
            w = max(fnt.measure(txt), tkfont.Font(family=FAMILY, size=9).measure(tip)) + 36
            cv = tk.Canvas(mrow, width=w, height=50, bg=C["card"], highlightthickness=0, cursor="hand2")
            cv.pack(side="left", padx=(0, 8))
            cv.bind("<Button-1>", lambda _e, k=key: self._set_mode(k))
            cv._meta = (txt, tip, w)
            self.mode_btns[key] = cv
        self._set_mode(self.mode.get())

        info = Card(p)
        info.pack(fill="x", pady=16)
        b = info.body
        label(b, "What “Prepare” adds to your project", 13, "bold").pack(anchor="w", pady=(0, 10))
        label(b, "Element group mode (default)", 10, "bold", color=C["blue"]).pack(anchor="w", pady=(0, 4))
        for k, v in (("Highlight rules", f"Graphic Override group “{CLOWN_GROUP}” + combination “{CLOWN_COMBINATION}”, "
                                         "rewritten at every capture"),
                     ("Colours", "one colour family per element type; its 3 biggest groups in frame get "
                                 "primary / secondary / tertiary shades, the rest a grey-tinted shade"),
                     ("Outlines", "every outline drawn with one pen (setting “outline_pen”, default pen 1)"),
                     ("Model", "no element and no material is changed")):
            r = tk.Frame(b, bg=C["card"])
            r.pack(fill="x", pady=3)
            label(r, k, 10, "bold", width=18).pack(side="left")
            label(r, v, 10, color=C["muted"]).pack(side="left")
        label(b, "Shared by all colour modes", 10, "bold", color=C["blue"]).pack(anchor="w", pady=(10, 4))
        for k, v in (("3D styles", f"“{STYLE_BASE}” with sun shadows · “{STYLE_ID}” with coloured sky and ground"),
                     ("Views", "none added: your own saved view is captured, then put back as it was")):
            r = tk.Frame(b, bg=C["card"])
            r.pack(fill="x", pady=3)
            label(r, k, 10, "bold", width=18).pack(side="left")
            label(r, v, 10, color=C["muted"]).pack(side="left")
        label(b, "Material mode", 10, "bold", color=C["blue"]).pack(anchor="w", pady=(10, 4))
        r = tk.Frame(b, bg=C["card"])
        r.pack(fill="x", pady=3)
        label(r, "Adds", 10, "bold", width=18).pack(side="left")
        label(r, "3D style “AI-Mat” and the view “<view> - AI-Mat”. Materials are coloured only while "
                 "capturing, then put back exactly.", 10, color=C["muted"]).pack(side="left")
        label(b, "Run it again any time: existing items are reused, never duplicated.", 9, color=C["faint"]).pack(anchor="w", pady=(10, 12))
        chips = tk.Frame(b, bg=C["card"])
        chips.pack(anchor="w")
        for name, v in list(ID_TYPES.items()) + [("Sky", {"rgb": SKY_RGB}), ("Ground", {"rgb": GROUND_RGB})]:
            fnt = tkfont.Font(family=FAMILY, size=9)
            w = fnt.measure(name) + 34
            cv = tk.Canvas(chips, width=w, height=26, bg=C["card"], highlightthickness=0)
            squircle(cv, 1, 1, w - 1, 25, 12, fill=C["field"], outline="")
            cv.create_oval(8, 8, 18, 18, fill=v["rgb"], outline="")
            cv.create_text(23, 13, text=name, anchor="w", font=fnt, fill=C["text"])
            cv.pack(side="left", padx=(0, 6))

    def _set_mode(self, key: str) -> None:
        self.mode.set(key)
        save_settings({**load_settings(), "mode": key})
        for k, cv in self.mode_btns.items():
            txt, tip, w = cv._meta
            on = k == key
            cv.delete("all")
            squircle(cv, 1, 1, w - 1, 49, 12, fill=C["blue_soft"] if on else C["field"],
                     outline=C["blue"] if on else "")
            cv.create_text(16, 17, text=txt, anchor="w", font=F(10, "bold"), fill=C["blue"] if on else C["text"])
            cv.create_text(16, 35, text=tip, anchor="w", font=F(9), fill=C["muted"])
        if getattr(self, "current", "") == "capture":
            self.primary.set_text(*self.primary_action("capture"))
        if hasattr(self, "cap_cards"):
            raw = key == "raw"
            if raw:
                self.cap_cards["id"].grid_remove()
            else:
                self.cap_cards["id"].grid()
            self.base_title.config(text="3D picture" if raw else "Shaded picture")
            self.base_sub.config(text=("Open any 3D view or saved view as you want it rendered, then press Capture. "
                                       "Nothing in the project is changed." if raw else
                                       "Open your saved view in Archicad, then press Capture both."))
        if hasattr(self, "cap_title"):
            mat = key == "material"
            self.cap_title.config(text="Material picture" if mat else "Colour-coded picture")
            self.cap_sub.config(text=("Open  “… - AI-Mat”, then press Capture. Every material is coloured, "
                                      "captured, then put back exactly." if mat else
                                      "Made right after the shaded one on the same window: the app applies its colours, "
                                      "finds the groups in frame (3 quick passes, ~30 s), then puts your view back."))

    def _page_capture(self, p: tk.Frame) -> None:
        bar = tk.Frame(p, bg=C["bg"])
        bar.pack(fill="x")
        Pill(bar, "Choose job folder…", self.pick_job, kind="secondary", bg=C["bg"], small=True).pack(side="left")
        self.job_lbl = label(bar, "A new folder is made for every job in Documents › AI Render Jobs", 9, color=C["muted"], bg=C["bg"])
        self.job_lbl.pack(side="left", padx=12)
        self.cap_hint = label(p, "Do step 2 (View) first.", 10, color=C["orange"], bg=C["bg"])
        self.cap_hint.pack(fill="x", pady=12)
        cards = tk.Frame(p, bg=C["bg"])
        cards.pack(fill="both", expand=True)
        self.prev: Dict[str, tk.Label] = {}
        self.prev_meta: Dict[str, tk.Label] = {}
        for i, (kind, title, sub) in enumerate((("base", "Shaded picture", "Open your saved view in Archicad, then press Capture both."),
                                                ("id", "Colour-coded picture", "Made automatically on the same window."))):
            cd = Card(cards)
            cd.grid(row=0, column=i, sticky="new", padx=(0, 16) if i == 0 else 0)
            cards.columnconfigure(i, weight=1, uniform="cap")
            b = cd.body
            t_lbl = label(b, title, 13, "bold")
            t_lbl.pack(anchor="w")
            s_lbl = label(b, sub, 9, color=C["muted"], wraplength=430)
            s_lbl.pack(anchor="w", pady=(2, 12))
            if kind == "id":
                self.cap_title, self.cap_sub = t_lbl, s_lbl
            else:
                self.base_title, self.base_sub = t_lbl, s_lbl
            self.cap_cards = getattr(self, "cap_cards", {})
            self.cap_cards[kind] = cd
            img = tk.Label(b, text="No picture yet", font=F(10), fg=C["faint"], bg=C["field"], height=13)
            img.pack(fill="x", pady=(0, 12))
            self.prev[kind] = img
            r = tk.Frame(b, bg=C["card"])
            r.pack(fill="x")
            Pill(r, "Capture this one only", lambda k=kind: self._capture_click(k), kind="secondary",
                 small=True).pack(side="left")
            meta = label(r, "", 9, color=C["muted"])
            meta.pack(side="left", padx=12)
            self.prev_meta[kind] = meta

    def _capture_click(self, kind: str) -> None:
        if kind == "id" and self.mode.get() == "material":
            if getattr(self, "is_teamwork", False):
                messagebox.showwarning("Material pass", "Material mode changes every Surface for a while, which a "
                                       "Teamwork project shares with others. Use Element type mode here.")
                return
            if not messagebox.askokcancel("Material pass", (
                    "The app will:\n\n1. back up every material,\n2. colour them flat (two passes),\n"
                    "3. capture the picture,\n4. put every material back and check it.\n\n"
                    "Archicad will not respond for about 10–20 minutes. Don't close it.\n"
                    "The “- AI-Mat” view must be open in the 3D window.")):
                return
            self.run_bg(lambda: self.capture(kind), "Material pass")
        elif kind == "id" and self.mode.get() == "group":
            if not self.offer_pillow():
                return
            self.run_bg(self._clown_on_window, "Element group pass (about 30 s)")
        else:
            self.run_bg(lambda: self.capture(kind), f"Capturing the {kind} picture")

    def restore_now(self) -> None:
        rec = json.loads(RESTORE_FILE.read_text(encoding="utf-8"))
        if rec.get("port") != self.client.port:
            raise RuntimeError(f"The saved backup belongs to the Archicad on port {rec.get('port')}.")
        restore_surfaces(self.client, rec["backup"], self.log)
        RESTORE_FILE.unlink(missing_ok=True)

    def _page_legend(self, p: tk.Frame) -> None:
        bar = tk.Frame(p, bg=C["bg"])
        bar.pack(fill="x", pady=(0, 12))
        Pill(bar, "Read materials from model", lambda: self.run_bg(self.measure, "Reading materials from the model"), bg=C["bg"]).pack(side="left")
        Pill(bar, "Load style preset…", self.load_preset, kind="secondary", bg=C["bg"]).pack(side="left", padx=8)
        Pill(bar, "Reset text", self.rebuild_legend, kind="secondary", bg=C["bg"]).pack(side="left")
        self.preset_lbl = label(bar, "Preset: default", 9, color=C["muted"], bg=C["bg"])
        self.preset_lbl.pack(side="right")
        card = Card(p, pad=8)
        card.pack(fill="both", expand=True)
        self.leg_rows = tk.Frame(card.body, bg=C["card"])
        self.leg_rows.pack(fill="both", expand=True)
        label(self.leg_rows, "Press “Read materials from model”. Each colour then gets a sentence you can edit.",
              10, color=C["muted"]).pack(anchor="w", padx=12, pady=18)

    def _page_prompt(self, p: tk.Frame) -> None:
        p.columnconfigure(0, weight=1, uniform="pp")
        p.columnconfigure(1, weight=1, uniform="pp")
        p.rowconfigure(0, weight=1)
        left = tk.Frame(p, bg=C["bg"])
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 16))
        right = tk.Frame(p, bg=C["bg"])
        right.grid(row=0, column=1, sticky="nsew")
        card = Card(left)
        card.pack(fill="x")
        self.fields: Dict[str, tk.Text] = {}
        for key, lbl, hint, h in (("style", "Mood & light", "time of day, weather, atmosphere", 4),
                                  ("photo", "Photo look", "focus, exposure, grain — not the camera", 2),
                                  ("add", "Add", "anything extra you want", 2),
                                  ("avoid", "Avoid", "what must not appear", 2)):
            row = tk.Frame(card.body, bg=C["card"])
            row.pack(fill="x", pady=(6, 4))
            label(row, lbl, 10, "bold").pack(side="left")
            label(row, "  " + hint, 9, color=C["faint"]).pack(side="left")
            box, t = field(card.body, h)
            t.insert("1.0", self.preset.get(key, ""))
            box.pack(fill="x")
            self.fields[key] = t
        self.lock_cam = tk.BooleanVar(value=True)
        tk.Checkbutton(card.body, text="Lock camera to the Archicad viewport (recommended)", variable=self.lock_cam,
                       command=self._cam_check, bg=C["card"], fg=C["text"], selectcolor=C["card"],
                       activebackground=C["card"], font=F(10), bd=0, highlightthickness=0).pack(anchor="w", pady=(12, 0))
        self.cam_warn = label(card.body, "", 9, color=C["orange"], wraplength=440)
        self.cam_warn.pack(anchor="w")
        self.fields["photo"].bind("<KeyRelease>", lambda _e: self._cam_check())
        self.send_id = tk.BooleanVar(value=False)
        tk.Checkbutton(card.body, text="Also send the colour-coded picture (experimental)", variable=self.send_id,
                       bg=C["card"], fg=C["text"], selectcolor=C["card"], activebackground=C["card"], font=F(10),
                       bd=0, highlightthickness=0).pack(anchor="w", pady=(12, 0))
        cfg = load_settings()
        gen = Card(right)
        gen.pack(fill="x", pady=(0, 16))
        g = gen.body
        label(g, "Generation", 13, "bold").pack(anchor="w")
        r1 = tk.Frame(g, bg=C["card"])
        r1.pack(fill="x", pady=(8, 0))
        label(r1, "Model", 10, "bold", width=8).pack(side="left")
        self.model_var = tk.StringVar(value=cfg.get("model", MODELS[0]))
        ttk.Combobox(r1, textvariable=self.model_var, values=MODELS, style="Mac.TCombobox", font=F(10)).pack(
            side="left", fill="x", expand=True)
        r2 = tk.Frame(g, bg=C["card"])
        r2.pack(fill="x", pady=(10, 0))
        label(r2, "Images", 10, "bold", width=8).pack(side="left")
        self.count_var = tk.IntVar(value=int(cfg.get("count", 4)))
        self.count_btns: List[tk.Canvas] = []
        for n in (1, 2, 3, 4):
            cv = tk.Canvas(r2, width=40, height=30, bg=C["card"], highlightthickness=0, cursor="hand2")
            cv.pack(side="left", padx=(0, 6))
            cv.bind("<Button-1>", lambda _e, n=n: self._set_count(n))
            self.count_btns.append(cv)
        self.draft_var = tk.BooleanVar(value=bool(cfg.get("draft_first", True)))
        tk.Checkbutton(g, text="Save premium credits: draft on the cheap model first", variable=self.draft_var,
                       command=self._gen_hint, bg=C["card"], fg=C["text"], selectcolor=C["card"],
                       activebackground=C["card"], font=F(10), bd=0, highlightthickness=0).pack(anchor="w", pady=(10, 0))
        self.gen_hint = label(g, "", 9, color=C["muted"], wraplength=400)
        g.bind("<Configure>", lambda e: self.gen_hint.config(wraplength=max(200, e.width - 10)), add="+")
        self.gen_hint.pack(anchor="w", pady=(10, 0))
        self.model_var.trace_add("write", lambda *_a: self._gen_hint())
        self._set_count(self.count_var.get())
        out = Card(right)
        out.pack(fill="both", expand=True)
        label(out.body, "Instruction for the AI", 13, "bold").pack(anchor="w")
        label(out.body, "Built from your model + the fields on the left. You can still edit it here.", 9, color=C["muted"]).pack(anchor="w", pady=(2, 10))
        box, self.prompt_txt = field(out.body, 9, mono=True)
        box.pack(fill="both", expand=True)
        r = tk.Frame(out.body, bg=C["card"])
        r.pack(fill="x", pady=(14, 0))
        Pill(r, "Build", self.do_compile, kind="secondary", small=True).pack(side="left")
        for txt, fn in (("Save job", self.save_package), ("Copy", self.copy_prompt),
                        ("Save & open Flow (by hand)", self.send_to_flow), ("Folder", self.open_job)):
            Pill(r, txt, fn, kind="secondary", small=True).pack(side="left", padx=(6, 0))

    def _set_count(self, n: int) -> None:
        self.count_var.set(n)
        for i, cv in enumerate(self.count_btns, start=1):
            cv.delete("all")
            on = i == n
            squircle(cv, 1, 1, 39, 29, 10, fill=C["blue"] if on else C["field"], outline="")
            cv.create_text(20, 15, text=str(i), font=F(10, "bold"), fill="#FFFFFF" if on else C["text"])
        self._gen_hint()
        if getattr(self, "current", "") == "prompt":
            self.primary.set_text(*self.primary_action("prompt"))

    def _gen_hint(self) -> None:
        n, m = self.count_var.get(), self.model_var.get()
        best = "2.1" in m or "Banana 3" in m
        if self.draft_var.get() and best:
            txt = (f"Plan: make {n} drafts on the cheap model, pick the best mood, then run only that prompt once on "
                   f"{m.split(' —')[0]}. Uses 1 premium generation instead of {n}.")
        else:
            txt = f"Plan: {n} images on {m.split(' —')[0]}. In Flow set “Outputs per prompt” to {n}."
        txt += "  Download each with the largest size Flow offers, into the job's out folder."
        self.gen_hint.config(text=txt)
        save_settings({**load_settings(), "model": m, "count": n, "draft_first": self.draft_var.get()})

    def _page_results(self, p: tk.Frame) -> None:
        bar = tk.Frame(p, bg=C["bg"])
        bar.pack(fill="x", pady=(0, 12))
        Pill(bar, "Add images from Flow…", self.import_results, bg=C["bg"]).pack(side="left")
        Pill(bar, "Refresh", self.load_results, kind="secondary", bg=C["bg"]).pack(side="left", padx=8)
        Pill(bar, "Save best (full resolution)", self.save_best, bg=C["bg"]).pack(side="right")
        self.res_info = label(p, "Download Flow's images into the job's out folder, or press “Add images from Flow…”. "
                                 "Click a picture to choose it.", 10, color=C["muted"], bg=C["bg"])
        self.res_info.pack(fill="x", pady=(0, 10))
        self.res_grid = tk.Frame(p, bg=C["bg"])
        self.res_grid.pack(fill="both", expand=True)
        self.results: List[Dict[str, Any]] = []
        self.best: Optional[Path] = None

    def import_results(self) -> None:
        job = self.ensure_job()
        files = filedialog.askopenfilenames(initialdir=str(Path.home() / "Downloads"),
                                            filetypes=[("Images", "*.png *.jpg *.jpeg *.webp")])
        out = job / "out"
        out.mkdir(exist_ok=True)
        for f in files:
            src = Path(f)
            dst = out / src.name
            k = 1
            while dst.exists():
                dst = out / f"{src.stem}_{k}{src.suffix}"
                k += 1
            shutil.copy2(src, dst)  # byte copy: never re-encoded, never resized
        self.log(f"Added {len(files)} image(s) to {out}")
        self.load_results()

    def load_results(self) -> None:
        for w in self.res_grid.winfo_children():
            w.destroy()
        self.results, self._res_thumbs, self._res_cards = [], [], {}
        if not self.job_dir or not (self.job_dir / "out").exists():
            self.res_info.config(text="No job folder yet. Save a job in step 4 first.")
            return
        base_w = (self.captures.get("base") or {}).get("width", 0)
        files = sorted((f for f in (self.job_dir / "out").iterdir() if f.suffix.lower() in IMG_EXT),
                       key=lambda f: f.stat().st_mtime)
        for i, f in enumerate(files):
            size = image_size(f)
            self.results.append({"file": f.name, "size": size, "bytes": f.stat().st_size})
            cell = tk.Frame(self.res_grid, bg=C["bg"], highlightthickness=3, highlightbackground=C["bg"], cursor="hand2")
            cell.grid(row=i // 3, column=i % 3, padx=6, pady=6, sticky="n")
            img = self._thumb(f, 280)
            pic = tk.Label(cell, image=img, text="" if img else f.name, bg=C["field"], width=None if img else 40,
                           height=None if img else 10)
            pic.pack()
            self._res_thumbs.append(img)
            res = f"{size[0]}×{size[1]}" if size else "size ?"
            low = bool(size and base_w and size[0] < base_w)
            short = f.name if len(f.name) <= 26 else f.name[:12] + "…" + f.name[-11:]
            label(cell, f"{short}   {res}   {f.stat().st_size // 1024} KB" + ("   ⚠ smaller than capture" if low else ""),
                  9, color=C["orange"] if low else C["muted"], bg=C["bg"]).pack(anchor="w", pady=(4, 0))
            for w in (cell, pic):
                w.bind("<Button-1>", lambda _e, f=f: self._choose(f))
            self._res_cards[f] = cell
        self.res_info.config(text=f"{len(files)} image(s). Click the best one, then “Save best (full resolution)”."
                             if files else "The out folder is empty.")
        if files:
            self._choose(max(files, key=lambda f: (image_size(f) or (0, 0))[0]) if not self.best else self.best)

    def _thumb(self, f: Path, w: int):
        try:
            if ImageTk:
                with Image.open(f) as im:
                    im.thumbnail((w, w))
                    return ImageTk.PhotoImage(im.copy())
            if f.suffix.lower() == ".png":
                img = tk.PhotoImage(file=str(f))
                k = max(1, -(-img.width() // w))
                return img.subsample(k, k)
        except Exception:
            pass
        return None

    def _choose(self, f: Path) -> None:
        if f not in getattr(self, "_res_cards", {}):
            return
        self.best = f
        for g, cell in self._res_cards.items():
            cell.config(highlightbackground=C["blue"] if g == f else C["bg"])

    def save_best(self) -> None:
        if not self.best or not self.best.exists():
            messagebox.showinfo("AI Render Studio", "Click a picture first.")
            return
        final = self.job_dir / "final"
        final.mkdir(exist_ok=True)
        v = next((x for x in self.views if x["path"] == self.view_var.get()), {"name": "render"})
        safe = "".join(ch if ch.isalnum() or ch in "-_ " else "_" for ch in v["name"]).strip()
        dst = final / f"{safe}_best{self.best.suffix.lower()}"
        shutil.copy2(self.best, dst)  # original bytes = original resolution and quality
        extra = ""
        if Image and self.best.suffix.lower() in (".webp", ".jpg", ".jpeg"):
            with Image.open(self.best) as im:
                im.save(final / f"{safe}_best_lossless.png")  # same pixels, no further compression
            extra = " + lossless PNG"
        pkg_path = self.job_dir / "package.json"
        if pkg_path.exists():
            pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
            pkg["results"] = {"images": self.results, "best": self.best.name, "saved_as": dst.name}
            pkg_path.write_text(json.dumps(pkg, indent=1, ensure_ascii=False), encoding="utf-8")
        size = image_size(self.best)
        self.mark("results")
        self.log(f"Best saved: {dst}" + (f"  ({size[0]}×{size[1]})" if size else "") + extra)
        os.startfile(str(final))  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ navigation
    def show_step(self, key: str) -> None:
        for k, *_ in STEPS:
            self.pages[k].pack_forget()
        self.pages[key].pack(fill="both", expand=True)
        if key == "results":
            self.load_results()
        self.update_idletasks()
        for w in self._all_cards(self.pages[key]):
            w._fit()
        i = [s[0] for s in STEPS].index(key)
        meta = STEPS[i]
        self.h1.config(text=meta[3])
        self.h1sub.config(text=meta[4])
        self.current = key
        self.step_lbl.config(text=f"Step {i + 1} of {len(STEPS)}  ·  {meta[2]}")
        self.back_btn.enabled = i > 0
        self.back_btn.configure(cursor="hand2" if i else "arrow")
        self.back_btn._draw()
        text, fn = self.primary_action(key)
        self.primary.set_text(text, fn)
        self.paint_nav()
        self._paint_crumb()

    def primary_action(self, key: str):
        """One primary button per screen, named for what it does."""
        if key == "start":
            return "Continue", lambda: self.show_step("setup")
        if key == "setup":
            return "Prepare views", lambda: self.run_bg(self.prepare, "Preparing AI views in Archicad")
        if key == "capture":
            if self.mode.get() == "material":
                return "Capture shaded picture", lambda: self._capture_click("base")
            return "Capture both", self.capture_both
        if key == "legend":
            return "Write prompt", lambda: (self.do_compile(), self.show_step("prompt"))
        if key == "prompt":
            n = self.count_var.get()
            return f"Render in Flow ({n} image{'s' if n > 1 else ''})", self.render_in_flow
        return "Save best", self.save_best

    def go_back(self) -> None:
        keys = [s[0] for s in STEPS]
        i = keys.index(getattr(self, "current", "start"))
        if i:
            self.show_step(keys[i - 1])

    def connect_flow(self) -> None:
        """One time: opens the app's own Chrome on Flow, waits until the user is signed in."""
        self.run_bg(self._connect_flow_work, "Connecting Google Flow")

    def _connect_flow_work(self) -> None:
        if True:
            self.log("Opening Flow in its own Chrome window: sign in to Google there (one time only)…")
            launch_flow_chrome(headless=False)
            t0, ok, d = time.time(), 0, None
            while time.time() - t0 < 600:
                try:
                    d = d or FlowDriver(self.log)
                    ready = d.signed_in() and (re.search(r"/project/", d.url()) or
                                               d.visible("New project|Project baru|Proyek baru"))
                    ok = ok + 1 if ready else 0
                except Exception:
                    d, ok = None, 0
                if ok >= 2:
                    break
                self.log("Waiting for you to sign in to Flow in the Chrome window…")
                time.sleep(2.5)
            else:
                raise RuntimeError("Flow was not signed in within 10 minutes. Press Connect Flow again.")
            d.close()
            save_settings({**load_settings(), "flow_auto": True, "flow_signed_in": True})
            self.log("Flow connected. Renders now run in the background; you can close that Chrome window.")
            self.after(0, self._flow_connected_ui)

    def _flow_connected_ui(self) -> None:
        self.flow_ok.set(True)
        self._paint_flow()
        self.set_pill(self.flow_pill, True, "connected")
        if getattr(self, "current", "") == "prompt":
            self.primary.set_text(*self.primary_action("prompt"))

    def render_in_flow(self) -> None:
        """Sends base.png (+ id.png if ticked) and the prompt to Flow in the background, waits for the renders,
        saves them in the job's out folder and opens Results."""
        if not self.prompt_txt.get("1.0", "end").strip():
            self.do_compile()
        self.save_package()
        job = self.job_dir
        if not job or not (job / "base.png").exists():
            messagebox.showerror("AI Render Studio", "Capture the shaded picture first (step 3).")
            return
        prompt = self.prompt_txt.get("1.0", "end").strip()
        n = self.count_var.get()
        refs = [job / "base.png"] + ([job / "id.png"] if self.send_id.get() and (job / "id.png").exists() else [])
        size = self.captures.get("base") or {}
        aspect = closest_aspect(size.get("width") or 16, size.get("height") or 9)
        model = self.model_var.get().split(" —")[0].strip()
        project = load_settings().get("flow_project_url", "")

        def work():
            if not load_settings().get("flow_auto"):
                self._connect_flow_work()  # first time: sign in once in the Chrome window that opens
            if not cdp_version():
                self.log("Starting Flow in the background…")
                launch_flow_chrome(headless=True)
            d = FlowDriver(self.log)
            saved: List[Path] = []
            try:
                proj = d.open_project(project)
                save_settings({**load_settings(), "flow_project_url": proj})
                self.log(f"Setting Flow: image, {aspect}, {n} output{'s' if n > 1 else ''}, {model}…")
                d.settings(n, aspect, model)
                d.upload(refs)
                self.log("Sending the prompt and starting the render…")
                urls = d.generate(prompt, n, 300,
                                  lambda sec, k: self.log(f"Rendering in Flow… {sec} s  ·  {k} of {n} ready"))
                out = job / "out"
                out.mkdir(exist_ok=True)
                stamp = dt.datetime.now().strftime("%H%M%S")
                for i, u in enumerate(urls, 1):
                    self.log(f"Downloading render {i} of {len(urls)} at full size…")
                    saved.append(d.download(u, out / f"flow_{stamp}_{i}"))
            finally:
                d.close()
            self.log(f"Done: {len(saved)} render{'s' if len(saved) != 1 else ''} saved in the job's out folder.")
            self.after(0, lambda: self.show_step("results"))
        self.run_bg(work, f"Rendering in Flow ({n} image{'s' if n > 1 else ''})")

    def send_to_flow(self) -> None:
        self.do_compile() if not self.prompt_txt.get("1.0", "end").strip() else None
        self.save_package()
        self.copy_prompt()
        webbrowser.open(FLOW_URL)
        self.show_step("results")

    def _status_pill(self, parent, name: str) -> tk.Canvas:
        cv = tk.Canvas(parent, height=28, width=120, bg=C["card"], highlightthickness=0, cursor="hand2")
        cv._name = name
        self.set_pill(cv, None, "checking")
        return cv

    def set_pill(self, cv: tk.Canvas, ok: Optional[bool], state: str) -> None:
        col = {True: C["green"], False: C["red"], None: C["orange"]}[ok]
        txt = f"{cv._name} · {state}"
        fnt = tkfont.Font(family=FAMILY, size=9)
        w = fnt.measure(txt) + 34
        cv.delete("all")
        cv.configure(width=w)
        squircle(cv, 1, 2, w - 1, 26, 12, fill=C["field"], outline="")
        cv.create_oval(10, 10, 18, 18, fill=col, outline="")
        cv.create_text(24, 14, text=txt, anchor="w", font=fnt, fill=C["text"])

    def _paint_crumb(self) -> None:
        parts = [getattr(self, "project_name", "")]
        if getattr(self, "view_var", None) and self.view_var.get():
            parts.append(self.view_var.get().split("/")[-1])
        self.crumb.config(text="  ·  ".join(p for p in parts if p))

    def _clown_on_window(self) -> None:
        c = self.client
        cam = c.tapir("Get3DProjectionSettings", {})
        orig = c.tapir("GetActiveGraphicalOverrideCombination", {}).get("name") or "No Overrides"
        try:
            c.tapir("SetActiveGraphicalOverrideCombination", {"name": CLOWN_COMBINATION})
            self.log("Colour pass on the same window (the camera stays put)…")
            self.capture("id")
        finally:
            try:
                c.tapir("SetActiveGraphicalOverrideCombination", {"name": orig})
                self.log(f"Window back to “{orig}”.")
            except Exception as exc:
                self.log(f"ERROR: could not put back “{orig}”: {exc}. Reopen your view in the Navigator.")
            if c.tapir("Get3DProjectionSettings", {}) != cam and cam.get("isPersp"):
                c.tapir("Set3DProjectionSettings", {"perspective": cam["perspective"]})
                self.log("Camera put back where it was.")

    def offer_pillow(self) -> bool:
        """Main thread. Returns True when Pillow is already there."""
        if Image is not None:
            return True
        if messagebox.askyesno("Pillow needed", "The colour-coded picture needs Pillow, a free image library "
                               "(about 7 MB from pypi.org).\n\nInstall it now? It takes under a minute."):
            def done():
                install_pillow(self.log)
                if getattr(self, "pil_bar", None):
                    self.after(0, self.pil_bar.pack_forget)
                self.after(0, lambda: messagebox.showinfo("Pillow", "Pillow is installed. Press Capture both again."))
            self.run_bg(done, "Installing Pillow")
        return False

    def capture_both(self) -> None:
        """Captures the open saved 3D view as it is, then applies “AI Clown Pass” to that same window, runs the
        colour pass and restores the window's own override combination and camera. No helper views."""
        mode = self.mode.get()
        if mode == "group" and not self.offer_pillow():
            return
        view = (self.view_var.get() or "").split("/")[-1] or "your view"
        c = self.client

        def run():
            self.captures.pop("base", None)
            self.captures.pop("id", None)
            if mode == "material":
                raise RuntimeError("Material mode still uses its helper views: use “Capture this one only” on each card.")
            self.log(f"Capturing the 3D window as it is now (open “{view}” first)…")
            self.capture("base")
            if mode == "raw":
                return
            self._clown_on_window()
        self.run_bg(run, "Capturing both pictures")

    def _all_cards(self, w):
        for c in w.winfo_children():
            if isinstance(c, Card):
                yield c
            yield from self._all_cards(c)

    def paint_nav(self) -> None:
        focus = self.focus_get()
        for (k, num, title, *_), cv in zip(STEPS, self.nav.values()):
            cv.delete("all")
            w = max(cv.winfo_width(), RAIL_W - 16)
            active = k == getattr(self, "current", "")
            done = self.step_state[k] == "done"
            if active:
                squircle(cv, 0, 1, w, 43, 10, fill=C["card"], outline=C["line"])
            if focus is cv:
                squircle(cv, 1, 1, w - 1, 43, 10, fill="", outline=C["blue"], width=2)
            dot = C["blue"] if active else (C["green"] if done else "#D1D1D6")
            cv.create_oval(10, 10, 34, 34, fill=dot, outline="")
            cv.create_text(22, 22, text="✓" if done and not active else num, font=F(10, "bold"),
                           fill="#FFFFFF" if (active or done) else C["muted"])
            cv.create_text(44, 22, text=title, anchor="w", font=F(10, "bold" if active else "normal"),
                           fill=C["text"] if active or done else C["muted"])

    def mark(self, key: str, state: str = "done") -> None:
        self.step_state[key] = state
        self.after(0, self.paint_nav)

    # ------------------------------------------------------------------ helpers
    def log(self, msg: str) -> None:
        def show():
            self.toast.config(text=msg, fg=C["red"] if msg.startswith("ERROR") else C["muted"])
            if self.busy.active:
                self.busy.detail(msg.strip())
        self.after(0, show)

    def _cam_check(self) -> None:
        bad = camera_conflicts(self.fields["photo"].get("1.0", "end")) if self.lock_cam.get() else []
        self.cam_warn.config(text=("⚠ These words try to move the camera and fight the lock: " + ", ".join(bad))
                             if bad else "")

    def run_bg(self, fn, title: str = "Working…") -> None:
        if self.busy.active:
            self.log("Please wait: another task is still running.")
            return
        self.after(0, lambda: self.busy.start(title))

        def wrap():
            ok = True
            try:
                fn()
            except Exception as exc:  # show every failure, never swallow
                ok = False
                self.log(f"ERROR: {exc}")
                msg = str(exc)  # exc is cleared when the except block ends
                self.after(0, lambda: messagebox.showerror("AI Render Studio", msg))
            finally:
                self.after(0, lambda: self.busy.stop(ok))
        threading.Thread(target=wrap, daemon=True).start()

    def selected_view(self) -> Dict[str, Any]:
        v = next((v for v in self.views if v["path"] == self.view_var.get()), None)
        if not v:
            raise RuntimeError("Choose a view in step 1 first.")
        return v

    def set_conn(self, ok: bool, text: str) -> None:
        def paint():
            self.conn_dot.delete("all")
            self.conn_dot.create_oval(0, 0, 10, 10, fill=C["green"] if ok else C["red"], outline="")
            self.conn_lbl.config(text=text, fg=C["muted"] if ok else C["red"])
            self.set_pill(self.ac_pill, ok, "connected" if ok else "not found")
            self._paint_crumb()
        self.after(0, paint)

    # ------------------------------------------------------------------ actions
    def connect(self) -> None:
        try:
            self.client.tapir("GetAddOnVersion", {}, timeout=3)
        except Exception:
            ports = TapirClient.scan()
            if not ports:
                self.set_conn(False, "No Archicad + Tapir\non 19723–19743")
                return
            self.client.port = ports[0]
        try:
            info = self.client.tapir("GetProjectInfo", {})
            self.is_teamwork = bool(info.get("isTeamwork"))
            name = info.get("projectName") or Path(info.get("projectPath", "")).stem or ""
            name = name or ("Untitled project" if info.get("isUntitled") else "project")
        except Exception:
            name = "project"
        self.project_name = name
        self.set_conn(True, f"{name}\nport {self.client.port}")
        views = [v for v in list_3d_views(self.client) if not v["name"].endswith((" - AI-ID", " - AI-Base", " - AI-Mat"))]
        self.views = views

        def fill():
            self.view_box["values"] = [v["path"] for v in views]
            if views and not self.view_var.get():
                self.view_box.current(0)
        self.after(0, fill)
        self.log(f"Connected to {name}: {len(views)} 3D views.")
        if RESTORE_FILE.exists():
            def ask():
                if messagebox.askyesno("Materials not restored",
                                       "A material pass did not finish restoring this project's materials.\n"
                                       "Restore them from the backup now?"):
                    self.run_bg(self.restore_now, "Restoring materials")
            self.after(500, ask)

    def prepare(self) -> None:
        v = self.selected_view()
        self.log(f"Preparing AI views for '{v['name']}'…")
        mode = self.mode.get()
        if mode == "raw":
            self.mark("setup")
            self.after(0, lambda: self.cap_hint.config(text=(
                f"Open  “{v['name']}”  (or any 3D view) in Archicad, then press Capture. No helper views needed."),
                fg=C["muted"]))
            self.log("Setup done: raw mode changes nothing in the project.")
            self.after(0, lambda: self.show_step("capture"))
            return
        if mode == "type":
            ensure_id_surfaces(self.client)
            ensure_go(self.client, self.log)
        if mode == "group":
            ensure_clown_combination(self.client, self.log)
            self.mark("setup")
            self.after(0, lambda: self.cap_hint.config(text=(
                f"Open your saved view  “{v['name']}”  in Archicad, then press Capture both. The app takes the "
                "shaded picture, switches that window to the colour pass, takes the coloured picture and puts "
                "your view back. No new views are made."), fg=C["muted"]))
            self.log("Setup done: no views added, only the “AI Clown Pass” override combination.")
            self.after(0, lambda: self.show_step("capture"))
            return
        ensure_3d_styles(self.client, self.log)
        ensure_companion_views(self.client, v, self.log, mode=mode)
        sfx = "AI-Mat" if mode == "material" else "AI-ID"
        self.mark("setup")
        self.after(0, lambda: self.cap_hint.config(text=(
            (f"Open  “{v['name']} - AI-Base”  and press Capture both, then open  “{v['name']} - {sfx}”: "
             "it is captured automatically.\n" if mode == "group" else
             f"Open  “{v['name']} - AI-Base”  → Capture,  then  “{v['name']} - {sfx}”  → Capture.\n") +
            "Don't move the camera or resize the 3D window in between."), fg=C["muted"]))
        self.log("Setup done.")
        self.after(0, lambda: self.show_step("capture"))

    def pick_job(self) -> None:
        d = filedialog.askdirectory(initialdir=str(JOBS_ROOT) if JOBS_ROOT.exists() else str(Path.home()))
        if d:
            self.job_dir = Path(d)
            self.job_lbl.config(text=str(self.job_dir))

    def ensure_job(self) -> Path:
        if not self.job_dir:
            v = self.selected_view()
            safe = "".join(ch if ch.isalnum() or ch in "-_ " else "_" for ch in v["name"]).strip()
            self.job_dir = JOBS_ROOT / f"{safe}_{dt.datetime.now():%Y%m%d-%H%M}"
            self.after(0, lambda: self.job_lbl.config(text=str(self.job_dir)))
        self.job_dir.mkdir(parents=True, exist_ok=True)
        return self.job_dir

    def capture(self, kind: str) -> None:
        job = self.ensure_job()
        path = job / f"{kind}.png"
        if kind == "id" and self.mode.get() == "material":
            self.mat_result = material_pass(self.client, job, self.log)
            size = self.mat_result["size"]
            self.after(0, self.rebuild_legend)
        elif kind == "id" and self.mode.get() == "group":
            pen = int(load_settings().get("outline_pen", OUTLINE_PEN_DEFAULT))
            self.mat_result = group_pass(self.client, job, self.log, pen=pen)
            size = self.mat_result["size"]
            self.after(0, self.rebuild_legend)
        else:
            size = capture_3d_window(self.client, path)
        self.captures[kind] = size
        self.log(f"Captured {path.name}: {size['width']}×{size['height']}")
        other = self.captures.get("id" if kind == "base" else "base")
        warn = bool(other and other != size)
        if warn:
            self.log("WARNING: base and ID sizes differ (3D window resized). Recapture both.")
        if "base" in self.captures and ("id" in self.captures or self.mode.get() == "raw") and not warn:
            self.mark("capture")

        def show():
            img = tk.PhotoImage(file=str(path))
            f = max(1, -(-img.width() // 470))
            img = img.subsample(f, f)
            self._thumbs[kind] = img
            self.prev[kind].config(image=img, text="", width=img.width(), height=img.height())
            self.prev_meta[kind].config(text=f"{size['width']}×{size['height']}" + ("   ⚠ size mismatch" if warn else "   ✓"))
        self.after(0, show)

    def measure(self) -> None:
        if self.mode.get() in ("material", "group"):
            if not getattr(self, "mat_result", None):
                raise RuntimeError("In this mode the legend comes from the colour-coded picture: capture it in step 2.")
            self.after(0, self.rebuild_legend)
            return
        self._measure_types()

    def _measure_types(self) -> None:
        self.log("Measuring materials (building elements, batches of 50)…")
        self.materials = measure_materials(self.client, self.log)
        self.after(0, self.rebuild_legend)

    def load_preset(self) -> None:
        f = filedialog.askopenfilename(filetypes=[("Preset JSON", "*.json")])
        if not f:
            return
        p = json.loads(Path(f).read_text(encoding="utf-8"))
        self.preset = {**DEFAULT_PRESET, **p}
        for k, t in self.fields.items():
            t.delete("1.0", "end")
            t.insert("1.0", self.preset.get(k, ""))
        self.preset_lbl.config(text=f"Preset: {self.preset.get('name', Path(f).stem)}")
        self.log(f"Preset loaded: {self.preset.get('name', f)}")
        self.rebuild_legend()

    def rebuild_legend(self) -> None:
        self.legend = []
        if self.mode.get() == "raw" and not self.materials:  # raw: no material text unless asked for
            self.draw_legend()
            return
        if self.mode.get() in ("material", "group"):
            res = getattr(self, "mat_result", None)
            if res:
                self.legend = [{"use": True, "rgb": r["rgb"], "key": r["key"], "description": r["description"],
                                "percent": r["percent"]} for r in res["legend"]]
                self.mark("legend")
            self.draw_legend()
            return
        for t, v in ID_TYPES.items():
            rows = self.materials.get(t, [])
            if t in MEASURED_TYPES and not rows and self.materials:
                continue
            self.legend.append({"use": True, "rgb": v["rgb"], "key": t,
                                "description": default_description(t, rows, self.preset)})
        self.legend.append({"use": True, "rgb": SKY_RGB, "key": "Sky", "description": "sky"})
        self.legend.append({"use": True, "rgb": GROUND_RGB, "key": "Ground", "description": "distant ground beyond the site"})
        self.draw_legend()
        if self.materials:
            self.mark("legend")

    def draw_legend(self) -> None:
        for w in self.leg_rows.winfo_children():
            w.destroy()
        for i, r in enumerate(self.legend):
            if i:
                tk.Frame(self.leg_rows, bg=C["line"], height=1).pack(fill="x", padx=12)
            row = tk.Frame(self.leg_rows, bg=C["card"])
            row.pack(fill="x", padx=12, pady=7)
            sw = tk.Canvas(row, width=30, height=30, bg=C["card"], highlightthickness=0)
            squircle(sw, 1, 1, 29, 29, 9, fill=r["rgb"], outline="")
            sw.pack(side="left")
            kw = max(9, min(28, max(len(x["key"]) for x in self.legend)))
            label(row, r["key"], 10, "bold", width=kw).pack(side="left", padx=(12, 0))
            label(row, f"{r['percent']:.1f}%" if "percent" in r else r["rgb"], 9, color=C["faint"], width=7).pack(side="left")
            use = tk.BooleanVar(value=r["use"])
            tk.Checkbutton(row, text="use", variable=use, bg=C["card"], fg=C["muted"], selectcolor=C["card"],
                           activebackground=C["card"], font=F(9), bd=0, highlightthickness=0,
                           command=lambda r=r, u=use: r.__setitem__("use", u.get())).pack(side="right", padx=(8, 0))
            var = tk.StringVar(value=r["description"])
            var.trace_add("write", lambda *_a, r=r, v=var: r.__setitem__("description", v.get()))
            box = Card(row, pad=6, radius=10, fill=C["field"], bg=C["card"])
            tk.Entry(box.body, textvariable=var, bg=C["field"], fg=C["text"], insertbackground=C["blue"], relief="flat",
                     bd=0, highlightthickness=0, font=F(10)).pack(fill="x", ipady=2)
            box.pack(side="left", fill="x", expand=True, padx=(6, 0))

    def current_preset(self) -> Dict[str, Any]:
        p = dict(self.preset)
        for k, t in self.fields.items():
            p[k] = t.get("1.0", "end").strip()
        return p

    def do_compile(self) -> str:
        if not self.legend:
            self.rebuild_legend()
        self._cam_check()
        txt = compile_prompt(self.current_preset(), self.legend, self.send_id.get() and self.mode.get() != "raw",
                             self.lock_cam.get())
        self.prompt_txt.delete("1.0", "end")
        self.prompt_txt.insert("1.0", txt)
        return txt

    def save_package(self) -> None:
        try:
            job = self.ensure_job()
        except Exception as exc:
            messagebox.showerror("AI Render Studio", str(exc))
            return
        prompt = self.prompt_txt.get("1.0", "end").strip() or self.do_compile()
        (job / "prompt.txt").write_text(prompt + "\n", encoding="utf-8")
        v = next((x for x in self.views if x["path"] == self.view_var.get()), {})
        pkg = {
            "schema": "ai-render-package/0",
            "created": dt.datetime.now().isoformat(timespec="seconds"),
            "source": {"port": self.client.port, "view": v.get("path"), "id_combination": ID_COMBINATION,
                       "styles": [STYLE_BASE, STYLE_ID]},
            "captures": self.captures,
            "camera_locked": self.lock_cam.get(),
            "id_mode": self.mode.get(),
            "inputs_sent": ["base.png"] + (["id.png"] if self.send_id.get() and self.mode.get() != "raw" else []),
            "legend": self.legend,
            "materials_by_type": self.materials,
            "preset": self.current_preset(),
            "transport": {"kind": "manual", "target": "Google Flow"},
            "generation": {"model": self.model_var.get(), "images": self.count_var.get(),
                           "draft_first": self.draft_var.get(), "download": "largest size offered"},
        }
        (job / "package.json").write_text(json.dumps(pkg, indent=1, ensure_ascii=False), encoding="utf-8")
        (job / "out").mkdir(exist_ok=True)
        self.mark("prompt")
        self.log(f"Package saved: {job}")

    def copy_prompt(self) -> None:
        txt = self.prompt_txt.get("1.0", "end").strip() or self.do_compile()
        self.clipboard_clear()
        self.clipboard_append(txt)
        self.log("Prompt copied. In Flow: upload base.png (+ id.png if ticked), paste, generate; save result into out/.")

    def open_job(self) -> None:
        if self.job_dir and self.job_dir.exists():
            os.startfile(str(self.job_dir))  # type: ignore[attr-defined]


def main() -> None:
    ap = argparse.ArgumentParser(description="Tapir AI Render Studio")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="Archicad port (19723..19743)")
    args, _unknown = ap.parse_known_args()  # launchers (Tapir Palette) may add their own arguments
    App(args.port).mainloop()


if __name__ == "__main__":
    main()
