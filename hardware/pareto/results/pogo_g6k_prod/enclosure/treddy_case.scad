// Treddy (pogo_g6k_prod, Option A) two-part sealed enclosure, parametric.
// Coordinates = PCB coordinates (origin = board top-left outline corner,
// +X toward J2/MOTOR, +Y toward South edge, Z = 0 at OUTSIDE of base floor, +Z up;
// 1-sided 4L Economic assembly: all BOM parts on F.Cu (+Z); bare TC2030-IDC-NL pads on B.Cu (-Z).
// Board-derived constants are re-derived from ../board.kicad_pcb by sync_scad.py
// and verified by validate_enclosure.py.
//
// Print (FDM, no supports; PETG or ABS; plastic only, 2.4 GHz chip antenna inside):
//   openscad -D 'part="base"'      -o treddy_base.stl treddy_case.scad
//   openscad -D 'part="lid_print"' -o treddy_lid.stl  treddy_case.scad
use <../../../../../kotlin/app/src/main/res/font/quicksand_bold.ttf>
txt_font = "Quicksand:style=Bold";
part = "both";   // "base" | "lid" | "lid_print" | "both" | "none"
labels = true;

/* ----------------------------- board (from the PCB) ------------------- */
board_l = 73.0;
board_w = 16.2;
board_t = 1.60;
j1_yc   = 8.10;
j2_yc   = 8.10;
jack_front = -1.40;
jack_h  = 12.5;
led1    = [56.15, 2.20];
led2    = [59.55, 2.20];

/* ----------------------------- enclosure ------------------------------ */
gap      = 0.35;             // 0.35 mm/side clears +/-0.20 mm routed PCB outline (closes Fable M7)
lap_gap  = 0.20;             // MJF PA12-HP Nylon lap clearance -> 1.00 mm lap walls & 0.45 mm snap overlap
wall_x   = 2.20;             // 2.20 mm symmetric perimeter walls -> half_wall = 1.00 mm (>= 1.0 mm MJF Nylon min)
wall_y0  = 2.20;
wall_y1  = 2.20;
floor_t  = 1.4;
ceil_t   = 1.4;
half_x   = (wall_x  - lap_gap) / 2;  // 1.00 mm
half_y0  = (wall_y0 - lap_gap) / 2;  // 1.00 mm
half_y1  = (wall_y1 - lap_gap) / 2;  // 1.00 mm
edge_ch  = 0.8;
seam_ch  = 0.3;

xi0 = -gap;
xi1 = board_l + gap;
yi0 = -gap;
yi1 = board_w + gap;

under   = 0.40;             // air space below bare B.Cu + Tag-Connect pads (1-sided top assembly)
zb0     = floor_t + under;
zbt     = zb0 + board_t;
head    = 13.05;            // F.Cu -> inner ceiling (+0.55 mm nominal, +0.39 mm at +10% 1.76 mm thick PCB; Codex H8 / Claude #3)
zc      = zbt + head;
z_top   = zc + ceil_t;
z1      = zbt + 0.24;       // +0.24 mm nominal (+0.08 mm clearance even on +10% 1.76 mm thick PCB; Codex H8)
lap     = 4.0;
zl      = z1 + lap;

corner_r = 2.6;

rj_w  = 15.90;              // +/-0.35 mm/side around 15.20 mm jack matching PCB cavity gap (Codex H8)
rj_z0 = zbt - 0.05;
rj_h  = head + 0.05;

// Board retention (re-derived from board.kicad_pcb by sync_scad.py)
ledge_in = 0.7;
ledges = [["y0", 0.6, 12.6], ["y0", 30.5, 42.5], ["y0", 60.4, 72.4], ["y1", 1.2, 14.2], ["y1", 22.6, 34.6], ["y1", 41.5, 53.5], ["y1", 60.4, 72.4], ["x0", 1.6, 14.6], ["x1", 1.6, 14.6]];
feet   = [["y0", 11.8, 13.8], ["y0", 23.7, 26.2], ["y0", 41.5, 43.5], ["y0", 45.1, 55.1], ["y1", 11.8, 22.0], ["y1", 43.8, 45.9], ["y1", 48.3, 53.8]];
foot_in = 0.7;

lab_depth = 0.35;           // 1.05 mm solid Nylon behind every glyph (>= 1.0 mm MJF Nylon min)
lp_od     = 3.2;            // 1.00 mm radial chimney wall ((3.2 - 1.2)/2 >= 1.0 mm MJF Nylon min)
lp_id     = 1.2;
lp_bottom = zbt + 2.80;     // 6.20 mm

snap_x = [16.1, 51.2];
snap_w = 5.0;
snap_z = z1 + 2.2;
bump   = 0.65;              // 0.45 mm/side snap engagement (bump 0.65 - lap_gap 0.20)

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
        translate([0, 0, z1]) cavity_asym(half_x + lap_gap, half_y0 + lap_gap, half_y1 + lap_gap, zl);
      }
      for (l = ledges) intersection() {
        edge_block(l[0], l[1], l[2], ledge_in, floor_t - 0.01, zb0 - floor_t + 0.01);
        cavity(0.3, zl);
      }
    }
    rj_openings();
    for (x = snap_x) {
      translate([x - snap_w/2 - 0.2, yi0 - wall_y0 - 0.5, snap_z - 0.60]) cube([snap_w + 0.4, half_y0 + 0.52, 1.20]);
      translate([x - snap_w/2 - 0.2, yi1 + wall_y1 - half_y1 - 0.02, snap_z - 0.60]) cube([snap_w + 0.4, half_y1 + 0.52, 1.20]);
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
      for (p = [led1, led2])
        translate([p[0], p[1], lp_bottom]) cylinder(h = zc - lp_bottom + 0.5, d = lp_od);
    }
    rj_openings();
    for (p = [led1, led2])
      translate([p[0], p[1], lp_bottom - 0.5]) cylinder(h = z_top - lp_bottom + 1.0, d = lp_id);
    if (labels) {
      translate([board_l / 2, board_w * 0.50, z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) text("Treddy", size = 4.2, halign = "center", valign = "center", font = txt_font);
      translate([0.55, j1_yc, z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) rotate([0, 0, -90]) text("CONSOLE", size = 1.8, halign = "center", valign = "bottom", font = txt_font);
      translate([board_l - 0.55, j2_yc, z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) rotate([0, 0, 90]) text("MOTOR", size = 1.8, halign = "center", valign = "bottom", font = txt_font);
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

module base() { translate([0, board_w, 0]) mirror([0, 1, 0]) base_kicad(); }
module lid()  { translate([0, board_w, 0]) mirror([0, 1, 0]) lid_kicad(); }

if (part == "base") base();
else if (part == "lid") lid();
else if (part == "lid_print") translate([0, board_w, z_top]) rotate([180, 0, 0]) lid();
else if (part == "both") { base(); lid(); }
