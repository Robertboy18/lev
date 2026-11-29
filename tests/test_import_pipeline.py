"""Check import ordering and late producer failures through Lake's stable 4.36 driver."""
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOLCHAIN = "leanprover/lean4:v4.36.0"
SUFFIXES = (".olean", ".olean.private", ".olean.server", ".ilean", ".ir", ".ir.sig", ".c")
HOOK = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
from pathlib import Path
tool = Path(sys.argv[0]).name
source = Path(sys.argv[1]).name
def record(event):
    with open("events.jsonl", "a") as f:
        f.write(json.dumps([tool, source, event, time.monotonic_ns()])+"\n")
record("start")
if source == "A.irsetup.json" and os.getenv("HOLD_IR"):
    end = time.monotonic() + 20
    while not Path("B.checked").exists() and time.monotonic() < end:
        time.sleep(.02)
    if not Path("B.checked").exists():
        sys.exit("B waited for A's IR")
    if os.getenv("FAIL_IR"):
        sys.exit("injected deferred compiler failure")
code = subprocess.call([str(Path(os.environ["COMPILERS"]) / tool), *sys.argv[1:]])
record("done")
if source == "B.lean" and code == 0:
    Path("B.checked").touch()
sys.exit(code)
'''


def exercise(root):
    env = dict(os.environ, ELAN_TOOLCHAIN=TOOLCHAIN, LAKE_ARTIFACT_CACHE="0", LAKE_NO_CACHE="1")
    bindir = Path(subprocess.check_output(["elan", "which", "lean"], text=True, env=env).strip()).parent
    hooks = root / "hooks"
    hooks.mkdir()
    (hooks / "lean").write_text(HOOK)
    (hooks / "lean").chmod(0o700)
    (hooks / "leanir").symlink_to("lean")
    env.update(LEV_FLEET_SESSION=str(hooks), COMPILERS=str(bindir))
    config = root / "lakefile.lean"
    config.write_text("import Lake\nopen Lake DSL\npackage pipeline\n"
                      "target makeGenerated pkg : System.FilePath := Job.async do\n"
                      '  let path := pkg.dir / "Probe" / "Generated.lean"\n'
                      '  unless ← path.pathExists do\n'
                      '    IO.FS.writeFile path "module\\npublic def generatedValue : Nat := 42\\n"\n'
                      "  return path\n"
                      "lean_lib Plug where\n  precompileModules := true\n"
                      "lean_lib Probe where\n  needs := #[makeGenerated]\n"
                      "  leanOptions := #[⟨`compiler.postponeCompile, true⟩]\n")
    (root / "lean-toolchain").write_text(TOOLCHAIN + "\n")
    (root / "Plug.lean").write_text('module\npublic meta def plugValue : Nat := 23\n')
    src = root / "Probe"
    src.mkdir()
    modules = {
        "A": "public import Probe.Generated\npublic def value : Nat := generatedValue",
        "PluginUser": "public import Probe.A\nmeta import Plug\n#eval plugValue",
        "B": "public import Probe.A\npublic theorem keep : value = value := rfl",
        "Meta": "public meta import Probe.A\n#eval value",
        "All": "import all Probe.A\nexample : value = value := rfl",
        "Mixed": "public import Probe.A\npublic import Probe.Meta\n#eval value",
        "Legacy": "import Probe.A\ndef legacy := value",
    }
    for name, code in modules.items():
        prefix = "" if name == "Legacy" else "module\n"
        (src / (name + ".lean")).write_text(prefix + code + "\n")
    targets = ["+Probe.B:irArts", "+Probe.Mixed:irArts", "+Probe.All:olean", "+Probe.Legacy:olean", "+Probe.PluginUser:olean"]
    driver = [bindir / "lean", "--load-dynlib=" + str(bindir.parent / "lib/lean/libLake_shared.so"),
              "--run", REPO / "lean/lakefleet/Pipeline.lean"]

    def call(cmd, *, ok=True, **extra_env):
        result = subprocess.run(cmd, cwd=root, env={**env, **extra_env}, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180)
        if (result.returncode == 0) != ok:
            raise AssertionError(result.stdout)
        return result.stdout

    build = root / ".lake/build"
    def outputs():
        return {str(p.relative_to(build)): hashlib.sha256(p.read_bytes()).digest()
                for p in build.rglob("*") if p.name.endswith(SUFFIXES)}

    call([bindir / "lake", "build", *targets])
    stock = outputs()
    assert stock
    editor_cmd = [bindir / "lake", "--quiet", "setup-file", "Probe/B.lean"]
    stock_editor = json.loads(call(editor_cmd))
    build.rename(root / "stock")
    (src / "Generated.lean").unlink()
    call([*driver, *targets], HOLD_IR="1")
    assert outputs() == stock
    assert json.loads(call(editor_cmd)) == stock_editor
    setup_dir = build / "ir/Probe"
    ordinary = json.loads((setup_dir / "B.setup.json").read_text())["importArts"]["Probe.A"]
    promoted = json.loads((setup_dir / "Mixed.setup.json").read_text())["importArts"]["Probe.A"]
    assert len(ordinary) == 1 and promoted[1][-1].endswith("A.ir")
    plugin = json.loads((setup_dir / "PluginUser.setup.json").read_text())
    assert any("Plug" in str(path) for path in plugin["plugins"] + plugin["dynlibs"]), plugin
    call([bindir / "lake", "--no-build", "build", *targets])
    times = {(file, event): ns for _, file, event, ns in
             map(json.loads, (root / "events.jsonl").read_text().splitlines())}
    assert times["B.lean", "done"] < times["A.irsetup.json", "done"]
    for name in ("Meta.lean", "All.lean", "Legacy.lean"):
        assert times[name, "start"] >= times["A.irsetup.json", "done"]

    build.rename(root / "pipelined")
    (root / "B.checked").unlink()
    failure = call([*driver, "+Probe.B:olean"], ok=False, HOLD_IR="1", FAIL_IR="1")
    assert "injected deferred compiler failure" in failure and (root / "B.checked").exists(), failure
    call([bindir / "lake", "--no-build", "build", "+Probe.B:olean"], ok=False)
    call([*driver, *targets])
    assert outputs() == stock

    # A lakefile is free to replace a built-in facet with its own implementation.
    with config.open("a") as f:
        f.write('\n@[«module_facet»] def sentinelFacet : ModuleFacetDecl :=\n'
                '  ⟨Lake.Module.elabArtsFacet, mkFacetJobConfig fun (_ : Lake.Module) =>\n'
                '    error "project-defined elaboration facet"⟩\n')
    message = call([*driver, "+Probe.B:olean"], ok=False)
    assert "project-defined elaboration facet" in message, message
    print("Pipeline order, transitive promotion, plugins, generated source, editor setup, exact outputs, stock freshness, late failure, recovery and project override passed.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="lakefleet-pipeline-test-") as tmp:
        exercise(Path(tmp).resolve())
