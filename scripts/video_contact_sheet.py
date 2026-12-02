# -*- coding: utf-8 -*-
"""把录屏按时间均匀抽帧，拼成带时间戳的 contact sheet，便于快速复盘。"""
import os
import sys

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

SRC = sys.argv[1]
OUT = sys.argv[2] if len(sys.argv) > 2 else r"D:\xiaoyun\eval\recording_contact_sheet.jpg"
COLS = 4
TARGET = 24
THUMB_W = 440

cap = cv2.VideoCapture(SRC)
fps = cap.get(cv2.CAP_PROP_FPS) or 25
n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 1920)
h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 1080)
dur = n / fps if fps else 0
print(f"fps={fps:.2f} frames={n} size={w}x{h} duration={dur:.1f}s ({dur/60:.2f} min)")

step = max(dur / TARGET, 1.0)
times = np.arange(0, dur, step)
thumbs = []
for t in times:
    cap.set(cv2.CAP_PROP_POS_MSEC, float(t) * 1000)
    ok, frame = cap.read()
    if not ok:
        continue
    frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    im = Image.fromarray(frame)
    th = int(THUMB_W * h / w)
    im = im.resize((THUMB_W, th), Image.LANCZOS)
    thumbs.append((t, im))
cap.release()

if not thumbs:
    sys.exit("no frames decoded")

font = ImageFont.load_default()
label_h = 22
cell_h = thumbs[0][1].height + label_h
rows = (len(thumbs) + COLS - 1) // COLS
sheet = Image.new("RGB", (COLS * THUMB_W, rows * cell_h), (245, 245, 245))
d = ImageDraw.Draw(sheet)
for i, (t, im) in enumerate(thumbs):
    x = (i % COLS) * THUMB_W
    y = (i // COLS) * cell_h
    sheet.paste(im, (x, y + label_h))
    d.text((x + 6, y + 4), f"{int(t//60):02d}:{int(t%60):02d}   frame {i+1}", fill=(20, 20, 20), font=font)
sheet.save(OUT, quality=88)
print(f"saved {OUT}  frames={len(thumbs)}  step={step:.1f}s  sheet={sheet.size}")
