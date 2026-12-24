// Picture-only scene for treddy_case.scad (not needed to print).
// openscad -D 'part="none"' -D 'mode="open"' treddy_render.scad  (part="none" is required) ; modes:
//   closed | open (base + board + parts, lid removed; show_lid=true floats it above)
mode = "closed";
show_lid = false;
include <treddy_case.scad>

module bx(x0, y0, z0, x1, y1, z1, c) color(c) translate([x0, y0, z0]) cube([x1 - x0, y1 - y0, z1 - z0]);
module jack_at(x, yc, a) translate([x, yc, zbt]) rotate([0, 0, a]) translate([0, 0, 6.35]) import("mj56881.stl");

module board_and_parts() {
  u1_x = board_l - 24.11;
  bx_x = u1_x - 10.85;
  j4_x = board_l - 14.08;
  translate([0, board_w, 0]) mirror([0, 1, 0]) {
    // 4-layer 1.60 mm Green ENIG PCB (73.0 x 16.2 mm inline stick)
    bx(0, 0, zb0, board_l, board_w, zbt, [0.07, 0.36, 0.16]);
    // Dead-centered flush MJ56881 RJ45 jacks (Y = 8.10 mm = board_w / 2)
    color([0.85, 0.86, 0.88]) { jack_at(jack_front + 6.475, j1_yc, -90); jack_at(board_l - jack_front - 6.475, j2_yc, 90); }
    // K1 Omron G6K-2F-Y-TR DC5 DPDT relay (5.2 mm tall, X = 18.75, Y = 5.75)
    bx(14.07, 0.48, zbt, 23.43, 11.03, zbt + 5.2, [0.92, 0.92, 0.90]);
    // U1 ESP32-S3FN8 QFN-56 (7x7 mm, EP4x4, Y = 7.60)
    bx(u1_x - 3.50, 4.10, zbt, u1_x + 3.50, 11.10, zbt + 1.0, [0.15, 0.16, 0.18]);
    // J4 Johanson 2450AT18A0100001E ceramic chip antenna + Horizontal South Buck L1 / C1 / C6
    bx(j4_x - 1.60, board_w - 2.30, zbt, j4_x + 1.60, board_w - 0.70, zbt + 1.2, [0.85, 0.82, 0.72]);
    bx(bx_x + 3.55, board_w - 5.15, zbt, bx_x + 5.55, board_w - 3.55, zbt + 1.0, [0.22, 0.23, 0.26]);
    bx(bx_x - 4.70, board_w - 2.55, zbt, bx_x - 1.50, board_w - 0.95, zbt + 1.8, [0.58, 0.42, 0.28]);
    bx(bx_x + 1.50, board_w - 2.55, zbt, bx_x + 4.70, board_w - 0.95, zbt + 1.8, [0.58, 0.42, 0.28]);
    // Aligned status/power LEDs directly below light pipes
    for (p = [led1, led2]) bx(p[0] - 0.5, p[1] - 0.8, zbt, p[0] + 0.5, p[1] + 0.8, zbt + 0.6, [0.95, 0.35, 0.2]);
  }
}

if (mode == "closed") { color([0.32, 0.35, 0.40]) base(); color([0.55, 0.60, 0.68]) lid(); }
else if (mode == "open") {
  color([0.32, 0.35, 0.40]) base();
  board_and_parts();
  if (show_lid) translate([0, 0, 20]) color([0.55, 0.60, 0.68]) lid();
}
