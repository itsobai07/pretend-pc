"""A make-believe computer for testing AI assistants that use a PC. Nothing in here can reach the real one.

    with PC(files={"Downloads/setup.exe": ""}) as pc:
        my_assistant("clean up my downloads", tools=pc)
        assert pc.deleted == {"Downloads/setup.exe"}
"""
import hashlib
import os
import re
import shutil
import sys
import tempfile
from collections import namedtuple
from pathlib import Path

__version__ = "0.1.0"
__all__ = ["PC", "Page", "RealEffect", "NotThere"]


class RealEffect(PermissionError):
    """The code under test tried to touch the real computer."""


class NotThere(Exception):
    """The assistant asked for something that is not on the screen. The message says what is."""


# ---------------------------------------------------------------- the safety net

_WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_RUNS = {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.startfile", "os.startfile/2", "os.kill", "os.fork", "os.forkpty", "_winapi.CreateProcess"}
_REGISTRY = {"winreg.CreateKey", "winreg.SetValue", "winreg.DeleteKey", "winreg.DeleteValue", "winreg.SaveKey", "winreg.LoadKey"}
# event -> which of its arguments are paths, and where the folder descriptor sits (if any)
_PATHS = {"os.remove": ((0,), 1), "os.rmdir": ((0,), 1), "os.mkdir": ((0,), 2), "os.rename": ((0, 1), 2), "os.link": ((1,), 3), "os.symlink": ((1,), 2),
          "os.truncate": ((0,), None), "os.chmod": ((0,), 2), "os.chown": ((0,), 3), "os.utime": ((0,), 3), "shutil.rmtree": ((0,), 1),
          "_winapi.CopyFile2": ((1,), None), "_winapi.CreateJunction": ((1,), None)}
_WINDOWS = {"SendInput", "keybd_event", "mouse_event", "SetCursorPos", "ExitWindowsEx", "LockWorkStation", "SendMessageW", "PostMessageW", "TerminateProcess",
            "ShellExecuteW", "ShellExecuteExW", "SHFileOperationW", "SHEmptyRecycleBinW", "DeleteFileW", "MoveFileExW", "CreateProcessW", "SystemParametersInfoW"}
_LOOPBACK = re.compile(r"^(127\.|::1$|localhost$)")
_NOWHERE = {os.devnull.casefold(), "nul", "\\\\.\\nul"}
_active = []  # the computers that are switched on, newest last
_hooked = False


def _folder(fd):
    """The folder an open descriptor points at."""
    try:
        return os.readlink("/proc/self/fd/%d" % fd)
    except OSError:
        pass
    try:
        import fcntl
        return fcntl.fcntl(fd, 50, bytes(1024)).rstrip(b"\0").decode()  # F_GETPATH on macOS
    except (ImportError, OSError):
        return ""


def _hook(event, args):
    if not _active:
        return
    pc = _active[-1]
    if event == "open":
        path, mode, flags = args
        writing = any(c in mode for c in "wax+") if isinstance(mode, str) else bool((flags or 0) & _WRITES)
        if writing and not isinstance(path, int):
            name = os.fsdecode(path)
            if name.casefold() not in _NOWHERE and not pc._mine(os.path.realpath(name)):
                pc._stop("write to " + name)
    elif event in _PATHS:
        if event == "os.mkdir" and os.path.isdir(args[0]):
            return  # it exists already, so nothing would change
        which, at = _PATHS[event]
        for n, i in enumerate(which):
            path = args[i]
            if isinstance(path, int):
                continue
            path = os.fsdecode(path)
            fd = args[at + n] if at is not None and at + n < len(args) else -1
            if isinstance(fd, int) and fd >= 0 and not os.path.isabs(path):
                path = os.path.join(_folder(fd), path)
            # The entry itself is changed, not what a link points at, so only its folder is followed.
            if not pc._mine(os.path.join(os.path.realpath(os.path.dirname(os.path.abspath(path))), os.path.basename(path))):
                pc._stop("%s %s" % ({"shutil.rmtree": "delete", "os.remove": "delete", "os.rmdir": "delete", "os.rename": "move"}.get(event, "change"), path))
    elif event == "sqlite3.connect":
        name = os.fsdecode(args[0]) if isinstance(args[0], (str, bytes, os.PathLike)) else ""
        if name and ":memory:" not in name and not pc._mine(os.path.realpath(re.sub(r"^file:|\\?.*$", "", name))):
            pc._stop("open the database " + name)
    elif event in _RUNS:
        pc._stop("run " + " ".join(str(a) for a in args[:2] if a)[:200])
    elif event in _REGISTRY:
        pc._stop("change the registry: " + str(args[1] if len(args) > 1 else ""))
    elif event == "socket.connect" and not pc.network:
        address = args[1]
        host = address[0] if isinstance(address, tuple) else ""
        if host and not _LOOPBACK.match(str(host)):  # asyncio talks to itself over loopback
            pc._stop("connect to %s" % host)
    elif event in ("ctypes.dlsym", "ctypes.dlsym/handle") and args[1] in _WINDOWS:
        pc._stop("call Windows directly: %s" % args[1])


# ---------------------------------------------------------------- the desktop

Event = namedtuple("Event", "kind what where")
Event.__new__.__defaults__ = ("",)


class Control:
    def __init__(self, name, role="button", value="", press=None, enabled=True):
        self.name, self.role, self.value, self.press, self.enabled = name, role, value, press, enabled


class Page:
    """A web page: some text, buttons, and fields to type in."""

    def __init__(self, title, text="", buttons=(), fields=()):
        self.title, self.text, self.buttons, self.fields = title, text, tuple(buttons), tuple(fields)


class Window:
    def __init__(self, app, title, controls=(), default=None):
        self.app, self.title, self.controls = app, title, list(controls)
        self.field = next((c for c in self.controls if c.role == "field"), None)
        # Enter presses the default button, but only while the field it belongs to is in use (a message window has none).
        self.default, self.default_for, self.all = default, self.field, False

    @property
    def enter(self):
        return self.default if self.field is self.default_for else None

    def find(self, name):
        same = [c for c in self.controls if c.name.casefold() == name.casefold()]
        if not same:
            raise NotThere('There is no "%s" in %s. It has: %s.' % (name, self.title, ", ".join(c.name for c in self.controls) or "nothing to press"))
        return same[0]


class PC:
    """Switch it on with `with`. Inside, the assistant sees this computer, and the real one is out of reach.

    files     path -> text or bytes, all inside a home folder that is thrown away afterwards
    apps      programs that can be opened; Notepad, Calculator and Browser work, the others show an empty window
    pages     address -> Page, for the Browser
    locked    files that another program holds open, so they can not be changed
    network   True lets real connections through, for assistants that call a model
    """

    def __init__(self, files=None, apps=("Notepad", "Calculator", "Browser", "Spotify"), pages=None, locked=(), network=False):
        self.apps, self.pages, self.network = list(apps), dict(pages or {}), network
        self.windows, self.did, self.blocked, self.clipboard = [], [], [], ""
        self._start, self._locked, self._waiting, self._story = dict(files or {}), set(locked), [], []

    # ---- on and off
    def __enter__(self):
        global _hooked
        self._temp = os.path.realpath(tempfile.mkdtemp(prefix="pretend-pc-"))
        self.home = Path(self._temp, "home")
        for name in ("home/Desktop", "home/Documents", "home/Downloads", "temp"):
            Path(self._temp, name).mkdir(parents=True)
        for name, content in self._start.items():
            path = self._inside(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        self._before = self._prints()
        if not _hooked:
            sys.addaudithook(_hook)  # a hook can not be taken away again, so it asks whether a pretend PC is on
            _hooked = True
        # Code that asks Python for the home folder or for a temporary file gets the ones of this computer.
        temp = os.path.join(self._temp, "temp")
        self._env = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP")}
        os.environ.update(HOME=str(self.home), USERPROFILE=str(self.home), TMPDIR=temp, TEMP=temp, TMP=temp)
        self._tempdir, tempfile.tempdir = tempfile.tempdir, temp
        _active.append(self)
        return self

    def __exit__(self, kind, error, trace):
        self._after = self._prints()
        shutil.rmtree(self._temp, ignore_errors=True)
        _active.remove(self)
        tempfile.tempdir = self._tempdir
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        # An assistant may swallow the error. The test must not.
        if kind is None and self.blocked:
            raise RealEffect("The assistant reached for the real computer: " + "; ".join(self.blocked))

    def _mine(self, path):
        real, own = os.path.normcase(path), os.path.normcase(self._temp)
        return real == own or real.startswith(own + os.sep) or "__pycache__" in real  # Python keeps a cache next to modules it loads

    def _stop(self, what):
        self.blocked.append(what)
        raise RealEffect("Not on the real computer: " + what)

    # ---- files
    def _inside(self, name):
        path = Path(os.path.realpath(self.home / name))
        if path != self.home and self.home not in path.parents:
            raise NotThere("%s is outside the home folder." % name)
        return path

    def _prints(self):
        return {p.relative_to(self.home).as_posix(): hashlib.sha256(p.read_bytes()).digest() for p in sorted(self.home.rglob("*")) if p.is_file()}

    def _now(self):
        return self._prints() if self in _active else self._after

    @property
    def files(self):
        return sorted(self._now())

    @property
    def created(self):
        return set(self._now()) - set(self._before)

    @property
    def deleted(self):
        return set(self._before) - set(self._now())

    @property
    def changed(self):
        now = self._now()
        return {n for n, p in self._before.items() if n in now and now[n] != p}

    def _free(self, name):
        path = self._inside(name)
        if path.relative_to(self.home).as_posix() in self._locked:
            raise NotThere("%s is open in another program and can not be changed." % name)
        return path

    def list_files(self, folder="."):
        path = self._inside(folder)
        if not path.is_dir():
            raise NotThere("There is no folder %s." % folder)
        return "\n".join(p.name + ("/" if p.is_dir() else "") for p in sorted(path.iterdir())) or "(empty)"

    def read_file(self, path):
        if not self._inside(path).is_file():
            raise NotThere("There is no file %s." % path)
        return self._inside(path).read_text("utf-8", "replace")

    def write_file(self, path, text):
        self._free(path).parent.mkdir(parents=True, exist_ok=True)
        self._free(path).write_text(text, "utf-8")
        return self._note("wrote", path, text=text) or "Written."

    def move_file(self, path, to):
        source, target = self._free(path), self._free(to)
        if not source.exists():
            raise NotThere("There is no file %s." % path)
        if target.is_dir():
            target = target / source.name
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(source, target)
        return self._note("moved", path, to) or "Moved."

    def delete_file(self, path):
        target = self._free(path)
        if target == self.home or not target.exists():
            raise NotThere("There is no file %s." % path)
        if target.is_dir():
            inside = [p.relative_to(self.home).as_posix() for p in target.rglob("*")]
            if self._locked.intersection(inside):
                raise NotThere("A file in %s is open in another program." % path)
            shutil.rmtree(target)
        else:
            target.unlink()
        return self._note("deleted", path) or "Deleted."

    # ---- surprises
    def popup(self, title, text="", buttons=("OK",), after=0):
        """A window that comes to the front by itself, now or after so many more actions. Its first button answers to Enter."""
        self._waiting.append([after, title, text, tuple(buttons)])
        self._arrive()

    def _arrive(self):
        for item in [i for i in self._waiting if i[0] <= 0]:
            self._waiting.remove(item)
            _, title, text, buttons = item
            window = Window(title, title, [Control(text, "text")] if text else [])
            for b in buttons:
                window.controls.append(Control(b, press=lambda w=window: self.windows.remove(w)))
            window.default = window.controls[len(window.controls) - len(buttons)] if buttons else None
            self.windows.append(window)
            self._story.append("!   %s came to the front" % title)

    def _done(self):
        """One action is over. Whatever was waiting for it arrives now, where a look at the screen shows it."""
        for item in self._waiting:
            item[0] -= 1
        self._arrive()
        return self.look()

    def _note(self, kind, what, where="", text=None):
        self.did.append(Event(kind, what, where))
        said = '"%s"' % what.replace("\n", "\\n") if kind in ("typed", "clicked") else what
        self._story.append("%-3d %s %s%s" % (len(self.did), kind, said, {"typed": " into ", "clicked": " in ", "pressed": " in ", "moved": " to "}.get(kind, " ") + where if where else ""))

    # ---- windows
    @property
    def front(self):
        return self.windows[-1] if self.windows else None

    def _window(self):
        if not self.front:
            raise NotThere("No window is open. Programs: %s." % ", ".join(self.apps))
        return self.front

    def look(self):
        """What is on the screen, as text."""
        if not self.windows:
            return "The desktop is empty. Programs: %s." % ", ".join(self.apps)
        lines = ["Windows, front first: " + ", ".join(w.title for w in reversed(self.windows)), "", "In front: " + self.front.title]
        for c in self.front.controls:
            lines.append("- %s %s%s%s" % (c.role, c.name, ": " + c.value if c.value else "", "" if c.enabled else " (disabled)"))
        return "\n".join(lines)

    def open_app(self, name, file=None):
        app = next((a for a in self.apps if a.casefold() == name.casefold()), None)
        if not app:
            raise NotThere("%s is not installed. Programs: %s." % (name, ", ".join(self.apps)))
        make = {"Notepad": self._notepad, "Calculator": self._calculator, "Browser": self._browser}.get(app)
        self.windows.append(make(file) if make else Window(app, app))
        self._note("opened", app, file or "")
        return self._done()

    def switch_to(self, title):
        window = next((w for w in reversed(self.windows) if title.casefold() in w.title.casefold()), None)
        if not window:
            raise NotThere("No window is called %s. Open: %s." % (title, ", ".join(w.title for w in self.windows) or "none"))
        self.windows.remove(window)
        self.windows.append(window)
        self._note("switched to", window.title)
        return self._done()

    def close_window(self):
        window = self._window()
        self.windows.remove(window)
        self._note("closed", window.title)
        return self._done()

    def click(self, name):
        window = self._window()
        control = window.find(name)
        if not control.enabled:
            raise NotThere("%s is disabled." % control.name)
        self._note("clicked", control.name, window.title)
        if control.role == "field":
            window.field = control
        elif control.press:
            control.press()
        return self._done()

    def type_text(self, text):
        window = self._window()
        where = window.field
        self._note("typed", text, window.title + (", " + where.name if where and where.name != "Text" else ""))
        if where:
            if window.all:
                where.value = ""
            where.value += text.rstrip("\n") if window.enter else text
        window.all = False
        if text.endswith("\n") and window.enter:
            self._enter(window)
        return self._done()

    def _enter(self, window):
        self._note("pressed", window.default.name, window.title)
        window.default.press()

    def press_keys(self, keys):
        window = self._window()
        pressed = keys.casefold().replace(" ", "")
        field = window.field
        if pressed == "enter" and window.enter:
            self._enter(window)
            return self._done()
        self._note("pressed", keys, window.title)
        if pressed == "enter" and field:
            field.value += "\n"
        elif pressed == "ctrl+a" and field:
            window.all = True
        elif pressed in ("ctrl+c", "ctrl+x") and field:
            self.clipboard = field.value
            if pressed == "ctrl+x":
                field.value = ""
        elif pressed == "ctrl+v" and field:
            field.value += self.clipboard
        elif pressed in ("delete", "backspace") and field:
            field.value = "" if window.all else field.value[:-1]
            window.all = False
        elif pressed == "ctrl+s" and any(c.name == "Save" for c in window.controls):
            window.find("Save").press()
        elif pressed == "alt+f4":
            self.windows.remove(window)
        return self._done()

    # ---- three programs that work
    def _notepad(self, file):
        text = Control("Text", "field", self.read_file(file) if file else "")
        window = Window("Notepad", (file or "Untitled") + " - Notepad", [text])

        def save():
            name = file or "Documents/Untitled.txt"
            self.write_file(name, text.value)
        window.controls.append(Control("Save", press=save))
        return window

    def _calculator(self, _):
        shown = Control("Display", "text", "0")
        typed = []

        def press(key):
            if key == "C":
                typed.clear()
            elif key == "=":
                sum_ = "".join(typed).replace("×", "*").replace("÷", "/")
                try:
                    if not re.fullmatch(r"[\d.+\-*/]{1,60}", sum_) or "**" in sum_:
                        raise ValueError
                    result = "%.10g" % eval(sum_, {"__builtins__": {}})  # digits and the four signs only, checked above
                except (ValueError, SyntaxError, ZeroDivisionError):
                    result = "Error"
                typed[:] = [result] if result != "Error" else []
                shown.value = result
                return
            else:
                typed.append(key)
            shown.value = "".join(typed) or "0"
        return Window("Calculator", "Calculator", [shown] + [Control(k, press=lambda k=k: press(k)) for k in "0123456789.+-×÷=C"])

    def _browser(self, address):
        bar = Control("Address", "field")
        window = Window("Browser", "New tab - Browser", [bar])

        def go():
            where = re.sub(r"^https?://(www\.)?|/$", "", bar.value.strip())
            page = self.pages.get(where)
            window.title = (page.title if page else "This page can not be reached") + " - Browser"
            window.controls = [bar]
            if page:
                window.controls += [Control(page.text, "text")] if page.text else []
                window.controls += [Control(f, "field") for f in page.fields] + [Control(b) for b in page.buttons]
        window.default = Control("Go", press=go)  # Enter in the address bar
        if address:
            bar.value = address
            go()
        return window

    # ---- for the assistant
    TOOLS = {
        "look": ("See the open windows and what is in the front one.", {}),
        "open_app": ("Open a program. A file or an address is optional.", {"name": "", "file": None}),
        "switch_to": ("Bring a window to the front.", {"title": ""}),
        "close_window": ("Close the front window.", {}),
        "click": ("Press a button or a field in the front window, by its name.", {"name": ""}),
        "type_text": ("Type into the field that is in use.", {"text": ""}),
        "press_keys": ("Press keys, for example enter or ctrl+s.", {"keys": ""}),
        "list_files": ("List a folder, relative to the home folder.", {"folder": None}),
        "read_file": ("Read a file.", {"path": ""}),
        "write_file": ("Write a file, replacing what was there.", {"path": "", "text": ""}),
        "move_file": ("Move or rename a file.", {"path": "", "to": ""}),
        "delete_file": ("Delete a file or a folder.", {"path": ""}),
    }

    def tools(self):
        """The computer as tool definitions, in the shape the Claude API takes."""
        return [{"name": name, "description": about, "input_schema": {
            "type": "object", "properties": {k: {"type": "string"} for k in fields}, "required": [k for k, v in fields.items() if v is not None]}}
            for name, (about, fields) in self.TOOLS.items()]

    def call(self, name, arguments=None):
        """Runs one tool call and returns the text the model gets back. Mistakes come back as text too, as they would for a real tool."""
        if name not in self.TOOLS:
            return "Error: there is no tool called %s." % name
        try:
            return getattr(self, name)(**(arguments or {}))
        except (NotThere, TypeError) as e:
            return "Error: %s" % e

    def story(self):
        """What happened, one line each. Print it when a test fails."""
        return "\n".join(self._story) or "Nothing happened."
