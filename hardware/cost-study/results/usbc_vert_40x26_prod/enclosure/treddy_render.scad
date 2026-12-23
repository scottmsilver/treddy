// Picture-only scene for treddy_case.scad (not needed to print).
// openscad -D 'part="none"' -D 'mode="open"' treddy_render.scad  (part="none" is required) ; modes:
//   closed | open (base + board + parts, lid removed; show_lid=true floats it above)
//   section (cut along Y = usb_xy[1] through the vertical J3 USB-C port & seated plug overmold)
mode = "closed";
show_lid = false;
include <treddy_case.scad>

module bx(x0, y0, z0, x1, y1, z1, c) color(c) translate([x0, y0, z0]) cube([x1 - x0, y1 - y0, z1 - z0]);
module jack_at(x, a) translate([x, j1_yc, zbt]) rotate([0, 0, a]) translate([0, 0, 6.35]) import("mj56881.stl");

module pill_xy(cx, cy, w, d, r, z0, h) {
  translate([0, 0, z0]) linear_extrude(h) hull()
    for (sx = [-1, 1], sy = [-1, 1])
      translate([cx + sx * (w/2 - r), cy + sy * (d/2 - r)]) circle(r = r, $fn = 24);
}

module board_and_parts() {
  translate([0, board_w, 0]) mirror([0, 1, 0]) {
    // 4-layer Green HASL PCB
    bx(0, 0, zb0, board_l, board_w, zbt, [0.07, 0.36, 0.16]);
    // F.Cu components (single-sided assembly)
    color([0.85, 0.86, 0.88]) { jack_at(jack_front + 6.475, -90); jack_at(board_l - jack_front - 6.475, 90); }
    // Vertical GT-USB-7051A receptacle (8.94 x 3.20 x 10.50 mm, R1.60)
    color([0.82, 0.84, 0.88]) pill_xy(usb_xy[0], usb_xy[1], 8.94, 3.20, 1.60, zbt, j3_h);
    // U1 ESP32-S3FN8 QFN-56
    bx(26.33, 9.68, zbt, 34.43, 16.92, zbt + 1.0, [0.15, 0.16, 0.18]);
    // J4 ceramic chip antenna + dual SSRs K1/K2
    bx(22.68, 11.89, zbt, 25.02, 15.82, zbt + 1.2, [0.85, 0.82, 0.72]);
    bx(18.04, 0.97, zbt, 25.55, 5.62, zbt + 2.3, [0.16, 0.16, 0.19]);
    bx(17.70, 5.83, zbt, 25.20, 10.47, zbt + 2.3, [0.16, 0.16, 0.19]);
    // Buck power inductor + large 1206 caps
    bx(30.77, 5.03, zbt, 34.32, 8.67, zbt + 2.0, [0.28, 0.28, 0.30]);
    bx(29.77, 2.57, zbt, 34.42, 4.92, zbt + 1.8, [0.64, 0.50, 0.30]);
    bx(34.67, 15.38, zbt, 37.02, 20.02, zbt + 1.8, [0.64, 0.50, 0.30]);
    // Status LEDs
    for (p = [led1, led2]) bx(p[0] - 0.8, p[1] - 0.5, zbt, p[0] + 0.8, p[1] + 0.5, zbt + 0.6, [0.95, 0.35, 0.2]);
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
      // Mating USB-C plug (metal shell + 12.4 x 6.6 mm overmold) seated to J3's top rim
      translate([0, board_w, 0]) mirror([0, 1, 0]) {
        color([0.85, 0.86, 0.89]) pill_xy(usb_xy[0], usb_xy[1], 8.24, 2.40, 0.90, zbt + 2.5, j3_h - 2.4);
        color([0.18, 0.48, 0.85]) pill_xy(usb_xy[0], usb_xy[1], 12.40, 6.60, 3.00, zbt + j3_h, 12.0);
      }
    }
    // Cut at physical Y = board_w - usb_xy[1] (right through J3 centerline), keeping back half (-Y removed)
    translate([-10, -10, -10]) cube([100, board_w - usb_xy[1] + 10, 60]);
  }
}
