// CouplerTap Rev F two-part enclosure (coupler-sized), parametric.
// Coordinates = PCB coordinates (origin = board top-left outline corner,
// +X toward J2/MOTOR, +Y toward the USB-C edge, Z = 0 at the OUTSIDE of the
// base floor, +Z up; the board's top (jack) side faces +Z).  Board-derived
// numbers below are re-derived from kicad/CouplerTap.kicad_pcb by
// validate_enclosure.py, which fails if they drift.
//
// Print (FDM, no supports; PETG or ABS; plastic only, 2.4 GHz antenna inside):
//   base: floor on the bed, as modelled.
//   lid : FLIPPED (ceiling on the bed).  Use `part="lid_print"`.
//   openscad -D 'part="base"'      -o couplertap_base.stl couplertap_case.scad
//   openscad -D 'part="lid_print"' -o couplertap_lid.stl  couplertap_case.scad
part = "both";   // "base" | "lid" | "lid_print" | "both" | "none"

/* ----------------------------- board (from the PCB) ------------------- */
board_l = 38.4;
board_w = 25.0;
board_t = 1.6;
j1_yc   = 7.92;   // J1 (CONSOLE) mouth centre Y, jack open off X=0
j2_yc   = 7.92;   // J2 (MOTOR)  mouth centre Y, jack open off X=board_l
jack_overhang = 0.07;  // jack mouths overhang each short edge
jack_h  = 13.4;   // jack height above the board top
usb_xc  = 5.66;   // J3 USB-C centre X
usb_mouth_y = 25.47;   // J3 shell front (0.47 mm beyond the Y=25 edge)
led1 = [27.60, 24.00];
led2 = [31.60, 24.00];
under_h = 4.0;    // tallest thing under the board (U1 + antenna connector)

/* ----------------------------- enclosure ------------------------------ */
wall   = 1.5;
gap    = 0.2;      // print clearance used everywhere
half   = (wall - gap) / 2;      // 0.65: each half of the lap joint
// interior (cavity) bounds in PCB coordinates
xi0 = -jack_overhang - gap;                 // -0.27
xi1 = board_l + jack_overhang + gap;        // 38.67
yi0 = -gap;                                 // -0.2   (Y=0 side: antenna wall)
yi1 = usb_mouth_y + gap;                    // 25.67  (USB-C side)
// Z levels
floor_t = 1.5;
under   = 4.3;                              // floor top -> board underside
zb0     = floor_t + under;                  // 5.8  board underside
zbt     = zb0 + board_t;                    // 7.4  board top
head    = 13.6;                             // board top -> ceiling (jack 13.4)
zc      = zbt + head;                       // 21.1 ceiling inner face
z_top   = zc + wall;                        // 22.6
z1      = zbt + 0.1;                        // 7.5  base shoulder (lap start)
lap     = 4.0;
zl      = z1 + lap;                         // 11.5 base wall top
corner_r = 2.0;

// RJ45 opening in each short wall: plug + latch (plug 11.7 wide, ~14 tall)
rj_w = 12.8;
rj_z0 = zbt - 0.3;
rj_h  = 14.0;
// USB-C opening in the Y=25 wall: cable overmold (spec max 12.35 x 6.5)
usb_ow = 12.8;
usb_oh = 6.6;       // z span zbt-1.7 .. zbt+4.9: plug centred 1.6 above the board,
                   // 6.5 mm overmold (the lower 1.7 mm hangs below the board top)
usb_ox = 5.66;     // opening centre X = J3 centre; reaches X=-0.69, into the
                   // 2.0 mm rounded corner, leaving 1.08 mm of corner wall

// board support below (ledges) and clamp above (feet): [edge, a, b]
// edge: "y0","y1","x0","x1"; a..b = free span along that edge.
ledge_in = 0.7;    // how far a ledge/foot overlaps the board edge
ledges = [["y1", 12.6, 22.0], ["y0", 16.0, 23.0], ["x1", 11.0, 19.0], ["x0", 16.0, 25.0]];
feet   = [["y1", 33.2, 38.0], ["x1", 16.4, 24.4]];
foot_in = 0.7;

// light-pipe tubes on the lid, over LED1/LED2
lp_od = 3.0;
lp_id = 1.5;
lp_bottom = zbt + 1.2;   // clear of the 0402 parts (top ~0.6 above board)

// FPC antenna on the INSIDE of the Y=0 wall, above the board plane.
ant_x0 = 3.0;  ant_l = 35.0;     // 35 x 6 mm FPC
ant_z0 = zbt + 5.2;  ant_h = 6.0;
ant_pocket = 0.4;                 // pocket depth into the wall
ant_slop = 0.4;
// pigtail groove from the antenna feed end down to the module
groove_x = 3.0; groove_w = 2.0; groove_depth = 1.1; tongue_groove = 0.3; groove_z0 = floor_t + 1.0;

// snap bumps (skirt) + windows (tongue), Y walls only
snap_x = [10.0, 29.0];
snap_w = 5.0;
snap_z = z1 + 2.2;
bump = 0.5;

$fn = 40;

module rrect(x0, y0, x1, y1, h, r) {
  hull() for (x = [x0 + r, x1 - r], y = [y0 + r, y1 - r])
    translate([x, y, 0]) cylinder(h = h, r = r);
}
module outer(h) rrect(xi0 - wall, yi0 - wall, xi1 + wall, yi1 + wall, h, corner_r);
module cavity(inflate, h) rrect(xi0 - inflate, yi0 - inflate, xi1 + inflate, yi1 + inflate, h, 0.5 + inflate);

module rj_openings() {
  for (s = [0, 1]) {
    xa = s == 0 ? xi0 - wall - 1 : xi1 - 1;
    yc = s == 0 ? j1_yc : j2_yc;
    translate([xa, yc - rj_w/2, rj_z0]) cube([wall + 2, rj_w, rj_h]);
  }
}
module usb_opening() {
  translate([usb_ox - usb_ow/2, yi1 - 0.5, zbt - 1.7]) cube([usb_ow, wall + 1.5, usb_oh]);
}

// block hugging an edge, from the wall inward to `depth` past the board edge
module edge_block(e, a, b, depth, z0, h, ext = 1) {
  if (e == "y0") translate([a, yi0 - ext, z0]) cube([b - a, ext + depth - yi0, h]);
  if (e == "y1") translate([a, board_w - depth, z0]) cube([b - a, yi1 + ext - (board_w - depth), h]);
  if (e == "x0") translate([xi0 - ext, a, z0]) cube([ext + depth - xi0, b - a, h]);
  if (e == "x1") translate([board_l - depth, a, z0]) cube([xi1 + ext - (board_l - depth), b - a, h]);
}

/* ----------------------------- base ----------------------------------- */
module base() {
  difference() {
    union() {
      difference() {
        outer(zl);
        translate([0, 0, floor_t]) cavity(0, zl);
        // lap: above z1 only the outer half of the wall remains
        translate([0, 0, z1]) cavity(wall - half, zl);
      }
      // board ledges (under the board edge)
      for (l = ledges) intersection() {
        edge_block(l[0], l[1], l[2], ledge_in, floor_t - 0.01, zb0 - floor_t + 0.01);
        translate([0, 0, 0]) cavity(0.3, zl);
      }
    }
    rj_openings();
    usb_opening();
    // snap windows through the tongue (Y walls)
    for (x = snap_x) for (y = [yi0 - wall - 0.5, yi1 + wall - half - 0.02])
      translate([x - snap_w/2 - 0.2, y, snap_z - 0.7]) cube([snap_w + 0.4, half + 0.52, 1.4]);
    // pigtail groove through the base wall (Y=0)
    translate([groove_x - groove_w/2, yi0 - groove_depth, groove_z0]) cube([groove_w, groove_depth + 1, z1 + 0.01 - groove_z0]);
    // shallow groove in the tongue's inner face (lap zone) for the same cable
    translate([groove_x - groove_w/2, yi0 - wall + half - 0.01 - tongue_groove + 0.0, z1 - 0.01])
      cube([groove_w, tongue_groove + 0.02, lap + 1]);
  }
}

/* ----------------------------- lid ------------------------------------ */
module lid() {
  difference() {
    union() {
      difference() {
        union() {
          translate([0, 0, zl]) outer(z_top - zl);
          // inner-half skirt down into the lap
          translate([0, 0, z1 + 0.15]) difference() {
            cavity(half, zl - z1 - 0.15 + 0.01);
            translate([0, 0, -1]) cavity(0, zl - z1 + 2);
          }
        }
        translate([0, 0, zl - 0.02]) cavity(0, zc - zl + 0.02);
      }
      // snap bumps on the skirt outer face (45 degree ramps both ways)
      for (x = snap_x) {
        bump_prism(x, yi0 - half, -1);
        bump_prism(x, yi1 + half, +1);
      }
      // clamp feet: lid skirt end, inward over the board top (gusset 45 deg)
      for (f = feet) foot(f[0], f[1], f[2]);
      // light-pipe tubes
      for (p = [led1, led2]) translate([p[0], p[1], lp_bottom]) cylinder(h = zc - lp_bottom + 0.5, d = lp_od);
    }
    rj_openings();
    usb_opening();
    for (p = [led1, led2]) translate([p[0], p[1], lp_bottom - 1]) cylinder(h = z_top - lp_bottom + 2, d = lp_id);
    // antenna pocket + pigtail groove in the lid wall (Y=0)
    translate([ant_x0 - ant_slop/2, yi0 - ant_pocket, ant_z0 - ant_slop/2])
      cube([ant_l + ant_slop, ant_pocket + 1, ant_h + ant_slop]);
    translate([groove_x - groove_w/2, yi0 - groove_depth, zl - 0.5])
      cube([groove_w, groove_depth + 1, ant_z0 + 1 - zl + 0.5]);
    // pigtail notch through the skirt where it crosses the lap
    translate([groove_x - groove_w/2, yi0 - half - 0.02, z1 - 1])
      cube([groove_w, half + 0.04, zl - z1 + 1.02]);
    // labels, engraved 0.4 deep into the top face
    translate([9.6, 8.0, z_top - 0.4]) linear_extrude(1) text("CONSOLE", size = 2.4, halign = "center", valign = "center", font = "Liberation Sans:style=Bold");
    translate([29.4, 8.0, z_top - 0.4]) linear_extrude(1) text("MOTOR", size = 2.4, halign = "center", valign = "center", font = "Liberation Sans:style=Bold");
  }
}

module bump_prism(x, y, dir) {
  // profile in (outward, z); extruded along X by snap_w
  translate([x - snap_w/2, y, snap_z])
    rotate([90, 0, 90]) linear_extrude(snap_w)
      polygon([[0, -bump - 0.0], [dir * bump, -0.1], [dir * bump, 0.1], [0, bump + 0.0]]);
}

function foot_reach(e) =
  e == "y1" ? yi1 - (board_w - foot_in) :
  e == "y0" ? foot_in - yi0 :
  e == "x1" ? xi1 - (board_l - foot_in) : foot_in - xi0;

module foot(e, a, b) {
  // flat contact face z1 (0.1 above the board top), 45 degree gusset up the
  // wall so the lid prints (flipped) without supports
  r = foot_reach(e);
  hull() {
    edge_block(e, a, b, foot_in, z1, 0.01, half);
    edge_block(e, a, b, foot_in - r, z1 + r, 0.01, half);
  }
}

if (part == "base") base();
else if (part == "lid") lid();
else if (part == "lid_print") translate([0, 0, z_top]) mirror([0, 0, 1]) lid();
else if (part == "both") { base(); lid(); }
