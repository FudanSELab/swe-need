"""Import every module of the given packages; print JSON diagnostics. usage: pyimport.py pkg [pkg...]"""
import importlib, json, pkgutil, sys, traceback
diags = []
WINONLY = {"msvcrt", "winreg", "_winapi", "_overlapped", "nt", "_winreg", "win32api", "win32con", "win32file", "win32pipe", "pywintypes", "_wmi", "winsound", "ctypes.wintypes_"}


def skip(e):   # platform-specific modules of another OS are not breakage
    return isinstance(e, ImportError) and getattr(e, "name", None) in WINONLY
for name in sys.argv[1:]:
    try:
        top = importlib.import_module(name)
    except BaseException as e:
        if skip(e):
            continue
        diags.append({"file": name, "line": 0, "code": type(e).__name__, "msg": str(e)[:300]}); continue
    paths = getattr(top, "__path__", None)
    if not paths:
        continue
    for m in pkgutil.walk_packages(paths, name + ".", onerror=lambda n: diags.append({"file": n, "line": 0, "code": "WalkError", "msg": n})):
        try:
            importlib.import_module(m.name)
        except BaseException as e:
            if skip(e):
                continue
            tb = traceback.extract_tb(e.__traceback__)
            fr = tb[-1] if tb else None
            diags.append({"file": fr.filename if fr else m.name, "line": fr.lineno if fr else 0,
                          "code": type(e).__name__, "msg": "%s: %s" % (m.name, str(e)[:300])})
print(json.dumps(diags))
sys.exit(1 if diags else 0)
