#!/usr/bin/env python3
"""Synthetic tests for L0 contour layer. Run where OpenCV exists (ai)."""
import os, tempfile
import cv2
import numpy as np
import contours


def _img(draw):
    img = np.full((768, 1024, 3), 240, np.uint8)
    draw(img)
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    cv2.imwrite(path, img)
    return path


def test_full_window():
    p = _img(lambda im: cv2.rectangle(im, (100, 80), (900, 700), (30, 30, 30), 3))
    res = contours.detect(p)
    ev = contours.evaluate(res["window_candidates"],
                           [{"title": "win", "box": [100, 80, 900, 700]}])
    assert ev["per_window"][0]["best_iou"] > 0.9, ev


def test_occluded_window_still_candidate():
    def draw(im):
        cv2.rectangle(im, (0, 75), (1023, 767), (30, 30, 30), 3)
        cv2.rectangle(im, (300, 200), (1023, 719), (200, 200, 200), -1)
        cv2.rectangle(im, (300, 200), (1023, 719), (30, 30, 30), 3)
    res = contours.detect(_img(draw))
    assert res["window_candidates"], "occluded window must yield a candidate"
    ev = contours.evaluate(res["window_candidates"],
                           [{"title": "win10", "box": [0, 75, 1024, 768]}])
    assert ev["per_window"][0]["best_iou"] > 0.5, ev


def test_blank_no_windows():
    res = contours.detect(_img(lambda im: None))
    assert res["window_candidates"] == []


if __name__ == "__main__":
    test_full_window(); test_occluded_window_still_candidate()
    test_blank_no_windows(); print("3/3 contour tests passed")
