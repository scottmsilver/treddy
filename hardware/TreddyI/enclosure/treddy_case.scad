// Treddy (CouplerTap Rev I) two-part enclosure, parametric.
// Coordinates = PCB coordinates (origin = board top-left outline corner,
// +X toward J2/MOTOR, +Y toward the USB-C edge, Z = 0 at the OUTSIDE of the
// base floor, +Z up; the board's top F.Cu side faces +Z, carrying all 81
// populated parts: J1, J2, J3, U1, K1, SW1, SW2, LED1, LED2; B.Cu is flat
// with only bare test pads TP1..TP13).  Board-derived numbers below are
// synced from kicad/Treddy.kicad_pcb by sync_scad.py and checked by
// validate_enclosure.py, which fails if they drift.
//
// Print (FDM, no supports; PETG or ABS; plastic only, 2.4 GHz antenna inside):
//   base: floor on the bed, as modelled.
//   lid : FLIPPED (ceiling on the bed).  Use `part="lid_print"`.
//   openscad -D 'part="base"'      -o treddy_base.stl treddy_case.scad
//   openscad -D 'part="lid_print"' -o treddy_lid.stl  treddy_case.scad
// All text is the app font, Quicksand Bold (path relative to this file).
use <../../../kotlin/app/src/main/res/font/quicksand_bold.ttf>
txt_font = "Quicksand:style=Bold";
part = "both";   // "base" | "lid" | "lid_print" | "both" | "none"
labels = true;   // false = skip all text (the validator's fit probes do)

/* ----------------------------- board (from the PCB) ------------------- */
board_l = 90.0;
board_w = 18.2;
board_t = 1.60;
j1_yc   = 9.10;   // J1 (CONSOLE) mouth centre Y, jack open off X=0
j2_yc   = 9.10;   // J2 (MOTOR)   mouth centre Y, jack open off X=board_l
jack_front = 0.00;     // each jack's mouth face relative to its short edge (0.00 = recessed flush with PCB edge)
jack_h  = 12.5;   // jack height above the board top (MJ56881 datasheet)
usb_xc  = 37.00;  // J3 USB-C centre X
usb_mouth_y = 18.20;   // J3 shell front (recessed flush with the Y=board_w PCB edge)
j3_h    = 3.26;   // J3 shell height above the board top face (F.Cu)
led1 = [15.10, 1.50];
led2 = [18.60, 1.50];
sw1  = [17.10, 6.95];  // RST  (SW1) plunger centre on F.Cu
sw2  = [20.80, 6.95];  // BOOT (SW2) plunger centre on F.Cu
sw_h = 1.6;       // switch height above the board top face (incl. plunger)
wfl  = [49.10, 1.95];  // W.FL (MHF III) connector centre on U1 (F.Cu footprint fab)
under_h = 0.0;    // single-sided F.Cu assembly: B.Cu carries only bare test pads

/* ----------------------------- enclosure ------------------------------ */
gap      = 0.2;    // print clearance used everywhere
wall_x   = 1.2;    // X end walls: recessed jacks sit gap + wall_x = 1.40 mm inside outer face
wall_y0  = 1.5;    // Y=0 wall: keeps 0.40 mm backing behind the 1.1 mm pigtail groove
wall_y1  = 1.2;    // Y=board_w wall (USB-C side)
floor_t  = 1.2;    // flat floor (no B.Cu component wells or bottom holes)
ceil_t   = 1.2;    // ceiling: keeps 0.80 mm solid plastic under 0.4 mm engraved labels
half_x   = (wall_x  - gap) / 2;  // 0.50: lap joint half on X walls
half_y0  = (wall_y0 - gap) / 2;  // 0.65: lap joint half on Y=0 wall
half_y1  = (wall_y1 - gap) / 2;  // 0.50: lap joint half on Y=board_w wall
edge_ch  = 0.8;    // 45 deg top/bottom outer perimeter chamfers (support-free FDM)
seam_ch  = 0.3;    // 45 deg V-groove reveal on both halves at Z = zl parting seam
// interior (cavity) bounds in PCB coordinates
xi0 = -gap;                                 // -0.2
xi1 = board_l + gap;                        // 90.2
yi0 = -gap;                                 // -0.2   (Y=0 side: antenna wall)
yi1 = board_w + gap;                        // 18.4   (USB-C side)
// Z levels
under   = 0.4;                              // floor top -> bare B.Cu underside (+0.4 mm pad/solder margin)
zb0     = floor_t + under;                  // 1.60 board underside
zbt     = zb0 + board_t;                    // 3.20 board top (F.Cu)
head    = 12.7;                             // board top -> ceiling (jack 12.5)
zc      = zbt + head;                       // 15.90 ceiling inner face
z_top   = zc + ceil_t;                      // 17.10
z1      = zbt + 0.1;                        // 3.30 base shoulder (lap start)
lap     = 4.0;
zl      = z1 + lap;                         // 7.30 base wall top
corner_r = 2.0;

// RJ45 opening in each short wall.  Because J1/J2 mouths are recessed flush with
// the PCB short edges (jack_front = 0.00), the outer 1.2 mm end wall frames the
// jack body and opens 12.8 x 11.0 mm (zbt + 1.4 .. zbt + 12.4) to clear the
// MJ56881 aperture (12.4 x 7.4 + latch slot to 12.1) and plug + latch envelope.
rj_w  = 12.8;
rj_z0 = zbt + 1.4;
rj_h  = 11.0;  // top at zbt + 12.4
// USB-C opening in the Y=board_w wall: J3 on F.Cu sits recessed flush with the
// PCB edge (usb_mouth_y = 18.20); pill cutout (9.34 x 3.66, R1.45) with 0.4 mm
// outer lead-in bevel admits the USB-C plug into J3 via open-top base U-slot +
// matching lid pill-arch tab.
usb_ow    = 9.34;
usb_oh    = 3.66;
usb_r     = 1.45;
usb_bevel = 0.40;
usb_zc    = zbt + j3_h / 2;        // 4.83
usb_z0    = usb_zc - usb_oh / 2;   // 3.00 (top of base lip)
usb_z1    = usb_zc + usb_oh / 2;   // 6.66 (0.20 mm above J3 shell top)
usb_ox    = usb_xc;

// board support below (ledges) and clamp above (feet): [edge, a, b]
// edge: "y0","y1","x0","x1"; a..b = free span along that edge.
ledge_in = 0.7;    // how far a ledge/foot overlaps the board edge
ledges = [["y0", 0.6, 12.6], ["y0", 39.0, 51.0], ["y0", 77.4, 89.4], ["y1", 0.6, 12.6], ["y1", 39.0, 51.0], ["y1", 77.4, 89.4], ["x0", 2.6, 15.6], ["x1", 2.6, 15.6]];
feet   = [["y0", 0.6, 13.3], ["y0", 20.4, 22.6], ["y0", 43.6, 45.6], ["y0", 76.8, 89.4], ["y1", 1.9, 14.9], ["y1", 21.3, 22.9], ["y1", 29.9, 32.0], ["y1", 42.0, 45.5], ["y1", 61.1, 63.0], ["y1", 76.2, 89.2]];
foot_in = 0.7;

// button access (top lid): ceiling hole + guide tube dropping down toward each F.Cu switch
btn_d    = 2.4;                 // hole / tube bore (2.0 mm tool passes)
btn_od   = 3.8;                 // tube outside diameter
btn_gap  = 0.5;                 // tube bottom stops this far above the switch plunger
sw_tip   = zbt + sw_h;          // 4.80: plunger tip Z
tube_bot = sw_tip + btn_gap;    // 5.30: guide tube bottom Z
lab_size = 1.6;  lab_depth = 0.4;

// light-pipe block on the lid, over inline LED1/LED2 (merged; 2.4 mm OD clears J1/R11/R12)
lp_od = 2.4;
lp_id = 1.5;
lp_bottom = zbt + 1.2;   // clear of the 0402/0603 parts (top ~0.6 above board)

// FPC antenna on the INSIDE of the Y=0 wall, above the board plane and K1/U1.
ant_x0 = 40.0;  ant_l = 35.0;    // 35 x 6 mm FPC over U1 + East SMD area, clear of J2 & LEDs
ant_z0 = zbt + 5.2;  ant_h = 6.0;
ant_pocket = 0.4;                 // pocket depth into the wall
ant_slop = 0.4;
// pigtail: from the F.Cu W.FL connector toward -Y above U1, then up a
// groove in the Y=0 wall to the antenna feed
groove_x = wfl[0]; groove_w = 2.0; groove_depth = 1.1; tongue_groove = 0.3;
cable_d = 1.13;
cable_z = zbt + 3.2;              // cable axis height (middle of the 2.4..4.0 mm U1+W.FL budget above F.Cu)
groove_z0 = cable_z - cable_d / 2 - 0.6;

// snap bumps (skirt) + windows (tongue), Y walls only (clear of J3 and W.FL groove)
snap_x = [19.8, 55.8, 73.8];
snap_w = 5.0;
snap_z = z1 + 2.2;
bump = 0.5;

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
// Pill-shaped USB-C opening in the Y=board_w wall: open-top U-slot in the base
// closed from above by usb_lid_tab(), with 0.4 mm outer lead-in bevel.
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
    usb_slot_base();
    // snap windows through the tongue (Y walls)
    for (x = snap_x) {
      translate([x - snap_w/2 - 0.2, yi0 - wall_y0 - 0.5, snap_z - 0.7]) cube([snap_w + 0.4, half_y0 + 0.52, 1.4]);
      translate([x - snap_w/2 - 0.2, yi1 + wall_y1 - half_y1 - 0.02, snap_z - 0.7]) cube([snap_w + 0.4, half_y1 + 0.52, 1.4]);
    }
    // pigtail groove in the base wall (if below z1) + shallow groove in the tongue's inner face (lap zone)
    if (groove_z0 < z1)
      translate([groove_x - groove_w/2, yi0 - groove_depth, groove_z0]) cube([groove_w, groove_depth + 1, z1 + 0.01 - groove_z0]);
    translate([groove_x - groove_w/2, yi0 - wall_y0 + half_y0 - 0.01 - tongue_groove, max(z1 - 0.01, groove_z0)])
      cube([groove_w, tongue_groove + 0.02, zl + 1 - max(z1 - 0.01, groove_z0)]);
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
      // tab closing the top of the base USB-C drop-in U-slot
      usb_lid_tab();
      // light-pipe block: two merged inline 2.4 mm tubes
      hull() for (p = [led1, led2]) translate([p[0], p[1], lp_bottom]) cylinder(h = zc - lp_bottom + 0.5, d = lp_od);
      // button guide tubes: ceiling down to btn_gap above each F.Cu switch plunger
      for (p = [sw1, sw2]) translate([p[0], p[1], tube_bot])
        cylinder(h = zc - tube_bot + 0.5, d = btn_od);
    }
    rj_openings();
    usb_pill_y(usb_ow, usb_oh, usb_r, yi1 - 0.5, wall_y1 + 1.5);
    usb_outer_bevel();
    for (p = [led1, led2]) translate([p[0], p[1], lp_bottom - 1]) cylinder(h = z_top - lp_bottom + 2, d = lp_id);
    // button pinholes through the ceiling and the guide tubes
    for (p = [sw1, sw2]) translate([p[0], p[1], tube_bot - 1]) cylinder(h = z_top - tube_bot + 2, d = btn_d);
    // antenna pocket + pigtail groove in the lid wall (Y=0)
    translate([ant_x0 - ant_slop/2, yi0 - ant_pocket, ant_z0 - ant_slop/2])
      cube([ant_l + ant_slop, ant_pocket + 1, ant_h + ant_slop]);
    translate([groove_x - groove_w/2, yi0 - groove_depth, zl - 0.5])
      cube([groove_w, groove_depth + 1, ant_z0 + 1 - zl + 0.5]);
    // pigtail notch through the skirt where it crosses the lap
    translate([groove_x - groove_w/2, yi0 - half_y0 - 0.02, max(z1 - 1, groove_z0)])
      cube([groove_w, half_y0 + 0.04, zl + 0.02 - max(z1 - 1, groove_z0)]);
    // labels, engraved 0.4 deep into the top face (mirrored inside KiCad Y-down so lid() reads normal)
    if (labels) {
      translate([board_l / 2, j1_yc, z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) text("Treddy", size = 4.4, halign = "center", valign = "center", font = txt_font);
      translate([5.6, j1_yc, z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) text("CONSOLE", size = 1.75, halign = "center", valign = "center", font = txt_font);
      translate([board_l - 6.2, j2_yc, z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) text("MOTOR", size = 1.75, halign = "center", valign = "center", font = txt_font);
      translate([sw1[0] - 2.0, sw1[1], z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) text("RST", size = lab_size, halign = "right", valign = "center", font = txt_font);
      translate([sw2[0] + 2.0, sw2[1], z_top - lab_depth]) linear_extrude(1)
        mirror([0, 1, 0]) text("BOOT", size = lab_size, halign = "left", valign = "center", font = txt_font);
    }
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
