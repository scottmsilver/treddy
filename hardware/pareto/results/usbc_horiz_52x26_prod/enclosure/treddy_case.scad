// Treddy (usbc_horiz_52x26_prod) two-part enclosure, parametric.
// Coordinates = PCB coordinates (origin = board top-left outline corner,
// +X toward J2/MOTOR, +Y toward the South USB-C edge, Z = 0 at the OUTSIDE
// of the base floor, +Z up; the board is single-sided F.Cu-only facing +Z).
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
board_l = 60.0;
board_w = 26.0;
board_t = 1.60;
j1_yc   = 13.00;  // J1 (CONSOLE) mouth centre Y, jack open off X=0
j2_yc   = 13.00;  // J2 (MOTOR)   mouth centre Y, jack open off X=board_l
jack_front = -1.40;   // each jack's mouth face relative to its short edge (- = overhang)
jack_h  = 12.5;
usb_xc  = 20.50;      // J3 (TYPE-C-31-M-12) horizontal centre X along South edge
usb_mouth_y = 27.37;  // J3 F.Fab mouth face Y (flush with outer South wall yi1 + wall_y1)
j3_h    = 3.26;       // J3 horizontal metal shell height above F.Cu
led1    = [28.00, 5.20];
led2    = [32.00, 5.20];

/* ----------------------------- enclosure ------------------------------ */
gap      = 0.2;             // PCB-to-inner-wall clearance
wall_x   = 1.2;             // X end walls (dead flush with MJ56881 -1.40 mm overhang)
wall_y0  = 1.2;             // North side wall (symmetric)
wall_y1  = 1.2;             // South side wall (flush with TYPE-C-31-M-12 mouth at 27.40)
floor_t  = 1.2;
ceil_t   = 1.2;
half_x   = (wall_x  - gap) / 2;  // 0.50 (outer base tongue / inner lid skirt)
half_y0  = (wall_y0 - gap) / 2;  // 0.50
half_y1  = (wall_y1 - gap) / 2;  // 0.50
edge_ch  = 0.8;             // outer bottom & top 45 deg edge chamfers
seam_ch  = 0.3;             // 45 deg V-groove reveal at the waist zl

xi0 = -gap;
xi1 = board_l + gap;
yi0 = -gap;
yi1 = board_w + gap;

under   = 0.4;              // air space below B.Cu (bare test pads & solder margin)
zb0     = floor_t + under;  // 1.60  board underside
zbt     = zb0 + board_t;    // 3.20  board top (F.Cu)
head    = 12.7;             // F.Cu -> inner ceiling (+0.20 mm over J1/J2 12.5 mm jacks)
zc      = zbt + head;       // 15.90 inner ceiling
z_top   = zc + ceil_t;      // 17.10 outer top (with two 1.40 mm optical LED bores over LED1/LED2)
z1      = zbt + 0.1;        // 3.30  lap bottom (= clamp foot face)
lap     = 4.0;
zl      = z1 + lap;         // 7.30  waist seam

corner_r = 2.0;

// RJ45 end-wall openings (full-height rectangular notches through 1.20 mm X walls)
rj_w  = 15.6;
rj_z0 = zbt - 0.05;
rj_h  = head + 0.05;

// Flush side-entry horizontal USB-C pill slot in Y=board_w South wall
usb_ow    = 9.34;                    // 8.94 + 2*0.20 clearance
usb_oh    = 3.66;                    // 3.26 + 2*0.20 clearance
usb_r     = 1.45;                    // 1.25 + 0.20 clearance
usb_bevel = 0.30;                    // 45 deg outer mouth chamfer
usb_zc    = zbt + j3_h / 2;          // 4.83 mm (shell centerline)
usb_z0    = usb_zc - usb_oh / 2;     // 3.00 mm
usb_z1    = usb_zc + usb_oh / 2;     // 6.66 mm (< zl = 7.30)
usb_ox    = usb_xc;

// Board retention (re-derived from board.kicad_pcb by sync_scad.py)
ledge_in = 0.7;
ledges = [["y0", 0.6, 12.6], ["y0", 24.0, 36.0], ["y0", 47.4, 59.4], ["y1", 1.2, 14.2], ["y1", 36.2, 49.2], ["x0", 6.5, 19.5], ["x1", 6.5, 19.5]];
feet   = [["y0", 0.6, 5.4], ["y0", 13.6, 15.6], ["y0", 27.0, 30.8], ["y0", 48.4, 51.3], ["y0", 57.4, 59.4], ["y1", 0.6, 7.2], ["y1", 26.1, 32.4], ["y1", 35.1, 37.2], ["y1", 42.2, 48.6], ["y1", 53.9, 59.4]];
foot_in = 0.7;

// Solid unbroken top face: straight 0 deg coaxial light pipes above aligned LED1 / LED2
lab_depth = 0.4;                     // leaves 0.80 mm solid plastic behind every glyph
lp_od     = 2.4;
lp_id     = 1.4;
lp_bottom = zbt + 2.80;              // 6.00 mm (clears 2.3 mm SSRs and F.Cu passives)

snap_x = [13.8, 46.2];               // snap bump centres on both Y walls
snap_w = 5.0;
snap_z = z1 + 2.2;
bump   = 0.5;

$fn = 40;

/* ----------------------------- shapes --------------------------------- */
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

module usb_pill_2d(w, h, r) {
  hull() for (sx = [-1, 1], sz = [-1, 1])
    translate([usb_ox + sx * (w/2 - r), usb_zc + sz * (h/2 - r)]) circle(r = r, $fn = 24);
}
module usb_pill_y(w, h, r, y0, len) {
  translate([0, y0 + len, 0]) rotate([90, 0, 0]) linear_extrude(len) usb_pill_2d(w, h, r);
}
module usb_outer_bevel(slot_top = false) {
  y_out = yi1 + wall_y1;
  d1 = usb_bevel + 0.05;
  hull() {
    usb_pill_y(usb_ow, usb_oh, usb_r, y_out - usb_bevel, 0.01);
    usb_pill_y(usb_ow + 2*d1, usb_oh + 2*d1, usb_r + d1, y_out + 0.05, 0.01);
    if (slot_top) {
      translate([usb_ox - usb_ow/2, y_out - usb_bevel, usb_zc]) cube([usb_ow, 0.01, zl + 1 - usb_zc]);
      translate([usb_ox - usb_ow/2 - d1, y_out + 0.05, usb_zc]) cube([usb_ow + 2*d1, 0.01, zl + 1 - usb_zc]);
    }
  }
}
module usb_slot_base() {
  hull() {
    usb_pill_y(usb_ow, usb_oh, usb_r, yi1 - 0.5, wall_y1 + 1.5);
    translate([usb_ox - usb_ow/2, yi1 - 0.5, usb_zc]) cube([usb_ow, wall_y1 + 1.5, zl + 1 - usb_zc]);
  }
  usb_outer_bevel(slot_top = true);
}
module usb_lid_tab() {
  difference() {
    hull() {
      translate([usb_ox - (usb_ow - 2*gap)/2, yi1, usb_zc])
        cube([usb_ow - 2*gap, wall_y1, zl - seam_ch - usb_zc]);
      translate([usb_ox - (usb_ow - 2*gap)/2, yi1, zl])
        cube([usb_ow - 2*gap, wall_y1 - seam_ch, 0.02]);
    }
    usb_pill_y(usb_ow, usb_oh, usb_r, yi1 - 0.5, wall_y1 + 1.0);
  }
}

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
        translate([0, 0, z1]) cavity_asym(half_x + gap, half_y0 + gap, half_y1 + gap, zl);
      }
      for (l = ledges) intersection() {
        edge_block(l[0], l[1], l[2], ledge_in, floor_t - 0.01, zb0 - floor_t + 0.01);
        cavity(0.3, zl);
      }
    }
    rj_openings();
    usb_slot_base();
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
          translate([0, 0, z1 + 0.15]) difference() {
            cavity_asym(half_x, half_y0, half_y1, zl - z1 - 0.15 + 0.01);
            translate([0, 0, -1]) cavity(0, zl - z1 + 2);
          }
        }
        translate([0, 0, zl - 0.02]) cavity(0, zc - zl + 0.02);
      }
      for (x = snap_x) {
        bump_prism(x, yi0 - half_y0, -1);
        bump_prism(x, yi1 + half_y1, +1);
      }
      for (f = feet) foot(f[0], f[1], f[2]);
      usb_lid_tab();
      // Straight vertical light-pipe chimneys above aligned LED1 & LED2
      for (p = [led1, led2])
        translate([p[0], p[1], lp_bottom]) cylinder(h = zc - lp_bottom + 0.5, d = lp_od);
    }
    rj_openings();
    usb_outer_bevel();
    usb_pill_y(usb_ow, usb_oh, usb_r, yi1 - 0.5, wall_y1 + 2.0);
    for (p = [led1, led2])
      translate([p[0], p[1], lp_bottom - 0.5]) cylinder(h = z_top - lp_bottom + 1.0, d = lp_id);
    // Clean engraved labels (0.4 mm deep, 0.8 mm solid plastic behind glyphs; NO "USB-C" label)
    if (labels) {
      translate([board_l / 2, 14.5, z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) text("Treddy", size = 5.0, halign = "center", valign = "center", font = txt_font);
      translate([0.40, j1_yc, z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) rotate([0, 0, -90]) text("CONSOLE", size = 2.0, halign = "center", valign = "bottom", font = txt_font);
      translate([board_l - 0.40, j2_yc, z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) rotate([0, 0, 90]) text("MOTOR", size = 2.0, halign = "center", valign = "bottom", font = txt_font);
    }
  }
}

module bump_prism(x, y, dir) {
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
