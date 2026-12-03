// Treddy (usbc_vert_40x26_prod) two-part enclosure, parametric.
// Coordinates = PCB coordinates (origin = board top-left outline corner,
// +X toward J2/MOTOR, +Y toward the USB-C edge, Z = 0 at the OUTSIDE of the
// base floor, +Z up; the board is single-sided F.Cu-only facing +Z).
// Board-derived numbers below are re-derived from ../board.kicad_pcb by
// sync_scad.py and verified by validate_enclosure.py, which fails if they drift.
//
// Print (FDM, no supports; PETG or ABS; plastic only, 2.4 GHz chip antenna inside):
//   base: floor on the bed, as modelled.
//   lid : FLIPPED (ceiling on the bed).  Use `part="lid_print"`.
//   openscad -D 'part="base"'      -o treddy_base.stl treddy_case.scad
//   openscad -D 'part="lid_print"' -o treddy_lid.stl  treddy_case.scad
// All text is the app font, Quicksand Bold (path relative to this file).
use <../../../../../kotlin/app/src/main/res/font/quicksand_bold.ttf>
txt_font = "Quicksand:style=Bold";
part = "both";   // "base" | "lid" | "lid_print" | "both" | "none"
labels = true;   // false = skip all text (the validator's fit probes do)

/* ----------------------------- board (from the PCB) ------------------- */
board_l = 52.0;
board_w = 26.0;
board_t = 1.60;
j1_yc   = 13.00;  // J1 (CONSOLE) mouth centre Y, jack open off X=0
j2_yc   = 13.00;  // J2 (MOTOR)   mouth centre Y, jack open off X=board_l
jack_front = -1.40;   // each jack's mouth face relative to its short edge (- = overhang)
jack_h  = 12.5;   // jack height above F.Cu board top (MJ56881 datasheet)
usb_xy  = [20.95, 22.45];  // J3 vertical top-entry USB-C receptacle centre
j3_h    = 10.50;  // J3 vertical shell height above F.Cu board top (GT-USB-7051A)
led1 = [15.70, 12.25];
led2 = [16.70, 9.00];

/* ----------------------------- enclosure ------------------------------ */
gap      = 0.2;    // print clearance used everywhere
wall_x   = 1.2;    // X end walls: gap (0.2) + wall_x (1.2) = 1.40 -> flush with RJ45 mouths
wall_y0  = 1.2;    // Y=0 wall (symmetric; onboard chip antenna J4 needs no FPC pocket)
wall_y1  = 1.2;    // Y=board_w wall (solid unbroken perimeter wall around vertical J3)
floor_t  = 1.2;    // floor: solid 1.2 mm
ceil_t   = 1.2;    // ceiling: keeps 0.80 mm solid plastic under 0.4 mm engraved labels
half_x   = (wall_x  - gap) / 2;  // 0.50: lap joint half on X walls
half_y0  = (wall_y0 - gap) / 2;  // 0.50: lap joint half on Y=0 wall
half_y1  = (wall_y1 - gap) / 2;  // 0.50: lap joint half on Y=board_w wall
edge_ch  = 0.8;    // 45 deg top/bottom outer perimeter chamfers (support-free FDM)
seam_ch  = 0.3;    // 45 deg V-groove reveal on both halves at Z = zl parting seam
// interior (cavity) bounds in PCB coordinates
xi0 = -gap;                                 // -0.2
xi1 = board_l + gap;                        // 52.2
yi0 = -gap;                                 // -0.2
yi1 = board_w + gap;                        // 26.2
// Z levels
under   = 0.4;                              // floor top -> board underside (bare B.Cu test pads)
zb0     = floor_t + under;                  // 1.60 board underside
zbt     = zb0 + board_t;                    // 3.20 board top (F.Cu)
head    = 12.7;                             // board top -> ceiling (jack 12.5 + 0.20 clearance)
zc      = zbt + head;                       // 15.90 ceiling inner face
z_top   = zc + ceil_t;                      // 17.10 outer top
z1      = zbt + 0.1;                        // 3.30 base shoulder (lap start)
lap     = 4.0;
zl      = z1 + lap;                         // 7.30 base wall top / parting reveal
corner_r = 2.0;

// RJ45 opening in each short wall.  Because the MJ56881 mouths sit flush with
// the outer end wall faces (jack_front = -1.40), the front 1.40 mm of the jack
// body (15.2 wide x 12.5 high) passes through the end wall, so the opening clears
// the full jack body with 0.2 mm gap on each side and above.
rj_w  = 15.6;
rj_z0 = zbt - 0.05;
rj_h  = head + 0.05;  // top at zc (board top + 12.7)

// Top-entry vertical USB-C sculpted funnel well + tight dust-sealing cuff around J3
// (GT-USB-7051A stainless steel barrel: 8.94 x 3.20 mm, R1.60 ends, top at zbt + 10.50 = 13.70 mm).
// Upper well (12.80 x 7.00 mm, R3.20) admits standard 12.4 x 6.6 mm molded USB-C plugs all the way
// to J3's top rim, then funnels inward at ~45 deg to a 9.34 x 3.60 mm (R1.80) cuff that hugs J3's
// steel barrel with a tight 0.20 mm radial clearance down 3.20 mm — sealing off the PCB cavity.
usb_w          = 12.80;
usb_d          = 7.00;
usb_r          = 3.20;
usb_bevel      = 0.50;
usb_cuff_w     = 9.34;                   // 8.94 + 2*gap (0.20 mm radial hug around J3 barrel)
usb_cuff_d     = 3.60;                   // 3.20 + 2*gap
usb_cuff_r     = 1.80;                   // 1.60 + gap (exact concentric offset of GT-USB-7051A)
usb_funnel_z1  = zbt + j3_h - 0.15;      // 13.55 (0.15 mm below J3 rim: plug seats on steel, not plastic)
usb_funnel_z0  = usb_funnel_z1 - 1.75;   // 11.80 (~44.7 deg support-free inward funnel)
usb_cuff_z0    = usb_funnel_z0 - 1.30;   // 10.50 (3.20 mm vertical engagement around J3 barrel)
usb_collar_t   = 0.80;                   // upper well wall thickness (clears J1 at X >= 13.75)
usb_cuff_t     = 1.10;                   // lower cuff wall thickness (>= 1.10 mm everywhere)
usb_lead_in    = 0.30;                   // 45 deg bottom chamfer to self-guide lid over J3 on snap-fit

// board support below (ledges) and clamp above (feet): [edge, a, b]
// edge: "y0","y1","x0","x1"; a..b = free span along that edge.
ledge_in = 0.7;    // how far a ledge/foot overlaps the board edge
ledges = [["y0", 0.6, 12.6], ["y0", 20.0, 32.0], ["y0", 39.4, 51.4], ["y1", 0.6, 12.6], ["y1", 20.0, 32.0], ["y1", 39.4, 51.4], ["x0", 6.5, 19.5], ["x1", 6.5, 19.5]];
feet   = [["y0", 9.2, 22.1], ["y0", 36.6, 38.7], ["y0", 45.1, 51.4], ["y1", 0.6, 13.1], ["y1", 40.5, 43.5], ["y1", 46.4, 48.3]];
foot_in = 0.7;

lab_depth = 0.4;

// discrete light-pipe tubes on the lid, over diagonal LED1/LED2 (zbt+2.80 clears K2 at 2.3 mm)
lp_od     = 2.4;
lp_id     = 1.4;
lp_bottom = zbt + 2.80;  // 6.00 (0.50 mm above K2 top at 5.50)

// snap bumps (skirt) + windows (tongue), Y walls only (clear of Y-edge jacks & corners)
snap_x = [12.0, 40.0];
snap_w = 5.0;
snap_z = z1 + 2.2;
bump   = 0.5;

$fn = 40;

module rrect(x0, y0, x1, y1, h, r) {
  hull() for (x = [x0 + r, x1 - r], y = [y0 + r, y1 - r])
    translate([x, y, 0]) cylinder(h = h, r = r);
}
module rrect_chamfer(x0, y0, x1, y1, h, r, ch_bot = 0, ch_top = 0) {
  hull() {
    if (ch_bot > 0) rrect(x0 + ch_bot, y0 + ch_bot, x1 - ch_bot, y1 - ch_bot, 0.01, max(0.2, r - ch_bot));
    translate([0, 0, ch_bot]) rrect(x0, y0, x1, y1, 0.01, r);
    translate([0, 0, h - ch_top - 0.01]) rrect(x0, y0, x1, y1, 0.01, r);
    if (ch_top > 0) translate([0, 0, h - 0.01]) rrect(x0 + ch_top, y0 + ch_top, x1 - ch_top, y1 - ch_top, 0.01, max(0.2, r - ch_top));
  }
}
module outer(h) rrect(xi0 - wall_x, yi0 - wall_y0, xi1 + wall_x, yi1 + wall_y1, h, corner_r);
module outer_ch(h, ch_bot = 0, ch_top = 0)
  rrect_chamfer(xi0 - wall_x, yi0 - wall_y0, xi1 + wall_x, yi1 + wall_y1, h, corner_r, ch_bot, ch_top);
module cavity_asym(ix, iy0, iy1, h) rrect(xi0 - ix, yi0 - iy0, xi1 + ix, yi1 + iy1, h, 0.5 + max(ix, max(iy0, iy1)));
module cavity(inflate, h) cavity_asym(inflate, inflate, inflate, h);

module rj_openings() {
  for (s = [0, 1]) {
    xa = s == 0 ? xi0 - wall_x - 1 : xi1 - 1;
    yc = s == 0 ? j1_yc : j2_yc;
    translate([xa, yc - rj_w/2, rj_z0]) cube([wall_x + 2, rj_w, rj_h]);
  }
}

module usb_stadium_2d(w, d, r) {
  hull() for (sx = [-1, 1], sy = [-1, 1])
    translate([usb_xy[0] + sx * (w/2 - r), usb_xy[1] + sy * (d/2 - r)]) circle(r = r, $fn = 28);
}

module usb_well_cutout() {
  // Upper straight stadium pocket for plug overmold down to 0.15 mm below J3 top rim
  translate([0, 0, usb_funnel_z1 - 0.01])
    linear_extrude(z_top - usb_funnel_z1 + 1.0)
      usb_stadium_2d(usb_w, usb_d, usb_r);
  // 45-degree top lead-in bevel at z_top
  hull() {
    translate([0, 0, z_top - usb_bevel])
      linear_extrude(0.01) usb_stadium_2d(usb_w, usb_d, usb_r);
    translate([0, 0, z_top + 0.05])
      linear_extrude(0.01) usb_stadium_2d(usb_w + 2 * (usb_bevel + 0.05), usb_d + 2 * (usb_bevel + 0.05), usb_r + usb_bevel + 0.05);
  }
  // Support-free 45-degree inner funnel closing down to J3's steel barrel
  hull() {
    translate([0, 0, usb_funnel_z0])
      linear_extrude(0.01) usb_stadium_2d(usb_cuff_w, usb_cuff_d, usb_cuff_r);
    translate([0, 0, usb_funnel_z1])
      linear_extrude(0.01) usb_stadium_2d(usb_w, usb_d, usb_r);
  }
  // Tight 0.20 mm sealing cuff around J3 barrel + 45-deg bottom assembly lead-in chamfer
  translate([0, 0, usb_cuff_z0 - 0.5])
    linear_extrude(usb_funnel_z0 - usb_cuff_z0 + 0.51)
      usb_stadium_2d(usb_cuff_w, usb_cuff_d, usb_cuff_r);
  hull() {
    translate([0, 0, usb_cuff_z0 - 0.05])
      linear_extrude(0.01) usb_stadium_2d(usb_cuff_w + 2 * (usb_lead_in + 0.05), usb_cuff_d + 2 * (usb_lead_in + 0.05), usb_cuff_r + usb_lead_in + 0.05);
    translate([0, 0, usb_cuff_z0 + usb_lead_in])
      linear_extrude(0.01) usb_stadium_2d(usb_cuff_w, usb_cuff_d, usb_cuff_r);
  }
}

module usb_collar_solid() {
  intersection() {
    union() {
      // Upper plug-well wall down to funnel shoulder
      translate([0, 0, usb_funnel_z1 - 0.40])
        linear_extrude(zc - (usb_funnel_z1 - 0.40) + 0.05)
          usb_stadium_2d(usb_w + 2 * usb_collar_t, usb_d + 2 * usb_collar_t, usb_r + usb_collar_t);
      // 45-degree sculpted outer transition between upper well and lower cuff
      hull() {
        translate([0, 0, usb_funnel_z0 - 0.40])
          linear_extrude(0.01)
            usb_stadium_2d(usb_cuff_w + 2 * usb_cuff_t, usb_cuff_d + 2 * usb_cuff_t, usb_cuff_r + usb_cuff_t);
        translate([0, 0, usb_funnel_z1 - 0.40])
          linear_extrude(0.01)
            usb_stadium_2d(usb_w + 2 * usb_collar_t, usb_d + 2 * usb_collar_t, usb_r + usb_collar_t);
      }
      // Lower cuff wall hugging J3's stainless steel barrel
      translate([0, 0, usb_cuff_z0])
        linear_extrude(usb_funnel_z0 - 0.39 - usb_cuff_z0)
          usb_stadium_2d(usb_cuff_w + 2 * usb_cuff_t, usb_cuff_d + 2 * usb_cuff_t, usb_cuff_r + usb_cuff_t);
    }
    translate([0, 0, usb_cuff_z0 - 0.1]) cavity(0.02, z_top);
  }
}

// block hugging an edge, from the wall inward to `depth` past the board edge
module edge_block(e, a, b, depth, z0, h, ext = 1) {
  if (e == "y0") translate([a, yi0 - ext, z0]) cube([b - a, ext + depth - yi0, h]);
  if (e == "y1") translate([a, board_w - depth, z0]) cube([b - a, yi1 + ext - (board_w - depth), h]);
  if (e == "x0") translate([xi0 - ext, a, z0]) cube([ext + depth - xi0, b - a, h]);
  if (e == "x1") translate([board_l - depth, a, z0]) cube([xi1 + ext - (board_l - depth), b - a, h]);
}

/* ----------------------------- base ----------------------------------- */
module base_kicad() {
  difference() {
    union() {
      difference() {
        outer_ch(zl, ch_bot = edge_ch, ch_top = seam_ch);
        translate([0, 0, floor_t]) cavity(0, zl);
        // lap: above z1 only the outer half of the wall remains
        translate([0, 0, z1]) cavity_asym(half_x + gap, half_y0 + gap, half_y1 + gap, zl);
      }
      // board ledges (under the board edge)
      for (l = ledges) intersection() {
        edge_block(l[0], l[1], l[2], ledge_in, floor_t - 0.01, zb0 - floor_t + 0.01);
        cavity(0.3, zl);
      }
    }
    rj_openings();
    // snap windows through the tongue (Y walls)
    for (x = snap_x) {
      translate([x - snap_w/2 - 0.2, yi0 - wall_y0 - 0.5, snap_z - 0.7]) cube([snap_w + 0.4, half_y0 + 0.52, 1.4]);
      translate([x - snap_w/2 - 0.2, yi1 + wall_y1 - half_y1 - 0.02, snap_z - 0.7]) cube([snap_w + 0.4, half_y1 + 0.52, 1.4]);
    }
  }
}

/* ----------------------------- lid ------------------------------------ */
module lid_kicad() {
  difference() {
    union() {
      difference() {
        union() {
          translate([0, 0, zl]) outer_ch(z_top - zl, ch_bot = seam_ch, ch_top = edge_ch);
          // inner-half skirt down into the lap
          translate([0, 0, z1 + 0.15]) difference() {
            cavity_asym(half_x, half_y0, half_y1, zl - z1 - 0.15 + 0.01);
            translate([0, 0, -1]) cavity(0, zl - z1 + 2);
          }
        }
        translate([0, 0, zl - 0.02]) cavity(0, zc - zl + 0.02);
      }
      // snap bumps on the skirt outer face (45 degree ramps both ways)
      for (x = snap_x) {
        bump_prism(x, yi0 - half_y0, -1);
        bump_prism(x, yi1 + half_y1, +1);
      }
      // clamp feet: lid skirt end, inward over the board top (gusset 45 deg)
      for (f = feet) foot(f[0], f[1], f[2]);
      // protective interior collar around the top-entry vertical USB-C plug well
      usb_collar_solid();
      // two discrete light-pipe tubes above diagonal LED1/LED2
      for (p = [led1, led2])
        translate([p[0], p[1], lp_bottom]) cylinder(h = zc - lp_bottom + 0.5, d = lp_od);
    }
    rj_openings();
    usb_well_cutout();
    for (p = [led1, led2])
      translate([p[0], p[1], lp_bottom - 1]) cylinder(h = z_top - lp_bottom + 2, d = lp_id);
    // labels, engraved 0.4 deep into the top face (mirrored inside KiCad Y-down so lid() reads normal)
    if (labels) {
      translate([30.5, 8.2, z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) text("Treddy", size = 4.6, halign = "center", valign = "center", font = txt_font);
      translate([6.2, j1_yc, z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) text("CONSOLE", size = 1.75, halign = "center", valign = "center", font = txt_font);
      translate([board_l - 6.2, j2_yc, z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) text("MOTOR", size = 1.75, halign = "center", valign = "center", font = txt_font);
      translate([33.2, usb_xy[1], z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) text("USB-C", size = 1.65, halign = "center", valign = "center", font = txt_font);
    }
  }
}

module bump_prism(x, y, dir) {
  // profile in (outward, z); extruded along X by snap_w
  translate([x - snap_w/2, y, snap_z])
    rotate([90, 0, 90]) linear_extrude(snap_w)
      polygon([[0, -bump], [dir * bump, -0.1], [dir * bump, 0.1], [0, bump]]);
}

function foot_reach(e) =
  e == "y1" ? yi1 - (board_w - foot_in) :
  e == "y0" ? foot_in - yi0 :
  e == "x1" ? xi1 - (board_l - foot_in) : foot_in - xi0;

function foot_ext(e) =
  e == "y0" ? half_y0 :
  e == "y1" ? half_y1 : half_x;

module foot(e, a, b) {
  // flat contact face z1 (0.1 above the board top), 45 degree gusset up the
  // wall so the lid prints (flipped) without supports
  r = foot_reach(e);
  ex = foot_ext(e);
  hull() {
    edge_block(e, a, b, foot_in, z1, 0.01, ex);
    edge_block(e, a, b, foot_in - r, z1 + r, 0.01, ex);
  }
}

// Convert KiCad (Y-down) coordinates into true right-handed physical space matching the PCB.
module base() { translate([0, board_w, 0]) mirror([0, 1, 0]) base_kicad(); }
module lid()  { translate([0, board_w, 0]) mirror([0, 1, 0]) lid_kicad(); }

if (part == "base") base();
else if (part == "lid") lid();
else if (part == "lid_print") translate([0, board_w, z_top]) rotate([180, 0, 0]) lid();
else if (part == "both") { base(); lid(); }
