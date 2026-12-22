#!/usr/bin/env python3
"""Build the ZaoLing launcher Lottie icon (transparent, shape-only for rlottie).

Idempotent: reads the base mascot/lid shapes from board_app/icon.json,
then replaces the animation layers/timing with a slim, agile 72-frame loop.
Run from repo root:

    python3 scripts/build_zaoling_icon_lottie.py            # rewrite board_app/icon.json
    python3 scripts/build_zaoling_icon_lottie.py out.json   # write a copy
"""
from __future__ import annotations
import copy, json, math, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'board_app' / 'icon.json'
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else SRC

N = 72  # 2.4s @30fps: snappier loop, obvious motion within first 1s
CREAM = [1.0, 0.945, 0.847, 1]
TEAL = [0.071, 0.227, 0.22, 1]
ORANGE = [1.0, 0.478, 0.094, 1]

def kf_scalar(t, s, *, i=0.32, o=0.56):
    d = {"t": t, "s": [s]}
    if t != N:
        d.update({"i": {"x": [i], "y": [1.0]}, "o": {"x": [o], "y": [0.0]}})
    return d

def kf_vec(t, s, dim=3, *, i=0.32, o=0.56):
    s = list(s)
    if len(s) == 2 and dim == 3:
        s = s + [0] if dim == 3 else s
    d = {"t": t, "s": s}
    if t != N:
        d.update({"i": {"x": [i]*len(s), "y": [1.0]*len(s)},
                  "o": {"x": [o]*len(s), "y": [0.0]*len(s)}})
    return d

def anim(keys, dim=3, scalar=False):
    """keys: [(t, value), ...] last must t=N."""
    out = [kf_scalar(t, v) if scalar else kf_vec(t, v, dim) for t, v in keys]
    assert out[0]["s"] == out[-1]["s"], (out[0], out[-1])
    return {"a": 1, "k": out}

def static(v):
    return {"a": 0, "k": v}

def tr_group(p=(0,0), a=(0,0), s=(100,100), r=0, o=100):
    return {"ty":"tr","p":{"a":0,"k":list(p)},"a":{"a":0,"k":list(a)},"s":{"a":0,"k":list(s)},
            "r":{"a":0,"k":r},"o":{"a":0,"k":o},"sk":{"a":0,"k":0},"sa":{"a":0,"k":0}}

def shape_layer(ind, nm, shapes, *, ks=None, parent=None, ip=0, op=N):
    layer = {"ddd":0,"ind":ind,"ty":4,"nm":nm,"sr":1,
             "ks": ks or default_ks(),
             "ao":0,"shapes":shapes,"ip":ip,"op":op,"st":0,"bm":0}
    if parent is not None:
        layer["parent"] = parent
    return layer

def default_ks():
    return {"o":static(100),"r":static(0),"p":static([0,0,0]),"a":static([0,0,0]),"s":static([100,100,100])}

def star_points(outer=26, inner=7.2, n=4):
    pts=[]
    for i in range(n*2):
        ang=-math.pi/2 + i*math.pi/n
        r=outer if i%2==0 else inner
        pts.append((r*math.cos(ang), r*math.sin(ang)))
    return pts

def star_group(nm, outer=26, inner=7.2, color=CREAM):
    pts=star_points(outer, inner)
    vs=[[round(x,2),round(y,2)] for x,y in pts]
    z=[[0,0] for _ in vs]
    return {"ty":"gr","nm":nm,"np":2,"cix":2,"bm":0,"it":[
        {"ty":"sh","nm":nm+"_p","ind":0,"ks":{"a":0,"k":{"i":z,"o":z,"v":vs,"c":True}},"hd":False},
        {"ty":"fl","nm":"fill","c":{"a":0,"k":color},"o":{"a":0,"k":100},"r":1,"bm":0,"hd":False},
        tr_group()
    ],"hd":False}

def clone_ember_template(base):
    t = copy.deepcopy(base)
    return t["shapes"]

def main():
    doc = json.loads(SRC.read_text(encoding='utf-8'))
    by_name = {l['nm']: l for l in doc['layers']}
    mascot = copy.deepcopy(by_name['ZaoLing mascot'])
    lid_rim = copy.deepcopy(by_name['lid_rim'])
    lid_dome = copy.deepcopy(by_name['lid_dome'])
    ember_tpl_shapes = clone_ember_template(by_name['ember 2'])
    doc['fr'] = 30; doc['ip'] = 0; doc['op'] = N; doc['w'] = 512; doc['h'] = 512

    # ---- mascot root: squash-stretch hop + flame sway + settle ----
    mascot['ind'] = 1
    # Slim agile motion: never widen (scaleX <= 100) and never squash shorter than
    # the resting aspect ratio (scaleX/scaleY <= 1.0). Energy comes from upward
    # stretch + hop + lean + lid pop — no chubby squash frames.
    mascot['ks'] = {
        "o": static(100),
        "r": anim([(0,-1.0),(6,-2.0),(13,1.6),(19,0.7),(26,-1.2),(33,0.9),(40,-0.35),(48,0.55),(56,-0.65),(64,0.25),(N,-1.0)], dim=1, scalar=True),
        "p": anim([(0,(256,448,0)),(6,(256,450,0)),(13,(258,424,0)),(19,(257,417,0)),(26,(254,451,0)),(33,(257,436,0)),(40,(256,448.5,0)),(48,(255,446.5,0)),(56,(256.5,449,0)),(64,(256,447,0)),(N,(256,448,0))], dim=3),
        "a": static([256,448,0]),
        "s": anim([(0,(100,100,100)),(6,(98.6,100.8,100)),(13,(96.5,107,100)),(19,(97.6,104.2,100)),(26,(98.2,100.8,100)),(33,(97.6,102.6,100)),(40,(99,101,100)),(48,(98.8,101.8,100)),(56,(99.4,100.5,100)),(64,(99,101.2,100)),(N,(100,100,100))], dim=3),
    }

    # ---- eyes: curious look + excited widen + blink on landing + quick blink ----
    for g in mascot['shapes']:
        if g.get('nm') == 'eyes':
            for it in g['it']:
                if it.get('ty') == 'tr':
                    it['p'] = anim([(0,(256,310,0)),(7,(259,307,0)),(15,(256,306,0)),(26,(255,311,0)),(40,(256,310,0)),(54,(258,308,0)),(64,(256,310,0)),(N,(256,310,0))], dim=3)
                    it['a'] = static([256,310,0])
                    it['s'] = anim([(0,(100,100,100)),(10,(108,112,100)),(18,(110,114,100)),(25,(100,100,100)),(31,(100,12,100)),(35,(100,100,100)),(44,(106,108,100)),(50,(100,100,100)),(57,(100,100,100)),(59,(100,12,100)),(63,(100,100,100)),(N,(100,100,100))], dim=3)
        if g.get('nm') == 'smile':
            for it in g['it']:
                if it.get('ty') == 'tr':
                    it['p'] = anim([(0,(257,336,0)),(7,(257,338,0)),(13,(257,331,0)),(19,(257,330,0)),(26,(257,339,0)),(33,(257,334,0)),(40,(257,336,0)),(48,(257,334.5,0)),(56,(257,336,0)),(N,(257,336,0))], dim=3)
                    it['a'] = static([257,336,0])
                    it['s'] = anim([(0,(100,100,100)),(12,(112,106,100)),(19,(114,108,100)),(27,(98,98,100)),(33,(94,96,100)),(40,(110,105,100)),(48,(100,100,100)),(N,(100,100,100))], dim=3)

    # ---- lid: delayed pop, tilt, clack, bounce (follow-through) ----
    def lid_anim(layer, keys_p, keys_r, keys_s):
        layer['ind'] = 5 if layer['nm'] == 'lid_dome' else 6
        layer['parent'] = 1
        layer['ks'] = {
            "o": static(100),
            "r": anim(keys_r, dim=1, scalar=True),
            "p": anim(keys_p, dim=3),
            "a": static([256,228,0]),
            "s": anim(keys_s, dim=3),
        }
    dome_p = [(0,(256,228,0)),(7,(256,229.5,0)),(15,(256,211,0)),(21,(256,206,0)),(29,(256,231,0)),(36,(256,221,0)),(44,(256,228.5,0)),(52,(256,226,0)),(60,(256,228.5,0)),(70,(256,228,0)),(N,(256,228,0))]
    dome_r = [(0,0),(7,-1.2),(15,4.4),(21,-3.0),(29,1.8),(36,-1.5),(44,0.8),(52,-0.5),(60,0.2),(70,0),(N,0)]
    dome_s = [(0,(100,100,100)),(7,(99,98,100)),(15,(98,103,100)),(21,(101,103,100)),(29,(102,98,100)),(36,(99,103,100)),(44,(100.5,99.5,100)),(52,(100,100.6,100)),(60,(100,99.6,100)),(70,(100,100,100)),(N,(100,100,100))]
    lid_anim(lid_dome, dome_p, dome_r, dome_s)
    rim_p = [(0,(256,228,0)),(9,(256,229.5,0)),(17,(256,212.5,0)),(23,(256,208,0)),(31,(256,230.5,0)),(38,(256,223,0)),(46,(256,228.5,0)),(54,(256,226.8,0)),(62,(256,228.2,0)),(70,(256,228,0)),(N,(256,228,0))]
    rim_r = [(0,0),(9,-0.8),(17,5.4),(23,-2.0),(31,1.4),(38,-1.1),(46,0.6),(54,-0.35),(62,0.15),(70,0),(N,0)]
    rim_s = [(0,(100,100,100)),(9,(99,98,100)),(17,(98.5,102,100)),(23,(101,102,100)),(31,(102,98,100)),(38,(99,102,100)),(46,(100.5,99.5,100)),(54,(100,100.5,100)),(62,(100,99.7,100)),(70,(100,100,100)),(N,(100,100,100))]
    lid_anim(lid_rim, rim_p, rim_r, rim_s)

    # ---- new layers ----
    next_ind = 10
    top_layers = []

    # sparkles (top)
    for i,(p, phase, outer) in enumerate([((408,104), (10, 34), 24), ((104,128), (36, 60), 18)]):
        t0,t1 = phase
        layer = shape_layer(next_ind, f"sparkle {i+1}", [star_group(f"sparkle{i+1}", outer=outer, inner=outer*0.27, color=CREAM)], ks={
            "o": anim([(0,0),(t0,0),(t0+4,100),(t1-4,100),(t1,0),(N,0)], dim=1, scalar=True),
            "r": anim([(0,-40+i*15),(t0,-40+i*15),(t1,140+i*20),(N,-40+i*15)], dim=1, scalar=True),
            "p": static([p[0],p[1],0]),
            "a": static([0,0,0]),
            "s": anim([(0,(0,0,100)),(t0,(0,0,100)),(t0+4,(100,100,100)),(t0+8,(118,118,100)),(t1,(0,0,100)),(N,(0,0,100))], dim=3),
        })
        top_layers.append(layer); next_ind += 1

    # embers: 5 staggered, bigger arcs, seamless loop
    # z-order (top first): sparkles -> lid rim -> lid dome -> mascot
    doc['layers'] = top_layers + [lid_rim, lid_dome, mascot]
    OUT.write_text(json.dumps(doc, ensure_ascii=False, separators=(',',':')), encoding='utf-8')
    print('wrote', OUT, OUT.stat().st_size)

if __name__ == '__main__':
    main()
