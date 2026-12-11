#!/usr/bin/env python3

import argparse
import math
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from glb_material_utils import apply_material_rgba, debug_rgba_for_name, strip_mesh_metadata
from path_utils import default_generated_parts_dir


def fail(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def import_trimesh_module():
    try:
        import trimesh
    except ModuleNotFoundError:
        fail("'trimesh' Python package not found. Install it with: python3 -m pip install trimesh")
    return trimesh


def sanitize_name(name: str) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return sanitized or "part"


def parse_vec(value: str | None, expected: int, default: list[float]) -> np.ndarray:
    if not value:
        return np.asarray(default, dtype=float)
    parts = [float(part) for part in value.split()]
    if len(parts) != expected:
        fail(f"Expected {expected} values, got '{value}'")
    return np.asarray(parts, dtype=float)


def quat_to_matrix(quat: np.ndarray) -> np.ndarray:
    w, x, y, z = quat
    norm = math.sqrt(w * w + x * x + y * y + z * z)
    if norm == 0:
        return np.eye(3)
    w, x, y, z = quat / norm
    return np.array(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ],
        dtype=float,
    )


def euler_to_matrix(euler: np.ndarray) -> np.ndarray:
    roll, pitch, yaw = euler
    cr, sr = math.cos(roll), math.sin(roll)
    cp, sp = math.cos(pitch), math.sin(pitch)
    cy, sy = math.cos(yaw), math.sin(yaw)
    rx = np.array([[1, 0, 0], [0, cr, -sr], [0, sr, cr]], dtype=float)
    ry = np.array([[cp, 0, sp], [0, 1, 0], [-sp, 0, cp]], dtype=float)
    rz = np.array([[cy, -sy, 0], [sy, cy, 0], [0, 0, 1]], dtype=float)
    return rz @ ry @ rx


def pose_to_transform(
    pos: str | None,
    quat: str | None,
    euler: str | None = None,
    euler_in_degrees: bool = False,
) -> np.ndarray:
    transform = np.eye(4)
    transform[:3, 3] = parse_vec(pos, 3, [0.0, 0.0, 0.0])
    if quat and euler:
        fail("MJCF element cannot specify both quat and euler")
    if euler:
        angles = parse_vec(euler, 3, [0.0, 0.0, 0.0])
        if euler_in_degrees:
            angles = np.radians(angles)
        transform[:3, :3] = euler_to_matrix(angles)
    else:
        transform[:3, :3] = quat_to_matrix(
            parse_vec(quat, 4, [1.0, 0.0, 0.0, 0.0])
        )
    return transform


@dataclass
class MeshAsset:
    file: Path
    scale: np.ndarray


@dataclass
class GeomSpec:
    name: str
    geometry_type: str
    params: dict
    transform: np.ndarray
    rgba: np.ndarray | None


@dataclass
class PartSpec:
    name: str
    frame_transform: np.ndarray
    geoms: list[tuple[GeomSpec, np.ndarray]]


def ros_to_three_transform() -> np.ndarray:
    """Map ROS/MJCF FLU axes to Three.js right/up/back axes."""
    return np.asarray(
        [
            [0.0, -1.0, 0.0, 0.0],
            [0.0, 0.0, 1.0, 0.0],
            [-1.0, 0.0, 0.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ],
        dtype=float,
    )


def parse_mesh_assets(root: ET.Element, mjcf_dir: Path) -> dict[str, MeshAsset]:
    assets: dict[str, MeshAsset] = {}
    asset_element = root.find("asset")
    if asset_element is None:
        return assets

    for mesh in asset_element.findall("mesh"):
        name = mesh.get("name")
        file_path = mesh.get("file")
        if not name or not file_path:
            continue
        mesh_path = Path(file_path).expanduser()
        if not mesh_path.is_absolute():
            mesh_path = mjcf_dir / mesh_path
        resolved = mesh_path.resolve()
        if not resolved.exists():
            fail(f"MJCF mesh asset not found: {resolved}")
        assets[name] = MeshAsset(
            file=resolved,
            scale=parse_vec(mesh.get("scale"), 3, [1.0, 1.0, 1.0]),
        )
    return assets


def parse_material_rgba(root: ET.Element) -> dict[str, np.ndarray]:
    """The colour of each named <asset><material>, for geoms that name a material."""
    colours: dict[str, np.ndarray] = {}
    asset_element = root.find("asset")
    if asset_element is None:
        return colours
    for material in asset_element.findall("material"):
        name = material.get("name")
        if name:
            colours[name] = parse_vec(material.get("rgba"), 4, [1.0, 1.0, 1.0, 1.0])
    return colours


def parse_rgba(value: str | None) -> np.ndarray | None:
    if not value:
        return None
    rgba = parse_vec(value, 4, [0.5, 0.5, 0.5, 1.0])
    return rgba


def parse_geom(
    geom: ET.Element,
    index: int,
    body_name: str,
    mesh_assets: dict[str, MeshAsset],
    euler_in_degrees: bool,
    visible_only: bool = False,
    material_rgba: dict[str, np.ndarray] | None = None,
) -> GeomSpec | None:
    geom_type = geom.get("type", "sphere")
    name = geom.get("name") or f"{body_name}_geom_{index}"
    transform = pose_to_transform(
        geom.get("pos"), geom.get("quat"), geom.get("euler"), euler_in_degrees
    )
    rgba = parse_rgba(geom.get("rgba"))
    if rgba is None and material_rgba and geom.get("material") in material_rgba:
        # MuJoCo draws a geom with its material's colour unless the geom sets rgba itself.
        rgba = material_rgba[geom.get("material")].copy()
    if visible_only and rgba is not None and rgba[3] <= 0.0:
        return None

    if geom_type == "mesh":
        mesh_name = geom.get("mesh")
        if not mesh_name:
            fail(f"Mesh geom '{name}' is missing mesh attribute.")
        asset = mesh_assets.get(mesh_name)
        if asset is None:
            fail(f"Mesh geom '{name}' references unknown asset '{mesh_name}'.")
        return GeomSpec(
            name=name,
            geometry_type="mesh",
            params={"file": asset.file, "scale": asset.scale},
            transform=transform,
            rgba=rgba,
        )

    if geom_type == "box":
        size = parse_vec(geom.get("size"), 3, [0.5, 0.5, 0.5])
        return GeomSpec(name=name, geometry_type="box", params={"size": size}, transform=transform, rgba=rgba)

    if geom_type == "cylinder":
        size = parse_vec(geom.get("size"), 2, [0.5, 0.5])
        return GeomSpec(
            name=name,
            geometry_type="cylinder",
            params={"radius": size[0], "half_length": size[1]},
            transform=transform,
            rgba=rgba,
        )

    if geom_type == "sphere":
        size = parse_vec(geom.get("size"), 1, [0.5])
        return GeomSpec(name=name, geometry_type="sphere", params={"radius": size[0]}, transform=transform, rgba=rgba)

    if geom_type == "ellipsoid":
        size = parse_vec(geom.get("size"), 3, [0.5, 0.5, 0.5])
        return GeomSpec(name=name, geometry_type="ellipsoid", params={"radii": size}, transform=transform, rgba=rgba)

    if geom_type == "capsule":
        raw_size = [float(part) for part in (geom.get("size") or "0.5").split()]
        if len(raw_size) not in (1, 2):
            fail(f"Capsule geom '{name}' size must contain one or two values")
        fromto = geom.get("fromto")
        params = {"radius": raw_size[0]}
        if fromto:
            params["fromto"] = parse_vec(fromto, 6, [0.0] * 6)
        else:
            params["half_length"] = raw_size[1] if len(raw_size) == 2 else 0.5
        return GeomSpec(
            name=name,
            geometry_type="capsule",
            params=params,
            transform=transform,
            rgba=rgba,
        )

    print(f"Warning: skipping unsupported geom type '{geom_type}' in '{name}'", file=sys.stderr)
    return None


# Segments of a capsule's tessellation ([around, along]); None keeps trimesh's
# default. --capsule-count sets it for bodies built from many small capsules.
CAPSULE_COUNT: list[int] | None = None


DIGITS = None  # --digits


def capsule_mesh(trimesh, height: float, radius: float):
    if CAPSULE_COUNT is None:
        return trimesh.creation.capsule(height=height, radius=radius)
    return trimesh.creation.capsule(height=height, radius=radius, count=CAPSULE_COUNT)


def create_geometry(trimesh, geom: GeomSpec, debug_colors: bool):
    color_rgba = debug_rgba_for_name(geom.name) if debug_colors else geom.rgba

    if geom.geometry_type == "mesh":
        loaded = trimesh.load(geom.params["file"], force="scene")
        scene = loaded if isinstance(loaded, trimesh.Scene) else trimesh.Scene(loaded)
        scale = geom.params["scale"]
        if not np.allclose(scale, np.ones(3)):
            scale_matrix = np.eye(4)
            scale_matrix[0, 0], scale_matrix[1, 1], scale_matrix[2, 2] = scale
            scene.apply_transform(scale_matrix)
        mesh = scene.to_mesh()
        strip_mesh_metadata(mesh)
        apply_material_rgba(trimesh, mesh, color_rgba)
        return mesh

    if geom.geometry_type == "box":
        mesh = trimesh.creation.box(extents=geom.params["size"] * 2.0)
        apply_material_rgba(trimesh, mesh, color_rgba)
        return mesh

    if geom.geometry_type == "cylinder":
        mesh = trimesh.creation.cylinder(
            radius=geom.params["radius"],
            height=geom.params["half_length"] * 2.0,
        )
        apply_material_rgba(trimesh, mesh, color_rgba)
        return mesh

    if geom.geometry_type == "sphere":
        mesh = trimesh.creation.icosphere(radius=geom.params["radius"])
        apply_material_rgba(trimesh, mesh, color_rgba)
        return mesh

    if geom.geometry_type == "ellipsoid":
        mesh = trimesh.creation.icosphere(radius=1.0)
        mesh.apply_scale(np.asarray(geom.params["radii"], dtype=float))
        apply_material_rgba(trimesh, mesh, color_rgba)
        return mesh

    if geom.geometry_type == "capsule":
        radius = geom.params["radius"]
        if "fromto" in geom.params:
            values = geom.params["fromto"]
            start, end = values[:3], values[3:]
            direction = end - start
            length = float(np.linalg.norm(direction))
            if length <= 0.0:
                fail(f"Capsule geom '{geom.name}' has zero-length fromto")
            mesh = capsule_mesh(trimesh, length, radius)
            align = trimesh.geometry.align_vectors(
                np.array([0.0, 0.0, 1.0]), direction / length
            )
            align[:3, 3] = (start + end) / 2.0
            mesh.apply_transform(align)
        else:
            half_length = geom.params["half_length"]
            mesh = capsule_mesh(trimesh, half_length * 2.0, radius)
        apply_material_rgba(trimesh, mesh, color_rgba)
        return mesh

    fail(f"Unsupported geom type: {geom.geometry_type}")


def collect_body_parts(
    body: ET.Element,
    parent_transform: np.ndarray,
    mesh_assets: dict[str, MeshAsset],
    parts: dict[str, PartSpec],
    euler_in_degrees: bool,
    visible_only: bool,
    material_rgba: dict[str, np.ndarray] | None = None,
) -> None:
    body_name = body.get("name", "worldbody")
    world_transform = parent_transform @ pose_to_transform(
        body.get("pos"), body.get("quat"), body.get("euler"), euler_in_degrees
    )

    direct_geoms: list[tuple[GeomSpec, np.ndarray]] = []
    for index, geom in enumerate(body.findall("geom")):
        spec = parse_geom(
            geom, index, body_name, mesh_assets, euler_in_degrees, visible_only,
            material_rgba,
        )
        if spec is not None:
            direct_geoms.append((spec, world_transform @ spec.transform))

    if direct_geoms:
        parts[body_name] = PartSpec(
            name=body_name,
            frame_transform=world_transform,
            geoms=direct_geoms,
        )

    for child in body.findall("body"):
        collect_body_parts(
            child, world_transform, mesh_assets, parts, euler_in_degrees, visible_only,
            material_rgba,
        )


def collect_geom_parts(
    body: ET.Element,
    parent_transform: np.ndarray,
    mesh_assets: dict[str, MeshAsset],
    parts: dict[str, PartSpec],
    euler_in_degrees: bool,
    visible_only: bool,
    material_rgba: dict[str, np.ndarray] | None = None,
) -> None:
    body_name = body.get("name", "worldbody")
    world_transform = parent_transform @ pose_to_transform(
        body.get("pos"), body.get("quat"), body.get("euler"), euler_in_degrees
    )

    for index, geom in enumerate(body.findall("geom")):
        spec = parse_geom(
            geom, index, body_name, mesh_assets, euler_in_degrees, visible_only,
            material_rgba,
        )
        if spec is not None:
            part_name = spec.name
            geom_world_transform = world_transform @ spec.transform
            parts[part_name] = PartSpec(
                name=part_name,
                frame_transform=geom_world_transform,
                geoms=[(spec, geom_world_transform)],
            )

    for child in body.findall("body"):
        collect_geom_parts(
            child, world_transform, mesh_assets, parts, euler_in_degrees, visible_only,
            material_rgba,
        )


def export_parts(
    input_file: Path,
    output_dir: Path,
    split_by: str,
    debug_colors: bool,
    visible_only: bool = False,
    target_frame: str = "mjcf",
) -> None:
    trimesh = import_trimesh_module()

    root = ET.parse(input_file).getroot()
    worldbody = root.find("worldbody")
    if worldbody is None:
        fail("MJCF is missing <worldbody>.")

    mesh_assets = parse_mesh_assets(root, input_file.parent.resolve())
    material_rgba = parse_material_rgba(root)
    parts: dict[str, PartSpec] = {}
    compiler = root.find("compiler")
    angle_unit = "degree" if compiler is None else compiler.get("angle", "degree")
    if angle_unit not in {"degree", "radian"}:
        fail(f"Unsupported MJCF compiler angle unit: {angle_unit}")
    euler_in_degrees = angle_unit == "degree"

    if split_by == "body":
        collect_body_parts(
            worldbody, np.eye(4), mesh_assets, parts, euler_in_degrees, visible_only,
            material_rgba,
        )
    elif split_by == "geom":
        collect_geom_parts(
            worldbody, np.eye(4), mesh_assets, parts, euler_in_degrees, visible_only,
            material_rgba,
        )
    else:
        fail(f"Unsupported split mode: {split_by}")

    if not parts:
        fail("No exportable geoms found in the MJCF.")

    output_dir.mkdir(parents=True, exist_ok=True)
    for part_name, part in parts.items():
        scene = trimesh.Scene(base_frame=part_name)
        inverse_part_transform = np.linalg.inv(part.frame_transform)
        for geom, world_transform in part.geoms:
            geometry = create_geometry(trimesh, geom, debug_colors)
            # Export each GLB in its own local frame instead of baking parent/world placement.
            local_transform = inverse_part_transform @ world_transform
            if DIGITS is not None:
                # sin/cos and matrix products end in digits that differ between
                # platforms; rounded, the GLB comes out the same everywhere.
                local_transform = np.round(local_transform, DIGITS) + 0.0
                geometry.vertices = np.round(geometry.vertices, DIGITS) + 0.0
                geometry.metadata = {key: round(value, DIGITS) if isinstance(value, float) else value
                                     for key, value in geometry.metadata.items()}
            scene.add_geometry(geometry, node_name=geom.name, transform=local_transform)
        if target_frame == "threejs":
            scene.apply_transform(ros_to_three_transform())
        output_path = output_dir / f"{sanitize_name(part_name)}.glb"
        output_path.write_bytes(scene.export(file_type="glb"))
        print(f"Wrote {output_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Split an MJCF XML model into per-body or per-geom GLB files."
    )
    parser.add_argument("input", help="Path to the input MJCF XML file.")
    parser.add_argument(
        "-o",
        "--output-dir",
        help="Directory for generated GLB files. Defaults to bodies/{name}/generated/parts when the input is under bodies/{name}/.",
    )
    parser.add_argument(
        "--split-by",
        choices=["body", "geom"],
        default="body",
        help="Split GLB files by direct MJCF body geoms or by individual geoms. Default: body.",
    )
    parser.add_argument(
        "--debug-colors",
        action="store_true",
        help="Override source colors with high-contrast debug materials to verify viewer import behavior.",
    )
    parser.add_argument(
        "--visible-only",
        action="store_true",
        help="Skip geoms whose explicit RGBA alpha is zero. Useful when exporting visual-only browser assets.",
    )
    parser.add_argument(
        "--target-frame",
        choices=["mjcf", "threejs"],
        default="mjcf",
        help="Output coordinate frame. 'threejs' maps MJCF FLU axes to Three.js right/up/back axes.",
    )
    parser.add_argument(
        "--digits",
        type=int,
        help="Round the geoms' placements and vertices to this many decimals (metres), so that the GLB is byte for byte the same on every platform.",
    )
    parser.add_argument(
        "--capsule-count",
        type=int,
        help="Segments around (and along) each capsule; fewer make lighter GLBs for bodies of many small capsules. Default: trimesh's.",
    )
    args = parser.parse_args()
    global CAPSULE_COUNT, DIGITS
    DIGITS = args.digits
    if args.capsule_count is not None:
        if args.capsule_count < 4:
            fail("--capsule-count must be at least 4")
        CAPSULE_COUNT = [args.capsule_count, args.capsule_count]

    input_file = Path(args.input)
    if not input_file.is_file():
        fail(f"Input file not found at {input_file}")

    if args.output_dir:
        output_dir = Path(args.output_dir)
    else:
        output_dir = default_generated_parts_dir(input_file)

    print(f"Splitting {input_file} -> {output_dir} ({args.split_by})")
    export_parts(
        input_file,
        output_dir,
        args.split_by,
        args.debug_colors,
        args.visible_only,
        args.target_frame,
    )


if __name__ == "__main__":
    main()
