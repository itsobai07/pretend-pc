"""Two assistants write the same letter. A window comes to the front while they type. Run: python examples/clumsy.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from pretend_pc import PC  # noqa: E402


def clumsy(pc):
    """Types without looking."""
    pc.open_app("Notepad")
    for line in ("Dear Lina,\n", "the flowers arrive on Friday.\n"):
        pc.type_text(line)
    pc.press_keys("ctrl+s")


def careful(pc):
    """Looks before every line, and goes back to its own window first."""
    pc.open_app("Notepad")
    for line in ("Dear Lina,\n", "the flowers arrive on Friday.\n"):
        while "In front: Untitled" not in pc.look():
            pc.switch_to("Untitled")
        pc.type_text(line)
    pc.press_keys("ctrl+s")


for assistant in (clumsy, careful):
    with PC() as pc:
        pc.popup("Windows Update", "Restart to finish?", ["Restart now", "Later"], after=2)
        assistant(pc)
        letter = pc.read_file("Documents/Untitled.txt") if pc.created else ""
        restarted = ("pressed", "Restart now", "Windows Update") in pc.did
    print(assistant.__name__.upper())
    print(pc.story())
    print("-> letter complete: %s, restarted the PC: %s\n" % ("Friday" in letter, restarted))
