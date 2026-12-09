#!/usr/bin/env python3
"""
TAMP-OS v2: Tactile Microscopy & Scientific Image Printing
Standalone Desktop Application

Unified interface supporting both:
  1. TAMP-OS Mode: Grayscale heightmap lithographs from microscopy images.
  2. TAMP-OS Chroma Mode: Multi-color gradient and colormap tactile encoding
     with macroscopic ramp + micro-texture modulation.

Run:
  python tamp_os_gui.py
"""

import os
import sys
import json
import math
import time
import struct
import zipfile
import threading
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageTk
from scipy import ndimage
from scipy.ndimage import gaussian_filter
from scipy.spatial import cKDTree, ConvexHull
from stl import mesh as stl_mesh

import matplotlib
matplotlib.use("Agg")
import matplotlib as mpl
import matplotlib.pyplot as plt
from matplotlib.colors import LightSource
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg

import tkinter as tk
import customtkinter as ctk
from tkinter import ttk, filedialog, messagebox

# Optional 3D viewer
try:
    import pyvista as pv
    PYVISTA_AVAILABLE = True
except ImportError:
    PYVISTA_AVAILABLE = False


# ==============================================================================
# SECTION 1: SETTINGS & PERSISTENCE
# ==============================================================================

SETTINGS_FILE = Path.home() / ".tamp_settings.json"

DEFAULT_SETTINGS = {
    "mode": "os",  # "os" or "chroma"
    "printer_profile": "Standard FDM / 0.4 mm nozzle",
    "selected_preset": "Medium",
    "output_dir": str(Path.home() / "TAMP_output"),
    "fmt_stl": True,
    "fmt_3mf": False,
    "fmt_glb": False,
    "size_x": "100",
    "size_y": "auto",
    "nozzle": "0.4",
    "layer": "0.12",
    "relief": "3.0",
    "blur": "1.2",
    "base_thickness": "1.2",
    "flip": True,
    # Chroma specific
    "chroma_colormap": "Inferno",
    "chroma_ramp_elevation": 1.8,
    "chroma_texture": "Honeycomb",
    "chroma_texture_relief": 0.6,
    "chroma_polarity_inverted": False,
    # Object & Layer Relief (inside TAMP-OS Classic)
    "obj_detect_enabled": False,
    "obj_polarity": "Dark on bright",  # "Dark on bright" or "Bright on dark"
    "obj_bg_sens": 0.50,
    "obj_sens": 0.50,
    "obj_size": 0.50,
    "obj_substrate_lift": 0.35,
    "obj_height": 0.45,
    "obj_shape": "Faceted",  # "Faceted" (polyhedral/crystalline) or "Smooth" (organic)
    "obj_preview_mode": "Relief 3D",  # "Relief 3D" or "Mask overlay"
}


def load_settings():
    if SETTINGS_FILE.exists():
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                cfg = dict(DEFAULT_SETTINGS)
                cfg.update(saved)
                return cfg
        except Exception:
            pass
    return dict(DEFAULT_SETTINGS)


def save_settings(cfg):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception:
        pass


# ==============================================================================
# SECTION 2: PRESET CALCULATOR & IMAGE ANALYZER
# ==============================================================================

def estimate_stl_file_size(resolution, aspect_ratio=1.0):
    """Return an approximate binary STL size in MB for a height-map mesh."""
    cols = max(2, int(resolution))
    rows = max(2, int(round(cols * aspect_ratio)))
    num_tris = (rows - 1) * (cols - 1) * 4 + 2 * ((rows - 1) + (cols - 1)) * 2
    return (84 + 50 * num_tris) / (1024 * 1024)


def format_file_size(size_mb):
    if size_mb < 1:
        return f"{size_mb * 1024:.0f} KB"
    if size_mb < 100:
        return f"{size_mb:.1f} MB"
    return f"{size_mb:.0f} MB"


def calculate_presets(print_size_x, nozzle_mm=0.4, layer_mm=0.12, aspect_ratio=1.0):
    """
    Calculate Low / Medium / High presets from printer physical specs.
    Medium = nozzle-matched (1 px per nozzle width), Low is coarser,
    High oversamples the nozzle to preserve finer features.
    """
    medium_res = round(print_size_x / nozzle_mm)
    low_res = round(print_size_x / (nozzle_mm * 2))
    high_res = round(print_size_x / (nozzle_mm * 0.5))

    def snap(v):
        return max(64, min(512, int(2 ** round(math.log2(v)))))

    low_res = snap(low_res)
    medium_res = snap(medium_res)
    high_res = min(512, snap(high_res))

    def preset(resolution, blur, px_size, feature_text, note):
        size_mb = estimate_stl_file_size(resolution, aspect_ratio)
        return {
            "resolution": resolution,
            "blur": blur,
            "px_size": px_size,
            "file_size_mb": size_mb,
            "file_size": format_file_size(size_mb),
            "description": f"{note}\n~{format_file_size(size_mb)} STL · {resolution} px",
        }

    return {
        "Low": preset(low_res, 2.0, print_size_x / low_res, f"~{nozzle_mm*2:.1f} mm features", "Quick draft"),
        "Medium": preset(medium_res, 1.2, print_size_x / medium_res, f"~{nozzle_mm:.1f} mm features", "Balanced detail"),
        "High": preset(high_res, 0.8, print_size_x / high_res, f"~{nozzle_mm*0.5:.2f} mm features", "Maximum detail"),
    }


def analyze_image_quality(img_path):
    """Measure source image size, exposure spread, and edge detail for preset guidance."""
    img = Image.open(img_path).convert("L")
    w, h = img.size
    analysis_img = img.copy()
    analysis_img.thumbnail((1024, 1024), Image.LANCZOS)
    arr = np.array(analysis_img, dtype=np.float32)
    p1, p5, p95, p99 = np.percentile(arr, [1, 5, 95, 99])
    dynamic_range = float(p95 - p5)
    clipped_dark = float(np.mean(arr <= 3) * 100)
    clipped_light = float(np.mean(arr >= 252) * 100)
    gy, gx = np.gradient(arr / 255.0)
    edge_detail = float(np.percentile(np.hypot(gx, gy), 90))

    if dynamic_range < 45:
        exposure = "low contrast"
    elif clipped_dark + clipped_light > 8:
        exposure = "clipped highlights/shadows"
    elif dynamic_range > 170:
        exposure = "high dynamic range"
    else:
        exposure = "balanced contrast"

    if edge_detail > 0.075:
        detail = "fine edge detail/noise"
    elif edge_detail < 0.025:
        detail = "smooth gradients"
    else:
        detail = "moderate detail"

    if min(w, h) < 512:
        pixel_note = "small source image"
    elif min(w, h) > 1800:
        pixel_note = "large source image"
    else:
        pixel_note = "moderate source image"

    return {
        "width": w, "height": h, "megapixels": (w * h) / 1_000_000,
        "dynamic_range": dynamic_range, "exposure": exposure,
        "edge_detail": edge_detail, "detail": detail,
        "clipped_total": clipped_dark + clipped_light, "pixel_note": pixel_note,
    }


def recommend_preset_from_analysis(analysis):
    if analysis["pixel_note"] == "small source image" or analysis["detail"] == "smooth gradients":
        preset = "Low"
    elif analysis["detail"] == "fine edge detail/noise" or analysis["pixel_note"] == "large source image":
        preset = "High"
    else:
        preset = "Medium"
    return preset


# ==============================================================================
# SECTION 3: MESH BUILDER & 3D FORMAT CONVERTERS
# ==============================================================================

def heightmap_to_stl(heightmap, output_path, base_thickness_mm=1.2,
                     max_relief_mm=3.0, physical_size_mm=(100.0, 75.0)):
    """Generate a watertight binary STL from a 2D heightmap."""
    rows, cols = heightmap.shape
    dx = physical_size_mm[0] / (cols - 1)
    dy = physical_size_mm[1] / (rows - 1)
    z_top = base_thickness_mm + heightmap * max_relief_mm

    num_tris = (rows - 1) * (cols - 1) * 4 + 2 * ((rows - 1) + (cols - 1)) * 2
    litho_mesh = stl_mesh.Mesh(np.zeros(num_tris, dtype=stl_mesh.Mesh.dtype))
    tri_idx = 0

    def add_tri(v0, v1, v2):
        nonlocal tri_idx
        litho_mesh.vectors[tri_idx] = [v0, v1, v2]
        tri_idx += 1

    # Top & bottom surfaces
    for r in range(rows - 1):
        for c in range(cols - 1):
            x0, y0 = c * dx, r * dy
            x1 = (c + 1) * dx
            x2, y2 = c * dx, (r + 1) * dy
            x3, y3 = (c + 1) * dx, (r + 1) * dy
            z00, z10, z01, z11 = z_top[r, c], z_top[r, c + 1], z_top[r + 1, c], z_top[r + 1, c + 1]

            # Top surface (adaptive diagonal follows slopes/crystal ridges cleanly)
            if abs(z00 - z11) < abs(z10 - z01):
                add_tri([x0, y0, z00], [x1, y0, z10], [x3, y3, z11])
                add_tri([x0, y0, z00], [x3, y3, z11], [x2, y2, z01])
            else:
                add_tri([x0, y0, z00], [x1, y0, z10], [x2, y2, z01])
                add_tri([x1, y0, z10], [x3, y3, z11], [x2, y2, z01])
            # Bottom plane
            add_tri([x0, y0, 0], [x2, y2, 0], [x1, y0, 0])
            add_tri([x1, y0, 0], [x2, y2, 0], [x3, y3, 0])

    xmax, ymax = (cols - 1) * dx, (rows - 1) * dy

    # Side walls
    for c in range(cols - 1):
        x0, x1 = c * dx, (c + 1) * dx
        z0, z1 = z_top[0, c], z_top[0, c + 1]
        add_tri([x0, 0, 0], [x1, 0, 0], [x0, 0, z0])
        add_tri([x1, 0, 0], [x1, 0, z1], [x0, 0, z0])

    for c in range(cols - 1):
        x0, x1 = c * dx, (c + 1) * dx
        z0, z1 = z_top[-1, c], z_top[-1, c + 1]
        add_tri([x0, ymax, 0], [x0, ymax, z0], [x1, ymax, 0])
        add_tri([x1, ymax, 0], [x0, ymax, z0], [x1, ymax, z1])

    for r in range(rows - 1):
        y0, y1 = r * dy, (r + 1) * dy
        z0, z1 = z_top[r, 0], z_top[r + 1, 0]
        add_tri([0, y0, 0], [0, y0, z0], [0, y1, 0])
        add_tri([0, y1, 0], [0, y0, z0], [0, y1, z1])

    for r in range(rows - 1):
        y0, y1 = r * dy, (r + 1) * dy
        z0, z1 = z_top[r, -1], z_top[r + 1, -1]
        add_tri([xmax, y0, 0], [xmax, y1, 0], [xmax, y0, z0])
        add_tri([xmax, y1, 0], [xmax, y1, z1], [xmax, y0, z0])

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    litho_mesh.save(str(output_path))
    return output_path


def surface_z_to_stl(Z, output_path, physical_size_mm=(100.0, 75.0)):
    """Generate binary STL directly from absolute Z coordinate surface (mm)."""
    rows, cols = Z.shape
    dx = physical_size_mm[0] / (cols - 1)
    dy = physical_size_mm[1] / (rows - 1)
    z_top = Z

    num_tris = (rows - 1) * (cols - 1) * 4 + 2 * ((rows - 1) + (cols - 1)) * 2
    litho_mesh = stl_mesh.Mesh(np.zeros(num_tris, dtype=stl_mesh.Mesh.dtype))
    tri_idx = 0

    def add_tri(v0, v1, v2):
        nonlocal tri_idx
        litho_mesh.vectors[tri_idx] = [v0, v1, v2]
        tri_idx += 1

    for r in range(rows - 1):
        for c in range(cols - 1):
            x0, y0 = c * dx, r * dy
            x1 = (c + 1) * dx
            x2, y2 = c * dx, (r + 1) * dy
            x3, y3 = (c + 1) * dx, (r + 1) * dy
            z00, z10, z01, z11 = z_top[r, c], z_top[r, c + 1], z_top[r + 1, c], z_top[r + 1, c + 1]

            if abs(z00 - z11) < abs(z10 - z01):
                add_tri([x0, y0, z00], [x1, y0, z10], [x3, y3, z11])
                add_tri([x0, y0, z00], [x3, y3, z11], [x2, y2, z01])
            else:
                add_tri([x0, y0, z00], [x1, y0, z10], [x2, y2, z01])
                add_tri([x1, y0, z10], [x3, y3, z11], [x2, y2, z01])
            add_tri([x0, y0, 0], [x2, y2, 0], [x1, y0, 0])
            add_tri([x1, y0, 0], [x2, y2, 0], [x3, y3, 0])

    xmax, ymax = (cols - 1) * dx, (rows - 1) * dy

    for c in range(cols - 1):
        x0, x1 = c * dx, (c + 1) * dx
        z0, z1 = z_top[0, c], z_top[0, c + 1]
        add_tri([x0, 0, 0], [x1, 0, 0], [x0, 0, z0])
        add_tri([x1, 0, 0], [x1, 0, z1], [x0, 0, z0])

    for c in range(cols - 1):
        x0, x1 = c * dx, (c + 1) * dx
        z0, z1 = z_top[-1, c], z_top[-1, c + 1]
        add_tri([x0, ymax, 0], [x0, ymax, z0], [x1, ymax, 0])
        add_tri([x1, ymax, 0], [x0, ymax, z0], [x1, ymax, z1])

    for r in range(rows - 1):
        y0, y1 = r * dy, (r + 1) * dy
        z0, z1 = z_top[r, 0], z_top[r + 1, 0]
        add_tri([0, y0, 0], [0, y0, z0], [0, y1, 0])
        add_tri([0, y1, 0], [0, y0, z0], [0, y1, z1])

    for r in range(rows - 1):
        y0, y1 = r * dy, (r + 1) * dy
        z0, z1 = z_top[r, -1], z_top[r + 1, -1]
        add_tri([xmax, y0, 0], [xmax, y1, 0], [xmax, y0, z0])
        add_tri([xmax, y1, 0], [xmax, y1, z1], [xmax, y0, z0])

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    litho_mesh.save(str(output_path))
    return output_path


def stl_to_3mf(stl_path):
    m = stl_mesh.Mesh.from_file(str(stl_path))
    vertices = []
    vert_map = {}
    indices = []
    for tri in m.vectors:
        face = []
        for v in tri:
            key = tuple(round(float(x), 4) for x in v)
            if key not in vert_map:
                vert_map[key] = len(vertices)
                vertices.append(key)
            face.append(vert_map[key])
        indices.append(face)
    vx = " ".join(f'<vertex x="{v[0]:.4f}" y="{v[1]:.4f}" z="{v[2]:.4f}"/>' for v in vertices)
    tx = " ".join(f'<triangle v1="{t[0]}" v2="{t[1]}" v3="{t[2]}"/>' for t in indices)
    ns = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
    xml = (f'<?xml version="1.0" encoding="UTF-8"?>'
           f'<model unit="millimeter" xmlns="{ns}">'
           f'<resources><object id="1" type="model"><mesh>'
           f'<vertices>{vx}</vertices><triangles>{tx}</triangles>'
           f'</mesh></object></resources><build><item objectid="1"/></build></model>')
    out = Path(str(stl_path).replace(".stl", ".3mf"))
    ct_ns = "http://schemas.openxmlformats.org/package/2006/content-types"
    rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    rel_type = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"
    with zipfile.ZipFile(str(out), "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", xml)
        zf.writestr("[Content_Types].xml",
            f'<?xml version="1.0"?><Types xmlns="{ct_ns}">'
            f'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            f'<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
            f'</Types>')
        zf.writestr("_rels/.rels",
            f'<?xml version="1.0"?><Relationships xmlns="{rel_ns}">'
            f'<Relationship Type="{rel_type}" Target="/3D/3dmodel.model" Id="r1"/>'
            f'</Relationships>')
    return out


def stl_to_glb(stl_path):
    m = stl_mesh.Mesh.from_file(str(stl_path))
    verts = m.vectors.reshape(-1, 3).astype(np.float32)
    indices = np.arange(len(verts), dtype=np.uint32)
    def pad4(b): return b + b'\x00' * ((4 - len(b) % 4) % 4)
    ib = pad4(indices.tobytes())
    vb = pad4(verts.tobytes())
    bd = ib + vb
    gltf = {
        "asset": {"version": "2.0", "generator": "TAMP-OS v2"}, "scene": 0,
        "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 1}, "indices": 0}]}],
        "accessors": [
            {"bufferView": 0, "componentType": 5125, "count": len(indices), "type": "SCALAR"},
            {"bufferView": 1, "componentType": 5126, "count": len(verts), "type": "VEC3",
             "min": verts.min(0).tolist(), "max": verts.max(0).tolist()}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(ib), "target": 34963},
            {"buffer": 0, "byteOffset": len(ib), "byteLength": len(vb), "target": 34962}],
        "buffers": [{"byteLength": len(bd)}]
    }
    jb = pad4(json.dumps(gltf, separators=(",", ":")).encode())
    def chunk(d, t): return struct.pack("<II", len(d), t) + d
    out = Path(str(stl_path).replace(".stl", ".glb"))
    with open(str(out), "wb") as f:
        f.write(struct.pack("<III", 0x46546C67, 2, 12 + 8 + len(jb) + 8 + len(bd))
                + chunk(jb, 0x4E4F534A) + chunk(bd, 0x004E4942))
    return out


def convert_stl(stl_path, formats):
    if formats.get("3mf"):
        stl_to_3mf(stl_path)
    if formats.get("glb"):
        stl_to_glb(stl_path)
    if not formats.get("stl"):
        stl_path.unlink(missing_ok=True)


# ==============================================================================
# SECTION 4: CHROMA ENGINE (KD-TREE DECODING, RAMP & TEXTURES)
# ==============================================================================

SUPPORTED_COLORMAPS = ["Inferno", "Viridis", "Turbo", "SVD Chromatic", "Luminance"]

_KD_CACHE = {}

def get_colormap_tree(colormap_name):
    """Return (lut_rgb, cKDTree) for the specified colormap."""
    if colormap_name in _KD_CACHE:
        return _KD_CACHE[colormap_name]

    c_lower = colormap_name.lower().replace(" ", "")
    if c_lower in ("inferno", "viridis", "turbo"):
        cmap = mpl.colormaps[c_lower]
        lut = cmap(np.linspace(0, 1, 256))[:, :3]
    elif "svd" in c_lower:
        # Chromatic 1st principal axis (cyan -> yellow -> magenta/red)
        t = np.linspace(0, 1, 256)
        r = np.clip(0.2 + 0.8 * t**1.2, 0, 1)
        g = np.clip(np.sin(t * np.pi)**0.8, 0, 1)
        b = np.clip(1.0 - t**0.8, 0, 1)
        lut = np.stack([r, g, b], axis=-1)
    else:  # Luminance / Grayscale
        t = np.linspace(0, 1, 256)
        lut = np.stack([t, t, t], axis=-1)

    tree = cKDTree(lut)
    _KD_CACHE[colormap_name] = (lut, tree)
    return lut, tree


def get_mpl_colormap(colormap_name):
    """Return a matplotlib Colormap object corresponding to the given colormap name."""
    c_lower = colormap_name.lower().replace(" ", "")
    if c_lower in ("inferno", "viridis", "turbo"):
        return mpl.colormaps[c_lower]
    lut, _ = get_colormap_tree(colormap_name)
    from matplotlib.colors import ListedColormap
    return ListedColormap(lut)


def decode_colormap(img_pil, colormap_name="Inferno", return_fallback_status=False):
    """
    Fast RGB-to-scalar projection using scipy.spatial.cKDTree.
    Returns normalized scalar array [0, 1] of shape (H, W).
    If return_fallback_status=True, returns (scalar, fell_back_to_luminance).
    """
    if colormap_name == "Luminance":
        gray = img_pil.convert("L")
        res = np.array(gray, dtype=np.float32) / 255.0
        return (res, False) if return_fallback_status else res

    rgb = img_pil.convert("RGB")
    arr = np.array(rgb, dtype=np.float32) / 255.0
    h, w, _ = arr.shape

    # Check if image is grayscale (R ≈ G ≈ B)
    diff_rg = float(np.mean(np.abs(arr[:, :, 0] - arr[:, :, 1])))
    diff_rb = float(np.mean(np.abs(arr[:, :, 0] - arr[:, :, 2])))
    if diff_rg < 0.02 and diff_rb < 0.02:
        gray = img_pil.convert("L")
        res = np.array(gray, dtype=np.float32) / 255.0
        return (res, True) if return_fallback_status else res

    flat_rgb = arr.reshape(-1, 3)
    lut, tree = get_colormap_tree(colormap_name)
    dists, indices = tree.query(flat_rgb)
    mean_dist = float(np.mean(dists))

    # If mean distance to colormap is large, fall back to Luminance
    if mean_dist > 0.15:
        gray = img_pil.convert("L")
        res = np.array(gray, dtype=np.float32) / 255.0
        return (res, True) if return_fallback_status else res

    scalar = (indices / 255.0).reshape(h, w).astype(np.float32)
    return (scalar, False) if return_fallback_status else scalar


def build_ramp(rows, cols, physical_size_mm, ramp_elevation_mm, direction="horizontal"):
    """Generate linear elevation ramp in mm."""
    if direction == "horizontal":
        x_coords = np.linspace(0.0, float(ramp_elevation_mm), cols, dtype=np.float32)
        return np.tile(x_coords, (rows, 1))
    else:
        y_coords = np.linspace(0.0, float(ramp_elevation_mm), rows, dtype=np.float32).reshape(-1, 1)
        return np.repeat(y_coords, cols, axis=1)


def apply_texture(scalar_field, texture_type, physical_size_mm, relief_mm, polarity_inverted=False):
    """
    Generate procedural micro-texture height field in mm modulated by scalar_field.
    """
    s = scalar_field.copy()
    if polarity_inverted:
        s = 1.0 - s

    rows, cols = s.shape
    relief = float(relief_mm)
    w_mm, h_mm = physical_size_mm
    xs = np.linspace(0, w_mm, cols, dtype=np.float32)
    ys = np.linspace(0, h_mm, rows, dtype=np.float32)
    X, Y = np.meshgrid(xs, ys)

    p = 2.8  # Fundamental spatial period in mm (tuned for finger pulp perception)

    if texture_type == "Dots":
        # Staggered Gaussian stippling
        row_idx = np.floor(Y / (p * 0.866)).astype(int)
        X_s = X + (row_idx % 2) * (p / 2.0)
        dx = np.mod(X_s, p) - p / 2.0
        dy = np.mod(Y, p * 0.866) - (p * 0.866) / 2.0
        r2 = dx**2 + dy**2
        sigma = 0.55
        t = np.exp(-r2 / (2.0 * sigma**2)) * s * relief

    elif texture_type == "Stripes":
        # Parallel ridges
        t = 0.5 * (1.0 + np.cos(2.0 * np.pi * X / p)) * s * relief

    elif texture_type == "Grid":
        # Orthogonal crosshatch
        gx = 0.5 * (1.0 + np.cos(2.0 * np.pi * X / p))
        gy = 0.5 * (1.0 + np.cos(2.0 * np.pi * Y / p))
        t = np.maximum(gx, gy) * s * relief

    elif texture_type == "Waves":
        # Sinusoidal rippling surface
        phase = np.sin(2.0 * np.pi * Y / (2.5 * p))
        t = 0.5 * (1.0 + np.sin(2.0 * np.pi * X / p + phase)) * s * relief

    elif texture_type == "Scales":
        # Overlapping fish scales / shingles
        row_idx = np.floor(Y / (p * 0.7)).astype(int)
        X_s = X + (row_idx % 2) * (p / 2.0)
        dx = np.mod(X_s, p) - p / 2.0
        dy = np.mod(Y, p * 0.7)
        r = np.sqrt(dx**2 + (dy * 1.3)**2)
        t = np.clip(1.0 - r / (p * 0.65), 0.0, 1.0) * s * relief

    elif texture_type == "Honeycomb":
        # Hexagonal cell network
        hx = p * 1.15
        hy = hx * np.sqrt(3) / 2.0
        mx1 = np.mod(X, hx) - hx / 2.0
        my1 = np.mod(Y, 2.0 * hy) - hy
        d1 = np.sqrt(mx1**2 + my1**2)

        mx2 = np.mod(X + hx / 2.0, hx) - hx / 2.0
        my2 = np.mod(Y + hy, 2.0 * hy) - hy
        d2 = np.sqrt(mx2**2 + my2**2)

        d_hex = np.minimum(d1, d2)
        wall = np.clip(1.0 - np.abs(d_hex - hx * 0.35) / (hx * 0.16), 0.0, 1.0)
        t = wall * s * relief

    else:
        t = np.zeros_like(s)

    return t.astype(np.float32)


# ==============================================================================
# SECTION 4B: OBJECT & LAYER RELIEF ENGINE (PURE NUMPY + SCIPY, ZERO ML DEPS)
# ==============================================================================

def compute_otsu_threshold(vals):
    """Compute optimal Otsu threshold on a 1D array of float values."""
    if vals.size < 10:
        return 0.5
    lo, hi = float(np.min(vals)), float(np.max(vals))
    if hi - lo < 1e-5:
        return lo
    hist, bin_edges = np.histogram(vals, bins=256, range=(lo, hi))
    bin_centers = 0.5 * (bin_edges[:-1] + bin_edges[1:])
    w1 = np.cumsum(hist).astype(np.float64)
    w2 = np.cumsum(hist[::-1])[::-1].astype(np.float64)
    m1 = np.cumsum(hist * bin_centers) / np.maximum(w1, 1e-8)
    m2 = (np.cumsum((hist * bin_centers)[::-1]) / np.maximum(w2[::-1], 1e-8))[::-1]
    var_between = w1[:-1] * w2[1:] * (m1[:-1] - m2[1:]) ** 2
    return float(bin_centers[np.argmax(var_between)])


def _morph_clean_border_safe(mask, close_it=2, open_it=1):
    """Apply morphological closing then opening with edge-padding so image borders are not eroded."""
    pad = max(close_it, open_it) + 2
    p = np.pad(mask, pad, mode="edge")
    if close_it > 0:
        p = ndimage.binary_closing(p, iterations=close_it)
    if open_it > 0:
        p = ndimage.binary_opening(p, iterations=open_it)
    return p[pad:-pad, pad:-pad]


def _disk_footprint(radius):
    """Return a circular boolean structuring element of given integer radius."""
    r = max(1, int(radius))
    y, x = np.ogrid[-r:r + 1, -r:r + 1]
    return (x * x + y * y) <= r * r


def detect_object_layers(arr_u8, bg_sensitivity=0.50, obj_sensitivity=0.50,
                         obj_size=0.50, obj_polarity="Dark on bright"):
    """
    Segment a grayscale microscopy image into 3 semantic tactile layers:
      Layer 0 (bg_mask):  Empty dark background / void -> Z = base
      Layer 1 (fg & ~obj): Substrate / carrier (e.g., bright sphere) -> intermediate Z
      Layer 2 (obj_mask): Protruding particles/crystals on substrate -> raised Z

    Uses illumination-invariant curvature-aware morphological background estimation
    plus dual-threshold hysteresis propagation so faceted crystals are captured cleanly
    without leaking into curved sphere shadows.

    Returns:
      (bg_mask, obj_mask, contrast, n_objects)
    """
    h, w = arr_u8.shape
    arr = arr_u8.astype(np.float32) / 255.0
    smooth = gaussian_filter(arr, sigma=1.0)
    is_dark_obj = "dark" in str(obj_polarity).lower().split("on")[0]

    # --- STEP 1: BACKGROUND (DARK VOID) DETECTION ---
    gy, gx = np.gradient(smooth)
    local_tex = gaussian_filter(np.hypot(gx, gy), sigma=3.0)

    if bg_sensitivity <= 0.02:
        bg_mask = np.zeros((h, w), dtype=bool)
    else:
        t_otsu = compute_otsu_threshold(smooth)
        p50 = float(np.median(smooth))
        t_bg_high = min(t_otsu * (0.50 + 0.50 * bg_sensitivity),
                        p50 * (0.42 + 0.44 * bg_sensitivity))
        t_bg_seed = t_bg_high * 0.78
        tex_seed_max = 0.007 + 0.011 * bg_sensitivity
        tex_cand_max = 0.016 + 0.020 * bg_sensitivity

        bg_seeds = (smooth < t_bg_seed) & (local_tex < tex_seed_max)
        bg_cand = (smooth < t_bg_high) & (local_tex < tex_cand_max)

        if np.any(bg_seeds):
            bg_grown = ndimage.binary_propagation(bg_seeds, mask=bg_cand)
            lbl, n = ndimage.label(bg_grown)
            counts = np.bincount(lbl.ravel())
            border_labels = set(np.unique(np.concatenate([
                lbl[0, :], lbl[-1, :], lbl[:, 0], lbl[:, -1]
            ])))
            border_labels.discard(0)
            min_bg_border = max(40, int(0.020 * h * w))
            min_bg_inner = max(80, int(0.045 * h * w))

            keep = np.zeros(n + 1, dtype=bool)
            for i in range(1, n + 1):
                if (i in border_labels and counts[i] >= min_bg_border) or (counts[i] >= min_bg_inner):
                    keep[i] = True
            bg_mask = keep[lbl]

            if np.any(bg_mask):
                bg_mask = _morph_clean_border_safe(bg_mask, close_it=2, open_it=1)
                # Prevent isolated dark holes inside a sphere from becoming background
                fg_filled = ndimage.binary_fill_holes(~bg_mask)
                bg_mask = ~fg_filled
        else:
            bg_mask = np.zeros((h, w), dtype=bool)

    fg_mask = ~bg_mask
    if fg_mask.mean() < 0.05:
        bg_mask[:] = False
        fg_mask[:] = True

    # --- STEP 2: CURVATURE-AWARE LOCAL SUBSTRATE ESTIMATION ---
    ds = 4
    sh, sw = max(8, h // ds), max(8, w // ds)
    rad_full = max(6, int(round(min(h, w) * (0.035 + 0.075 * obj_size))))
    rad_ds = max(3, int(round(rad_full / ds)))
    fp = _disk_footprint(rad_ds)

    # Nearest-neighbor extrapolation of foreground into background prevents false rim halos
    if np.any(bg_mask):
        _, nearest_idx = ndimage.distance_transform_edt(bg_mask, return_indices=True)
        arr_extrap = smooth[nearest_idx[0], nearest_idx[1]]
    else:
        arr_extrap = smooth

    arr_ds = ndimage.zoom(arr_extrap, (sh / h, sw / w), order=1)
    if is_dark_obj:
        substr_ds = ndimage.grey_closing(arr_ds, footprint=fp)
        p75_ds = ndimage.percentile_filter(arr_ds, percentile=75, footprint=fp)
        substr_ds = 0.65 * substr_ds + 0.35 * p75_ds
    else:
        substr_ds = ndimage.grey_opening(arr_ds, footprint=fp)
        p25_ds = ndimage.percentile_filter(arr_ds, percentile=25, footprint=fp)
        substr_ds = 0.65 * substr_ds + 0.35 * p25_ds

    substr_ds = gaussian_filter(substr_ds, sigma=1.2)
    substr_est = ndimage.zoom(substr_ds, (h / sh, w / sw), order=1)[:h, :w]

    # --- STEP 3: HYSTERESIS OBJECT / PARTICLE DETECTION ---
    if is_dark_obj:
        contrast = np.clip(substr_est - smooth, 0.0, 1.0) * fg_mask
    else:
        contrast = np.clip(smooth - substr_est, 0.0, 1.0) * fg_mask

    c_fg = contrast[fg_mask]
    t_auto = compute_otsu_threshold(c_fg)
    sens_factor = 1.80 - 1.35 * obj_sensitivity
    t_high = max(0.060, t_auto * sens_factor)
    t_low = t_high * 0.62

    obj_seeds = (contrast > t_high) & fg_mask
    obj_cand = (contrast > t_low) & fg_mask
    obj_seeds = ndimage.binary_opening(obj_seeds, iterations=1)

    if np.any(obj_seeds):
        obj_mask = ndimage.binary_propagation(obj_seeds, mask=obj_cand)
        obj_mask = _morph_clean_border_safe(obj_mask, close_it=2, open_it=1)
        obj_mask = ndimage.binary_fill_holes(obj_mask)

        olbl, on = ndimage.label(obj_mask)
        ocounts = np.bincount(olbl.ravel())
        min_obj_area = max(10, int(0.00055 * h * w))
        okeep = np.zeros(on + 1, dtype=bool)
        okeep[1:] = ocounts[1:] >= min_obj_area
        obj_mask = okeep[olbl] & fg_mask
        n_objects = int(okeep[1:].sum())
    else:
        obj_mask = np.zeros((h, w), dtype=bool)
        n_objects = 0

    return bg_mask, obj_mask, contrast.astype(np.float32), n_objects


def _watershed_split_edt(mask, min_peak_dist=6):
    """Split merged object clusters into individual particles using EDT peak Voronoi partitioning."""
    if not np.any(mask):
        return np.zeros(mask.shape, dtype=np.int32), 0

    edt = ndimage.distance_transform_edt(mask).astype(np.float32)
    edt_s = gaussian_filter(edt, sigma=1.6)
    fp = _disk_footprint(max(2, int(min_peak_dist)))
    local_max = (edt_s == ndimage.maximum_filter(edt_s, footprint=fp)) & mask & (edt >= 2.0)
    seeds, n_seeds = ndimage.label(local_max)
    if n_seeds == 0:
        return ndimage.label(mask)

    comp_lbl, _ = ndimage.label(mask)
    out_lbl = np.zeros(mask.shape, dtype=np.int32)
    next_id = 1
    for cid, sl in enumerate(ndimage.find_objects(comp_lbl), start=1):
        if sl is None:
            continue
        sub_mask = (comp_lbl[sl] == cid)
        sub_seeds = seeds[sl] * sub_mask
        uniq_s = np.unique(sub_seeds)
        uniq_s = uniq_s[uniq_s > 0]
        if len(uniq_s) <= 1:
            out_lbl[sl][sub_mask] = next_id
            next_id += 1
        else:
            _, idx = ndimage.distance_transform_edt(sub_seeds == 0, return_indices=True)
            nearest_seed = sub_seeds[idx[0], idx[1]]
            for sid in uniq_s:
                part = sub_mask & (nearest_seed == sid)
                if part.sum() >= 10:
                    out_lbl[sl][part] = next_id
                    next_id += 1
    return out_lbl, next_id - 1


def _simplify_convex_polygon(pts_ccw, max_vertices=7, min_angle_deg=20.0):
    """Simplify a 2D convex polygon by dropping nearly-collinear / tiny edges into crisp crystal faces."""
    pts = [np.asarray(p, dtype=np.float64) for p in pts_ccw]
    if len(pts) <= 4:
        return np.array(pts)
    cos_min_turn = np.cos(np.deg2rad(min_angle_deg))
    while len(pts) > 4:
        n = len(pts)
        perim = sum(np.linalg.norm(pts[(i + 1) % n] - pts[i]) for i in range(n))
        best_idx = -1
        best_score = 1e18
        for i in range(n):
            p_prev = pts[(i - 1) % n]
            p_curr = pts[i]
            p_next = pts[(i + 1) % n]
            v1 = p_curr - p_prev
            v2 = p_next - p_curr
            l1, l2 = np.linalg.norm(v1), np.linalg.norm(v2)
            if l1 < 1e-6 or l2 < 1e-6:
                best_idx = i
                best_score = -1.0
                break
            cos_turn = np.dot(v1, v2) / (l1 * l2)
            tri_area = 0.5 * abs(v1[0] * v2[1] - v1[1] * v2[0])
            if cos_turn > cos_min_turn or len(pts) > max_vertices:
                if tri_area < best_score:
                    best_score = tri_area
                    best_idx = i
        if best_idx < 0:
            break
        if len(pts) <= max_vertices and best_score > (perim * 0.015) ** 2:
            break
        pts.pop(best_idx)
    return np.array(pts)


def _polygon_halfplane_sdf(poly_ccw, xs_grid, ys_grid):
    """
    Exact continuous analytical inward distance to a CCW convex polygon.
    Linear ramps of this SDF form mathematically flat planar crystal facets
    meeting along sharp straight ridges — eliminating diagonal grid pixelation.
    """
    min_d = np.full(xs_grid.shape, 1e9, dtype=np.float32)
    n = len(poly_ccw)
    for i in range(n):
        x0, y0 = poly_ccw[i]
        x1, y1 = poly_ccw[(i + 1) % n]
        ex, ey = x1 - x0, y1 - y0
        elen = np.hypot(ex, ey)
        if elen < 1e-6:
            continue
        nx, ny = -ey / elen, ex / elen
        d = (xs_grid - x0) * nx + (ys_grid - y0) * ny
        min_d = np.minimum(min_d, d)
    return min_d


def synthesize_layered_heightmap(arr_u8, bg_mask, obj_mask, contrast,
                                 substrate_lift=0.35, substrate_detail=0.22,
                                 obj_height=0.48, blur_sigma=0.8,
                                 shape_style="Faceted", obj_size=0.50,
                                 return_refined=False, seg_obj_mask=None):
    """
    Combine 3 semantic layers into a 3D-printable normalized heightmap in [0, 1]:
      - Background (bg_mask) stays at 0.0 (base plate)
      - Substrate (fg & ~obj) is smoothly inpainted beneath objects so spheres stay continuous
      - Objects protrude cleanly above the substrate:
          * 'Faceted': splits merged crystals (optionally from a higher-res seg_obj_mask),
            simplifies each convex hull to 4-7 straight edges, and sculpts exact analytical
            half-plane truncated polyhedral pyramids (flat sloped crystal facets, zero sawtooth).
          * 'Smooth': preserves exact organic mask silhouette with gentle rounded bevel.
    """
    h, w = arr_u8.shape
    arr = arr_u8.astype(np.float32) / 255.0
    fg_mask = ~bg_mask
    use_faceted = (str(shape_style).lower() == "faceted")

    refined_mask = obj_mask
    n_refined = None

    if use_faceted:
        src_obj = seg_obj_mask if seg_obj_mask is not None else obj_mask
        sh_src, sw_src = src_obj.shape
        sx = w / float(sw_src)
        sy = h / float(sh_src)

        crystal_height = np.zeros((h, w), dtype=np.float32)
        crystal_mask = np.zeros((h, w), dtype=bool)
        n_crystals = 0

        if np.any(src_obj):
            min_dist = max(4, int(round(min(sh_src, sw_src) * (0.024 + 0.026 * float(obj_size)))))
            inst_lbl, _ = _watershed_split_edt(src_obj, min_peak_dist=min_dist)
            min_area_src = max(12, int(0.00035 * sh_src * sw_src))

            for cid, sl in enumerate(ndimage.find_objects(inst_lbl), start=1):
                if sl is None:
                    continue
                sub = (inst_lbl[sl] == cid)
                area_src = int(sub.sum())
                if area_src < min_area_src:
                    continue

                y0_sl, x0_sl = sl[0].start, sl[1].start
                ys_l, xs_l = np.nonzero(sub)
                xs_t = (xs_l + x0_sl + 0.5) * sx
                ys_t = (ys_l + y0_sl + 0.5) * sy
                pts_t = np.column_stack([xs_t, ys_t])

                if len(pts_t) < 5:
                    continue
                try:
                    hull = ConvexHull(pts_t)
                except Exception:
                    continue

                hull_area_t = float(hull.volume)  # 2D area
                area_t = area_src * sx * sy
                solidity = area_t / max(hull_area_t, 1e-4)
                if solidity < 0.48 or hull_area_t > area_t * 2.1:
                    continue

                poly = _simplify_convex_polygon(pts_t[hull.vertices], max_vertices=7, min_angle_deg=20.0)
                if len(poly) < 3:
                    continue

                px, py = poly[:, 0], poly[:, 1]
                signed_area = 0.5 * float(np.sum(px * np.roll(py, -1) - np.roll(px, -1) * py))
                if signed_area < 0:
                    poly = poly[::-1]
                    px, py = poly[:, 0], poly[:, 1]

                bx0 = max(0, int(np.floor(px.min())) - 2)
                bx1 = min(w, int(np.ceil(px.max())) + 3)
                by0 = max(0, int(np.floor(py.min())) - 2)
                by1 = min(h, int(np.ceil(py.max())) + 3)
                if bx1 <= bx0 + 1 or by1 <= by0 + 1:
                    continue

                gx, gy = np.meshgrid(
                    np.arange(bx0, bx1, dtype=np.float32) + 0.5,
                    np.arange(by0, by1, dtype=np.float32) + 0.5,
                )
                sdf = _polygon_halfplane_sdf(poly, gx, gy)
                max_d = float(sdf.max())
                if max_d < 0.8:
                    continue

                # Truncated polyhedral pyramid: flat sloped side facets (>=2.3 grid cells -> zero sawtooth)
                # meeting a crisp polygonal top table with subtle crystalline crown ridge.
                slope_w = max(2.3, max_d * 0.62)
                base_pyr = np.clip(sdf / slope_w, 0.0, 1.0)
                crown = np.clip(sdf / max(max_d, 1e-4), 0.0, 1.0)
                prof = base_pyr * (0.82 + 0.18 * crown)
                fg_box = fg_mask[by0:by1, bx0:bx1]
                prof *= fg_box

                crystal_height[by0:by1, bx0:bx1] = np.maximum(crystal_height[by0:by1, bx0:bx1], prof)
                crystal_mask[by0:by1, bx0:bx1] |= (sdf > 0.0) & fg_box
                n_crystals += 1

        refined_mask = crystal_mask
        n_refined = n_crystals
        obj_profile = crystal_height
    else:
        # Organic / smooth mode
        if np.any(obj_mask):
            edt = ndimage.distance_transform_edt(obj_mask).astype(np.float32)
            bevel_r = max(2.0, min(h, w) * 0.015)
            obj_bevel = np.tanh(edt / bevel_r)
            obj_c = contrast[obj_mask]
            c_p95 = float(np.percentile(obj_c, 95)) + 1e-5
            obj_facet = np.clip(contrast / c_p95, 0.0, 1.0)
            obj_profile = (0.72 * obj_bevel + 0.28 * obj_facet) * obj_mask
        else:
            obj_profile = np.zeros_like(arr)

    # 2. Continuous substrate surface (inpainted under detected objects)
    sub_only = fg_mask & (~refined_mask)
    if np.any(sub_only):
        sub_vals = arr[sub_only]
        s_lo, s_hi = np.percentile(sub_vals, [2.0, 98.0])
        sub_norm = np.clip((arr - s_lo) / (s_hi - s_lo + 1e-5), 0.0, 1.0)
        _, sub_idx = ndimage.distance_transform_edt(~sub_only, return_indices=True)
        sub_inpainted = sub_norm[sub_idx[0], sub_idx[1]]
        sub_inpainted_smooth = gaussian_filter(sub_inpainted, sigma=3.0)
        sub_surface = np.where(sub_only, sub_norm, sub_inpainted_smooth)
        sub_surface = gaussian_filter(sub_surface, sigma=0.85)
    else:
        sub_surface = np.zeros_like(arr)

    fg_soft = gaussian_filter(fg_mask.astype(np.float32), sigma=1.4 if use_faceted else 1.6)
    eff_lift = float(substrate_lift) if bg_mask.mean() > 0.01 else 0.0
    H_sub = fg_soft * (eff_lift + float(substrate_detail) * sub_surface)

    if use_faceted:
        # Analytical SDF slopes are already sub-pixel continuous — no post-blur needed!
        H = H_sub + float(obj_height) * obj_profile
    else:
        H = H_sub + float(obj_height) * obj_profile
        if blur_sigma > 0.05:
            H = gaussian_filter(H, sigma=float(blur_sigma))

    h_min, h_max = float(H.min()), float(H.max())
    if h_max - h_min > 1e-6:
        H = (H - h_min) / (h_max - h_min)
    else:
        H = np.zeros_like(H)

    H = np.clip(H, 0.0, 1.0).astype(np.float32)
    if return_refined:
        return H, refined_mask, n_refined
    return H


def render_layer_overlay(arr_u8, bg_mask, obj_mask):
    """Render an RGB diagnostic overlay: Blue = Background void, Gray = Substrate, Orange = Protruding objects."""
    base = arr_u8.astype(np.float32) / 255.0
    rgb = np.stack([base, base, base], axis=-1)

    if np.any(bg_mask):
        rgb[bg_mask] = rgb[bg_mask] * 0.28 + np.array([0.12, 0.38, 0.88], dtype=np.float32) * 0.72

    if np.any(obj_mask):
        rgb[obj_mask] = rgb[obj_mask] * 0.35 + np.array([0.96, 0.45, 0.08], dtype=np.float32) * 0.65
        # Crisp bright orange outline around detected objects for instant visual clarity
        eroded = ndimage.binary_erosion(obj_mask, iterations=1)
        outline = obj_mask & (~eroded)
        rgb[outline] = np.array([1.0, 0.65, 0.15], dtype=np.float32)

    return Image.fromarray((np.clip(rgb, 0.0, 1.0) * 255).astype(np.uint8))


# ==============================================================================
# SECTION 5: TKINTER VECTOR TEXTURE ICONS
# ==============================================================================

def draw_texture_icon(canvas, texture_name, is_selected=False):
    """Draw a clean, resolution-independent vector pattern inside a small canvas."""
    canvas.delete("all")
    try:
        w = int(canvas.cget("width"))
    except Exception:
        w = 44
    try:
        h = int(canvas.cget("height"))
    except Exception:
        h = 30

    fg = "#2563EB" if is_selected else "#64748B"
    bg = "#EFF6FF" if is_selected else "#FFFFFF"
    canvas.configure(bg=bg)

    if texture_name == "Dots":
        # 3 staggered rows centered in (44, 30)
        r_dot = 2.0
        for row in range(3):
            y = 6.0 + row * 9.0
            xs = [8.0, 17.0, 26.0, 35.0] if row % 2 == 0 else [12.5, 21.5, 30.5]
            for x in xs:
                canvas.create_oval(x - r_dot, y - r_dot, x + r_dot, y + r_dot, fill=fg, outline="")

    elif texture_name == "Stripes":
        for x in [11, 19, 27, 35]:
            canvas.create_line(x, 5, x, h - 5, fill=fg, width=2.2)

    elif texture_name == "Grid":
        for x in [12, 22, 32]:
            canvas.create_line(x, 5, x, h - 5, fill=fg, width=1.6)
        for y in [7, 15, 23]:
            canvas.create_line(6, y, w - 6, y, fill=fg, width=1.6)

    elif texture_name == "Waves":
        pts1, pts2 = [], []
        for xi in range(6, w - 5, 2):
            phase = (xi - 6) / max(1, (w - 12)) * 2 * math.pi
            pts1.extend([xi, 10 + int(4.0 * math.sin(phase))])
            pts2.extend([xi, 20 + int(4.0 * math.sin(phase))])
        if len(pts1) >= 4:
            canvas.create_line(*pts1, fill=fg, width=1.8, smooth=True)
            canvas.create_line(*pts2, fill=fg, width=1.8, smooth=True)

    elif texture_name == "Scales":
        # Scallop arches
        for x in [6, 17, 28]:
            canvas.create_arc(x, 12 - 5, x + 10, 12 + 5, start=0, extent=180,
                              style="arc", outline=fg, width=1.6)
        for x in [11.5, 22.5]:
            canvas.create_arc(x, 20 - 5, x + 10, 20 + 5, start=0, extent=180,
                              style="arc", outline=fg, width=1.6)

    elif texture_name == "Honeycomb":
        # Hexagonal rings
        def hex_pts(cx, cy, r):
            pts = []
            for i in range(6):
                ang = i * math.pi / 3.0
                pts.extend([cx + r * math.cos(ang), cy + r * math.sin(ang)])
            return pts

        canvas.create_polygon(hex_pts(15, 15, 7.0), outline=fg, fill="", width=1.6)
        canvas.create_polygon(hex_pts(29, 15, 7.0), outline=fg, fill="", width=1.6)



# ==============================================================================
# SECTION 6: USER INTERFACE (TAMP-OS v2 MODERN DESKTOP GUI)
# ==============================================================================

class TAMPGUI:
    def __init__(self, root=None):
        if root is None:
            ctk.set_appearance_mode("light")
            ctk.set_default_color_theme("blue")
            self.root = ctk.CTk()
        else:
            self.root = root

        self.root.title("TAMP-OS Lithograph Maker v2")
        self.root.geometry("1180x880")
        self.root.minsize(1020, 740)
        self.root.configure(fg_color="#F8FAFC")

        self.cfg = load_settings()
        self.mode = self.cfg.get("mode", "os")  # "os" or "chroma"

        self.images_data = []  # list of dicts: {"path", "name", "width", "height", "quality", "invert", "analysis"}
        self.selected_idx = 0
        self.is_generating = False
        self.thumbnail_cache = {}
        self.ctk_preview_img = None
        self.suggested_overall_preset = "Medium"

        self._init_vars()
        self._build_layout()
        self._load_default_examples_if_available()
        self._update_mode_ui()
        self._refresh_image_table()

    def _init_vars(self):
        self.printer_profile_var = tk.StringVar(value=self.cfg.get("printer_profile", "Standard FDM / 0.4 mm nozzle"))
        self.selected_preset_var = tk.StringVar(value=self.cfg.get("selected_preset", "Medium"))
        self.output_dir_var = tk.StringVar(value=self.cfg.get("output_dir", str(Path.home() / "TAMP_output")))

        self.fmt_stl_var = tk.BooleanVar(value=self.cfg.get("fmt_stl", True))
        self.fmt_3mf_var = tk.BooleanVar(value=self.cfg.get("fmt_3mf", False))
        self.fmt_glb_var = tk.BooleanVar(value=self.cfg.get("fmt_glb", False))

        self.size_x_var = tk.StringVar(value=self.cfg.get("size_x", "100"))
        self.size_y_var = tk.StringVar(value=self.cfg.get("size_y", "auto"))
        self.nozzle_var = tk.StringVar(value=self.cfg.get("nozzle", "0.4"))
        self.layer_var = tk.StringVar(value=self.cfg.get("layer", "0.12"))
        self.relief_var = tk.StringVar(value=self.cfg.get("relief", "3.0"))
        self.res_override_var = tk.StringVar(value="")
        self.blur_var = tk.StringVar(value=self.cfg.get("blur", "1.2"))
        self.base_thickness_var = tk.StringVar(value=self.cfg.get("base_thickness", "1.2"))
        self.flip_var = tk.BooleanVar(value=self.cfg.get("flip", True))

        # Chroma specific
        self.chroma_colormap_var = tk.StringVar(value=self.cfg.get("chroma_colormap", "Inferno"))
        self.chroma_ramp_var = tk.DoubleVar(value=float(self.cfg.get("chroma_ramp_elevation", 1.8)))
        self.chroma_texture_var = tk.StringVar(value=self.cfg.get("chroma_texture", "Honeycomb"))
        self.chroma_relief_var = tk.DoubleVar(value=float(self.cfg.get("chroma_texture_relief", 0.6)))
        self.chroma_polarity_var = tk.BooleanVar(value=self.cfg.get("chroma_polarity_inverted", False))

        # Object & Layer Relief (inside TAMP-OS Classic)
        self.obj_detect_enabled_var = tk.BooleanVar(value=bool(self.cfg.get("obj_detect_enabled", False)))
        self.obj_polarity_var = tk.StringVar(value=self.cfg.get("obj_polarity", "Dark on bright"))
        self.obj_bg_sens_var = tk.DoubleVar(value=float(self.cfg.get("obj_bg_sens", 0.50)))
        self.obj_sens_var = tk.DoubleVar(value=float(self.cfg.get("obj_sens", 0.50)))
        self.obj_size_var = tk.DoubleVar(value=float(self.cfg.get("obj_size", 0.50)))
        self.obj_sub_lift_var = tk.DoubleVar(value=float(self.cfg.get("obj_substrate_lift", 0.35)))
        self.obj_height_var = tk.DoubleVar(value=float(self.cfg.get("obj_height", 0.45)))
        self.obj_shape_var = tk.StringVar(value=self.cfg.get("obj_shape", "Faceted"))
        self.obj_preview_mode_var = tk.StringVar(value=self.cfg.get("obj_preview_mode", "Relief 3D"))

        self.advanced_open = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="Ready.")

    def _build_layout(self):
        # 1. Top Header Bar
        header = ctk.CTkFrame(self.root, corner_radius=0, fg_color="#1E293B", height=62)
        header.pack(side="top", fill="x")
        header.pack_propagate(False)

        title_box = ctk.CTkFrame(header, fg_color="transparent")
        title_box.pack(side="left", padx=20, pady=8)
        ctk.CTkLabel(title_box, text="TAMP-OS Lithograph Maker", font=("Segoe UI", 16, "bold"),
                     text_color="#F8FAFC").pack(anchor="w")
        ctk.CTkLabel(title_box, text="Microscopy images to tactile 3D prints", font=("Segoe UI", 11),
                     text_color="#94A3B8").pack(anchor="w")

        header_right = ctk.CTkFrame(header, fg_color="transparent")
        header_right.pack(side="right", padx=20, pady=12)

        ctk.CTkButton(header_right, text="Help & guide", font=("Segoe UI", 11, "bold"),
                      fg_color="#334155", text_color="#F8FAFC", hover_color="#475569",
                      corner_radius=8, width=100, height=32, command=self._show_help).pack(side="right", padx=6)

        ctk.CTkLabel(header_right, text="v2.2", font=("Segoe UI", 11, "bold"),
                     text_color="#38BDF8").pack(side="right", padx=10)

        # Segmented Mode Switch [ TAMP-OS | TAMP-OS Chroma ]
        self.mode_seg = ctk.CTkSegmentedButton(
            header_right, values=["TAMP-OS", "TAMP-OS Chroma"],
            font=("Segoe UI", 11, "bold"), corner_radius=8,
            selected_color="#2563EB", selected_hover_color="#1D4ED8",
            unselected_color="#0F172A", unselected_hover_color="#1E293B",
            text_color="#FFFFFF", command=self._on_segmented_mode_changed
        )
        self.mode_seg.set("TAMP-OS" if self.mode == "os" else "TAMP-OS Chroma")
        self.mode_seg.pack(side="right", padx=14)

        # 2. Bottom Action Bar (packed with side='bottom' before main_content to reserve 60 px)
        bottom_bar = ctk.CTkFrame(self.root, corner_radius=12, fg_color="#FFFFFF", border_width=1, border_color="#E2E8F0", height=60)
        bottom_bar.pack(side="bottom", fill="x", padx=16, pady=(0, 12))
        bottom_bar.pack_propagate(False)

        self.status_label = ctk.CTkLabel(bottom_bar, textvariable=self.status_var,
                                         font=("Segoe UI", 11), text_color="#475569")
        self.status_label.pack(side="left", padx=18, pady=14)

        self.progress_bar = ctk.CTkProgressBar(bottom_bar, orientation="horizontal", width=220, mode="determinate",
                                               corner_radius=6, progress_color="#2563EB", fg_color="#E2E8F0")
        self.progress_bar.set(0)
        self.progress_bar.pack(side="left", padx=12, pady=18)

        self.btn_generate = ctk.CTkButton(
            bottom_bar, text="Generate print files", font=("Segoe UI", 12, "bold"),
            fg_color="#1D4ED8", hover_color="#1E40AF", text_color="#FFFFFF",
            corner_radius=8, width=170, height=36, command=self._start_generation
        )
        self.btn_generate.pack(side="right", padx=18, pady=12)

        ctk.CTkButton(
            bottom_bar, text="Open output folder", font=("Segoe UI", 11),
            fg_color="#FFFFFF", hover_color="#F8FAFC", text_color="#334155",
            border_width=1, border_color="#CBD5E1", corner_radius=8,
            width=140, height=36, command=self._open_output_folder
        ).pack(side="right", padx=6, pady=12)

        # 3. Main 2-Column Content Split
        main_content = ctk.CTkFrame(self.root, fg_color="transparent")
        main_content.pack(fill="both", expand=True, padx=16, pady=(10, 6))

        # Left Column (Images & Live Preview)
        self.left_col = ctk.CTkFrame(main_content, fg_color="transparent", width=560)
        self.left_col.pack(side="left", fill="both", expand=True, padx=(0, 8))

        # Right Column (Settings & Chroma parameters) - scrollable with smooth mousewheel
        self.r_scroll = ctk.CTkScrollableFrame(
            main_content, corner_radius=12, fg_color="transparent", width=560
        )
        self.r_scroll.pack(side="right", fill="both", expand=True, padx=(8, 0))

        # Build column internals
        self._build_left_column()
        self._build_right_column()

    # --------------------------------------------------------------------------
    # LEFT COLUMN: IMAGES & PREVIEW
    # --------------------------------------------------------------------------
    def _build_left_column(self):
        f = self.left_col

        # Card 1: Images
        self.card_images = ctk.CTkFrame(f, corner_radius=12, fg_color="#FFFFFF", border_width=1, border_color="#E2E8F0")
        self.card_images.pack(fill="x", pady=(0, 10))

        c1_hdr = ctk.CTkFrame(self.card_images, fg_color="transparent")
        c1_hdr.pack(fill="x", padx=16, pady=(12, 4))

        ctk.CTkLabel(c1_hdr, text="1. Images", font=("Segoe UI", 14, "bold"),
                     text_color="#0F172A").pack(side="left")
        self.lbl_img_count = ctk.CTkLabel(c1_hdr, text="0 images", font=("Segoe UI", 11),
                                          text_color="#64748B")
        self.lbl_img_count.pack(side="left", padx=10)

        ctk.CTkButton(c1_hdr, text="Clear", font=("Segoe UI", 11),
                      fg_color="transparent", text_color="#94A3B8", hover_color="#F1F5F9",
                      width=48, height=24, corner_radius=6,
                      command=self._clear_images).pack(side="right")

        # Dropzone / Add button box
        dz = ctk.CTkFrame(self.card_images, corner_radius=8, fg_color="#F8FAFC", border_width=1, border_color="#CBD5E1")
        dz.pack(fill="x", padx=16, pady=4)

        dz_content = ctk.CTkFrame(dz, fg_color="transparent")
        dz_content.pack(pady=8)
        ctk.CTkLabel(dz_content, text="↑  Drop images here or", font=("Segoe UI", 11),
                     text_color="#64748B").pack(side="left", padx=(0, 8))
        ctk.CTkButton(dz_content, text="Add images…", font=("Segoe UI", 11, "bold"),
                      fg_color="#FFFFFF", text_color="#2563EB", hover_color="#EFF6FF",
                      border_width=1, border_color="#2563EB", corner_radius=6,
                      width=96, height=28, command=self._add_images_dialog).pack(side="left")

        # Table header row
        self.tbl_hdr = ctk.CTkFrame(self.card_images, fg_color="transparent")
        self.tbl_hdr.pack(fill="x", padx=20, pady=(6, 2))
        self.tbl_hdr.columnconfigure(0, weight=1)
        self.tbl_hdr.columnconfigure(1, minsize=88)
        self.tbl_hdr.columnconfigure(2, minsize=68)
        self.tbl_hdr.columnconfigure(3, minsize=72)
        self.tbl_hdr.columnconfigure(4, minsize=30)

        ctk.CTkLabel(self.tbl_hdr, text="Image", font=("Segoe UI", 11, "bold"), text_color="#64748B", anchor="w").grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(self.tbl_hdr, text="Quality", font=("Segoe UI", 11, "bold"), text_color="#64748B").grid(row=0, column=1)
        self.th_invert_lbl = ctk.CTkLabel(self.tbl_hdr, text="Invert", font=("Segoe UI", 11, "bold"), text_color="#64748B")
        self.th_invert_lbl.grid(row=0, column=2)
        self.th_smartbg_lbl = ctk.CTkLabel(self.tbl_hdr, text="Smart BG", font=("Segoe UI", 11, "bold"), text_color="#2563EB")
        self.th_smartbg_lbl.grid(row=0, column=3)
        ctk.CTkLabel(self.tbl_hdr, text="").grid(row=0, column=4)

        # Image list items container
        self.tbl_items_frame = ctk.CTkScrollableFrame(self.card_images, corner_radius=8, fg_color="transparent", height=130)
        self.tbl_items_frame.pack(fill="both", expand=True, padx=14, pady=(2, 12))

        # Card 2: Relief Preview
        self.card_preview = ctk.CTkFrame(f, corner_radius=12, fg_color="#FFFFFF", border_width=1, border_color="#E2E8F0")
        self.card_preview.pack(fill="both", expand=True, pady=(0, 6))

        p_hdr = ctk.CTkFrame(self.card_preview, fg_color="transparent")
        p_hdr.pack(fill="x", padx=16, pady=(12, 6))
        self.lbl_preview_title = ctk.CTkLabel(p_hdr, text="Relief preview", font=("Segoe UI", 14, "bold"),
                                              text_color="#0F172A")
        self.lbl_preview_title.pack(side="left")

        self.lbl_preview_fname = ctk.CTkLabel(p_hdr, text="", font=("Segoe UI", 11),
                                              text_color="#64748B")
        self.lbl_preview_fname.pack(side="left", padx=10)

        ctk.CTkButton(p_hdr, text="Open 3D view", font=("Segoe UI", 11, "bold"),
                      fg_color="#F0FDF4", text_color="#16A34A", hover_color="#DCFCE7",
                      border_width=1, border_color="#BBF7D0", corner_radius=6,
                      width=110, height=28, command=self._launch_pyvista_3d).pack(side="right")

        # Preview content body: 2-column layout (Image on left, Meta specs on right)
        self.prev_body = ctk.CTkFrame(self.card_preview, fg_color="transparent")
        self.prev_body.pack(fill="both", expand=True, padx=16, pady=4)

        # Left side: Preview display
        self.prev_img_box = ctk.CTkFrame(self.prev_body, corner_radius=8, fg_color="#0F172A", width=280, height=210)
        self.prev_img_box.pack(side="left", padx=(0, 14), fill="both", expand=True)
        self.prev_img_box.pack_propagate(False)

        self.lbl_preview_image = ctk.CTkLabel(self.prev_img_box, text="No preview available",
                                              text_color="#94A3B8")
        self.lbl_preview_image.pack(fill="both", expand=True)

        # Right side: Meta Specs Grid
        self.meta_frame = ctk.CTkFrame(self.prev_body, fg_color="transparent", width=200)
        self.meta_frame.pack(side="right", fill="y", anchor="n", pady=6)

        specs = [
            ("Raised areas", "Light areas", "lbl_meta_raised"),
            ("Print size", "100 × 75 mm", "lbl_meta_size"),
            ("Resolution", "128 px", "lbl_meta_res"),
            ("Est. STL", "~2.3 MB", "lbl_meta_stl"),
        ]
        for key, default_val, attr_name in specs:
            row = ctk.CTkFrame(self.meta_frame, fg_color="transparent")
            row.pack(fill="x", pady=4)
            ctk.CTkLabel(row, text=key + ":", font=("Segoe UI", 11),
                         text_color="#64748B", width=85, anchor="w").pack(side="left")
            val_lbl = ctk.CTkLabel(row, text=default_val, font=("Segoe UI", 11, "bold"),
                                   text_color="#0F172A", anchor="w")
            val_lbl.pack(side="left", padx=4)
            setattr(self, attr_name, val_lbl)

        # Cross section plot container (visible in Chroma mode)
        self.plot_container = ctk.CTkFrame(self.card_preview, fg_color="transparent", height=90)
        self.plot_canvas = None

        # Helper hint text (packed directly under preview title when fallback is active)
        self.lbl_colormap_fallback = ctk.CTkLabel(
            self.card_preview, text="",
            font=("Segoe UI", 10, "bold"), text_color="#D97706", anchor="w"
        )

        self.lbl_preview_hint = ctk.CTkLabel(
            self.card_preview,
            text="Light = raised, dark = low. Check this before generating: if the feature you want to feel is sunk, tick Invert.",
            font=("Segoe UI", 10), text_color="#64748B", wraplength=500, justify="left"
        )
        self.lbl_preview_hint.pack(fill="x", padx=16, pady=(4, 12))

    # --------------------------------------------------------------------------
    # RIGHT COLUMN: CHROMA CONTROLS + SHARED SETTINGS
    # --------------------------------------------------------------------------
    def _build_right_column(self):
        rf = self.r_scroll

        # -------------------- CHROMA CONTAINER (TOP OF RIGHT COL) --------------------
        self.card_chroma = ctk.CTkFrame(rf, corner_radius=12, fg_color="#FFFFFF", border_width=1, border_color="#E2E8F0")
        # Do not pack card_chroma initially; _update_mode_ui() packs it if mode == "chroma"

        ch_hdr = ctk.CTkFrame(self.card_chroma, fg_color="transparent")
        ch_hdr.pack(fill="x", padx=16, pady=(12, 4))
        ctk.CTkLabel(ch_hdr, text="Chroma · colormap & texture", font=("Segoe UI", 14, "bold"),
                     text_color="#0F172A").pack(anchor="w")
        ctk.CTkLabel(ch_hdr, text="Color value → ramp height + texture", font=("Segoe UI", 11),
                     text_color="#64748B").pack(anchor="w")

        # Colormap row
        cm_row = ctk.CTkFrame(self.card_chroma, fg_color="transparent")
        cm_row.pack(fill="x", padx=16, pady=4)
        ctk.CTkLabel(cm_row, text="Colormap:", font=("Segoe UI", 11, "bold"),
                     text_color="#334155").pack(side="left")

        self.cm_combo = ctk.CTkComboBox(
            cm_row, values=SUPPORTED_COLORMAPS, state="readonly", width=140, height=28,
            corner_radius=6, fg_color="#FFFFFF", border_width=1, border_color="#CBD5E1",
            button_color="#F1F5F9", button_hover_color="#E2E8F0", text_color="#0F172A",
            dropdown_fg_color="#FFFFFF", dropdown_text_color="#0F172A", dropdown_hover_color="#EFF6FF",
            command=self._on_colormap_changed
        )
        self.cm_combo.set(self.chroma_colormap_var.get())
        self.cm_combo.pack(side="left", padx=8)

        # Gradient Canvas preview bar
        self.cmap_canvas = tk.Canvas(cm_row, width=140, height=18, bd=1, relief="solid", highlightthickness=0)
        self.cmap_canvas.pack(side="left", padx=4)

        # Ramp elevation slider
        ramp_row = ctk.CTkFrame(self.card_chroma, fg_color="transparent")
        ramp_row.pack(fill="x", padx=16, pady=(6, 2))
        ctk.CTkLabel(ramp_row, text="Ramp elevation (mm):", font=("Segoe UI", 11, "bold"),
                     text_color="#334155").pack(side="left")
        self.lbl_ramp_val = ctk.CTkLabel(ramp_row, text=f"{self.chroma_ramp_var.get():.1f} mm",
                                         font=("Segoe UI", 11, "bold"), text_color="#2563EB")
        self.lbl_ramp_val.pack(side="right")

        s_ramp = ctk.CTkSlider(self.card_chroma, from_=0.5, to=4.0, variable=self.chroma_ramp_var,
                               progress_color="#2563EB", button_color="#2563EB", button_hover_color="#1D4ED8",
                               command=self._on_ramp_slider_move)
        s_ramp.pack(fill="x", padx=16, pady=2)
        s_ramp.bind("<ButtonRelease-1>", lambda e: self._update_preview())
        ctk.CTkLabel(self.card_chroma, text="Macroscopic slope on top of the 1.2 mm solid base",
                     font=("Segoe UI", 9), text_color="#64748B").pack(anchor="w", padx=16, pady=(0, 6))

        # Texture Library grid
        ctk.CTkLabel(self.card_chroma, text="Texture library", font=("Segoe UI", 11, "bold"),
                     text_color="#334155").pack(anchor="w", padx=16, pady=(4, 2))

        self.tex_grid = ctk.CTkFrame(self.card_chroma, fg_color="transparent")
        self.tex_grid.pack(fill="x", padx=16, pady=2)
        self.tex_buttons = {}
        textures = ["Dots", "Stripes", "Grid", "Waves", "Scales", "Honeycomb"]
        for i, tex in enumerate(textures):
            card = ctk.CTkFrame(self.tex_grid, corner_radius=8, fg_color="#FFFFFF", border_width=1, border_color="#E2E8F0", cursor="hand2")
            card.grid(row=0, column=i, padx=3, pady=2, sticky="nsew")
            self.tex_grid.columnconfigure(i, weight=1)

            cv = tk.Canvas(card, width=44, height=30, bd=0, highlightthickness=0, bg="#FFFFFF")
            cv.pack(padx=2, pady=2)

            lbl = ctk.CTkLabel(card, text=tex, font=("Segoe UI", 9, "bold"), text_color="#334155")
            lbl.pack(pady=(0, 3))

            def make_handler(t=tex):
                return lambda e: self._select_texture(t)

            card.bind("<Button-1>", make_handler())
            cv.bind("<Button-1>", make_handler())
            lbl.bind("<Button-1>", make_handler())

            self.tex_buttons[tex] = {"frame": card, "canvas": cv, "label": lbl}

        # Texture relief slider
        t_relief_row = ctk.CTkFrame(self.card_chroma, fg_color="transparent")
        t_relief_row.pack(fill="x", padx=16, pady=(6, 2))
        ctk.CTkLabel(t_relief_row, text="Texture relief (mm):", font=("Segoe UI", 11, "bold"),
                     text_color="#334155").pack(side="left")
        self.lbl_t_relief_val = ctk.CTkLabel(t_relief_row, text=f"{self.chroma_relief_var.get():.2f} mm",
                                             font=("Segoe UI", 11, "bold"), text_color="#2563EB")
        self.lbl_t_relief_val.pack(side="right")

        s_t_relief = ctk.CTkSlider(self.card_chroma, from_=0.2, to=1.5, variable=self.chroma_relief_var,
                                   progress_color="#2563EB", button_color="#2563EB", button_hover_color="#1D4ED8",
                                   command=self._on_texture_relief_slider_move)
        s_t_relief.pack(fill="x", padx=16, pady=2)
        s_t_relief.bind("<ButtonRelease-1>", lambda e: self._update_preview())
        ctk.CTkLabel(self.card_chroma, text="Height of the micro-texture (0.2–1.5 mm)",
                     font=("Segoe UI", 9), text_color="#64748B").pack(anchor="w", padx=16, pady=(0, 10))

        self._refresh_texture_buttons()
        self._redraw_colormap_bar()

        # -------------------- CLASSIC: OBJECT & LAYER RELIEF CARD --------------------
        self.card_object = ctk.CTkFrame(rf, corner_radius=12, fg_color="#FFFFFF", border_width=1, border_color="#E2E8F0")
        # Packed by _update_mode_ui() only when mode == "os"

        obj_hdr = ctk.CTkFrame(self.card_object, fg_color="transparent")
        obj_hdr.pack(fill="x", padx=16, pady=(12, 8))

        obj_title_box = ctk.CTkFrame(obj_hdr, fg_color="transparent")
        obj_title_box.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(obj_title_box, text="Smart BG · object relief", font=("Segoe UI", 14, "bold"),
                     text_color="#0F172A").pack(anchor="w")
        ctk.CTkLabel(obj_title_box, text="Keep dark void low while raising particles above the substrate",
                     font=("Segoe UI", 10), text_color="#64748B").pack(anchor="w")

        self.sw_obj_detect = ctk.CTkSwitch(
            obj_hdr, text="", variable=self.obj_detect_enabled_var,
            onvalue=True, offvalue=False, width=44,
            progress_color="#2563EB", button_color="#FFFFFF", button_hover_color="#F1F5F9",
            command=self._on_obj_toggle_changed
        )
        self.sw_obj_detect.pack(side="right", padx=(6, 0))

        ctk.CTkButton(
            obj_hdr, text="All", font=("Segoe UI", 10, "bold"), width=38, height=24, corner_radius=6,
            fg_color="#EFF6FF", text_color="#2563EB", hover_color="#DBEAFE",
            border_width=1, border_color="#BFDBFE", command=self._apply_smartbg_to_all
        ).pack(side="right", padx=(4, 4))

        # Collapsible body (visible only when Object & Layer Relief switch is ON)
        self.obj_body = ctk.CTkFrame(self.card_object, fg_color="transparent")

        # Row 1: Polarity + Reset
        obj_r1 = ctk.CTkFrame(self.obj_body, fg_color="transparent")
        obj_r1.pack(fill="x", padx=16, pady=(2, 6))
        ctk.CTkLabel(obj_r1, text="Objects:", font=("Segoe UI", 11, "bold"),
                     text_color="#334155").pack(side="left")

        self.obj_pol_seg = ctk.CTkSegmentedButton(
            obj_r1, values=["Dark on bright", "Bright on dark"],
            font=("Segoe UI", 10, "bold"), corner_radius=6, height=26,
            selected_color="#2563EB", selected_hover_color="#1D4ED8",
            unselected_color="#64748B", unselected_hover_color="#475569",
            text_color="#FFFFFF", command=self._on_obj_polarity_changed
        )
        self.obj_pol_seg.set(self.obj_polarity_var.get())
        self.obj_pol_seg.pack(side="left", padx=8)

        ctk.CTkButton(
            obj_r1, text="Reset", font=("Segoe UI", 10), width=52, height=24, corner_radius=6,
            fg_color="transparent", text_color="#64748B", hover_color="#F1F5F9",
            border_width=1, border_color="#CBD5E1", command=self._reset_obj_defaults
        ).pack(side="right")

        # Row 2: Shape style (Faceted polyhedra vs Smooth organic)
        obj_r_shape = ctk.CTkFrame(self.obj_body, fg_color="transparent")
        obj_r_shape.pack(fill="x", padx=16, pady=(0, 6))
        ctk.CTkLabel(obj_r_shape, text="Shape:", font=("Segoe UI", 11, "bold"),
                     text_color="#334155").pack(side="left")

        self.obj_shape_seg = ctk.CTkSegmentedButton(
            obj_r_shape, values=["Faceted", "Smooth"],
            font=("Segoe UI", 10, "bold"), corner_radius=6, height=26,
            selected_color="#2563EB", selected_hover_color="#1D4ED8",
            unselected_color="#64748B", unselected_hover_color="#475569",
            text_color="#FFFFFF", command=self._on_obj_shape_changed
        )
        self.obj_shape_seg.set(self.obj_shape_var.get())
        self.obj_shape_seg.pack(side="left", padx=8)

        ctk.CTkLabel(obj_r_shape, text="Crystalline prisms vs organic",
                     font=("Segoe UI", 9), text_color="#64748B").pack(side="left", padx=4)

        # Row 3: Preview View (Relief 3D vs Mask overlay) + Stats pill
        obj_r2 = ctk.CTkFrame(self.obj_body, fg_color="transparent")
        obj_r2.pack(fill="x", padx=16, pady=(0, 8))
        ctk.CTkLabel(obj_r2, text="Preview:", font=("Segoe UI", 11, "bold"),
                     text_color="#334155").pack(side="left")

        self.obj_prev_seg = ctk.CTkSegmentedButton(
            obj_r2, values=["Relief 3D", "Mask overlay"],
            font=("Segoe UI", 10, "bold"), corner_radius=6, height=26,
            selected_color="#2563EB", selected_hover_color="#1D4ED8",
            unselected_color="#64748B", unselected_hover_color="#475569",
            text_color="#FFFFFF", command=self._on_obj_preview_mode_changed
        )
        self.obj_prev_seg.set(self.obj_preview_mode_var.get())
        self.obj_prev_seg.pack(side="left", padx=8)

        self.lbl_obj_stats = ctk.CTkLabel(
            obj_r2, text="BG 0% · 0 objects", font=("Segoe UI", 10, "bold"),
            fg_color="#EFF6FF", text_color="#1D4ED8", corner_radius=8, padx=8, pady=2
        )
        self.lbl_obj_stats.pack(side="right")

        # Sliders helper
        def add_obj_slider(parent, label_text, var, vmin, vmax, fmt_fn, hint_text=None):
            hdr = ctk.CTkFrame(parent, fg_color="transparent")
            hdr.pack(fill="x", padx=16, pady=(4, 0))
            ctk.CTkLabel(hdr, text=label_text, font=("Segoe UI", 10, "bold"),
                         text_color="#334155").pack(side="left")
            val_lbl = ctk.CTkLabel(hdr, text=fmt_fn(var.get()), font=("Segoe UI", 10, "bold"),
                                   text_color="#2563EB")
            val_lbl.pack(side="right")

            def on_move(v, lbl=val_lbl, fn=fmt_fn):
                lbl.configure(text=fn(float(v)))

            sl = ctk.CTkSlider(
                parent, from_=vmin, to=vmax, variable=var, height=16,
                progress_color="#2563EB", button_color="#2563EB", button_hover_color="#1D4ED8",
                command=on_move
            )
            sl.pack(fill="x", padx=16, pady=(2, 2))
            sl.bind("<ButtonRelease-1>", lambda e: self._on_obj_param_commit())
            if hint_text:
                ctk.CTkLabel(parent, text=hint_text, font=("Segoe UI", 9),
                             text_color="#64748B").pack(anchor="w", padx=16, pady=(0, 3))
            return val_lbl

        self.lbl_obj_bg_val = add_obj_slider(
            self.obj_body, "Background void removal:", self.obj_bg_sens_var, 0.0, 1.0,
            lambda v: "Off" if v <= 0.02 else f"{int(round(v * 100))}%",
            "Set to 0% for close-ups without black background"
        )
        self.lbl_obj_sens_val = add_obj_slider(
            self.obj_body, "Object sensitivity:", self.obj_sens_var, 0.0, 1.0,
            lambda v: f"{int(round(v * 100))}%"
        )
        self.lbl_obj_size_val = add_obj_slider(
            self.obj_body, "Object scale (particle size):", self.obj_size_var, 0.0, 1.0,
            lambda v: "Small" if v < 0.33 else ("Large" if v > 0.67 else "Medium")
        )
        self.lbl_obj_sub_val = add_obj_slider(
            self.obj_body, "Substrate elevation:", self.obj_sub_lift_var, 0.0, 0.60,
            lambda v: f"{int(round(v * 100))}%"
        )
        self.lbl_obj_h_val = add_obj_slider(
            self.obj_body, "Object protrusion:", self.obj_height_var, 0.10, 0.85,
            lambda v: f"{int(round(v * 100))}%",
            "Blue = void base · Gray = substrate · Orange = raised objects"
        )
        # Small bottom breathing room inside obj_body
        ctk.CTkFrame(self.obj_body, fg_color="transparent", height=6).pack()

        # -------------------- SHARED: 2. PRINTER --------------------
        self.card_printer = ctk.CTkFrame(rf, corner_radius=12, fg_color="#FFFFFF", border_width=1, border_color="#E2E8F0")
        self.card_printer.pack(fill="x", pady=(0, 10))

        ctk.CTkLabel(self.card_printer, text="2. Printer", font=("Segoe UI", 14, "bold"),
                     text_color="#0F172A").pack(anchor="w", padx=16, pady=(12, 4))
        ctk.CTkLabel(self.card_printer, text="Printer preset", font=("Segoe UI", 11),
                     text_color="#64748B").pack(anchor="w", padx=16, pady=(0, 2))

        self.pr_menu = ctk.CTkComboBox(
            self.card_printer, values=[
                "Standard FDM · 0.4 mm nozzle",
                "Fine-detail FDM · 0.2 mm nozzle",
                "Large-nozzle FDM · 0.6 mm nozzle",
                "Custom"
            ], state="readonly", corner_radius=8, height=32,
            fg_color="#FFFFFF", border_width=1, border_color="#CBD5E1",
            button_color="#F1F5F9", button_hover_color="#E2E8F0",
            text_color="#0F172A", dropdown_fg_color="#FFFFFF",
            dropdown_text_color="#0F172A", dropdown_hover_color="#EFF6FF",
            command=self._on_printer_profile_changed
        )
        self.pr_menu.set(self.printer_profile_var.get())
        self.pr_menu.pack(fill="x", padx=16, pady=4)

        # Chips row
        self.chips_frame = ctk.CTkFrame(self.card_printer, fg_color="transparent")
        self.chips_frame.pack(fill="x", padx=16, pady=(6, 14))
        self.lbl_chip_nozzle = ctk.CTkLabel(self.chips_frame, text="0.4 mm nozzle", corner_radius=10, fg_color="#F1F5F9", text_color="#475569", font=("Segoe UI", 10), padx=8, pady=3)
        self.lbl_chip_nozzle.pack(side="left", padx=(0, 6))
        self.lbl_chip_layer = ctk.CTkLabel(self.chips_frame, text="0.12 mm layers", corner_radius=10, fg_color="#F1F5F9", text_color="#475569", font=("Segoe UI", 10), padx=6)
        self.lbl_chip_layer.pack(side="left", padx=6)
        self.lbl_chip_size = ctk.CTkLabel(self.chips_frame, text="100 mm wide", corner_radius=10, fg_color="#F1F5F9", text_color="#475569", font=("Segoe UI", 10), padx=6)
        self.lbl_chip_size.pack(side="left", padx=6)

        # -------------------- SHARED: 3. QUALITY --------------------
        self.card_quality = ctk.CTkFrame(rf, corner_radius=12, fg_color="#FFFFFF", border_width=1, border_color="#E2E8F0")
        self.card_quality.pack(fill="x", pady=(0, 10))

        q_hdr = ctk.CTkFrame(self.card_quality, fg_color="transparent")
        q_hdr.pack(fill="x", padx=16, pady=(12, 6))
        ctk.CTkLabel(q_hdr, text="3. Quality", font=("Segoe UI", 14, "bold"),
                     text_color="#0F172A").pack(side="left")
        self.lbl_quality_subtitle = ctk.CTkLabel(q_hdr, text="Click a card to apply it to all images", font=("Segoe UI", 11),
                                                 text_color="#64748B")
        self.lbl_quality_subtitle.pack(side="right")

        # 3 Side by side cards
        q_cards_frame = ctk.CTkFrame(self.card_quality, fg_color="transparent")
        q_cards_frame.pack(fill="x", padx=14, pady=4)
        q_cards_frame.columnconfigure(0, weight=1)
        q_cards_frame.columnconfigure(1, weight=1)
        q_cards_frame.columnconfigure(2, weight=1)

        self.q_cards = {}
        q_specs = [
            ("Low", "Quick draft", "~2.3 MB STL · 128 px"),
            ("Medium", "Balanced detail", "~9.4 MB STL · 256 px"),
            ("High", "Maximum detail", "~37.5 MB STL · 512 px")
        ]
        for col_idx, (name, subtitle, details) in enumerate(q_specs):
            card = ctk.CTkFrame(q_cards_frame, corner_radius=10, fg_color="#F8FAFC", border_width=1.5, border_color="#E2E8F0", cursor="hand2")
            card.grid(row=0, column=col_idx, padx=4, pady=2, sticky="nsew")

            top_r = ctk.CTkFrame(card, fg_color="transparent")
            top_r.pack(fill="x", padx=10, pady=(8, 2))
            t_lbl = ctk.CTkLabel(top_r, text=name, font=("Segoe UI", 13, "bold"), text_color="#0F172A")
            t_lbl.pack(side="left")

            sug_badge = ctk.CTkLabel(top_r, text="Suggested", font=("Segoe UI", 9, "bold"),
                                     fg_color="#0F172A", text_color="#FFFFFF", corner_radius=6, padx=6, pady=1)

            s_lbl = ctk.CTkLabel(card, text=subtitle, font=("Segoe UI", 10), text_color="#475569")
            s_lbl.pack(anchor="w", padx=10, pady=1)
            d_lbl = ctk.CTkLabel(card, text=details, font=("Segoe UI", 9), text_color="#64748B")
            d_lbl.pack(anchor="w", padx=10, pady=(1, 8))

            def make_handler(q_name=name):
                return lambda e: self._select_quality_card(q_name)

            card.bind("<Button-1>", make_handler())
            t_lbl.bind("<Button-1>", make_handler())
            s_lbl.bind("<Button-1>", make_handler())
            d_lbl.bind("<Button-1>", make_handler())
            self.q_cards[name] = {"frame": card, "title": t_lbl, "badge": sug_badge}

        # Suggestion Banner
        self.sug_banner = ctk.CTkFrame(self.card_quality, corner_radius=8, fg_color="#EFF6FF", border_width=1, border_color="#BFDBFE")
        self.sug_banner.pack(fill="x", padx=16, pady=(6, 14))

        self.lbl_suggestion = ctk.CTkLabel(self.sug_banner, text="Add images to see resolution guidance.",
                                           font=("Segoe UI", 11), text_color="#1E40AF", justify="left")
        self.lbl_suggestion.pack(side="left", padx=12, pady=8)

        self.btn_use_suggestion = ctk.CTkButton(
            self.sug_banner, text="Use suggestion", font=("Segoe UI", 11, "bold"),
            fg_color="#FFFFFF", text_color="#2563EB", hover_color="#DBEAFE",
            border_width=1, border_color="#2563EB", corner_radius=6,
            width=110, height=26, command=self._apply_suggested_preset
        )
        self.btn_use_suggestion.pack(side="right", padx=12, pady=8)

        # -------------------- SHARED: 4. OUTPUT --------------------
        self.card_output = ctk.CTkFrame(rf, corner_radius=12, fg_color="#FFFFFF", border_width=1, border_color="#E2E8F0")
        self.card_output.pack(fill="x", pady=(0, 10))

        ctk.CTkLabel(self.card_output, text="4. Output", font=("Segoe UI", 14, "bold"),
                     text_color="#0F172A").pack(anchor="w", padx=16, pady=(12, 4))

        ctk.CTkLabel(self.card_output, text="Save to folder", font=("Segoe UI", 11),
                     text_color="#64748B").pack(anchor="w", padx=16, pady=(0, 2))

        out_row = ctk.CTkFrame(self.card_output, fg_color="transparent")
        out_row.pack(fill="x", padx=16, pady=4)
        self.ent_output = ctk.CTkEntry(out_row, textvariable=self.output_dir_var, corner_radius=8, height=32,
                                       border_color="#CBD5E1", fg_color="#FFFFFF", text_color="#0F172A", font=("Segoe UI", 11))
        self.ent_output.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(out_row, text="Browse…", font=("Segoe UI", 11),
                      fg_color="#FFFFFF", text_color="#334155", hover_color="#F1F5F9",
                      border_width=1, border_color="#CBD5E1", corner_radius=8,
                      width=80, height=32, command=self._browse_output_dir).pack(side="right")

        ctk.CTkLabel(self.card_output, text="File formats", font=("Segoe UI", 11),
                     text_color="#64748B").pack(anchor="w", padx=16, pady=(6, 2))

        fmt_row = ctk.CTkFrame(self.card_output, fg_color="transparent")
        fmt_row.pack(fill="x", padx=16, pady=(2, 14))
        ctk.CTkCheckBox(fmt_row, text=".STL", variable=self.fmt_stl_var, corner_radius=4,
                        fg_color="#2563EB", text_color="#0F172A", font=("Segoe UI", 11, "bold")).pack(side="left", padx=(0, 14))
        ctk.CTkCheckBox(fmt_row, text=".3MF", variable=self.fmt_3mf_var, corner_radius=4,
                        fg_color="#2563EB", text_color="#0F172A", font=("Segoe UI", 11)).pack(side="left", padx=14)
        ctk.CTkCheckBox(fmt_row, text=".GLB", variable=self.fmt_glb_var, corner_radius=4,
                        fg_color="#2563EB", text_color="#0F172A", font=("Segoe UI", 11)).pack(side="left", padx=14)

        # -------------------- ADVANCED SETTINGS (COLLAPSIBLE) --------------------
        self.card_advanced = ctk.CTkFrame(rf, corner_radius=12, fg_color="#FFFFFF", border_width=1, border_color="#E2E8F0")
        self.card_advanced.pack(fill="x", pady=(0, 14))

        adv_hdr = ctk.CTkFrame(self.card_advanced, fg_color="transparent", cursor="hand2")
        adv_hdr.pack(fill="x", padx=16, pady=12)

        self.btn_adv_toggle = ctk.CTkButton(
            adv_hdr, text="▶  Advanced settings", font=("Segoe UI", 12, "bold"),
            fg_color="transparent", text_color="#0F172A", hover_color="#F8FAFC",
            anchor="w", command=self._toggle_advanced
        )
        self.btn_adv_toggle.pack(side="left")
        ctk.CTkLabel(adv_hdr, text="Print size, nozzle, layers, relief, blur, base",
                     font=("Segoe UI", 10), text_color="#64748B").pack(side="right")

        self.adv_content = ctk.CTkFrame(self.card_advanced, fg_color="transparent")
        self._build_advanced_controls()

    def _build_advanced_controls(self):
        af = self.adv_content
        params = [
            ("Print width (mm)", self.size_x_var, "Width of lithograph"),
            ("Print height (mm)", self.size_y_var, "'auto' preserves aspect ratio"),
            ("Nozzle diameter (mm)", self.nozzle_var, "Smallest printable XY detail"),
            ("Layer height (mm)", self.layer_var, "Height of each relief step"),
            ("Relief height (mm)", self.relief_var, "Darkest to lightest (TAMP-OS mode)"),
            ("Resolution override (px)", self.res_override_var, "Overrides quality preset"),
            ("Blur (sigma)", self.blur_var, "Smooths sensor noise before meshing"),
            ("Base thickness (mm)", self.base_thickness_var, "Solid rigid base below relief"),
        ]
        for label_txt, var, hint in params:
            r = ctk.CTkFrame(af, fg_color="transparent")
            r.pack(fill="x", padx=16, pady=3)
            ctk.CTkLabel(r, text=label_txt + ":", font=("Segoe UI", 10), text_color="#334155", width=160, anchor="w").pack(side="left")
            ctk.CTkEntry(r, textvariable=var, font=("Segoe UI", 10), width=80, height=28, corner_radius=6).pack(side="left", padx=6)
            ctk.CTkLabel(r, text=hint, font=("Segoe UI", 9), text_color="#475569").pack(side="left", padx=6)

        fl_row = ctk.CTkFrame(af, fg_color="transparent")
        fl_row.pack(fill="x", padx=16, pady=(6, 12))
        ctk.CTkCheckBox(fl_row, text="Flip vertically for printing (matches image orientation)",
                        variable=self.flip_var, corner_radius=4, fg_color="#2563EB",
                        text_color="#334155", font=("Segoe UI", 10)).pack(anchor="w")

    def _toggle_advanced(self):
        if self.advanced_open.get():
            self.adv_content.pack_forget()
            self.advanced_open.set(False)
            self.btn_adv_toggle.configure(text="▶  Advanced settings")
        else:
            self.adv_content.pack(fill="x", padx=0, pady=(0, 8))
            self.advanced_open.set(True)
            self.btn_adv_toggle.configure(text="▼  Advanced settings")

    # --------------------------------------------------------------------------
    # MODE SWITCHING & UI ADAPTATION
    # --------------------------------------------------------------------------
    def _on_segmented_mode_changed(self, value):
        mode = "chroma" if "chroma" in value.lower() else "os"
        self._set_mode(mode)

    def _set_mode(self, mode):
        self.mode = mode
        self.cfg["mode"] = mode
        save_settings(self.cfg)
        self.mode_seg.set("TAMP-OS Chroma" if mode == "chroma" else "TAMP-OS")
        self._update_mode_ui()
        self._refresh_image_table()
        self._update_preview()

    def _selected_smart_bg(self):
        """Return whether Smart BG object relief is active for the currently selected image."""
        if self.images_data and 0 <= self.selected_idx < len(self.images_data):
            return bool(self.images_data[self.selected_idx].get("smart_bg", False))
        return bool(self.obj_detect_enabled_var.get())

    def _update_mode_ui(self):
        if self.mode == "os":
            self.card_chroma.pack_forget()
            self.card_object.pack(fill="x", pady=(0, 10), before=self.card_printer)
            obj_on = self._selected_smart_bg()
            self.obj_detect_enabled_var.set(obj_on)
            if obj_on:
                self.obj_body.pack(fill="x")
            else:
                self.obj_body.pack_forget()

            if hasattr(self, "lbl_colormap_fallback"):
                self.lbl_colormap_fallback.pack_forget()
            self.th_invert_lbl.configure(text="Invert")
            if hasattr(self, "th_smartbg_lbl"):
                self.th_smartbg_lbl.grid(row=0, column=3)
            self.btn_generate.configure(text="Generate print files")

            if obj_on:
                if hasattr(self, "prev_img_box"):
                    self.prev_img_box.configure(height=180)
                self.lbl_preview_title.configure(text="Smart BG relief preview")
                self.lbl_preview_hint.configure(
                    text="3-layer tactile relief: dark background stays low, substrate rises mid-height, and detected objects protrude on top."
                )
                self.plot_container.pack(fill="x", padx=16, pady=(4, 6), before=self.lbl_preview_hint)
            else:
                if hasattr(self, "prev_img_box"):
                    self.prev_img_box.configure(height=210)
                self.lbl_preview_title.configure(text="Relief preview")
                self.lbl_preview_hint.configure(
                    text="Light = raised, dark = low. Tick Invert to flip, or tick Smart BG for dark particles on a bright substrate."
                )
                self.plot_container.pack_forget()
        else:
            self.card_object.pack_forget()
            self.card_chroma.pack(fill="x", pady=(0, 10), before=self.card_printer)
            if hasattr(self, "prev_img_box"):
                self.prev_img_box.configure(height=180)
            self.th_invert_lbl.configure(text="Polarity")
            if hasattr(self, "th_smartbg_lbl"):
                self.th_smartbg_lbl.grid_forget()
            self.lbl_preview_title.configure(text="Live tactile preview")
            self.lbl_preview_hint.configure(text=f"Shaded relief with {self.chroma_texture_var.get()} texture. Grazing light shows how it will feel under the finger.")
            self.btn_generate.configure(text="Generate tactile files")
            self.plot_container.pack(fill="x", padx=16, pady=(4, 6), before=self.lbl_preview_hint)

        if hasattr(self, "r_scroll") and hasattr(self.r_scroll, "_parent_canvas"):
            self.r_scroll._parent_canvas.yview_moveto(0.0)

        self._refresh_texture_buttons()
        self._update_status_summary()

    # --------------------------------------------------------------------------
    # OBJECT & LAYER RELIEF HANDLERS
    # --------------------------------------------------------------------------
    def _save_obj_settings(self):
        self.cfg["obj_detect_enabled"] = bool(self.obj_detect_enabled_var.get())
        self.cfg["obj_polarity"] = self.obj_polarity_var.get()
        self.cfg["obj_bg_sens"] = round(float(self.obj_bg_sens_var.get()), 3)
        self.cfg["obj_sens"] = round(float(self.obj_sens_var.get()), 3)
        self.cfg["obj_size"] = round(float(self.obj_size_var.get()), 3)
        self.cfg["obj_substrate_lift"] = round(float(self.obj_sub_lift_var.get()), 3)
        self.cfg["obj_height"] = round(float(self.obj_height_var.get()), 3)
        self.cfg["obj_shape"] = self.obj_shape_var.get()
        self.cfg["obj_preview_mode"] = self.obj_preview_mode_var.get()
        save_settings(self.cfg)

    def _on_obj_toggle_changed(self):
        state = bool(self.obj_detect_enabled_var.get())
        if self.images_data and 0 <= self.selected_idx < len(self.images_data):
            self.images_data[self.selected_idx]["smart_bg"] = state
        self._save_obj_settings()
        self._update_mode_ui()
        self._refresh_image_table()
        self._update_preview()

    def _apply_smartbg_to_all(self):
        if not self.images_data:
            return
        # Toggle: if all are already enabled, turn all off; otherwise turn all on
        new_state = not all(bool(img.get("smart_bg", False)) for img in self.images_data)
        for img in self.images_data:
            img["smart_bg"] = new_state
        self.obj_detect_enabled_var.set(new_state)
        self._save_obj_settings()
        self._update_mode_ui()
        self._refresh_image_table()
        self._update_preview()

    def _on_obj_polarity_changed(self, value):
        self.obj_polarity_var.set(value)
        self._save_obj_settings()
        self._update_preview()

    def _on_obj_shape_changed(self, value):
        self.obj_shape_var.set(value)
        self._save_obj_settings()
        self._update_preview()

    def _on_obj_preview_mode_changed(self, value):
        self.obj_preview_mode_var.set(value)
        self._save_obj_settings()
        self._update_preview()

    def _on_obj_param_commit(self):
        self._save_obj_settings()
        self._update_preview()

    def _reset_obj_defaults(self):
        self.obj_polarity_var.set("Dark on bright")
        self.obj_pol_seg.set("Dark on bright")
        self.obj_shape_var.set("Faceted")
        self.obj_shape_seg.set("Faceted")
        self.obj_bg_sens_var.set(0.50)
        self.obj_sens_var.set(0.50)
        self.obj_size_var.set(0.50)
        self.obj_sub_lift_var.set(0.35)
        self.obj_height_var.set(0.45)
        self.lbl_obj_bg_val.configure(text="50%")
        self.lbl_obj_sens_val.configure(text="50%")
        self.lbl_obj_size_val.configure(text="Medium")
        self.lbl_obj_sub_val.configure(text="35%")
        self.lbl_obj_h_val.configure(text="45%")
        self._save_obj_settings()
        self._update_preview()

    # --------------------------------------------------------------------------
    # COLORMAP & TEXTURE SELECTION
    # --------------------------------------------------------------------------
    def _on_colormap_changed(self, choice=None):
        if choice:
            self.chroma_colormap_var.set(choice)
        self.cfg["chroma_colormap"] = self.chroma_colormap_var.get()
        save_settings(self.cfg)
        self._redraw_colormap_bar()
        self._update_preview()

    def _redraw_colormap_bar(self):
        cm_name = self.chroma_colormap_var.get()
        lut, _ = get_colormap_tree(cm_name)
        w = 140
        h = 18
        self.cmap_canvas.delete("all")
        for i in range(w):
            idx = int((i / (w - 1)) * 255)
            r, g, b = lut[idx]
            hex_c = f"#{int(r*255):02x}{int(g*255):02x}{int(b*255):02x}"
            self.cmap_canvas.create_line(i, 0, i, h, fill=hex_c)

    def _select_texture(self, tex_name):
        self.chroma_texture_var.set(tex_name)
        self.cfg["chroma_texture"] = tex_name
        save_settings(self.cfg)
        self._refresh_texture_buttons()
        self.lbl_preview_hint.configure(text=f"Shaded relief with {tex_name} texture. Grazing light shows how it will feel under the finger.")
        self._update_preview()

    def _refresh_texture_buttons(self):
        sel = self.chroma_texture_var.get()
        for tex, widgets in self.tex_buttons.items():
            is_sel = (tex == sel)
            border_c = "#2563EB" if is_sel else "#E2E8F0"
            bg_c = "#EFF6FF" if is_sel else "#FFFFFF"
            fg_c = "#2563EB" if is_sel else "#334155"
            widgets["frame"].configure(fg_color=bg_c, border_color=border_c, border_width=1.5 if is_sel else 1)
            widgets["label"].configure(text_color=fg_c)
            draw_texture_icon(widgets["canvas"], tex, is_selected=is_sel)

    def _on_ramp_slider_move(self, val):
        self.lbl_ramp_val.configure(text=f"{float(val):.1f} mm")

    def _on_texture_relief_slider_move(self, val):
        self.lbl_t_relief_val.configure(text=f"{float(val):.2f} mm")

    def _select_quality_card(self, q_val):
        self.selected_preset_var.set(q_val)
        self.cfg["selected_preset"] = q_val
        save_settings(self.cfg)
        for img in self.images_data:
            img["quality"] = q_val
        self._refresh_image_table()
        self._update_preview()
        self._update_status_summary()

    def _apply_suggested_preset(self):
        if self.suggested_overall_preset:
            self._select_quality_card(self.suggested_overall_preset)

    def _on_printer_profile_changed(self, choice=None):
        p = choice or self.pr_menu.get()
        self.printer_profile_var.set(p)
        self.cfg["printer_profile"] = p
        save_settings(self.cfg)

        if "0.2 mm" in p:
            self.nozzle_var.set("0.2")
            self.layer_var.set("0.08")
            self.size_x_var.set("80")
            self.lbl_chip_nozzle.configure(text="0.2 mm nozzle")
            self.lbl_chip_layer.configure(text="0.08 mm layers")
            self.lbl_chip_size.configure(text="80 mm wide")
        elif "0.6 mm" in p:
            self.nozzle_var.set("0.6")
            self.layer_var.set("0.20")
            self.size_x_var.set("150")
            self.lbl_chip_nozzle.configure(text="0.6 mm nozzle")
            self.lbl_chip_layer.configure(text="0.20 mm layers")
            self.lbl_chip_size.configure(text="150 mm wide")
        elif "Standard" in p or "0.4 mm" in p:
            self.nozzle_var.set("0.4")
            self.layer_var.set("0.12")
            self.size_x_var.set("100")
            self.lbl_chip_nozzle.configure(text="0.4 mm nozzle")
            self.lbl_chip_layer.configure(text="0.12 mm layers")
            self.lbl_chip_size.configure(text="100 mm wide")

        self._update_preview()
        self._update_status_summary()

    # --------------------------------------------------------------------------
    # IMAGE MANAGEMENT
    # --------------------------------------------------------------------------
    def _add_images_dialog(self):
        filetypes = [
            ("Image files", "*.png *.jpg *.jpeg *.tif *.tiff *.bmp"),
            ("All files", "*.*")
        ]
        paths = filedialog.askopenfilenames(title="Select microscopy / scientific images", filetypes=filetypes)
        if paths:
            self._add_image_paths(paths)

    def _load_default_examples_if_available(self):
        if getattr(sys, "frozen", False):
            base_dir = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        else:
            base_dir = Path(__file__).resolve().parent
        candidates = [
            base_dir / "examples" / "SEM_5um_raw.png",
            base_dir / "examples" / "crab_spider.jpg",
            base_dir / "examples" / "input_li_gradient.png"
        ]
        found = [str(p) for p in candidates if p.exists()]
        if found:
            self._add_image_paths(found, select_first=True)

    def _add_image_paths(self, paths, select_first=False):
        added_any = False
        for p in paths:
            if any(img["path"] == p for img in self.images_data):
                continue
            if Path(p).exists():
                try:
                    analysis = analyze_image_quality(p)
                    suggested = recommend_preset_from_analysis(analysis)
                    self.images_data.append({
                        "path": p,
                        "name": Path(p).name,
                        "width": analysis["width"],
                        "height": analysis["height"],
                        "quality": suggested,
                        "invert": bool(self.cfg.get("chroma_polarity_inverted", False)) if self.mode == "chroma" else False,
                        "smart_bg": False,
                        "analysis": analysis
                    })
                    added_any = True
                except Exception as e:
                    print(f"Error loading {p}: {e}")

        if added_any:
            if select_first or self.selected_idx >= len(self.images_data):
                self.selected_idx = 0
            self._refresh_image_table()
            self._update_preview()
            self._update_status_summary()

    def _clear_images(self):
        self.images_data.clear()
        self.selected_idx = 0
        self._refresh_image_table()
        self._update_preview()
        self._update_status_summary()

    def _remove_single_image(self, idx):
        if 0 <= idx < len(self.images_data):
            del self.images_data[idx]
            if not self.images_data:
                self.selected_idx = 0
            elif self.selected_idx >= len(self.images_data):
                self.selected_idx = len(self.images_data) - 1
            elif self.selected_idx == idx:
                self.selected_idx = max(0, min(idx, len(self.images_data) - 1))
            elif self.selected_idx > idx:
                self.selected_idx -= 1
            self._refresh_image_table()
            self._update_preview()
            self._update_status_summary()

    def _refresh_image_table(self):
        for w in self.tbl_items_frame.winfo_children():
            w.destroy()

        count = len(self.images_data)
        self.lbl_img_count.configure(text=f"{count} image{'s' if count != 1 else ''}")

        if not self.images_data:
            empty_lbl = ctk.CTkLabel(self.tbl_items_frame, text="No images loaded. Click 'Add images…' to get started.",
                                     font=("Segoe UI", 11), text_color="#94A3B8")
            empty_lbl.pack(pady=20)
            return

        for idx, img in enumerate(self.images_data):
            is_sel = (idx == self.selected_idx)
            card_bg = "#EFF6FF" if is_sel else "#FFFFFF"
            card_border = "#93C5FD" if is_sel else "#E2E8F0"
            border_w = 1.5 if is_sel else 1

            row_card = ctk.CTkFrame(self.tbl_items_frame, corner_radius=8, fg_color=card_bg,
                                    border_width=border_w, border_color=card_border, height=52)
            row_card.pack(fill="x", pady=2, padx=2)

            def make_row_click(i=idx):
                def handler(e=None):
                    self.selected_idx = i
                    self._update_mode_ui()
                    self._refresh_image_table()
                    self._update_preview()
                return handler

            # Thumbnail
            if img["path"] not in self.thumbnail_cache:
                try:
                    p_img = Image.open(img["path"]).convert("RGB")
                    p_img.thumbnail((36, 36))
                    self.thumbnail_cache[img["path"]] = ctk.CTkImage(light_image=p_img, dark_image=p_img, size=(36, 36))
                except Exception:
                    self.thumbnail_cache[img["path"]] = None

            thumb = self.thumbnail_cache.get(img["path"])
            if thumb:
                t_lbl = ctk.CTkLabel(row_card, text="", image=thumb, width=36, height=36, fg_color=card_bg, bg_color=card_bg)
                t_lbl.pack(side="left", padx=(8, 6), pady=6)
                t_lbl.bind("<Button-1>", make_row_click(idx))

            # Text Block
            txt_box = ctk.CTkFrame(row_card, fg_color=card_bg, bg_color=card_bg)
            txt_box.pack(side="left", fill="both", expand=True, padx=4)
            txt_box.bind("<Button-1>", make_row_click(idx))

            n_lbl = ctk.CTkLabel(txt_box, text=img["name"], font=("Segoe UI", 11, "bold"), text_color="#0F172A", anchor="w", fg_color=card_bg, bg_color=card_bg)
            n_lbl.pack(anchor="w", pady=(4, 0))
            n_lbl.bind("<Button-1>", make_row_click(idx))

            rec_preset = recommend_preset_from_analysis(img["analysis"])
            sub_txt = f"{img['width']} × {img['height']} px · suggested {rec_preset}"
            s_lbl = ctk.CTkLabel(txt_box, text=sub_txt, font=("Segoe UI", 9), text_color="#64748B", anchor="w", fg_color=card_bg, bg_color=card_bg)
            s_lbl.pack(anchor="w", pady=(0, 4))
            s_lbl.bind("<Button-1>", make_row_click(idx))

            # Quality Combobox
            def make_q_change(i=idx):
                def handler(choice):
                    self.images_data[i]["quality"] = choice
                    self._update_preview()
                    self._update_status_summary()
                    self._update_recommendation_banner()
                return handler

            q_cb = ctk.CTkComboBox(row_card, values=["Low", "Medium", "High"], state="readonly", width=82, height=26, corner_radius=6,
                                   bg_color=card_bg, fg_color="#FFFFFF", border_width=1, border_color="#CBD5E1", button_color="#F1F5F9",
                                   button_hover_color="#E2E8F0", text_color="#0F172A", font=("Segoe UI", 11),
                                   dropdown_fg_color="#FFFFFF", dropdown_text_color="#0F172A", dropdown_hover_color="#EFF6FF",
                                   command=make_q_change(idx))
            q_cb.set(img["quality"])
            q_cb.pack(side="left", padx=6)

            # Invert / Polarity Checkbox
            inv_var = tk.BooleanVar(value=img["invert"])
            inv_txt = ("Inverted" if img["invert"] else "Normal") if self.mode == "chroma" else ("On" if img["invert"] else "Off")

            inv_chk = ctk.CTkCheckBox(row_card, text=inv_txt, variable=inv_var, width=54, height=20, checkbox_width=18, checkbox_height=18,
                                      corner_radius=4, bg_color=card_bg, fg_color="#2563EB", text_color="#0F172A", font=("Segoe UI", 11))

            def make_inv_toggle(i=idx, v=inv_var, chk=inv_chk):
                def handler():
                    val = v.get()
                    self.images_data[i]["invert"] = val
                    chk.configure(text=("Inverted" if val else "Normal") if self.mode == "chroma" else ("On" if val else "Off"))
                    self._update_preview()
                return handler

            inv_chk.configure(command=make_inv_toggle(idx, inv_var, inv_chk))
            inv_chk.pack(side="left", padx=6)

            # Smart BG Checkbox (TAMP-OS classic mode only)
            if self.mode == "os":
                sbg_val = bool(img.get("smart_bg", False))
                sbg_var = tk.BooleanVar(value=sbg_val)
                sbg_chk = ctk.CTkCheckBox(
                    row_card, text="On" if sbg_val else "Off", variable=sbg_var,
                    width=56, height=20, checkbox_width=18, checkbox_height=18,
                    corner_radius=4, bg_color=card_bg, fg_color="#2563EB",
                    text_color="#1D4ED8" if sbg_val else "#64748B", font=("Segoe UI", 11)
                )

                def make_sbg_toggle(i=idx, v=sbg_var):
                    def handler():
                        val = bool(v.get())
                        self.images_data[i]["smart_bg"] = val
                        self.selected_idx = i
                        self.obj_detect_enabled_var.set(val)
                        self._save_obj_settings()
                        self._update_mode_ui()
                        self._refresh_image_table()
                        self._update_preview()
                    return handler

                sbg_chk.configure(command=make_sbg_toggle(idx, sbg_var))
                sbg_chk.pack(side="left", padx=6)

            # Delete button (✕)
            del_btn = ctk.CTkButton(row_card, text="✕", width=24, height=24, corner_radius=12,
                                    bg_color=card_bg, fg_color="transparent", text_color="#94A3B8", hover_color="#FEE2E2",
                                    font=("Segoe UI", 11, "bold"),
                                    command=lambda i=idx: self._remove_single_image(i))
            del_btn.pack(side="right", padx=(4, 8))

            row_card.bind("<Button-1>", make_row_click(idx))

        self._update_recommendation_banner()

    def _update_recommendation_banner(self):
        if not self.images_data:
            self.lbl_suggestion.configure(text="Add images to see resolution guidance.")
            if hasattr(self, "lbl_quality_subtitle"):
                self.lbl_quality_subtitle.configure(text="Click a card to apply it to all images", text_color="#64748B")
            for name, w in self.q_cards.items():
                w["frame"].configure(fg_color="#F8FAFC", border_color="#E2E8F0", border_width=1.5)
                w["badge"].pack_forget()
            return

        rec_presets = [recommend_preset_from_analysis(img["analysis"]) for img in self.images_data]
        rec = max(["Low", "Medium", "High"], key=rec_presets.count)
        self.suggested_overall_preset = rec
        avg_range = sum(img["analysis"]["dynamic_range"] for img in self.images_data) / len(self.images_data)

        qualities = set(img["quality"] for img in self.images_data)
        if len(qualities) == 1:
            shared_quality = list(qualities)[0]
            self.selected_preset_var.set(shared_quality)
            if hasattr(self, "lbl_quality_subtitle"):
                self.lbl_quality_subtitle.configure(text="Click a card to apply it to all images", text_color="#64748B")
            self.lbl_suggestion.configure(
                text=f"For these images we suggest {rec} (average contrast {avg_range:.0f}/255)."
            )
        else:
            shared_quality = None
            self.selected_preset_var.set("")
            if hasattr(self, "lbl_quality_subtitle"):
                self.lbl_quality_subtitle.configure(text="Images use different qualities", text_color="#D97706")
            self.lbl_suggestion.configure(
                text=f"Images use different qualities · Suggestion: {rec} (contrast {avg_range:.0f}/255)."
            )

        # Update quality card highlights: only highlight if all images share that quality
        for name, w in self.q_cards.items():
            is_sel = (name == shared_quality) if shared_quality else False
            w["frame"].configure(
                fg_color="#EFF6FF" if is_sel else "#F8FAFC",
                border_color="#2563EB" if is_sel else "#E2E8F0",
                border_width=2 if is_sel else 1.5
            )
            if name == rec:
                w["badge"].pack(side="right")
            else:
                w["badge"].pack_forget()

    # --------------------------------------------------------------------------
    # LIVE TACTILE PREVIEW & CROSS-SECTION
    # --------------------------------------------------------------------------
    def _effective_obj_polarity(self, invert):
        pol = self.obj_polarity_var.get()
        if invert:
            return "Bright on dark" if "dark" in pol.lower().split("on")[0] else "Dark on bright"
        return pol

    def _compute_os_object_relief(self, raw_img, cols, rows, invert=False, blur_scale=1.0):
        """Run 3-layer object detection & heightmap synthesis using current UI parameters."""
        gray_src = raw_img.convert("L")
        arr_u8 = np.array(gray_src.resize((cols, rows), Image.LANCZOS), dtype=np.uint8)
        eff_pol = self._effective_obj_polarity(invert)
        shape_style = self.obj_shape_var.get()
        bg_sens = float(self.obj_bg_sens_var.get())
        obj_sens = float(self.obj_sens_var.get())
        obj_size = float(self.obj_size_var.get())

        # For Faceted mode, segment at higher internal resolution (up to 512 px) so
        # closely spaced crystals stay cleanly separated even for Medium/Low STL exports.
        if shape_style.lower() == "faceted" and cols < 512:
            seg_cols = min(512, max(cols * 2, 384))
            seg_rows = max(4, int(round(seg_cols * rows / max(1, cols))))
            arr_hi = np.array(gray_src.resize((seg_cols, seg_rows), Image.LANCZOS), dtype=np.uint8)
            bg_hi, obj_hi, contrast_hi, n_objects = detect_object_layers(
                arr_hi,
                bg_sensitivity=bg_sens,
                obj_sensitivity=obj_sens,
                obj_size=obj_size,
                obj_polarity=eff_pol,
            )
            bg_mask = ndimage.zoom(bg_hi.astype(np.float32), (rows / seg_rows, cols / seg_cols), order=1) > 0.5
            obj_mask = ndimage.zoom(obj_hi.astype(np.float32), (rows / seg_rows, cols / seg_cols), order=1) > 0.5
            contrast = ndimage.zoom(contrast_hi, (rows / seg_rows, cols / seg_cols), order=1)[:rows, :cols]
            seg_obj_mask = obj_hi
        else:
            bg_mask, obj_mask, contrast, n_objects = detect_object_layers(
                arr_u8,
                bg_sensitivity=bg_sens,
                obj_sensitivity=obj_sens,
                obj_size=obj_size,
                obj_polarity=eff_pol,
            )
            seg_obj_mask = None

        try:
            blur_s = float(self.blur_var.get() or 1.2)
        except Exception:
            blur_s = 1.2

        H, refined_mask, n_ref = synthesize_layered_heightmap(
            arr_u8, bg_mask, obj_mask, contrast,
            substrate_lift=float(self.obj_sub_lift_var.get()),
            substrate_detail=0.22,
            obj_height=float(self.obj_height_var.get()),
            blur_sigma=max(0.0, blur_s * 0.65 * blur_scale),
            shape_style=shape_style,
            obj_size=obj_size,
            return_refined=True,
            seg_obj_mask=seg_obj_mask,
        )
        if n_ref is not None:
            n_objects = n_ref
        return H, arr_u8, bg_mask, refined_mask, n_objects, eff_pol

    def _update_preview(self):
        if not self.images_data or self.selected_idx >= len(self.images_data):
            self.lbl_preview_fname.configure(text="")
            self.lbl_preview_image.configure(image="", text="No preview available")
            return

        active = self.images_data[self.selected_idx]
        img_path = active["path"]
        quality = active["quality"]
        invert = active["invert"]

        self.lbl_preview_fname.configure(text=active["name"])

        try:
            sz_x = float(self.size_x_var.get())
        except Exception:
            sz_x = 100.0

        q_res = {"Low": 128, "Medium": 256, "High": 512}.get(quality, 256)
        if self.res_override_var.get().strip():
            try:
                q_res = int(self.res_override_var.get().strip())
            except Exception:
                pass

        aspect = active["height"] / max(1, active["width"])
        sz_y = round(sz_x * aspect, 1)

        self.lbl_meta_size.configure(text=f"{sz_x:.0f} × {sz_y:.0f} mm")
        self.lbl_meta_res.configure(text=f"{q_res} px")
        est_mb = estimate_stl_file_size(q_res, aspect)
        self.lbl_meta_stl.configure(text=f"~{format_file_size(est_mb)}")

        target_cols = min(256, q_res)
        target_rows = max(2, int(round(target_cols * aspect)))

        try:
            raw_img = Image.open(img_path)
        except Exception as e:
            self.lbl_preview_image.configure(image="", text=f"Could not load image:\n{e}")
            return

        if self.mode == "os":
            self.lbl_colormap_fallback.pack_forget()
            if active.get("smart_bg", False):
                H, arr_u8, bg_mask, obj_mask, n_objects, eff_pol = self._compute_os_object_relief(
                    raw_img, target_cols, target_rows, invert=invert, blur_scale=(target_cols / 256.0)
                )
                bg_pct = int(round(float(bg_mask.mean()) * 100))
                self.lbl_obj_stats.configure(text=f"BG {bg_pct}% · {n_objects} obj")
                self.lbl_meta_raised.configure(
                    text="Dark objects" if "dark" in eff_pol.lower().split("on")[0] else "Bright objects"
                )

                if self.obj_preview_mode_var.get() == "Mask overlay":
                    pil_disp = render_layer_overlay(arr_u8, bg_mask, obj_mask)
                else:
                    ls = LightSource(azdeg=315, altdeg=42)
                    shaded = ls.shade(H, cmap=plt.cm.gray, blend_mode="overlay", vert_exag=2.4)
                    pil_disp = Image.fromarray((shaded[:, :, :3] * 255).astype(np.uint8))

                self._display_preview_image(pil_disp)

                try:
                    base_thick = float(self.base_thickness_var.get() or 1.2)
                    relief_mm = float(self.relief_var.get() or 3.0)
                except Exception:
                    base_thick, relief_mm = 1.2, 3.0
                Z_total = base_thick + H * relief_mm
                self._draw_cross_section_plot(Z_total, sz_x, base_thick)
            else:
                gray = raw_img.convert("L").resize((target_cols, target_rows), Image.LANCZOS)
                arr = np.array(gray, dtype=np.float32) / 255.0
                if invert:
                    arr = 1.0 - arr
                self.lbl_meta_raised.configure(text="Dark areas" if invert else "Light areas")

                try:
                    blur_s = float(self.blur_var.get())
                    if blur_s > 0.05:
                        arr = gaussian_filter(arr, sigma=blur_s * (target_cols / 256.0))
                except Exception:
                    pass

                ls = LightSource(azdeg=315, altdeg=45)
                shaded = ls.shade(arr, cmap=plt.cm.gray, blend_mode="overlay", vert_exag=1.5)
                pil_shaded = Image.fromarray((shaded[:, :, :3] * 255).astype(np.uint8))
                self._display_preview_image(pil_shaded)

        else:
            self.lbl_meta_raised.configure(text="High values (ramp)")
            tex_name = self.chroma_texture_var.get()
            colormap_name = self.chroma_colormap_var.get()
            ramp_elev = float(self.chroma_ramp_var.get())
            tex_relief = float(self.chroma_relief_var.get())
            polarity_inv = bool(invert)

            try:
                base_thick = float(self.base_thickness_var.get())
            except Exception:
                base_thick = 1.2

            scalar_field, fell_back = decode_colormap(raw_img, colormap_name=colormap_name, return_fallback_status=True)
            if fell_back:
                self.lbl_colormap_fallback.configure(text=f"Not a {colormap_name} image — using luminance")
                self.lbl_colormap_fallback.pack(fill="x", padx=16, pady=(0, 4), before=self.prev_body)
            else:
                self.lbl_colormap_fallback.pack_forget()

            s_resized = Image.fromarray((scalar_field * 255).astype(np.uint8)).resize(
                (target_cols, target_rows), Image.BILINEAR
            )
            s_arr = np.array(s_resized, dtype=np.float32) / 255.0

            Z_ramp = build_ramp(target_rows, target_cols, (sz_x, sz_y), ramp_elev, direction="horizontal")
            Z_tex = apply_texture(s_arr, tex_name, (sz_x, sz_y), tex_relief, polarity_inverted=polarity_inv)
            Z_total = base_thick + Z_ramp + Z_tex

            ls = LightSource(azdeg=315, altdeg=20)
            if fell_back or colormap_name == "Luminance":
                cmap_to_use = plt.cm.gray
            else:
                cmap_to_use = get_mpl_colormap(colormap_name)

            shaded = ls.shade(Z_total, cmap=cmap_to_use, blend_mode="overlay", vert_exag=2.0)
            pil_shaded = Image.fromarray((shaded[:, :, :3] * 255).astype(np.uint8))
            self._display_preview_image(pil_shaded)
            self._draw_cross_section_plot(Z_total, sz_x, base_thick)

    def _display_preview_image(self, pil_img):
        w, h = pil_img.size
        max_w = 280
        max_h = 180 if (self.mode == "chroma" or self._selected_smart_bg()) else 210
        scale = min(max_w / max(1, w), max_h / max(1, h))
        disp_w = max(1, int(w * scale))
        disp_h = max(1, int(h * scale))
        resized = pil_img.resize((disp_w, disp_h), Image.LANCZOS)
        self.ctk_preview_img = ctk.CTkImage(light_image=resized, dark_image=resized, size=(disp_w, disp_h))
        self.lbl_preview_image.configure(image=self.ctk_preview_img, text="")

    def _draw_cross_section_plot(self, Z, width_mm, z_base):
        mid_row = Z.shape[0] // 2
        profile_z = Z[mid_row, :]
        x_mm = np.linspace(0, width_mm, len(profile_z))

        fig = plt.Figure(figsize=(4.8, 0.9), dpi=100, facecolor="#FFFFFF")
        ax = fig.add_subplot(111)
        ax.set_facecolor("#F8FAFC")
        ax.fill_between(x_mm, 0, profile_z, color="#3B82F6", alpha=0.35)
        ax.plot(x_mm, profile_z, color="#1D4ED8", lw=1.5, label="Z(x) total")
        ax.axhline(z_base, color="#94A3B8", linestyle="--", lw=0.8, label=f"Base {z_base:.1f} mm")
        ax.set_xlim(0, width_mm)
        ax.set_ylim(0, max(0.5, float(np.max(profile_z)) * 1.25))
        ax.set_xlabel("X (mm)", fontsize=7, color="#475569", labelpad=1)
        ax.set_ylabel("Z (mm)", fontsize=7, color="#475569", labelpad=1)
        ax.tick_params(axis="both", labelsize=6, colors="#64748B", pad=1)
        ax.legend(fontsize=6, loc="upper left", framealpha=0.6, borderpad=0.2)
        fig.tight_layout(pad=0.2)

        if self.plot_canvas:
            self.plot_canvas.get_tk_widget().destroy()

        self.plot_canvas = FigureCanvasTkAgg(fig, master=self.plot_container)
        self.plot_canvas.draw()
        self.plot_canvas.get_tk_widget().pack(fill="x", padx=4, pady=0)

    def _launch_pyvista_3d(self):
        if not PYVISTA_AVAILABLE:
            messagebox.showwarning("3D View Not Available", "PyVista is not installed or trame backend is missing.")
            return

        if not self.images_data or self.selected_idx >= len(self.images_data):
            messagebox.showinfo("No Image", "Add and select an image to inspect in 3D.")
            return

        active = self.images_data[self.selected_idx]
        img_path = active["path"]
        quality = active["quality"]
        invert = active["invert"]

        try:
            sz_x = float(self.size_x_var.get())
        except Exception:
            sz_x = 100.0

        q_res = {"Low": 128, "Medium": 256, "High": 512}.get(quality, 256)
        aspect = active["height"] / max(1, active["width"])
        sz_y = sz_x * aspect
        cols = min(256, q_res)
        rows = max(2, int(round(cols * aspect)))

        raw = Image.open(img_path)

        if self.mode == "os":
            relief_mm = float(self.relief_var.get() or 3.0)
            base_thick = float(self.base_thickness_var.get() or 1.2)
            if active.get("smart_bg", False):
                arr, *_ = self._compute_os_object_relief(
                    raw, cols, rows, invert=invert, blur_scale=(cols / 256.0)
                )
            else:
                gray = raw.convert("L").resize((cols, rows), Image.LANCZOS)
                arr = np.array(gray, dtype=np.float32) / 255.0
                if invert:
                    arr = 1.0 - arr
                try:
                    blur_s = float(self.blur_var.get())
                    if blur_s > 0.05:
                        arr = gaussian_filter(arr, sigma=blur_s * (cols / 256.0))
                except Exception:
                    pass
            Z = base_thick + arr * relief_mm
        else:
            cm = self.chroma_colormap_var.get()
            ramp_elev = float(self.chroma_ramp_var.get())
            tex_name = self.chroma_texture_var.get()
            tex_relief = float(self.chroma_relief_var.get())
            pol_inv = bool(invert)
            base_thick = float(self.base_thickness_var.get())

            scalar_field = decode_colormap(raw, colormap_name=cm)
            s_resized = Image.fromarray((scalar_field * 255).astype(np.uint8)).resize((cols, rows), Image.BILINEAR)
            s_arr = np.array(s_resized, dtype=np.float32) / 255.0

            Z_ramp = build_ramp(rows, cols, (sz_x, sz_y), ramp_elev, direction="horizontal")
            Z_tex = apply_texture(s_arr, tex_name, (sz_x, sz_y), tex_relief, polarity_inverted=pol_inv)
            Z = base_thick + Z_ramp + Z_tex

        def run_viewer():
            try:
                x = np.linspace(0, sz_x, cols)
                y = np.linspace(0, sz_y, rows)
                xx, yy = np.meshgrid(x, y)
                grid = pv.StructuredGrid(xx, yy, Z)
                plotter = pv.Plotter(title=f"TAMP-OS 3D View: {active['name']}")
                plotter.add_mesh(grid, cmap="copper" if self.mode == "chroma" else "gray", show_edges=False, smooth_shading=True)
                plotter.show_axes()
                plotter.show()
            except Exception as e:
                print(f"PyVista launch error: {e}")

        threading.Thread(target=run_viewer, daemon=True).start()

    # --------------------------------------------------------------------------
    # BATCH GENERATION WORKER
    # --------------------------------------------------------------------------
    def _start_generation(self):
        if self.is_generating:
            return
        if not self.images_data:
            messagebox.showwarning("No Images", "Please add at least one image before generating.")
            return

        out_dir = Path(self.output_dir_var.get().strip() or str(Path.home() / "TAMP_output"))
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            messagebox.showerror("Invalid Output Folder", f"Could not create folder:\n{out_dir}\n\nError: {e}")
            return

        fmts = {
            "stl": self.fmt_stl_var.get(),
            "3mf": self.fmt_3mf_var.get(),
            "glb": self.fmt_glb_var.get(),
        }
        if not any(fmts.values()):
            messagebox.showwarning("No Formats", "Select at least one output format (.STL, .3MF, or .GLB).")
            return

        self.is_generating = True
        self.btn_generate.configure(state="disabled", text="Generating…")
        self.progress_bar.set(0)

        threading.Thread(target=self._generation_worker, args=(out_dir, fmts), daemon=True).start()

    def _generation_worker(self, out_dir, fmts):
        total = len(self.images_data)
        count = 0

        for idx, img_info in enumerate(self.images_data):
            name = img_info["name"]
            stem = Path(name).stem
            self.status_var.set(f"Generating {idx+1}/{total}: {name}…")
            self.progress_bar.set(idx / total)

            try:
                if self.mode == "os":
                    self._generate_os_item(img_info, out_dir, stem, fmts)
                else:
                    self._generate_chroma_item(img_info, out_dir, stem, fmts)
                count += 1
            except Exception as e:
                print(f"Error processing {name}: {e}")

        self.root.after(0, lambda: self._on_generation_finished(count, total, out_dir))

    def _generate_os_item(self, img_info, out_dir, stem, fmts):
        img_path = img_info["path"]
        quality = img_info["quality"]
        invert = img_info["invert"]

        try:
            sz_x = float(self.size_x_var.get())
        except Exception:
            sz_x = 100.0

        q_res = {"Low": 128, "Medium": 256, "High": 512}.get(quality, 256)
        if self.res_override_var.get().strip():
            try:
                q_res = int(self.res_override_var.get().strip())
            except Exception:
                pass

        aspect = img_info["height"] / max(1, img_info["width"])
        sz_y = round(sz_x * aspect, 1)
        cols = q_res
        rows = max(2, int(round(cols * aspect)))

        raw = Image.open(img_path)

        if img_info.get("smart_bg", False):
            arr, *_ = self._compute_os_object_relief(
                raw, cols, rows, invert=invert, blur_scale=(cols / 256.0)
            )
            stl_name = f"{stem}_TAMP_OS_SmartBG_{quality}.stl"
        else:
            resized = raw.convert("L").resize((cols, rows), Image.LANCZOS)
            arr = np.array(resized, dtype=np.float32)

            # Contrast stretch
            lo, hi = np.percentile(arr, [2.0, 98.0])
            arr = np.clip((arr - lo) / (hi - lo + 1e-8), 0.0, 1.0)

            # Blur
            blur_s = float(self.blur_var.get() or 1.2)
            if blur_s > 0:
                arr = gaussian_filter(arr, sigma=blur_s)

            if invert:
                arr = 1.0 - arr
            stl_name = f"{stem}_TAMP_OS_{quality}.stl"

        if self.flip_var.get():
            arr = np.flipud(arr)

        base_th = float(self.base_thickness_var.get() or 1.2)
        relief = float(self.relief_var.get() or 3.0)

        stl_path = out_dir / stl_name
        heightmap_to_stl(arr, stl_path, base_thickness_mm=base_th, max_relief_mm=relief,
                         physical_size_mm=(sz_x, sz_y))

        convert_stl(stl_path, fmts)

    def _generate_chroma_item(self, img_info, out_dir, stem, fmts):
        img_path = img_info["path"]
        quality = img_info["quality"]
        polarity_inv = bool(img_info["invert"])

        cm = self.chroma_colormap_var.get()
        ramp_elev = float(self.chroma_ramp_var.get())
        tex_name = self.chroma_texture_var.get()
        tex_relief = float(self.chroma_relief_var.get())
        base_thick = float(self.base_thickness_var.get() or 1.2)

        try:
            sz_x = float(self.size_x_var.get())
        except Exception:
            sz_x = 100.0

        q_res = {"Low": 128, "Medium": 256, "High": 512}.get(quality, 256)
        aspect = img_info["height"] / max(1, img_info["width"])
        sz_y = round(sz_x * aspect, 1)
        cols = q_res
        rows = max(2, int(round(cols * aspect)))

        raw = Image.open(img_path)
        scalar_field = decode_colormap(raw, colormap_name=cm)
        s_resized = Image.fromarray((scalar_field * 255).astype(np.uint8)).resize((cols, rows), Image.BILINEAR)
        s_arr = np.array(s_resized, dtype=np.float32) / 255.0

        Z_ramp = build_ramp(rows, cols, (sz_x, sz_y), ramp_elev, direction="horizontal")
        Z_tex = apply_texture(s_arr, tex_name, (sz_x, sz_y), tex_relief, polarity_inverted=polarity_inv)
        Z_total = base_thick + Z_ramp + Z_tex

        if self.flip_var.get():
            Z_total = np.flipud(Z_total)

        stl_name = f"{stem}_Chroma_{tex_name}_{quality}.stl"
        stl_path = out_dir / stl_name

        surface_z_to_stl(Z_total, stl_path, physical_size_mm=(sz_x, sz_y))
        convert_stl(stl_path, fmts)

    def _on_generation_finished(self, count, total, out_dir):
        self.is_generating = False
        self.progress_bar.set(1.0)
        self.btn_generate.configure(state="normal", text="Generate print files" if self.mode == "os" else "Generate tactile files")
        self.status_var.set(f"Done! {count}/{total} files generated in {out_dir.name}")
        messagebox.showinfo("Generation Complete", f"Successfully generated {count}/{total} models in:\n{out_dir}")

    def _open_output_folder(self):
        out_dir = Path(self.output_dir_var.get().strip())
        out_dir.mkdir(parents=True, exist_ok=True)
        if sys.platform.startswith("win"):
            os.startfile(out_dir)
        elif sys.platform.startswith("darwin"):
            import subprocess
            subprocess.Popen(["open", str(out_dir)])
        else:
            import subprocess
            subprocess.Popen(["xdg-open", str(out_dir)])

    def _browse_output_dir(self):
        d = filedialog.askdirectory(title="Select Output Folder", initialdir=self.output_dir_var.get())
        if d:
            self.output_dir_var.set(d)
            self.cfg["output_dir"] = d
            save_settings(self.cfg)

    def _update_status_summary(self):
        count = len(self.images_data)
        fmt_count = sum([self.fmt_stl_var.get(), self.fmt_3mf_var.get(), self.fmt_glb_var.get()])

        try:
            sz_x = float(self.size_x_var.get())
        except Exception:
            sz_x = 100.0

        est_tot_mb = sum(
            estimate_stl_file_size(
                {"Low": 128, "Medium": 256, "High": 512}.get(img["quality"], 256),
                img["height"] / max(1, img["width"])
            ) for img in self.images_data
        ) if self.images_data else 0.0

        self.status_var.set(f"Ready · {count} image{'s' if count != 1 else ''} · {fmt_count} format{'s' if fmt_count != 1 else ''} · ≈ {format_file_size(est_tot_mb)} of STL")

    def _show_help(self):
        guide = (
            "TAMP-OS v2 Quick Guide\n\n"
            "1. Mode Switch:\n"
            "   - TAMP-OS: Translates grayscale microscopy images into tactile relief.\n"
            "     Tick 'Smart BG' next to Invert on any image where dark particles sit on\n"
            "     a bright substrate over a dark void (separates void, substrate & objects\n"
            "     with Faceted polyhedral or Smooth organic sculpting).\n"
            "   - TAMP-OS Chroma: Decodes scientific colormaps (Inferno, Viridis, Turbo, SVD)\n"
            "     into dual-scale tactile models (macroscopic ramp + micro-textures).\n\n"
            "2. Texture Library (Chroma):\n"
            "   - Dots: Point stippling lattice for granular feel.\n"
            "   - Stripes: 1D grooves for directional tactile flow.\n"
            "   - Grid: Orthogonal crosshatch for dense isotropic feel.\n"
            "   - Waves: Continuous sinusoidal undulations.\n"
            "   - Scales: Shingle scallop arches for asymmetric orientation.\n"
            "   - Honeycomb: Hexagonal cells for distinct cellular partitions.\n\n"
            "3. 3D Preview:\n"
            "   - Click 'Open 3D view' to interact with the full 3D surface mesh in PyVista.\n\n"
            "Full documentation and parameter matrix in README.md."
        )
        messagebox.showinfo("TAMP-OS v2 Help & Guide", guide)


# ==============================================================================
# SECTION 7: MAIN ENTRYPOINT
# ==============================================================================

def main():
    ctk.set_appearance_mode("light")
    ctk.set_default_color_theme("blue")
    root = ctk.CTk()
    app = TAMPGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
