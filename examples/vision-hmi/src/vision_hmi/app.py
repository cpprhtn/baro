"""비전 HMI 스텁: 합성 이미지를 OpenCV로 이진화해 흰 픽셀 수를 Qt 창에 보여 준다.

--smoke: 창을 0.3초 띄웠다가 닫고 결과를 stdout에 JSON으로 출력(무인 검증용).
"""
import json
import os
import sys

import cv2
import numpy as np


def inspect() -> dict:
    img = np.zeros((480, 640, 3), np.uint8)
    cv2.circle(img, (320, 240), 100, (255, 255, 255), -1)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    _, th = cv2.threshold(gray, 127, 255, cv2.THRESH_BINARY)
    return {"white_pixels": int((th > 0).sum()), "numpy": np.__version__, "cv2": cv2.__version__}


def main() -> int:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QLabel

    result = inspect()
    app = QApplication(sys.argv)
    w = QLabel(f"검사 결과: 흰 픽셀 {result['white_pixels']}개")
    w.resize(360, 80)
    w.setWindowTitle("vision-hmi (baro example)")
    w.show()
    if "--smoke" in sys.argv:
        result.update(qt_platform=app.platformName(), python=sys.version.split()[0],
                      data_dir=os.environ.get("BARO_DATA_DIR"))
        QTimer.singleShot(300, app.quit)
        app.exec()
        out = os.environ.get("VISION_HMI_SMOKE_OUT")
        text = json.dumps(result, ensure_ascii=False)
        if out:  # pythonw(GUI 프로파일)에는 stdout이 없으므로 파일로도 남긴다
            with open(out, "w", encoding="utf-8") as f:
                f.write(text)
        elif sys.stdout:
            print(text)
        return 0
    return app.exec()
