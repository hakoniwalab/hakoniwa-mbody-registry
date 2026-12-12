#!/usr/bin/env python3
"""Convert a glTF binary (.glb) or glTF (.gltf) model into Wavefront OBJ for MuJoCo.

The whole scene is converted with its node transforms. glTF is Y-up, MuJoCo is Z-up, so by default the model is
turned +90 degrees about X: (x, y, z) -> (x, -z, y). Only the geometry is written (vertices and triangles); the
materials, textures, UVs and normals are dropped, as a MuJoCo mesh needs none of them (ray casting and collision
use the shape only).

  python tools/glb2obj.py model.glb                    # model.obj
  python tools/glb2obj.py model.glb -o out/model.obj
  python tools/glb2obj.py model.gltf --split           # model_<part>.obj, one per mesh part
  python tools/glb2obj.py model.glb --up z --scale 0.001

Then, in MJCF: <mesh name="model" file="model.obj"/> and <geom type="mesh" mesh="model"/>.
"""

import argparse
import re
import sys
from pathlib import Path


def fail(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def import_trimesh_module():
    try:
        import trimesh
    except ModuleNotFoundError:
        fail(
            "'trimesh' Python package not found. "
            "Install it with: python3 -m pip install trimesh"
        )

    return trimesh


# glTF Y-up to MuJoCo Z-up: +90 degrees about X.
Y_UP_TO_Z_UP = (
    (1.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, -1.0, 0.0),
    (0.0, 1.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
)


def load_parts(input_file: Path):
    """Returns [(name, mesh)] with every node transform applied, in scene order."""
    trimesh = import_trimesh_module()

    try:
        scene = trimesh.load(
            input_file,
            force="scene",
            process=False,
        )
    except Exception as exc:
        fail(f"Failed to load glTF file '{input_file}': {exc}")

    parts = []
    for node in scene.graph.nodes_geometry:
        transform, geometry_name = scene.graph[node]
        geometry = scene.geometry[geometry_name]
        if not isinstance(geometry, trimesh.Trimesh) or len(geometry.faces) == 0:
            continue
        mesh = trimesh.Trimesh(
            vertices=geometry.vertices.copy(),
            faces=geometry.faces.copy(),
            process=False,
        )
        mesh.apply_transform(transform)
        parts.append((str(node), mesh))

    if not parts:
        fail(f"No triangle mesh found in '{input_file}'")

    return parts


def safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_") or "part"


def write_obj(mesh, output_file: Path) -> None:
    output_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        mesh.export(
            output_file,
            file_type="obj",
            include_normals=False,
            include_texture=False,
            include_color=False,
        )
    except Exception as exc:
        fail(f"Failed to export OBJ file '{output_file}': {exc}")

    print(f"Wrote {output_file} ({len(mesh.vertices)} vertices, {len(mesh.faces)} triangles)")


def convert(input_file: Path, output_file: Path, up: str, scale: float, split: bool) -> list[Path]:
    trimesh = import_trimesh_module()

    print(f"Converting {input_file} -> {output_file}")
    parts = load_parts(input_file)

    for _, mesh in parts:
        if up == "y":
            mesh.apply_transform(Y_UP_TO_Z_UP)
        if scale != 1.0:
            mesh.apply_scale(scale)

    written = []
    if split:
        used = set()
        for name, mesh in parts:
            stem = safe_name(name)
            candidate, n = stem, 2
            while candidate in used:
                candidate, n = f"{stem}_{n}", n + 1
            used.add(candidate)
            path = output_file.with_name(f"{output_file.stem}_{candidate}.obj")
            write_obj(mesh, path)
            written.append(path)
    else:
        merged = trimesh.util.concatenate([mesh for _, mesh in parts])
        write_obj(merged, output_file)
        written.append(output_file)

    return written


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert a glTF (.glb or .gltf) model into Wavefront OBJ for MuJoCo (Z-up)."
    )
    parser.add_argument("input", help="Path to the input .glb or .gltf file.")
    parser.add_argument(
        "-o",
        "--output",
        help="Path to the output .obj file. Defaults to the input path with the .obj extension.",
    )
    parser.add_argument(
        "--up",
        choices=("y", "z"),
        default="y",
        help="Up axis of the input. y (default, the glTF convention) is turned to Z-up; z is written as is.",
    )
    parser.add_argument(
        "--scale",
        type=float,
        default=1.0,
        help="Scale factor applied after the axis change (glTF is in metres; default 1).",
    )
    parser.add_argument(
        "--split",
        action="store_true",
        help="Write one OBJ per mesh part (<output stem>_<part>.obj) instead of one merged OBJ.",
    )
    args = parser.parse_args()

    input_file = Path(args.input)
    if not input_file.is_file():
        fail(f"Input file not found at '{input_file}'")
    if input_file.suffix.lower() not in (".glb", ".gltf"):
        fail(f"Input file must have a .glb or .gltf extension: '{input_file}'")
    if not args.scale > 0.0:
        fail(f"--scale must be positive: {args.scale}")

    output_file = Path(args.output) if args.output else input_file.with_suffix(".obj")
    convert(input_file, output_file, args.up, args.scale, args.split)


if __name__ == "__main__":
    main()
