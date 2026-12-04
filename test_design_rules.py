"""Guards for the design rules the UI follows.

The pages were rebuilt on shared tokens and components, and the old look came back in two
ways that no markup assertion sees: a leftover `var(--old-name)` that resolves to nothing,
and a banned style (a pill radius, a gradient, a glass blur) pasted back in. Both render
without error, so these read the sources.
"""

import re
import unittest
from pathlib import Path

APP = Path(__file__).parent / "app"
STYLES = sorted((APP / "static" / "css").glob("*.css"))
SCRIPTS = sorted((APP / "static" / "js").glob("*.js"))
TEMPLATES = sorted((APP / "templates").glob("*.html"))
SOURCES = STYLES + SCRIPTS + TEMPLATES


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class TestDesignRules(unittest.TestCase):
    def test_every_custom_property_in_use_is_defined(self):
        defined = set()
        for path in SOURCES:
            defined |= set(re.findall(r"(--[a-z0-9-]+)\s*:", read(path)))
        for path in SOURCES:
            # A var() with a fallback is allowed to be undefined; a bare one is not.
            used = set(re.findall(r"var\((--[a-z0-9-]+)\)", read(path)))
            self.assertFalse(used - defined, f"{path.name} uses undefined {sorted(used - defined)}")

    def test_banned_styles_are_absent(self):
        banned = {
            "pill or circle radius": r"border-radius:\s*(9999px|50%)",
            "glass blur": r"backdrop-filter",
            "gradient": r"gradient\(",
            "idle loop": r"animation[^;{]*infinite",
            "all-caps text": r"text-transform:\s*uppercase",
            "tracked type": r"letter-spacing",
            "theme switch": r"data-theme|localStorage",
        }
        for path in STYLES + TEMPLATES:
            text = re.sub(r"/\*.*?\*/", "", read(path), flags=re.S)
            for name, pattern in banned.items():
                self.assertIsNone(re.search(pattern, text), f"{path.name} has a {name}")

    def test_no_em_or_en_dashes_in_rendered_copy(self):
        for path in TEMPLATES + SCRIPTS:
            text = read(path)
            for dash in ("\u2014", "\u2013", "&mdash;", "&ndash;"):
                self.assertNotIn(dash, text, f"{path.name} contains a dash")

    def test_signal_red_stays_with_escalate_and_the_locked_state(self):
        """Signal red marks ESCALATE and locked levers only (see tokens.css)."""
        users = {
            path.name for path in STYLES + TEMPLATES if "var(--signal" in read(path)
        }
        # components.css: the Escalate plate, the lock button, the locked plate.
        # operator.html: the engaged kill switch.
        self.assertEqual(users, {"components.css", "operator.html"})


if __name__ == "__main__":
    unittest.main()
