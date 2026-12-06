# OCR models (third-party, Apache-2.0)

`PP-OCRv6_det_small.onnx` and `PP-OCRv6_rec_small.onnx` are PaddleOCR PP-OCRv6 small text detection and
recognition models (PaddlePaddle/PaddleOCR, Apache License 2.0), in the ONNX form shipped inside the
RapidOCR package (`rapidocr` 3.10.0 on PyPI, Apache License 2.0). They are used unmodified by
`s42demo/ocr.py` as the independent OCR pass that grounds Grok's vision extraction.

- PaddleOCR: https://github.com/PaddlePaddle/PaddleOCR (Apache-2.0)
- RapidOCR: https://github.com/RapidAI/RapidOCR (Apache-2.0)
