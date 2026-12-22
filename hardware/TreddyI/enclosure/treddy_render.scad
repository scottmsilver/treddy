// Picture-only scene for treddy_case.scad (not needed to print).
// openscad -D 'part="none"' -D 'mode="open"' treddy_render.scad  (part="none" is required) ; modes:
//   closed | open (base + board + parts, lid removed; show_lid=true floats it above) | section (cut through both button holes, Y = sw1[1])
// Part envelopes are the validator's height estimates; the jacks use the vendor-STL copy mj56881.stl.
mode = "closed";
show_lid = false;
include <treddy_case.scad>

module bx(x0, y0, z0, x1, y1, z1, c) color(c) translate([x0, y0, z0]) cube([x1 - x0, y1 - y0, z1 - z0]);
module jack_at(x, a) translate([x, j1_yc, zbt]) rotate([0, 0, a]) translate([0, 0, 6.35]) import("mj56881.stl");

module board_and_parts() {
  translate([0, board_w, 0]) mirror([0, 1, 0]) {
    // 4-layer Green HASL PCB
    bx(0, 0, zb0, board_l, board_w, zbt, [0.07, 0.36, 0.16]);
    // F.Cu components (single-sided assembly)
    color([0.9, 0.9, 0.88]) { jack_at(jack_front + 6.475, -90); jack_at(board_l - jack_front - 6.475, 90); }
    bx(32.73, 0.07, zbt, 43.27, 9.42, zbt + 5.2, [0.92, 0.8, 0.2]);                  // K1
    for (p = [led1, led2]) bx(p[0] - 0.5, p[1] - 0.25, zbt, p[0] + 0.5, p[1] + 0.25, zbt + 0.5, [1, 0.3, 0.2]);
    bx(45.90, 0.35, zbt, 61.30, 15.75, zbt + 2.4, [0.72, 0.72, 0.76]);                 // U1 module
    bx(wfl[0] - 0.8, wfl[1] - 0.8, zbt + 2.4, wfl[0] + 0.8, wfl[1] + 0.8, zbt + 4.0, [0.85, 0.7, 0.3]); // W.FL plug
    color([0.1, 0.1, 0.1]) translate([wfl[0], wfl[1], cable_z]) rotate([90, 0, 0]) cylinder(h = wfl[1] + 0.72, d = cable_d, $fn = 16);
    color([0.1, 0.1, 0.1]) translate([wfl[0], -0.72, cable_z]) cylinder(h = ant_z0 + 3 - cable_z, d = cable_d, $fn = 16);
    bx(usb_xc - 4.47, usb_mouth_y - 7.35, zbt, usb_xc + 4.47, usb_mouth_y, zbt + j3_h, [0.8, 0.8, 0.84]); // J3
    for (p = [sw1, sw2]) { bx(p[0] - 1.5, p[1] - 1.3, zbt, p[0] + 1.5, p[1] + 1.3, zbt + 1.5, [0.3, 0.3, 0.35]);
      color([0.9, 0.2, 0.2]) translate([p[0], p[1], zbt + 1.4]) cylinder(h = 0.2, d = 1.5, $fn = 24); }
    bx(67.69, 4.00, zbt, 71.24, 7.55, zbt + 2.0, [0.25, 0.25, 0.25]);                  // L1
    bx(63.32, 10.64, zbt, 67.97, 12.99, zbt + 1.8, [0.6, 0.5, 0.3]);                 // C1
    bx(67.69, 13.22, zbt, 72.34, 15.57, zbt + 1.8, [0.6, 0.5, 0.3]);                 // C6
    bx(ant_x0, -0.4, ant_z0, ant_x0 + ant_l, -0.2, ant_z0 + ant_h, [0.9, 0.6, 0.1]); // FPC antenna
  }
}

if (mode == "closed") { color([0.32, 0.35, 0.40]) base(); color([0.55, 0.60, 0.68]) lid(); }
else if (mode == "open") {
  color([0.32, 0.35, 0.40]) base();
  board_and_parts();
  if (show_lid) translate([0, 0, 26]) color([0.55, 0.60, 0.68]) lid();   // exploded above; off by default
}
else if (mode == "section") {
  difference() {
    union() { color([0.32, 0.35, 0.40]) base(); board_and_parts(); color([0.55, 0.60, 0.68]) lid();
      // 2.0 mm tool entering from the top through the lid guide hole to the switch plunger
      translate([0, board_w, 0]) mirror([0, 1, 0])
        for (p = [sw1, sw2]) color([0.2, 0.5, 0.9]) translate([p[0], p[1], sw_tip]) cylinder(h = z_top + 4 - sw_tip, d = 2.0, $fn = 32); }
    translate([-10, -10, -10]) cube([120, board_w - sw1[1] + 10, 60]);   // cut plane through both button axes
  }
}
