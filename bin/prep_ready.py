"""Check whether a task environment can enter the author queue."""
import json
import sys
from pathlib import Path


def has_baseline(env):
    return (env.get("prep_ok", True) is True and env.get("selftest") == "ok"
            and isinstance(env.get("baseline_diags"), list)
            and isinstance(env.get("baseline_full_diags"), list)
            and bool(env.get("image")))


def ready(workspace, check_runner=False):
    try:
        env = json.loads((Path(workspace) / "ENV.json").read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(env, dict) or not has_baseline(env):
        return False
    if not check_runner:
        return True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "env"))
    import env as images
    try:
        return images.supports_test_runner(images.profile_of_image(env["image"], load_if_missing=False))
    except (SystemExit, ValueError, KeyError, OSError):
        return False


if __name__ == "__main__":
    sys.exit(0 if ready(sys.argv[1], "--runner" in sys.argv[2:]) else 1)
