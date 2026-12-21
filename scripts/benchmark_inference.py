#!/usr/bin/env python3
"""
Benchmark script for WasteWiseAI ONNX CPU inference.
Runs N frames through FoodDetector and prints CPU model, p50/p95 latency, and FPS.

Usage:
    PYTHONPATH=. .venv/bin/python scripts/benchmark_inference.py --frames 50
"""

import argparse
import io
import platform
import subprocess
import time
from pathlib import Path

import numpy as np
from PIL import Image

from app.inference.detector import FoodDetector


def get_cpu_model() -> str:
    """Returns a human-readable CPU model string across macOS, Linux, and Windows."""
    system = platform.system()
    if system == "Darwin":
        try:
            out = subprocess.check_output(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
            if out:
                return out
        except Exception:
            pass
    elif system == "Linux":
        try:
            with open("/proc/cpuinfo", "r", encoding="utf-8") as f:
                for line in f:
                    if "model name" in line or "Model" in line:
                        return line.split(":", 1)[1].strip()
        except Exception:
            pass
    return platform.processor() or platform.machine() or "Unknown CPU"


def load_sample_frame_bytes(image_path: Path | None) -> bytes:
    """Loads the specified image or generates a synthetic 640x640 RGB plate frame."""
    if image_path and image_path.exists():
        return image_path.read_bytes()

    default_sample = (
        Path(__file__).resolve().parent.parent
        / "demo"
        / "sample_plates"
        / "plate_02_rice_chicken_leftover.jpg"
    )
    if default_sample.exists():
        return default_sample.read_bytes()

    img = Image.new("RGB", (640, 640), (235, 232, 225))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def main():
    parser = argparse.ArgumentParser(description="Benchmark WasteWiseAI ONNX CPU inference.")
    parser.add_argument("-n", "--frames", type=int, default=50, help="Number of timed frames (default: 50)")
    parser.add_argument("-w", "--warmup", type=int, default=5, help="Warmup frames before timing (default: 5)")
    parser.add_argument("--image", type=Path, default=None, help="Optional path to test image")
    args = parser.parse_args()

    detector = FoodDetector()
    status = detector.get_status()
    frame_bytes = load_sample_frame_bytes(args.image)

    # Warmup
    for _ in range(args.warmup):
        detector.detect(frame_bytes, image_name="benchmark_warmup.jpg")

    latencies_ms = []
    t_total_start = time.perf_counter()
    for i in range(args.frames):
        t0 = time.perf_counter()
        detector.detect(frame_bytes, image_name=f"benchmark_{i}.jpg")
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
    total_elapsed_s = time.perf_counter() - t_total_start

    arr = np.array(latencies_ms, dtype=np.float64)
    p50 = float(np.percentile(arr, 50))
    p95 = float(np.percentile(arr, 95))
    mean_ms = float(np.mean(arr))
    fps = args.frames / total_elapsed_s if total_elapsed_s > 0 else 0.0

    cpu_model = get_cpu_model()
    mode = "MOCK" if status["is_mock"] else "ONNX Runtime (CPU)"

    print("=" * 60)
    print("WasteWiseAI Inference Benchmark")
    print("=" * 60)
    print(f"CPU Model   : {cpu_model}")
    print(f"Engine Mode : {mode}")
    print(f"Model Path  : {status['model_path']} (exists={status['model_exists']})")
    print(f"Classes     : {status['classes_count']}")
    print(f"Frames      : {args.frames} (warmup={args.warmup})")
    print("-" * 60)
    print(f"Mean Latency: {mean_ms:.2f} ms")
    print(f"p50 Latency : {p50:.2f} ms")
    print(f"p95 Latency : {p95:.2f} ms")
    print(f"Throughput  : {fps:.2f} FPS")
    print("=" * 60)


if __name__ == "__main__":
    main()
