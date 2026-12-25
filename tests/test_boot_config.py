#!/usr/bin/env python3
"""No-hardware unit checks for the configurable boot target parser."""
import importlib.util
import json
import sys
import tempfile
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
# The target parser itself is pure-stdlib; Linux-only fcntl is imported only
# because the boot orchestrator reuses the Linux width tool. Stub it on Windows
# so this no-hardware parser test can also run in a Windows checkout.
try:
    import fcntl  # noqa: F401
except ImportError:
    sys.modules["fcntl"] = types.ModuleType("fcntl")
spec = importlib.util.spec_from_file_location("p102_x16_boot", SCRIPTS / "p102-x16-boot.py")
boot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boot)


def main() -> int:
    with tempfile.TemporaryDirectory(dir=str(HERE)) as td:
        cfg = Path(td) / "targets.json"
        boot.CONFIG_PATH = str(cfg)
        assert boot.load_targets() == boot.DEFAULT_TARGETS  # missing -> reference defaults
        cfg.write_text(json.dumps({"targets": [
            {"gpu": "0000:01:00.0", "upstream": "0000:00:01.0"},
            {"gpu": "0000:02:00.0", "upstream": "0000:00:02.0"}]}))
        assert boot.load_targets() == [("0000:01:00.0", "0000:00:01.0"), ("0000:02:00.0", "0000:00:02.0")]
        for bad in ([], [{"gpu": "x", "upstream": "y"}], [{"gpu": "0000:01:00.0", "upstream": "0000:01:00.0"}]):
            cfg.write_text(json.dumps(bad))
            try:
                boot.load_targets()
            except ValueError:
                pass
            else:
                raise AssertionError("accepted invalid config: %r" % bad)
    print("boot config parser tests PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
