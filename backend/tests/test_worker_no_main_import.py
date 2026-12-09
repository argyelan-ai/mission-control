"""Architecture E part 2: the worker must NOT import app.main —
neither at module import nor in the boot path.

The point of the separate worker process is process separation: the complete
FastAPI body (app = FastAPI(...) + 61 include_router() + CORS/rate-limit
middleware + verticals discovery) should only run in the API. If the
worker pulls in app.main, the separation is worthless — an import error in
any router would then take down both processes again (the debt from
part 1, see docstring in app/worker.py).

Checked threefold (reviewer review PR #500, blocker B2: the previous version
measured only the import time and was green while
prepare_process() pulled in app.main via `from app.main import _seed_*` after all):

1. static: the sources of app/worker.py AND app/background.py
   contain no app.main import (the regression sat in background.py —
   checking worker.py alone cannot find it in principle),
2. dynamic import time: after `import app.worker` app.main is not in
   sys.modules,
3. dynamic boot path: `asyncio.run(prepare_process())` in a subprocess
   (validate_boot_secrets stubbed, DB accesses fail — abort
   is tolerated as long as no app.main routing was loaded) leaves
   app.main NOT in sys.modules. Exactly this is the property
   that holds in the container.
"""

import ast
import subprocess
import sys
from pathlib import Path

_BACKEND_ROOT = Path(__file__).resolve().parent.parent
_NO_MAIN_MODULES = ("app/worker.py", "app/background.py")


def test_worker_and_background_source_have_no_app_main_import():
    for rel in _NO_MAIN_MODULES:
        src = (_BACKEND_ROOT / rel).read_text()
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or ""]
            else:
                continue
            for m in mods:
                assert not m.startswith("app.main"), (
                    f"{rel} imports '{m}' — the worker must not pull in app.main "
                    "(the FastAPI body belongs only in the API, "
                    "architecture E part 2). Seed helpers live in app.seeds."
                )


def test_importing_worker_leaves_app_main_out_of_sys_modules():
    # Own interpreter: in the test process app.main may already be loaded
    # (the conftest/client fixture imports it for the API tests). Checking sys.modules
    # there would be a false negative/false positive — the subprocess
    # is the real boot situation `python -m app.worker`.
    code = (
        "import sys, app.worker; "
        "assert 'app.main' not in sys.modules, "
        "'app.worker import zog app.main an: ' + str(sorted(m for m in sys.modules if m.startswith('app.')))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=_BACKEND_ROOT,
        timeout=120,
    )
    assert result.returncode == 0, (
        f"worker import failed or pulled app.main:\n{result.stdout}\n{result.stderr}"
    )


def test_worker_boot_path_leaves_app_main_out_of_sys_modules():
    # B2 core: the BOOT PATH (prepare_process, boot step 1 in worker.run())
    # must not pull in app.main — not only the module import. This is where the
    # regression sat (from app.main import _seed_*) that the previous version did not find.
    #
    # validate_boot_secrets is stubbed (no env in CI); after that the
    # DB seeds break for real (no Postgres in the subprocess) — intended: no matter where
    # prepare_process aborts, no app.main routing may have been
    # loaded by then. The abort itself is tolerated; the only failure
    # mode is app.main in sys.modules (or an import error before that).
    code = (
        "import asyncio, sys\n"
        "import app.worker\n"
        "import app.background as bg\n"
        "bg.validate_boot_secrets = lambda *a, **k: None\n"
        "try:\n"
        "    asyncio.run(bg.prepare_process())\n"
        "except BaseException:\n"
        "    pass\n"
        "loaded = sorted(m for m in sys.modules if m.startswith('app.routers'))\n"
        "assert 'app.main' not in sys.modules, (\n"
        "    'prepare_process() zog app.main an: ' + str(loaded)\n"
        ")\n"
        # B7 (reviewer review PR #500, follow-up finding 38d1d1b): the error class
        # "router import pulls into the worker" had already come back once
        # within this PR (obsidian_export imports _attachments_root
        # from app.routers.memory — 38d1d1b moved the resolver to
        # app.services.fs_roots). app.main stays False as long as only the
        # router is loaded — hence the stronger property: the
        # worker boot path loads NO app.routers.* module at all.
        "assert not loaded, (\n"
        "    'prepare_process() pulled router modules into the worker: '\n"
        "    + str(loaded)\n"
        ")\n"
        # N1 (reviewer review PR #500): positive sentinel. With a future
        # early abort of prepare_process() (e.g. a new validation guard
        # before all imports) `loaded` would stay empty and the router guard
        # silently green — the test would then prove only absence. The sentinel
        # must be a module that is loaded ONLY IN THE BOOT PATH:
        # app.seeds is imported lazily in prepare_process (background.py:266)
        # and is NOT yet in sys.modules after `import app.worker`
        # (measured). obsidian_export does NOT qualify — it pulls in app.worker
        # already at module import. If the sentinel fails,
        # prepare_process aborted earlier than the guard assumes and
        # the router guard has proven nothing.
        "assert 'app.seeds' in sys.modules, (\n"
        "    'prepare_process() aborted EARLIER than expected — the '\n"
        "    'router guard above has proven nothing (sentinel import '\n"
        "    'app.seeds missing in sys.modules)'\n"
        ")\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=_BACKEND_ROOT,
        timeout=120,
    )
    assert result.returncode == 0, (
        f"worker boot path pulled app.main:\n{result.stdout}\n{result.stderr}"
    )
