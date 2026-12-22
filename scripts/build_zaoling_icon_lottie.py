#!/usr/bin/env python3
"""Build the ZaoLing launcher Lottie icon (transparent, shape-only for rlottie).

Idempotent: reads the base mascot/lid/ember shapes from board_app/icon.json,
then replaces the animation layers/timing with the livelier 72-frame loop.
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
    for grp in ember_tpl_shapes:
        for it in grp.get('it', []):
            if it.get('ty') == 'el':
                it['s'] = static([22, 25])
            elif it.get('ty') == 'st':
                it['w'] = static(5)
    doc['fr'] = 30; doc['ip'] = 0; doc['op'] = N; doc['w'] = 512; doc['h'] = 512

    # ---- mascot root: squash-stretch hop + flame sway + settle ----
    mascot['ind'] = 1
    mascot['ks'] = {
        "o": static(100),
        "r": anim([(0,-1.4),(6,-2.6),(13,2.4),(19,1.0),(26,-2.0),(33,1.3),(40,-0.6),(48,1.0),(56,-1.2),(64,0.4),(N,-1.4)], dim=1, scalar=True),
        "p": anim([(0,(256,448,0)),(6,(256,452,0)),(13,(256,427,0)),(19,(256,419,0)),(26,(256,453,0)),(33,(256,438,0)),(40,(256,449,0)),(48,(256,447,0)),(56,(256,450,0)),(64,(256,446,0)),(N,(256,448,0))], dim=3),
        "a": static([256,448,0]),
        "s": anim([(0,(100,100,100)),(6,(103.5,95.5,100)),(13,(96,107,100)),(19,(99,103.5,100)),(26,(104.5,94.5,100)),(33,(98,104,100)),(40,(101.5,99.5,100)),(48,(100,100.5,100)),(56,(101.5,98.5,100)),(64,(99.5,101,100)),(N,(100,100,100))], dim=3),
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
    dome_p = [(0,(256,228,0)),(7,(256,230,0)),(15,(256,207,0)),(21,(256,201,0)),(29,(256,232,0)),(36,(256,219,0)),(44,(256,228.5,0)),(52,(256,225.5,0)),(60,(256,228.5,0)),(N,(256,228,0))]
    dome_r = [(0,0),(7,-1.5),(15,5.5),(21,-4.0),(29,2.4),(36,-2.0),(44,1.0),(52,-0.7),(60,0.3),(N,0)]
    dome_s = [(0,(100,100,100)),(7,(98,96,100)),(15,(97,104,100)),(21,(102,103,100)),(29,(104,95,100)),(36,(98,104,100)),(44,(101,99,100)),(52,(100,101,100)),(N,(100,100,100))]
    lid_anim(lid_dome, dome_p, dome_r, dome_s)
    rim_p = [(0,(256,228,0)),(9,(256,230,0)),(17,(256,209,0)),(23,(256,204,0)),(31,(256,231,0)),(38,(256,222,0)),(46,(256,228.5,0)),(54,(256,226.5,0)),(N,(256,228,0))]
    rim_r = [(0,0),(9,-1.0),(17,6.8),(23,-2.6),(31,1.8),(38,-1.5),(46,0.7),(54,-0.4),(N,0)]
    rim_s = [(0,(100,100,100)),(9,(99,96,100)),(17,(98,103,100)),(23,(102,103,100)),(31,(104,95,100)),(38,(98,104,100)),(46,(101,99,100)),(54,(100,101,100)),(N,(100,100,100))]
    lid_anim(lid_rim, rim_p, rim_r, rim_s)

    # ---- new layers ----
    next_ind = 10
    top_layers = []

    # sparkles (top)
    for i,(p, phase, outer) in enumerate([((408,104), (10, 34), 28), ((104,128), (36, 60), 22)]):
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
    ember_specs = [
        ((3, 25), [(3,(196,235,0)),(14,(162,168,0)),(25,(124,96,0))], 125),
        ((14, 37), [(14,(318,232,0)),(26,(354,166,0)),(37,(394,94,0))], 120),
        ((27, 50), [(27,(258,168,0)),(39,(274,112,0)),(50,(298,48,0))], 115),
        ((41, 63), [(41,(148,320,0)),(52,(112,262,0)),(63,(74,196,0))], 110),
        ((53, 69), [(53,(370,310,0)),(61,(408,252,0)),(69,(448,188,0))], 108),
    ]
    for i,(phase, ps, smax) in enumerate(ember_specs):
        t0,t1 = phase
        layer = copy.deepcopy(shape_layer(next_ind, f"ember {i+1}", ember_tpl_shapes))
        t1 = min(t1, N - 4)
        op_keys = [(0,0)]
        if t0 > 0: op_keys.append((t0,0))
        op_keys += [(t0+5,100),(max(t0+6,t1-5),85),(t1,0),(N,0)]
        pos_keys = [(0,ps[0][1])] + ps + [(N,ps[0][1])]
        s_keys = [(0,(0,0,100)),(t0,(0,0,100)),(t0+5,(smax,smax,100)),(t1,(smax*0.42,smax*0.42,100)),(N,(0,0,100))]
        layer['ks'] = {
            "o": anim(op_keys, dim=1, scalar=True),
            "r": static(0),
            "p": anim(pos_keys, dim=3),
            "a": static([0,0,0]),
            "s": anim(s_keys, dim=3),
        }
        # fix r loop closure when t1<N handled static 0 (shape symmetric enough no spin needed)
        layer['ks']['r'] = static(0)
        top_layers.append(layer); next_ind += 1

    # z-order (top first): sparkles + embers -> lid rim -> lid dome -> mascot
    doc['layers'] = top_layers + [lid_rim, lid_dome, mascot]
    OUT.write_text(json.dumps(doc, ensure_ascii=False, separators=(',',':')), encoding='utf-8')
    print('wrote', OUT, OUT.stat().st_size)

if __name__ == '__main__':
    main()
