#!/usr/bin/python3
"""Throwaway 4-layer board for proving autoroute.py: SMD parts on both sides."""
import sys, pcbnew
from pcbnew import FromMM, VECTOR2I

out = sys.argv[1]
b = pcbnew.BOARD()
b.SetCopperLayerCount(4)
for (x1, y1, x2, y2) in [(0,0,30,0),(30,0,30,20),(30,20,0,20),(0,20,0,0)]:
    s = pcbnew.PCB_SHAPE(b); s.SetShape(pcbnew.SHAPE_T_SEGMENT)
    s.SetLayer(pcbnew.Edge_Cuts); s.SetStart(VECTOR2I(FromMM(x1),FromMM(y1)))
    s.SetEnd(VECTOR2I(FromMM(x2),FromMM(y2))); b.Add(s)
nets = {}
def net(n):
    if n not in nets:
        ni = pcbnew.NETINFO_ITEM(b, n); b.Add(ni); nets[n] = ni
    return nets[n]
FP = "/usr/share/kicad/footprints"
def place(ref, lib, name, x, y, back, padnets):
    f = pcbnew.FootprintLoad(f"{FP}/{lib}.pretty", name)
    f.SetReference(ref); b.Add(f)
    f.SetPosition(VECTOR2I(FromMM(x), FromMM(y)))
    if back: f.Flip(f.GetPosition(), False)
    for p in f.Pads():
        n = padnets.get(p.GetNumber())
        if n: p.SetNet(net(n))
# 8 resistors top, 8 caps bottom, 2 SOT-23 top, chained by nets
for i in range(8):
    place(f"R{i}", "Resistor_SMD", "R_0402_1005Metric", 4+i*3, 5, False,
          {"1": f"N{i}", "2": f"N{(i+1)%8}"})
    place(f"C{i}", "Capacitor_SMD", "C_0402_1005Metric", 4+i*3, 15, True,
          {"1": f"N{(i+3)%8}", "2": "GND"})
place("Q1", "Package_TO_SOT_SMD", "SOT-23", 8, 10, False, {"1":"N0","2":"GND","3":"N4"})
place("Q2", "Package_TO_SOT_SMD", "SOT-23", 22, 10, True, {"1":"N2","2":"GND","3":"N6"})
place("U1", "Package_SO", "SOIC-8_3.9x4.9mm_P1.27mm", 15, 10, False,
      {"1":"N1","2":"N5","3":"N7","4":"GND","5":"N3","6":"N0","7":"N6","8":"N2"})
b.Save(out)
