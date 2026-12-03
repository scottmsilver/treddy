// Picture-only scene for treddy_case.scad (not needed to print).
// openscad -D 'part="none"' -D 'mode="open"' treddy_render.scad  (part="none" is required) ; modes:
//   closed | open (base + board + parts, lid removed; show_lid=true floats it above)
//   section (cut along X = usb_xc through the flush horizontal J3 USB-C South-wall slot)
mode = "closed";
show_lid = false;
include <treddy_case.scad>

module bx(x0, y0, z0, x1, y1, z1, c) color(c) translate([x0, y0, z0]) cube([x1 - x0, y1 - y0, z1 - z0]);
module jack_at(x, a) translate([x, j1_yc, zbt]) rotate([0, 0, a]) translate([0, 0, 6.35]) import("mj56881.stl");

module horiz_pill_y(cx, cz, w, h, r, y0, len) {
  translate([0, y0 + len, 0]) rotate([90, 0, 0]) linear_extrude(len) hull()
    for (sx = [-1, 1], sz = [-1, 1])
      translate([cx + sx * (w/2 - r), cz + sz * (h/2 - r)]) circle(r = r, $fn = 24);
}

module board_and_parts() {
  translate([0, board_w, 0]) mirror([0, 1, 0]) {
    // 4-layer Green HASL PCB
    bx(0, 0, zb0, board_l, board_w, zbt, [0.07, 0.36, 0.16]);
    // Flush MJ56881 RJ45 jacks
    color([0.85, 0.86, 0.88]) { jack_at(jack_front + 6.475, -90); jack_at(board_l - jack_front - 6.475, 90); }
    // Flush TYPE-C-31-M-12 horizontal receptacle (8.94 x 7.35 x 3.26 mm, R1.25)
    color([0.82, 0.84, 0.88]) horiz_pill_y(usb_xc, usb_zc, 8.94, j3_h, 1.25, usb_mouth_y - 7.35, 7.35);
    // U1 ESP32-S3FN8 QFN-56
    bx(25.95, 9.45, zbt, 34.05, 17.55, zbt + 1.0, [0.15, 0.16, 0.18]);
    // J4 ceramic chip antenna + dual SSRs K1/K2
    bx(22.73, 12.13, zbt, 25.07, 16.07, zbt + 1.2, [0.85, 0.82, 0.72]);
    bx(15.60, 0.32, zbt, 23.10, 4.97, zbt + 2.3, [0.16, 0.16, 0.19]);
    bx(16.05, 6.88, zbt, 23.55, 11.52, zbt + 2.3, [0.16, 0.16, 0.19]);
    // Aligned status/power LEDs
    for (p = [led1, led2]) bx(p[0] - 0.5, p[1] - 0.8, zbt, p[0] + 0.5, p[1] + 0.8, zbt + 0.6, [0.95, 0.35, 0.2]);
  }
}

if (mode == "closed") { color([0.32, 0.35, 0.40]) base(); color([0.55, 0.60, 0.68]) lid(); }
else if (mode == "open") {
  color([0.32, 0.35, 0.40]) base();
  board_and_parts();
  if (show_lid) translate([0, 0, 22]) color([0.55, 0.60, 0.68]) lid();
}
else if (mode == "section") {
  difference() {
    union() {
      color([0.28, 0.31, 0.36]) base();
      board_and_parts();
      color([0.55, 0.60, 0.68]) lid();
      translate([0, board_w, 0]) mirror([0, 1, 0]) {
        color([0.85, 0.86, 0.89]) horiz_pill_y(usb_xc, usb_zc, 8.24, 2.40, 0.90, usb_mouth_y - 3.5, 4.0);
        color([0.18, 0.48, 0.85]) horiz_pill_y(usb_xc, usb_zc, 12.40, 6.60, 2.50, usb_mouth_y + 0.05, 12.0);
      }
    }
    translate([-10, -10, -10]) cube([usb_xc + 10, 60, 60]);
  }
}
