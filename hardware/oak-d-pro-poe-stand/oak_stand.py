"""
Parametric desk stand for the Luxonis OAK-D Pro PoE (CadQuery).

Two printed parts:
  * base   - weighted foot + two-cheek fork + PoE cable clip (prints flat)
  * cradle - camera seat with front/end locating lips, 1/4"-20 screw slots at
             BOTH ends (the tripod thread is off-centre), and a hinge tongue
             (prints standing on its back edge - no supports)

Hardware: 1x 1/4"-20 x 1/2" camera screw (+ optional 1/4" flat washer),
          1x M5 x 25 bolt + M5 hex nut (nut sits in a trap), optional rubber feet.

Camera dimensions are from the Luxonis datasheet (NG9097, Rev. 2, Fig. 5):
111 x 40 mm face, 31.3 mm deep incl. heatsink fins, 184 g, 1/4"-20 thread 7 mm
deep on the bottom, M12 PoE + M8 connectors on the back.

Run:  python oak_stand.py   -> writes STL (print-oriented), STEP and preview PNGs
"""
import math
from pathlib import Path

import cadquery as cq

OUT = Path(__file__).resolve().parent

# ── Camera (from datasheet) ──────────────────────────────────────────────────
CAM_L = 111.0            # width (X)
CAM_D = 31.3             # depth front-to-fin-tips (Y)
CAM_H = 40.0             # height (Z)
LENS_Z = 30.0            # camera centres above the bottom face
# 1/4"-20 tripod hole centre, scaled from the drawing (verify with a ruler):
TRIPOD_FROM_END = 17.9   # from the nearest end face
TRIPOD_FROM_FRONT = 17.0 # from the front (glass) face

# ── Fit ──────────────────────────────────────────────────────────────────────
CLR = 0.4                # clearance per side around the camera

# ── Cradle ───────────────────────────────────────────────────────────────────
PLATE_T = 6.0            # screw web: 1/2" screw (+1.5 washer) -> ~5 mm thread engagement (< 7 mm hole)
LIP_W, LIP_H = 2.5, 3.0  # locating lips: front + both ends (back left open for the M12 plug)
SLOT_D = 7.0             # 1/4" clearance
SLOT_DX, SLOT_DY = 2.0, 3.0   # extra slot travel to absorb drawing tolerance

PIVOT_Y = 12.0           # pivot behind the front face (~ camera centre of mass)
PIVOT_DROP = 14.0        # pivot below the plate underside
TONGUE_T = 8.0           # hinge tongue thickness
EAR_R = 10.0             # rounding radius around the pivot (tongue + cheeks)
M5_CLR = 5.5

# ── Base ─────────────────────────────────────────────────────────────────────
PIVOT_H = 50.0           # pivot height above the desk (camera centres ~100 mm up when level)
BASE_T = 8.0
BASE_W = 125.0           # X
BASE_FRONT = 35.0        # base extends this far in front of the pivot
BASE_BACK = 70.0         # ...and this far behind (counters the PoE cable pull)
BASE_R = 14.0            # corner radius
CHEEK_T = 6.0
GAP = TONGUE_T + 0.4     # fork gap for the tongue
NUT_AF, NUT_DEPTH = 8.2, 4.2   # M5 nut trap (across flats, depth)
GUSSET_L, GUSSET_H, GUSSET_T = 12.0, 18.0, 6.0
CABLE_D = 7.5            # PoE cable outer diameter (M12 X-coded Cat6a ~6.5-8 mm)
FOOT_D, FOOT_DEPTH = 10.5, 1.2  # recesses for stick-on rubber feet


# ── helpers ──────────────────────────────────────────────────────────────────
def box(x0, x1, y0, y1, z0, z1):
    x0, x1 = min(x0, x1), max(x0, x1)
    return (cq.Workplane("XY")
            .box(x1 - x0, y1 - y0, z1 - z0, centered=False)
            .translate((x0, y0, z0)))


def cyl(r, p, d, length):
    return cq.Workplane("XY").add(
        cq.Solid.makeCylinder(r, length, cq.Vector(*p), cq.Vector(*d)))


# ── cradle (camera frame: front face y=0, bottom face z=0, centred in X) ─────
def make_cradle():
    y0 = -(CLR + LIP_W)            # plate front edge
    y1 = CAM_D + CLR               # plate back edge (flush with the fin tips)
    hx = CAM_L / 2 + CLR + LIP_W   # plate half-length
    ix = CAM_L / 2 + CLR           # pocket inner half-length

    c = box(-hx, hx, y0, y1, -PLATE_T, 0)
    c = c.union(box(-hx, hx, y0, -CLR, 0, LIP_H))                 # front lip
    for s in (1, -1):
        c = c.union(box(s * ix, s * hx, y0, y1, 0, LIP_H))        # end lips

    # Hinge tongue. Its lower outline is a 45-degree line tangent to the pivot
    # circle so the part prints standing on its back edge without supports.
    zc = -(PLATE_T + PIVOT_DROP)
    k = EAR_R / math.sqrt(2)
    p1 = (PIVOT_Y - EAR_R, -PLATE_T + 0.5)
    p2 = (PIVOT_Y - EAR_R, zc)
    a = math.radians(247.5)
    mid = (PIVOT_Y + EAR_R * math.cos(a), zc + EAR_R * math.sin(a))
    tan_pt = (PIVOT_Y + k, zc - k)
    back = (y1, tan_pt[1] + (y1 - tan_pt[0]))                     # continue the 45-degree line
    tongue = (cq.Workplane("YZ").workplane(offset=-TONGUE_T / 2)
              .moveTo(*p1).lineTo(*p2).threePointArc(mid, tan_pt)
              .lineTo(*back).lineTo(y1, -PLATE_T + 0.5).close()
              .extrude(TONGUE_T))
    c = c.union(tongue)
    c = c.cut(cyl(M5_CLR / 2, (-TONGUE_T, PIVOT_Y, zc), (1, 0, 0), 2 * TONGUE_T))

    # 1/4"-20 clearance slots at both ends (the thread is off-centre)
    for s in (1, -1):
        cx = s * (CAM_L / 2 - TRIPOD_FROM_END)
        slot = (cq.Workplane("XY").workplane(offset=-PLATE_T - 1)
                .center(cx, TRIPOD_FROM_FRONT)
                .rect(SLOT_D + SLOT_DX, SLOT_D + SLOT_DY)
                .extrude(PLATE_T + 2)
                .edges("|Z").fillet(SLOT_D / 2 - 0.05))
        c = c.cut(slot)
    return c


# ── base (pivot at x=0, y=0, z=PIVOT_H; desk at z=0) ─────────────────────────
def make_base():
    b = (box(-BASE_W / 2, BASE_W / 2, -BASE_FRONT, BASE_BACK, 0, BASE_T)
         .edges("|Z").fillet(BASE_R)
         .faces(">Z").edges().fillet(2.0)
         .faces("<Z").edges().chamfer(0.6))

    xi, xo = GAP / 2, GAP / 2 + CHEEK_T
    for s in (1, -1):
        b = b.union(box(s * xi, s * xo, -EAR_R, EAR_R, BASE_T - 0.5, PIVOT_H))
        x_start = min(s * xi, s * xo)
        b = b.union(cyl(EAR_R, (x_start, 0, PIVOT_H), (1, 0, 0), CHEEK_T))
        g = (cq.Workplane(cq.Plane(origin=(0, GUSSET_T / 2, 0),
                                   xDir=(1, 0, 0), normal=(0, -1, 0)))
             .polyline([(s * xo, BASE_T - 0.5), (s * (xo + GUSSET_L), BASE_T - 0.5),
                        (s * xo, BASE_T + GUSSET_H)]).close()
             .extrude(GUSSET_T))
        b = b.union(g)

    b = b.cut(cyl(M5_CLR / 2, (-xo - 1, 0, PIVOT_H), (1, 0, 0), 2 * xo + 2))
    nut = (cq.Workplane("YZ").workplane(offset=xo - NUT_DEPTH)
           .center(0, PIVOT_H).transformed(rotate=(0, 0, 30))     # point-up hex: self-supporting
           .polygon(6, NUT_AF / math.cos(math.pi / 6))
           .extrude(NUT_DEPTH + 1))
    b = b.cut(nut)

    # PoE cable clip near the back edge (cable snaps in from above)
    yc = BASE_BACK - 12
    r_in = CABLE_D / 2 + 0.2
    r_out = r_in + 2.6
    zc = BASE_T + r_out - 1.0
    clip = cyl(r_out, (0, yc - 5, zc), (0, 1, 0), 10).union(
        box(-r_out, r_out, yc - 5, yc + 5, BASE_T - 0.5, zc))
    clip = clip.cut(cyl(r_in, (0, yc - 6, zc), (0, 1, 0), 12))
    clip = clip.cut(box(-0.45 * CABLE_D, 0.45 * CABLE_D, yc - 6, yc + 6, zc, zc + r_out + 1))
    b = b.union(clip)

    fx, fy = BASE_W / 2 - 14, 14
    for x in (-fx, fx):
        for y in (-BASE_FRONT + fy, BASE_BACK - fy):
            b = b.cut(cyl(FOOT_D / 2, (x, y, -0.01), (0, 0, 1), FOOT_DEPTH))
    return b


def to_assembly(wp, tilt_deg):
    """Cradle-frame object -> base frame, tilted up by tilt_deg about the pivot."""
    moved = wp.translate((0, -PIVOT_Y, PIVOT_H + PLATE_T + PIVOT_DROP))
    return moved.rotate((0, 0, PIVOT_H), (1, 0, PIVOT_H), -tilt_deg)


def camera_dummy():
    return box(-CAM_L / 2, CAM_L / 2, 0, CAM_D, 0, CAM_H)


def inter_vol(a, b):
    try:
        return a.intersect(b).val().Volume()
    except Exception:
        return 0.0


def overhang_area(wp, limit_deg=45.0, bed_eps=0.3):
    """Area (mm^2) of downward faces steeper than limit_deg from vertical, excluding the bed."""
    import numpy as np
    verts, tris = wp.val().tessellate(0.1, 0.2)
    V = np.array([(v.x, v.y, v.z) for v in verts])
    P = V[np.array(tris)]
    n = np.cross(P[:, 1] - P[:, 0], P[:, 2] - P[:, 0])
    area = np.linalg.norm(n, axis=1) / 2
    nz = n[:, 2] / (np.linalg.norm(n, axis=1) + 1e-12)
    on_bed = P[:, :, 2].max(axis=1) < V[:, 2].min() + bed_eps
    bad = (nz < -math.sin(math.radians(limit_deg))) & ~on_bed
    return float(area[bad].sum())


def render(parts, fname, elev, azim, title):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np
    from mpl_toolkits.mplot3d.art3d import Poly3DCollection

    light = np.array([0.35, -0.55, 0.75])
    light /= np.linalg.norm(light)
    polys, colors, allv = [], [], []
    for wp, color in parts:
        verts, tris = wp.val().tessellate(0.3, 0.3)
        V = np.array([(v.x, v.y, v.z) for v in verts])
        P = V[np.array(tris)]
        n = np.cross(P[:, 1] - P[:, 0], P[:, 2] - P[:, 0])
        n /= np.linalg.norm(n, axis=1, keepdims=True) + 1e-12
        shade = 0.30 + 0.70 * np.clip(n @ light, 0, 1)
        rgb = np.array(matplotlib.colors.to_rgb(color))
        polys.extend(P)
        colors.extend(np.clip(rgb[None, :] * shade[:, None], 0, 1))
        allv.append(V)
    fig = plt.figure(figsize=(8, 6), dpi=130)
    ax = fig.add_subplot(111, projection="3d")
    ax.add_collection3d(Poly3DCollection(polys, facecolors=colors, edgecolors="none"))
    A = np.vstack(allv)
    c, r = (A.min(0) + A.max(0)) / 2, (A.max(0) - A.min(0)).max() / 2
    ax.set_xlim(c[0] - r, c[0] + r); ax.set_ylim(c[1] - r, c[1] + r); ax.set_zlim(c[2] - r, c[2] + r)
    ax.set_box_aspect((1, 1, 1)); ax.view_init(elev, azim); ax.set_axis_off()
    ax.set_title(title)
    fig.savefig(fname, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def main():
    cradle = make_cradle()
    base = make_base()
    for name, wp in (("cradle", cradle), ("base", base)):
        assert len(wp.solids().vals()) == 1, f"{name} is not a single solid"
        assert wp.val().isValid(), f"{name} geometry invalid"

    # Fit / collision checks across the tilt range
    print("interference (mm^3) - should all be ~0:")
    for t in (-15, 0, 15, 30):
        cr, cam = to_assembly(cradle, t), to_assembly(camera_dummy(), t)
        print(f"  tilt {t:+3d} deg  cradle-base {inter_vol(cr, base):7.2f}  "
              f"camera-cradle {inter_vol(cam, cr):7.2f}  camera-base {inter_vol(cam, base):7.2f}")

    # Print orientations: base flat; cradle standing on its back edge
    cradle_p = cradle.rotate((0, 0, 0), (1, 0, 0), -90)
    bb = cradle_p.val().BoundingBox()
    cradle_p = cradle_p.translate((-(bb.xmin + bb.xmax) / 2, -(bb.ymin + bb.ymax) / 2, -bb.zmin))

    stl, step = OUT / "stl", OUT / "step"
    stl.mkdir(exist_ok=True); step.mkdir(exist_ok=True)
    cq.exporters.export(base, str(stl / "oak_stand_base.stl"), tolerance=0.02, angularTolerance=0.1)
    cq.exporters.export(cradle_p, str(stl / "oak_stand_cradle.stl"), tolerance=0.02, angularTolerance=0.1)
    cq.exporters.export(base, str(step / "oak_stand_base.step"))
    cq.exporters.export(cradle, str(step / "oak_stand_cradle.step"))

    for name, wp in (("base", base), ("cradle (print pose)", cradle_p)):
        b = wp.val().BoundingBox()
        print(f"{name:20s} {b.xlen:6.1f} x {b.ylen:6.1f} x {b.zlen:6.1f} mm  "
              f"vol {wp.val().Volume() / 1000:6.1f} cm^3  "
              f">45deg overhang {overhang_area(wp):6.1f} mm^2")

    cam_col, base_col, cradle_col = "#9aa0a6", "#3a7bd5", "#f28c28"
    render([(base, base_col), (to_assembly(cradle, 15), cradle_col),
            (to_assembly(camera_dummy(), 15), cam_col)],
           OUT / "preview_assembly.png", 18, -60, "Assembly (camera tilted up 15 deg)")
    render([(base, base_col), (to_assembly(cradle, 0), cradle_col)],
           OUT / "preview_parts.png", 28, -125, "Base + cradle (rear view, camera removed)")
    render([(base, base_col)], OUT / "preview_base_print.png", 30, -55, "Base - print as-is")
    render([(cradle_p, cradle_col)], OUT / "preview_cradle_print.png", 25, -60,
           "Cradle - print standing on its back edge")
    print("wrote STL/STEP/previews to", OUT)


if __name__ == "__main__":
    main()
