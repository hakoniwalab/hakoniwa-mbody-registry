import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

try:
    import trimesh
except ModuleNotFoundError:  # pragma: no cover
    trimesh = None

TOOLS = Path(__file__).resolve().parents[1] / "tools"
SPEC = importlib.util.spec_from_file_location("glb2obj", TOOLS / "glb2obj.py")
GLB2OBJ = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = GLB2OBJ
SPEC.loader.exec_module(GLB2OBJ)


def read_obj(path):
    vertices, faces = [], []
    for line in Path(path).read_text().splitlines():
        if line.startswith("v "):
            vertices.append([float(x) for x in line.split()[1:4]])
        elif line.startswith("f "):
            faces.append([int(x.split("/")[0]) for x in line.split()[1:]])
    return np.array(vertices), faces


@unittest.skipIf(trimesh is None, "trimesh is not installed")
class Glb2ObjTest(unittest.TestCase):
    def make_glb(self, directory):
        # A Y-up scene of two parts: a tall box (0.1 x 0.4 x 0.2) lifted 0.2 m along +Y by its node, and a
        # flat plate at the origin.
        scene = trimesh.Scene()
        tall = trimesh.creation.box(extents=(0.1, 0.4, 0.2))
        lift = np.eye(4)
        lift[1, 3] = 0.2
        scene.add_geometry(tall, node_name="tall", geom_name="tall", transform=lift)
        scene.add_geometry(trimesh.creation.box(extents=(0.3, 0.01, 0.3)), node_name="plate", geom_name="plate")
        path = Path(directory) / "model.glb"
        scene.export(path)
        return path

    def test_y_up_becomes_z_up_with_node_transforms(self):
        with tempfile.TemporaryDirectory() as d:
            glb = self.make_glb(d)
            out = Path(d) / "model.obj"
            GLB2OBJ.convert(glb, out, up="y", scale=1.0, split=False)
            v, f = read_obj(out)
            self.assertEqual(len(f), 24)  # two boxes of 12 triangles
            # The tall box: Y 0.0..0.4 in glTF -> Z 0.0..0.4; its Z (depth) ±0.1 -> Y ∓0.1.
            self.assertAlmostEqual(v[:, 2].max(), 0.4, places=6)
            self.assertAlmostEqual(v[:, 1].max(), 0.15, places=6)  # the plate, 0.3 deep
            self.assertAlmostEqual(v[:, 0].max(), 0.15, places=6)

    def test_up_z_keeps_the_axes_and_scale_applies(self):
        with tempfile.TemporaryDirectory() as d:
            glb = self.make_glb(d)
            out = Path(d) / "model.obj"
            GLB2OBJ.convert(glb, out, up="z", scale=10.0, split=False)
            v, _ = read_obj(out)
            self.assertAlmostEqual(v[:, 1].max(), 4.0, places=5)  # Y stays up, x10

    def test_split_writes_one_obj_per_part(self):
        with tempfile.TemporaryDirectory() as d:
            glb = self.make_glb(d)
            written = GLB2OBJ.convert(glb, Path(d) / "model.obj", up="y", scale=1.0, split=True)
            self.assertEqual(sorted(p.name for p in written), ["model_plate.obj", "model_tall.obj"])
            for p in written:
                _, f = read_obj(p)
                self.assertEqual(len(f), 12)

    def test_the_obj_loads_in_mujoco(self):
        try:
            import mujoco
        except ModuleNotFoundError:
            self.skipTest("mujoco is not installed")
        with tempfile.TemporaryDirectory() as d:
            glb = self.make_glb(d)
            GLB2OBJ.convert(glb, Path(d) / "model.obj", up="y", scale=1.0, split=False)
            xml = (f'<mujoco><compiler meshdir="{d}"/><asset><mesh name="m" file="model.obj"/></asset>'
                   '<worldbody><geom type="mesh" mesh="m"/></worldbody></mujoco>')
            model = mujoco.MjModel.from_xml_string(xml)
            self.assertEqual(model.mesh_facenum[0], 24)


if __name__ == "__main__":
    unittest.main()
