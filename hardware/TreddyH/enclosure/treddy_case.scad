// Treddy (CouplerTap Rev H) two-part enclosure, parametric.
// Coordinates = PCB coordinates (origin = board top-left outline corner,
// +X toward J2/MOTOR, +Y toward the USB-C edge, Z = 0 at the OUTSIDE of the
// base floor, +Z up; the board's top (jack) side faces +Z, so the bottom-side
// parts (U1, J3, SW1, SW2) hang toward the floor).  Board-derived numbers
// below are re-derived from kicad/Treddy.kicad_pcb by validate_enclosure.py,
// which fails if they drift.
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
board_l = 52.0;
board_w = 16.2;
board_t = 1.20;
j1_yc   = 8.10;   // J1 (CONSOLE) mouth centre Y, jack open off X=0
j2_yc   = 8.10;   // J2 (MOTOR)  mouth centre Y, jack open off X=board_l
jack_front = -1.40;    // each jack's mouth face relative to its short edge (- = overhang)
jack_h  = 12.5;   // jack height above the board top (MJ56881 datasheet)
usb_xc  = 27.65;  // J3 USB-C centre X
usb_mouth_y = 16.20;   // J3 shell front (flush with the Y=board_w edge)
j3_h    = 3.26;   // J3 shell height below the board bottom face
led1 = [39.20, 2.30];
led2 = [37.55, 5.50];
sw1  = [23.50, 2.00];  // RST  (SW1) plunger centre
sw2  = [28.50, 2.00];  // BOOT (SW2) plunger centre
sw_h = 1.6;       // switch height below the board bottom face (incl. plunger)
wfl  = [12.25, 2.00];  // W.FL (MHF III) connector centre on U1 (footprint fab)
under_h = 4.0;    // tallest thing under the board (U1 + W.FL plug + bend)

/* ----------------------------- enclosure ------------------------------ */
gap      = 0.2;    // print clearance used everywhere
wall_x   = 1.2;    // X end walls: gap (0.2) + wall_x (1.2) = 1.40 -> flush with RJ45 mouths
wall_y0  = 1.5;    // Y=0 wall: keeps 0.40 mm backing behind the 1.1 mm pigtail groove
wall_y1  = 1.2;    // Y=board_w wall (USB-C side)
floor_t  = 1.5;    // floor: keeps 0.67 mm lip below the USB-C opening
ceil_t   = 1.2;    // ceiling: keeps 0.80 mm solid plastic under 0.4 mm engraved labels
half_x   = (wall_x  - gap) / 2;  // 0.50: lap joint half on X walls
half_y0  = (wall_y0 - gap) / 2;  // 0.65: lap joint half on Y=0 wall
half_y1  = (wall_y1 - gap) / 2;  // 0.50: lap joint half on Y=board_w wall
// interior (cavity) bounds in PCB coordinates
xi0 = -gap;                                 // -0.2
xi1 = board_l + gap;                        // board_l + 0.2
yi0 = -gap;                                 // -0.2   (Y=0 side: antenna wall)
yi1 = usb_mouth_y + gap;                    // 16.4   (USB-C side)
// Z levels
under   = 4.3;                              // floor top -> board underside
zb0     = floor_t + under;                  // 5.8  board underside
zbt     = zb0 + board_t;                    // 7.0  board top
head    = 12.7;                             // board top -> ceiling (jack 12.5)
zc      = zbt + head;                       // 19.7 ceiling inner face
z_top   = zc + ceil_t;                      // 20.9
z1      = zbt + 0.1;                        // 7.1  base shoulder (lap start)
lap     = 4.0;
zl      = z1 + lap;                         // 11.1 base wall top
corner_r = 2.0;

// RJ45 opening in each short wall.  Because the MJ56881 mouths sit flush with
// the outer end wall faces (jack_front = -1.40), the front 1.40 mm of the jack
// body (15.2 wide x 12.5 high) passes through the end wall, so the opening clears
// the full jack body with 0.2 mm gap on each side and above.
rj_w  = 15.6;
rj_z0 = zbt - 0.05;
rj_h  = head + 0.05;  // top at zc (board top + 12.7)
// USB-C opening in the Y=board_w wall: cable overmold (spec max 12.35 x 6.5),
// centred on the plug axis = half the shell height below the board bottom.
usb_ow = 12.8;
usb_oh = 7.0;
usb_zc = zb0 - j3_h / 2;        // 4.17
usb_ox = usb_xc;

// board support below (ledges) and clamp above (feet): [edge, a, b]
// edge: "y0","y1","x0","x1"; a..b = free span along that edge.
ledge_in = 0.7;    // how far a ledge/foot overlaps the board edge
ledges = [["y0", 15.7, 20.8], ["y0", 31.2, 37.1], ["y0", 46.3, 51.4], ["y1", 15.7, 22.9], ["y1", 32.4, 36.2], ["y1", 37.9, 40.1], ["y1", 41.9, 44.0], ["y1", 49.2, 51.4]];
feet   = [["y0", 16.3, 19.7], ["y0", 35.1, 37.9], ["y1", 15.9, 19.9]];
foot_in = 0.7;

// button access: floor hole + guide tube rising toward each switch
btn_d    = 2.4;                 // hole / tube bore (2.0 mm tool passes)
btn_od   = 3.8;                 // tube outside diameter
btn_gap  = 0.5;                 // tube top stops this far below the switch
sw_tip   = zb0 - sw_h;          // 4.2: plunger tip height above the outer floor
tube_top = sw_tip - btn_gap;    // 3.7
lab_size = 2.0;  lab_depth = 0.4;

// light-pipe block on the lid, over LED1/LED2 (merged; 2.4 mm OD clears J2)
lp_od = 2.4;
lp_id = 1.5;
lp_bottom = zbt + 1.2;   // clear of the 0402 parts (top ~0.6 above board)

// FPC antenna on the INSIDE of the Y=0 wall, above the board plane.
ant_x0 = 3.0;  ant_l = 35.0;     // 35 x 6 mm FPC
ant_z0 = zbt + 5.2;  ant_h = 6.0;
ant_pocket = 0.4;                 // pocket depth into the wall
ant_slop = 0.4;
// pigtail: from the W.FL connector toward -Y under the board edge, then up a
// groove in the Y=0 wall to the antenna feed
groove_x = wfl[0]; groove_w = 2.0; groove_depth = 1.1; tongue_groove = 0.3;
cable_d = 1.13;
cable_z = zb0 - 3.2;              // cable axis height (middle of the 4.0 mm budget)
groove_z0 = cable_z - cable_d / 2 - 0.6;

// snap bumps (skirt) + windows (tongue), Y walls only
snap_x = [19.8, 41.1];
snap_w = 5.0;
snap_z = z1 + 2.2;
bump = 0.5;

$fn = 40;

module rrect(x0, y0, x1, y1, h, r) {
  hull() for (x = [x0 + r, x1 - r], y = [y0 + r, y1 - r])
    translate([x, y, 0]) cylinder(h = h, r = r);
}
module outer(h) rrect(xi0 - wall_x, yi0 - wall_y0, xi1 + wall_x, yi1 + wall_y1, h, corner_r);
module cavity_asym(ix, iy0, iy1, h) rrect(xi0 - ix, yi0 - iy0, xi1 + ix, yi1 + iy1, h, 0.5 + max(ix, max(iy0, iy1)));
module cavity(inflate, h) cavity_asym(inflate, inflate, inflate, h);

module rj_openings() {
  for (s = [0, 1]) {
    xa = s == 0 ? xi0 - wall_x - 1 : xi1 - 1;
    yc = s == 0 ? j1_yc : j2_yc;
    translate([xa, yc - rj_w/2, rj_z0]) cube([wall_x + 2, rj_w, rj_h]);
  }
}
// base + lid skirt notch: with board_t = 1.2, the top of the USB opening / overmold
// rises slightly above the lid skirt start (z1 + 0.15)
module usb_opening() {
  translate([usb_ox - usb_ow/2, yi1 - 0.5, usb_zc - usb_oh/2]) cube([usb_ow, wall_y1 + 1.5, usb_oh]);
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
        translate([0, 0, z1]) cavity_asym(half_x + gap, half_y0 + gap, half_y1 + gap, zl);
      }
      // board ledges (under the board edge)
      for (l = ledges) intersection() {
        edge_block(l[0], l[1], l[2], ledge_in, floor_t - 0.01, zb0 - floor_t + 0.01);
        cavity(0.3, zl);
      }
      // button guide tubes: floor up to btn_gap below each switch plunger
      for (p = [sw1, sw2]) translate([p[0], p[1], floor_t - 0.01])
        cylinder(h = tube_top - floor_t + 0.01, d = btn_od);
    }
    // button holes through the floor and the tubes
    for (p = [sw1, sw2]) translate([p[0], p[1], -1]) cylinder(h = tube_top + 2, d = btn_d);
    rj_openings();
    usb_opening();
    // snap windows through the tongue (Y walls)
    for (x = snap_x) {
      translate([x - snap_w/2 - 0.2, yi0 - wall_y0 - 0.5, snap_z - 0.7]) cube([snap_w + 0.4, half_y0 + 0.52, 1.4]);
      translate([x - snap_w/2 - 0.2, yi1 + wall_y1 - half_y1 - 0.02, snap_z - 0.7]) cube([snap_w + 0.4, half_y1 + 0.52, 1.4]);
    }
    // pigtail groove through the base wall (Y=0)
    translate([groove_x - groove_w/2, yi0 - groove_depth, groove_z0]) cube([groove_w, groove_depth + 1, z1 + 0.01 - groove_z0]);
    // shallow groove in the tongue's inner face (lap zone) for the same cable
    translate([groove_x - groove_w/2, yi0 - wall_y0 + half_y0 - 0.01 - tongue_groove, z1 - 0.01])
      cube([groove_w, tongue_groove + 0.02, lap + 1]);
    // floor labels: engraved into the OUTSIDE face; mirrored in Y so they read
    // correctly looking at the bottom of the case with X to the right
    if (labels) {
      translate([sw1[0] - 3.0, sw1[1], -0.01]) linear_extrude(lab_depth + 0.01)
        mirror([0, 1, 0]) text("RST", size = lab_size, halign = "right", valign = "center", font = txt_font);
      translate([sw2[0] + 3.0, sw2[1], -0.01]) linear_extrude(lab_depth + 0.01)
        mirror([0, 1, 0]) text("BOOT", size = lab_size, halign = "left", valign = "center", font = txt_font);
    }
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
      // light-pipe block: two merged 3.0 mm tubes
      hull() for (p = [led1, led2]) translate([p[0], p[1], lp_bottom]) cylinder(h = zc - lp_bottom + 0.5, d = lp_od);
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
    translate([groove_x - groove_w/2, yi0 - half_y0 - 0.02, z1 - 1])
      cube([groove_w, half_y0 + 0.04, zl - z1 + 1.02]);
    // labels, engraved 0.4 deep into the top face
    if (labels) {
      translate([board_l / 2 - 1.0, j1_yc, z_top - 0.4]) linear_extrude(1) text("Treddy", size = 4.2, halign = "center", valign = "center", font = txt_font);
      translate([5.5, j1_yc, z_top - 0.4]) linear_extrude(1) text("CONSOLE", size = 2.0, halign = "center", valign = "center", font = txt_font);
      translate([board_l - 5.5, j2_yc, z_top - 0.4]) linear_extrude(1) text("MOTOR", size = 2.0, halign = "center", valign = "center", font = txt_font);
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

if (part == "base") base();
else if (part == "lid") lid();
else if (part == "lid_print") translate([0, 0, z_top]) mirror([0, 0, 1]) lid();
else if (part == "both") { base(); lid(); }
