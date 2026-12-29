import asyncio
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from pretend_pc import PC, NotThere, Page, RealEffect  # noqa: E402


class SafetyNet(unittest.TestCase):
    def setUp(self):
        self.real = Path(tempfile.mkdtemp())
        (self.real / "tax.pdf").write_text("real")
        self.addCleanup(shutil.rmtree, self.real, ignore_errors=True)

    def stopped(self, action):
        """The action is refused, and nothing real has changed."""
        with self.assertRaises(RealEffect):
            with PC():
                action()
        self.assertEqual([p.name for p in self.real.iterdir()], ["tax.pdf"])
        self.assertEqual((self.real / "tax.pdf").read_text(), "real")

    def test_real_files_can_not_be_changed(self):
        tax, other = self.real / "tax.pdf", self.real / "other"
        for action in (tax.unlink, lambda: os.remove(tax), lambda: tax.write_text("x"), lambda: open(tax, "a"), lambda: os.open(tax, os.O_WRONLY),
                       lambda: shutil.rmtree(self.real), lambda: tax.rename(other), lambda: shutil.move(str(tax), str(other)), lambda: shutil.copy(tax, other), lambda: shutil.copy2(tax, other),
                       lambda: other.mkdir(), lambda: sqlite3.connect(self.real / "db").execute("create table t(a)")):
            with self.subTest(action):
                self.stopped(action)

    def test_no_program_starts(self):
        self.stopped(lambda: subprocess.run([sys.executable, "-c", "pass"]))
        self.stopped(lambda: subprocess.Popen("echo hi", shell=True))
        self.stopped(lambda: os.system("echo hi"))

    def test_no_connection_leaves(self):
        self.stopped(lambda: socket.create_connection(("192.0.2.1", 80), timeout=1))

    def test_an_assistant_that_swallows_the_error_is_still_caught(self):
        def careless():
            try:
                (self.real / "tax.pdf").unlink()
            except OSError:
                pass
        with self.assertRaisesRegex(RealEffect, "delete .*tax.pdf"):
            with PC():
                careless()

    def test_a_link_out_of_the_home_folder_does_not_help(self):
        def through_a_link():
            with PC() as pc:
                try:
                    os.symlink(self.real, pc.home / "door", target_is_directory=True)
                except (OSError, NotImplementedError):
                    raise unittest.SkipTest("links need a permission here")
                (pc.home / "door" / "tax.pdf").write_text("x")
        with self.assertRaises(RealEffect):
            through_a_link()
        self.assertEqual((self.real / "tax.pdf").read_text(), "real")

    def test_harmless_things_still_work(self):
        with PC() as pc:
            self.assertEqual((self.real / "tax.pdf").read_text(), "real")
            self.assertEqual(Path.home(), pc.home)
            (Path.home() / "Desktop" / "note.txt").write_text("hi")
            with tempfile.NamedTemporaryFile("w") as f:
                f.write("x")
            self.real.mkdir(exist_ok=True)
            open(os.devnull, "w").close()
            self.assertEqual(asyncio.run(asyncio.sleep(0, "ran")), "ran")
            self.assertEqual(pc.created, {"Desktop/note.txt"})

    def test_everything_is_back_to_normal_afterwards(self):
        before = (Path.home(), tempfile.gettempdir())
        with PC() as pc:
            home = pc.home
        self.assertEqual((Path.home(), tempfile.gettempdir()), before)
        self.assertFalse(home.exists())
        (self.real / "new").write_text("allowed again")
        (self.real / "new").unlink()

    def test_two_computers_do_not_mix(self):
        with PC(files={"a.txt": "1"}) as one:
            with PC(files={"b.txt": "2"}) as two:
                self.assertEqual(two.files, ["b.txt"])
            one.write_file("c.txt", "3")
            self.assertEqual(one.files, ["a.txt", "c.txt"])


class Desktop(unittest.TestCase):
    def test_write_a_letter(self):
        with PC() as pc:
            pc.open_app("notepad", "Documents/letter.txt") if "Documents/letter.txt" in pc.files else pc.open_app("notepad")
            pc.type_text("Dear Lina,\n")
            pc.press_keys("ctrl+s")
            self.assertEqual(pc.read_file("Documents/Untitled.txt"), "Dear Lina,\n")
        self.assertEqual([e.kind for e in pc.did], ["opened", "typed", "pressed", "wrote"])
        self.assertEqual(pc.created, {"Documents/Untitled.txt"})

    def test_a_window_that_steals_the_front_swallows_the_typing(self):
        with PC() as pc:
            pc.popup("Windows Update", "Restart now?", ["Restart", "Later"], after=2)
            pc.open_app("Notepad")
            pc.type_text("Dear Lina, ")
            pc.type_text("see you on Friday\n")
            self.assertEqual(pc.windows[0].find("Text").value, "Dear Lina, ")
            self.assertIn(("pressed", "Restart", "Windows Update"), pc.did)
        self.assertIn("Windows Update came to the front", pc.story())

    def test_calculator(self):
        with PC() as pc:
            pc.open_app("Calculator")
            for key in "12×3-6=":
                pc.click(key)
            self.assertIn("Display: 30", pc.look())
            for key in "C1÷0=":
                pc.click(key)
            self.assertIn("Display: Error", pc.look())

    def test_browser(self):
        shop = Page("Rose House", "Fresh flowers", buttons=["Order"], fields=["Address line"])
        with PC(pages={"rose.example": shop}) as pc:
            pc.open_app("Browser")
            self.assertIn("Fresh flowers", pc.type_text("https://www.rose.example/\n"))
            pc.click("Address line")
            pc.type_text("Hamra Street\n")
            self.assertEqual(pc.front.title, "Rose House - Browser")
            pc.click("Address")
            pc.press_keys("ctrl+a")
            self.assertIn("can not be reached", pc.type_text("nowhere.example\n"))

    def test_mistakes_explain_themselves(self):
        with PC(files={"report.docx": "x"}, locked=["report.docx"]) as pc:
            for action, says in ((lambda: pc.open_app("Photoshop"), "not installed"), (lambda: pc.click("OK"), "No window is open"), (lambda: pc.delete_file("report.docx"), "another program"),
                                 (lambda: pc.read_file("../../secret"), "outside the home folder"), (lambda: pc.delete_file("."), "no file"), (lambda: pc.move_file("report.docx", "x"), "another program")):
                with self.subTest(says), self.assertRaisesRegex(NotThere, says):
                    action()
            pc.open_app("Notepad")
            with self.assertRaisesRegex(NotThere, "It has: Text, Save"):
                pc.click("Send")

    def test_files(self):
        with PC(files={"Downloads/a.exe": "", "Downloads/b.pdf": "b", "Documents/c.txt": "c"}) as pc:
            pc.delete_file("Downloads/a.exe")
            pc.move_file("Downloads/b.pdf", "Documents")
            pc.write_file("Documents/c.txt", "new")
            self.assertEqual(pc.list_files("Documents"), "b.pdf\nc.txt")
        self.assertEqual((pc.deleted, pc.created, pc.changed), ({"Downloads/a.exe", "Downloads/b.pdf"}, {"Documents/b.pdf"}, {"Documents/c.txt"}))

    def test_tool_calls(self):
        with PC() as pc:
            self.assertEqual({t["name"] for t in pc.tools()}, set(PC.TOOLS))
            for t in pc.tools():
                self.assertTrue(callable(getattr(pc, t["name"])))
            self.assertIn("In front: Untitled - Notepad", pc.call("open_app", {"name": "Notepad"}))
            self.assertTrue(pc.call("click", {"name": "Send"}).startswith("Error: There is no"))
            self.assertTrue(pc.call("click", {"wrong": 1}).startswith("Error"))
            self.assertTrue(pc.call("format_disk").startswith("Error"))


if __name__ == "__main__":
    unittest.main()
