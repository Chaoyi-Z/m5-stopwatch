# OAK-D Pro PoE desk stand

A 3D-printable, tilt-adjustable desk stand for the **Luxonis OAK-D Pro PoE** camera.
It's meant for face and presence detection at a desk, with the camera aimed up at the user.

![assembly](preview_assembly.png)

## Files

| File | Use |
|------|-----|
| `stl/oak_stand_base.stl` | Print as-is (flat on the bed) |
| `stl/oak_stand_cradle.stl` | Already oriented: stands on its back edge |
| `step/*.step` | Editable CAD for Fusion, SolidWorks or FreeCAD |
| `oak_stand.py` | Parametric source (CadQuery). Edit the numbers at the top and re-run |

## Hardware

- 1 × **¼"-20 × ½" camera screw**, plus an optional ¼" flat washer. The camera's thread is 7 mm deep, and the 6 mm cradle plate gives about 5 mm of thread engagement, so it won't bottom out.
- 1 × **M5 × 25 bolt** and 1 × **M5 hex nut** for the tilt hinge. The nut drops into a trap.
- Optional: 4 × **10 mm stick-on rubber feet**. The base has recesses for them.

## Print settings

- PETG or PLA, 0.2 mm layers, **4 walls**, 30–40 % gyroid infill.
- **No supports.** The cradle's hinge underside is shaped at 45° so it prints standing up.
- Use extra infill or walls on the base: the weight keeps the stiff PoE cable from tipping it.

## Assembly

1. Push the M5 nut into the hex trap on the side of the base fork.
2. Slide the cradle's tongue between the fork cheeks and insert the M5 bolt. Tighten it just enough that the tilt holds.
3. Set the camera in the cradle, front glass toward the front lip. The tripod thread is **off-centre** (about 18 mm from one end), so the cradle has a slot at each end. Use whichever one lines up.
4. Drive the ¼"-20 screw up through that slot from underneath.
5. Plug in the PoE cable and snap it into the clip at the back of the base. The clip takes the cable's pull so it doesn't tug the camera.

## Before you print: check one measurement

The tripod-hole position was scaled from the Luxonis drawing (datasheet NG9097 Rev. 2, Fig. 5):
**17.9 mm from the nearest end, 17.0 mm back from the front glass.** The slots allow about ±1 mm and ±1.5 mm of error.
Measure it with a ruler. If it's further off, change `TRIPOD_FROM_END` / `TRIPOD_FROM_FRONT`
in `oak_stand.py` and regenerate:

```bash
python oak_stand.py
```

Other useful knobs: `PIVOT_H` (stand height, default puts the lenses ~100 mm above the desk),
`CABLE_D` (your PoE cable's diameter), `CLR` (fit clearance).

The script also checks for collisions between the camera, cradle and base across a −15° to +30° tilt range. All of them should come out at 0.
