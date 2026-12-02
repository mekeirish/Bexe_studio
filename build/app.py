import ast
import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

import webview

PORT = 48231
HTML_PAGE = {{HTML_PAGE}}

PY_VERSION = "3.12.8"
PY_URL = "https://www.python.org/ftp/python/" + PY_VERSION + "/python-" + PY_VERSION + "-embed-amd64.zip"
PIP_URL = "https://bootstrap.pypa.io/get-pip.py"
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
PLACEHOLDER = "{" + "{HTML_PAGE}" + "}"
FENCE = "`" * 3
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

RUNNER_CODE = (
    "import os\n"
    "import runpy\n"
    "import sys\n"
    "sys.path.insert(0, os.getcwd())\n"
    "here = os.path.dirname(os.path.abspath(__file__))\n"
    "with open(os.path.join(here, 'page.html'), encoding='utf-8') as handle:\n"
    "    page = handle.read()\n"
    "runpy.run_path(sys.argv[1], init_globals={'HTML_PAGE': page}, run_name='__main__')\n"
)

PIP_NAMES = {
    "webview": "pywebview", "flask": "flask", "requests": "requests", "serial": "pyserial", "PIL": "pillow",
    "cv2": "opencv-python", "numpy": "numpy", "pandas": "pandas", "openpyxl": "openpyxl", "docx": "python-docx",
    "pptx": "python-pptx", "fitz": "PyMuPDF", "pypdf": "pypdf", "reportlab": "reportlab", "bs4": "beautifulsoup4",
    "yaml": "pyyaml", "psutil": "psutil", "pyautogui": "pyautogui", "pyperclip": "pyperclip",
    "win32api": "pywin32", "win32com": "pywin32", "win32print": "pywin32", "dotenv": "python-dotenv",
    "matplotlib": "matplotlib", "scipy": "scipy", "sklearn": "scikit-learn", "lxml": "lxml", "tqdm": "tqdm",
    "pygame": "pygame", "pynput": "pynput", "keyboard": "keyboard", "mutagen": "mutagen", "send2trash": "send2trash",
    "xlrd": "xlrd", "xlsxwriter": "xlsxwriter", "markdown": "markdown", "jinja2": "jinja2", "cryptography": "cryptography",
}
HISTORY_KEEP = 30
HISTORY_GAP = 120
APP_FILES = ("app.py", "page.html", "requirements.txt", "config.json")

DEFAULT_PY = '''import http.server
import socketserver
import threading

import webview

PORT = 48555
HTML_PAGE = ''' + PLACEHOLDER + '''


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        content = HTML_PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    server = Server(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    webview.create_window("Mon application", "http://127.0.0.1:" + str(PORT) + "/", width=900, height=640)
    webview.start(private_mode=False)
    server.shutdown()


if __name__ == "__main__":
    main()
'''

DEFAULT_HTML = '''<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<title>Mon application</title>
<style>
body { font-family: sans-serif; background: #121212; color: #eee; text-align: center; padding-top: 80px; }
</style>
</head>
<body>
<h1>Application prête</h1>
<p>Modifie le code dans Bexe Studio, enregistre, puis clique sur Lancer.</p>
</body>
</html>
'''

DEFAULT_REQS = "pywebview"


def ok(data=None):
    return {"ok": True, "data": data}


def fail(exc):
    if isinstance(exc, ValueError):
        return {"ok": False, "error": str(exc)}
    return {"ok": False, "error": type(exc).__name__ + ": " + str(exc)}


def marker(key):
    return "=" * 3 + " BEXE:" + key + " " + "=" * 3


class QuietHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            content = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)
        else:
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Not found")


class ReusableTCPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class Api:
    def __init__(self):
        self._window = None
        self._lock = threading.Lock()
        self._data = self._init_data_dir()
        self._apps = self._data / "apps"
        self._apps.mkdir(parents=True, exist_ok=True)
        self._pydir = self._data / "python"
        self._settings_file = self._data / "settings.json"
        self._settings = self._load_settings()
        self._log = []
        self._epoch = 0
        self._proc = None
        self._running = False
        self._env_busy = False

    def set_window(self, window):
        self._window = window

    def _init_data_dir(self) -> Path:
        base = os.environ.get("APPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Roaming"
        target = root / "BexeStudio"
        target.mkdir(parents=True, exist_ok=True)
        return target

    def _load_settings(self) -> dict:
        try:
            data = json.loads(self._settings_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {}

    def _save_settings(self) -> None:
        self._settings_file.write_text(
            json.dumps(self._settings, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def _python_exe(self) -> Path:
        return self._pydir / "python.exe"

    def _env_ready(self) -> bool:
        site = self._pydir / "Lib" / "site-packages"
        return self._python_exe().exists() and (site / "pip").exists() and (site / "webview").exists()

    def _app_dir(self, name) -> Path:
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise ValueError("Nom invalide : lettres, chiffres, - ou _ (sans espaces).")
        return self._apps / name

    def _clean_config(self, cfg) -> dict:
        cfg = cfg if isinstance(cfg, dict) else {}
        return {
            "hidden": str(cfg.get("hidden", "")).strip(),
            "extra": str(cfg.get("extra", "")).strip(),
            "onefile": bool(cfg.get("onefile", True)),
            "windowed": bool(cfg.get("windowed", True)),
        }

    def _write_text(self, path: Path, text) -> None:
        path.write_text(str(text), encoding="utf-8", newline="\n")

    def _write_app(self, name, py, html, reqs, cfg) -> None:
        app = self._app_dir(name)
        app.mkdir(parents=True, exist_ok=True)
        cfg_text = json.dumps(self._clean_config(cfg), indent=2, ensure_ascii=False)
        new_texts = {"app.py": str(py), "page.html": str(html), "requirements.txt": str(reqs), "config.json": cfg_text}
        if (app / "app.py").exists():
            if any(self._read_text(app / key) != value for key, value in new_texts.items()):
                self._snapshot(name)
        self._write_text(app / "app.py", py)
        self._write_text(app / "page.html", html)
        self._write_text(app / "requirements.txt", reqs)
        self._write_text(app / "config.json", cfg_text)

    def _snapshot(self, name, force=False) -> None:
        app = self._app_dir(name)
        if not (app / "app.py").exists():
            return
        hist = app / ".history"
        hist.mkdir(exist_ok=True)
        snaps = sorted([entry for entry in hist.iterdir() if entry.is_dir()], key=lambda entry: entry.name)
        if snaps:
            latest = snaps[-1]
            if all(self._read_text(latest / key) == self._read_text(app / key) for key in APP_FILES):
                return
            if not force and time.time() - latest.stat().st_mtime < HISTORY_GAP:
                return
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = hist / stamp
        counter = 1
        while target.exists():
            counter += 1
            target = hist / (stamp + "-" + str(counter))
        target.mkdir()
        for key in APP_FILES:
            if (app / key).exists():
                shutil.copy2(app / key, target / key)
        snaps = sorted([entry for entry in hist.iterdir() if entry.is_dir()], key=lambda entry: entry.name)
        for old in snaps[:-HISTORY_KEEP]:
            shutil.rmtree(old, ignore_errors=True)

    def snapshot_app(self, name):
        try:
            self._snapshot(name, force=True)
            return ok(True)
        except Exception as exc:
            return fail(exc)

    def undo_app(self, name):
        try:
            app = self._app_dir(name)
            hist = app / ".history"
            snaps = []
            if hist.is_dir():
                snaps = sorted([entry for entry in hist.iterdir() if entry.is_dir()], key=lambda entry: entry.name)
            target = None
            for snap in reversed(snaps):
                if any(self._read_text(snap / key) != self._read_text(app / key) for key in APP_FILES):
                    target = snap
                    break
            if target is None:
                raise ValueError("Aucune version précédente.")
            self._snapshot(name, force=True)
            for key in APP_FILES:
                if (target / key).exists():
                    shutil.copy2(target / key, app / key)
            return ok(self._read_app(name))
        except Exception as exc:
            return fail(exc)

    def _read_text(self, path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except Exception:
            return ""

    def _read_app(self, name) -> dict:
        app = self._app_dir(name)
        if not app.is_dir():
            raise ValueError("Application introuvable : " + str(name))
        try:
            cfg = json.loads(self._read_text(app / "config.json"))
        except Exception:
            cfg = {}
        return {
            "py": self._read_text(app / "app.py"),
            "html": self._read_text(app / "page.html"),
            "reqs": self._read_text(app / "requirements.txt"),
            "config": self._clean_config(cfg),
        }

    def _app_names(self) -> list:
        names = []
        for entry in self._apps.iterdir():
            if entry.is_dir() and NAME_RE.match(entry.name):
                names.append(entry.name)
        return sorted(names, key=lambda n: n.lower())

    def _insert_after_imports(self, py, line) -> str:
        try:
            tree = ast.parse(py)
        except SyntaxError:
            return line + "\n" + py
        last = 0
        for index, node in enumerate(tree.body):
            is_doc = (
                index == 0
                and isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            )
            if is_doc or isinstance(node, (ast.Import, ast.ImportFrom)):
                last = node.end_lineno
            else:
                break
        lines = py.split("\n")
        lines.insert(last, "")
        lines.insert(last + 1, line)
        return "\n".join(lines)

    def _normalize(self, py, html):
        notes = []
        for quote in ('"""', "'''", '"', "'"):
            wrapped = quote + PLACEHOLDER + quote
            if wrapped in py:
                py = py.replace(wrapped, PLACEHOLDER)
                notes.append("guillemets retirés autour de HTML_PAGE")
        if html.strip() and PLACEHOLDER not in py and re.search(r"^\s*HTML_PAGE\s*=", py, re.M) is None:
            py = self._insert_after_imports(py, "HTML_PAGE = " + PLACEHOLDER)
            notes.append("ligne HTML_PAGE = " + PLACEHOLDER + " ajoutée au Python")
        if PLACEHOLDER in py and not html.strip():
            notes.append("le Python attend du HTML mais la section HTML est vide")
        return py, notes

    def _detect_libs(self, code, reqs, app):
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return reqs, [], []
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    modules.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules.add(node.module.split(".")[0])
        present = set()
        for line in reqs.split("\n"):
            first = re.split(r"[<>=!~\[; ]", line.strip())[0].lower()
            if first:
                present.add(first)
        added = []
        unknown = []
        for module in sorted(modules):
            if module in sys.stdlib_module_names:
                continue
            if (app / (module + ".py")).exists() or (app / module).is_dir():
                continue
            pip = PIP_NAMES.get(module)
            if pip:
                if pip.lower() not in present and pip not in added:
                    added.append(pip)
            elif module.lower() not in present:
                unknown.append(module)
        new_reqs = reqs
        if added:
            new_reqs = (reqs.strip() + "\n" + "\n".join(added)).strip() + "\n"
        return new_reqs, added, unknown

    def _log_line(self, text) -> None:
        with self._lock:
            self._log.append(str(text))

    def _clear_log(self) -> None:
        with self._lock:
            self._log = []
            self._epoch += 1

    def _clean_env(self) -> dict:
        env = {}
        for key, value in os.environ.items():
            upper = key.upper()
            if upper in ("PYTHONHOME", "PYTHONPATH") or upper.startswith("_PYI") or upper.startswith("_MEI"):
                continue
            env[key] = value
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def _spawn(self, cmd, cwd=None):
        return subprocess.Popen(
            [str(part) for part in cmd],
            cwd=str(cwd) if cwd else None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=self._clean_env(),
            creationflags=NO_WINDOW,
        )

    def _pump(self, proc) -> None:
        for line in proc.stdout:
            self._log_line(line.rstrip("\r\n"))

    def _run_cmd(self, cmd, cwd=None) -> int:
        proc = self._spawn(cmd, cwd)
        self._pump(proc)
        return proc.wait()

    def _download(self, url, dest: Path) -> None:
        self._log_line("Téléchargement : " + url)
        req = urllib.request.Request(url, headers={"User-Agent": "BexeStudio"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            last = -1
            with open(dest, "wb") as out:
                while True:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    if total:
                        step = (done * 100 // total) // 25
                        if step != last:
                            last = step
                            self._log_line("  " + str(done * 100 // total) + " %")

    def get_state(self):
        try:
            names = self._app_names()
            if not names:
                self._write_app("MonApp", DEFAULT_PY, DEFAULT_HTML, DEFAULT_REQS, {})
                names = self._app_names()
            last = self._settings.get("last_app", "")
            if last not in names:
                last = names[0]
            return ok({
                "apps": names,
                "last": last,
                "data_dir": str(self._data),
                "python_version": PY_VERSION,
            })
        except Exception as exc:
            return fail(exc)

    def load_app(self, name):
        try:
            data = self._read_app(name)
            self._settings["last_app"] = name
            self._save_settings()
            return ok(data)
        except Exception as exc:
            return fail(exc)

    def save_app(self, name, data):
        try:
            if not isinstance(data, dict):
                raise ValueError("Données invalides.")
            self._write_app(name, data.get("py", ""), data.get("html", ""), data.get("reqs", ""), data.get("config", {}))
            return ok(True)
        except Exception as exc:
            return fail(exc)

    def new_app(self, name):
        try:
            app = self._app_dir(name)
            if app.exists():
                raise ValueError("Cette application existe déjà.")
            self._write_app(name, DEFAULT_PY, DEFAULT_HTML, DEFAULT_REQS, {})
            return ok(name)
        except Exception as exc:
            return fail(exc)

    def open_folder(self, name):
        try:
            app = self._app_dir(name)
            os.startfile(str(app))
            return ok(True)
        except Exception as exc:
            return fail(exc)

    def prepare_python(self):
        try:
            with self._lock:
                if self._env_busy:
                    raise ValueError("Une préparation est déjà en cours.")
                self._env_busy = True
            self._clear_log()
            threading.Thread(target=self._prepare_worker, daemon=True).start()
            return ok(True)
        except Exception as exc:
            return fail(exc)

    def _prepare_worker(self):
        try:
            py = self._python_exe()
            if not py.exists():
                tmp = self._data / "tmp"
                tmp.mkdir(parents=True, exist_ok=True)
                zpath = tmp / "python-embed.zip"
                self._download(PY_URL, zpath)
                if self._pydir.exists():
                    shutil.rmtree(self._pydir, ignore_errors=True)
                self._pydir.mkdir(parents=True, exist_ok=True)
                self._log_line("Extraction de Python...")
                with zipfile.ZipFile(zpath) as zf:
                    zf.extractall(self._pydir)
                zpath.unlink()
                for pth in self._pydir.glob("python*._pth"):
                    text = pth.read_text(encoding="utf-8")
                    pth.write_text(text.replace("#import site", "import site"), encoding="utf-8")
            site = self._pydir / "Lib" / "site-packages"
            if not (site / "pip").exists():
                getpip = self._data / "tmp" / "get-pip.py"
                getpip.parent.mkdir(parents=True, exist_ok=True)
                self._download(PIP_URL, getpip)
                self._log_line("Installation de pip...")
                code = self._run_cmd([py, str(getpip), "--no-warn-script-location"])
                if code != 0:
                    raise RuntimeError("Installation de pip impossible.")
            if not (site / "webview").exists():
                self._log_line("Installation de pywebview...")
                code = self._run_cmd([
                    py, "-m", "pip", "install", "--disable-pip-version-check",
                    "--no-warn-script-location", "pywebview",
                ])
                if code != 0:
                    raise RuntimeError("Installation de pywebview impossible.")
            self._log_line("Python portable prêt.")
        except Exception as exc:
            self._log_line("Échec de la préparation : " + type(exc).__name__ + ": " + str(exc))
        finally:
            with self._lock:
                self._env_busy = False

    def run_app(self, name, data=None):
        try:
            app = self._app_dir(name)
            if isinstance(data, dict):
                self._write_app(name, data.get("py", ""), data.get("html", ""), data.get("reqs", ""), data.get("config", {}))
            if not app.is_dir():
                raise ValueError("Application introuvable : " + str(name))
            with self._lock:
                if self._running:
                    raise ValueError("Une application est déjà en cours : arrête-la d'abord.")
                self._running = True
            self._clear_log()
            code = self._read_text(app / "app.py")
            reqs = self._read_text(app / "requirements.txt")
            new_reqs, added, unknown = self._detect_libs(code, reqs, app)
            if added:
                self._write_text(app / "requirements.txt", new_reqs)
                self._log_line("Bibliothèques ajoutées automatiquement : " + ", ".join(added))
            for module in unknown:
                self._log_line("Attention : le module " + module + " n'est pas standard. Ajoute son paquet pip dans Bibliothèques.")
            threading.Thread(target=self._run_worker, args=(name,), daemon=True).start()
            return ok({"reqs": new_reqs, "added": added})
        except Exception as exc:
            return fail(exc)

    def _run_worker(self, name):
        try:
            app = self._app_dir(name)
            if not self._env_ready():
                self._log_line("Python portable absent : clique sur Préparer Python.")
                return
            py = self._python_exe()
            code = self._read_text(app / "app.py")
            html = self._read_text(app / "page.html")
            reqs = self._read_text(app / "requirements.txt")
            run_dir = app / ".run"
            run_dir.mkdir(exist_ok=True)

            code, notes = self._normalize(code, html)
            for note in notes:
                self._log_line("Correction automatique : " + note + ".")
            code = code.replace(PLACEHOLDER, repr(html))
            try:
                compile(code, "app.py", "exec")
            except SyntaxError as error:
                self._log_line("Erreur de syntaxe Python, ligne " + str(error.lineno) + " : " + str(error.msg))
                return

            stamp = run_dir / "installed.txt"
            if reqs.strip() != self._read_text(stamp).strip():
                if reqs.strip():
                    self._log_line("Installation des bibliothèques...")
                    code_pip = self._run_cmd([
                        py, "-m", "pip", "install", "--disable-pip-version-check",
                        "--no-warn-script-location", "-r", str(app / "requirements.txt"),
                    ], cwd=app)
                    if code_pip != 0:
                        self._log_line("Installation des bibliothèques impossible.")
                        return
                self._write_text(stamp, reqs)

            self._write_text(run_dir / "app_to_run.py", code)
            self._write_text(run_dir / "run.py", RUNNER_CODE)
            self._write_text(run_dir / "page.html", html)

            proc = self._spawn([py, "-u", str(run_dir / "run.py"), str(run_dir / "app_to_run.py")], cwd=app)
            self._proc = proc
            self._log_line("--- " + name + " lancé ---")
            self._pump(proc)
            self._log_line("--- terminé (code " + str(proc.wait()) + ") ---")
        except Exception as exc:
            self._log_line("Erreur : " + type(exc).__name__ + ": " + str(exc))
        finally:
            self._proc = None
            with self._lock:
                self._running = False

    def stop_app(self):
        try:
            proc = self._proc
            if proc is not None and proc.poll() is None:
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        creationflags=NO_WINDOW,
                    )
                except Exception:
                    proc.terminate()
            return ok(True)
        except Exception as exc:
            return fail(exc)

    def poll(self, since, epoch):
        try:
            with self._lock:
                if epoch != self._epoch:
                    since = 0
                since = max(0, int(since))
                lines = self._log[since:]
                return ok({
                    "epoch": self._epoch,
                    "lines": lines,
                    "next": len(self._log),
                    "running": self._running,
                    "env_busy": self._env_busy,
                    "env_ready": self._env_ready(),
                })
        except Exception as exc:
            return fail(exc)

    def export_bexe(self, name):
        try:
            data = self._read_app(name)
            cfg = data["config"]
            py_text, notes = self._normalize(data["py"], data["html"])
            html_text = data["html"]
            if PLACEHOLDER in py_text and not html_text.strip():
                html_text = '<!DOCTYPE html><html><head><meta charset="UTF-8"></head><body></body></html>'
            parts = [
                marker("NOM"), name,
                marker("PYTHON"), py_text.rstrip("\n"),
                marker("HTML"), html_text.rstrip("\n"),
                marker("BIBLIOTHEQUES"), data["reqs"].strip(),
                marker("ONEFILE"), "oui" if cfg["onefile"] else "non",
                marker("WINDOWED"), "oui" if cfg["windowed"] else "non",
                marker("HIDDEN"), cfg["hidden"],
                marker("ARGUMENTS"), cfg["extra"],
                marker("FIN"),
            ]
            return ok("\n".join(parts) + "\n")
        except Exception as exc:
            return fail(exc)

    def _clean_section(self, lines) -> str:
        def junk(line):
            text = line.strip()
            return text == "" or text.startswith(FENCE) or text.startswith("~" * 3)

        start = 0
        end = len(lines)
        while start < end and junk(lines[start]):
            start += 1
        while end > start and junk(lines[end - 1]):
            end -= 1
        return "\n".join(lines[start:end])

    def parse_ai(self, text):
        try:
            pattern = re.compile(r"^\s*={3,}\s*BEXE\s*:\s*([A-Za-z_]+)\s*={3,}\s*$")
            raw = {}
            key = None
            finished = False
            for line in str(text).replace("\r", "").split("\n"):
                found = pattern.match(line)
                if found:
                    key = found.group(1).upper()
                    if key == "FIN":
                        finished = True
                        break
                    if key in raw:
                        raise ValueError("Section en double : " + key + ". Colle une seule réponse.")
                    raw[key] = []
                elif key is not None:
                    raw[key].append(line)
            if not raw:
                raise ValueError("Aucune section BEXE trouvée.")
            if not finished:
                raise ValueError("Réponse incomplète (BEXE:FIN absent).")
            result = {name: self._clean_section(lines) for name, lines in raw.items()}
            if not result.get("PYTHON"):
                raise ValueError("Le code Python est absent.")
            result["PYTHON"], notes = self._normalize(result["PYTHON"], result.get("HTML", ""))
            result["_notes"] = notes
            return ok(result)
        except Exception as exc:
            return fail(exc)

    def _current_code(self, data) -> str:
        cfg = data["config"]
        lines = [
            "Code actuel de l'application :",
            "=== CODE ACTUEL : PYTHON ===",
            data["py"].rstrip("\n"),
            "=== CODE ACTUEL : HTML ===",
            data["html"].rstrip("\n"),
            "=== CODE ACTUEL : BIBLIOTHEQUES ===",
            data["reqs"].strip(),
            "=== CODE ACTUEL : OPTIONS ===",
            "ONEFILE " + ("oui" if cfg["onefile"] else "non")
            + ", WINDOWED " + ("oui" if cfg["windowed"] else "non")
            + ', HIDDEN "' + cfg["hidden"] + '", ARGUMENTS "' + cfg["extra"] + '"',
            "=== FIN DU CODE ACTUEL ===",
        ]
        return "\n".join(lines)

    def _ai_prompt(self, name) -> str:
        lines = [
            "Je vais lancer notre application avec mon outil Bexe Studio (Windows), puis éventuellement la compiler en .exe avec Bexe (PyInstaller).",
            "Redonne-moi le projet tel que nous l'avons défini, au format ci-dessous.",
            "",
            "Règles :",
            "- Réponds avec UN SEUL bloc de code markdown, ouvert et fermé par quatre accents graves.",
            '- Garde les lignes "' + "=" * 3 + " BEXE:... " + "=" * 3 + '" exactement, chacune seule sur sa ligne.',
            '- Donne les fichiers COMPLETS : jamais de "...", de résumé ni de "reste inchangé".',
            "- PYTHON : un seul fichier. S'il y a une interface HTML, écris la ligne HTML_PAGE = " + PLACEHOLDER
            + " (sans guillemets autour) et mets le HTML dans la section HTML, pas dans le Python.",
            "- HTML : un seul fichier, CSS et JS inclus. Laisse vide s'il n'y a pas d'interface HTML.",
            "- BIBLIOTHEQUES : les paquets pip nécessaires, un par ligne (pas les modules standard, pas pyinstaller).",
            "- HIDDEN : imports cachés séparés par des virgules, sinon vide.",
            "- ARGUMENTS : arguments PyInstaller en plus, sinon vide. N'y mets pas --name, --onefile, --windowed, --icon.",
            "",
            "Format :",
            marker("NOM"),
            "(nom sans espaces)",
            marker("PYTHON"),
            "(code Python)",
            marker("HTML"),
            "(code HTML)",
            marker("BIBLIOTHEQUES"),
            "(paquets)",
            marker("ONEFILE"),
            "oui ou non",
            marker("WINDOWED"),
            "oui ou non (oui = sans console)",
            marker("HIDDEN"),
            "",
            marker("ARGUMENTS"),
            "",
            marker("FIN"),
            "",
            "Informations à utiliser telles quelles :",
            "- Section NOM : " + name,
            "- Cible : Windows 10/11, Python 3.12 portable avec pip (les paquets de la section BIBLIOTHEQUES sont installés automatiquement). Le PC final n'a pas Python.",
            "",
            "Architecture :",
            "- Utilise Python pour tout ce que le web ne peut pas faire (fichiers, dossiers, USB, impression, programmes, automatisation).",
            "- S'il y a une interface : tout va dans la section HTML, le Python la sert avec " + PLACEHOLDER
            + " via http.server sur 127.0.0.1, avec un port fixe propre à l'application, et une méthode log_message vide.",
            "- L'interface appelle Python avec le js_api de pywebview : classe Api passée à create_window(js_api=...). En JS, attends l'événement pywebviewready, puis utilise await window.pywebview.api.nom_fonction().",
            "- Dans Api, les attributs internes (fenêtre, chemins) commencent par _.",
            "- Utilise webview.start(private_mode=False).",
            "- Sélection de fichiers ou dossiers : boîtes de dialogue pywebview, jamais de chemin écrit en dur.",
            "",
            "Robustesse :",
            '- Chaque fonction de Api attrape ses erreurs et renvoie {"ok": true, "data": ...} ou {"ok": false, "error": "..."}. L\'interface affiche l\'erreur avec un bouton pour la copier.',
            "- Données et réglages dans %APPDATA%/" + name + ", jamais à côté du script ni dans le dossier temporaire.",
            "- Avant de supprimer, déplacer ou écraser : montre ce qui sera touché et demande confirmation.",
            "- Tâches longues : ne bloque pas l'interface et montre la progression.",
            "- Les print() s'affichent dans la console de Bexe Studio : utilise-les pour le diagnostic. Pas d'input().",
            "- Importe les bibliothèques en haut du fichier.",
            "",
            "Compilation :",
            "- ONEFILE : oui, sauf demande contraire. Remplis toi-même toutes les options.",
            "- Ne mets jamais de token, de clé ni de mot de passe dans le code : le dépôt peut être public.",
            "- N'ouvre une adresse en ligne que si je te l'ai demandé. Ne laisse aucun texte à remplacer à la main.",
        ]
        return "\n".join(lines)

    def ask_ai(self, name, change=""):
        try:
            data = self._read_app(name)
            change = str(change if change else "").strip()
            head = []
            if data["py"].strip() in ("", DEFAULT_PY.strip()):
                head.append("Nous créons une nouvelle application.")
                if change:
                    head.append("Ce que je veux : " + change)
            else:
                head.append("Nous faisons évoluer une application existante.")
                if change:
                    head.append("Ce que je veux changer (ne change rien d'autre) : " + change)
                else:
                    head.append("Reprends-la telle quelle, sans rien changer.")
                head.append("")
                head.append(self._current_code(data))
            return ok("\n".join(head) + "\n\n" + self._ai_prompt(name))
        except Exception as exc:
            return fail(exc)


def start_server():
    server = ReusableTCPServer(("127.0.0.1", PORT), QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main():
    api = Api()
    server = start_server()
    try:
        window = webview.create_window(
            title="Bexe Studio",
            url="http://127.0.0.1:" + str(PORT) + "/",
            width=1180,
            height=800,
            min_size=(900, 600),
            js_api=api,
        )
        api.set_window(window)
        webview.start(private_mode=False)
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()