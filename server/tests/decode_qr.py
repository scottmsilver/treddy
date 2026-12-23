"""Asks a running server for a pairing and reads its QR code with OpenCV.

    SERVER_PORT=8893 BROKER_PORT=8894 scripts/server-dev.sh     # in another terminal
    uv run --no-project --with opencv-python-headless server/tests/decode_qr.py http://localhost:8893
"""

import json
import sys
import urllib.request

import cv2
import numpy as np

SQUARE = 8
BORDER = 4  # squares of white, as the tablet draws it

ask = {"kind": "treadmill", "name": "Kitchen treadmill", "people": []}
request = urllib.request.Request(sys.argv[1] + "/v1/pairings", json.dumps(ask).encode(), method="POST")
with urllib.request.urlopen(request) as answer:
    pairing = json.load(answer)
dark = np.array([[c == "1" for c in row] for row in pairing["qr"]])
image = np.where(np.pad(dark, BORDER), 0, 255).astype(np.uint8)
image = np.kron(image, np.ones((SQUARE, SQUARE), np.uint8))
read, _, _ = cv2.QRCodeDetector().detectAndDecode(image)
assert read == pairing["url"], f"read {read!r}, not {pairing['url']!r}"
print("The QR code reads as", read)
