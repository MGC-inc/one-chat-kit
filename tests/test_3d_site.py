import json
import re
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

SITE = Path(__file__).resolve().parents[1] / "3d-site"


def nodes(glb):
    raw = glb.read_bytes()
    return {n.get("name") for n in json.loads(raw[20:20 + struct.unpack("<I", raw[12:16])[0]])["nodes"]}


class Site(unittest.TestCase):
    def test_every_part_that_is_named_is_in_its_model(self):
        listed = (SITE / "src/machines.js").read_text().split("export const machines", 1)[1]
        for machine in re.split(r"\n  \{ id: ", listed)[1:]:
            name = re.match(r"'([^']+)'", machine)[1]
            parts = re.findall(r"\['([^']+)', '", machine.split("parts:", 1)[1].split("]]", 1)[0])
            self.assertTrue(parts, name)
            have = nodes(SITE / f"public/models/{name}.glb")
            self.assertEqual([p for p in parts if p not in have], [], name)
            motion = json.loads((SITE / f"public/models/{name}.json").read_text())
            self.assertEqual([j for j in motion["joints"] if j not in have], [], name)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_packing_says_what_is_wrong(self):
        with tempfile.TemporaryDirectory() as folder:
            other = Path(folder) / "model.txt"
            other.write_text("x")
            for given in ([], [str(other)], [str(Path(folder) / "gone.glb")]):
                done = subprocess.run(["node", str(SITE / "scripts/pack.mjs"), *given], capture_output=True, text=True)
                self.assertEqual(done.returncode, 2)
                self.assertIn("使い方", done.stderr)


if __name__ == "__main__":
    unittest.main()
