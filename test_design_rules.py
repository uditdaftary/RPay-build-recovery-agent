"""Guards for the design rules the UI follows.

The pages were rebuilt on shared tokens and components, and the old look came back in two
ways that no markup assertion sees: a leftover `var(--old-name)` that resolves to nothing,
and a banned style (a pill radius, a gradient, a glass blur) pasted back in. Both render
without error, so these read the sources.
"""

import colorsys
import re
import unittest
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from app.disputes import DisputeCategory
from app.envelope import ActionClass, Channel, Language, Strategy, Tone
from app.ledger import InvoiceState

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

    def test_no_surface_imitates_a_bevel_or_casts_a_shadow(self):
        """The design direction: flat by construction, one shadow in the system (the toast), and no bevel,
        because the cabin footage carries the material. A box-shadow is allowed only as an inset
        rule drawn in a token colour (an edge on one side) or as the toast's lift."""
        toast_lift = "0 8px 24px rgb(0 0 0 / 0.45)"
        for path in STYLES + TEMPLATES:
            text = re.sub(r"/\*.*?\*/", "", read(path), flags=re.S)
            for value in re.findall(r"(?<![-\w])box-shadow\s*:\s*([^;}]+)", text):
                value = value.strip()
                is_token_rule = value.startswith("inset") and "var(--" in value and "rgb(" not in value
                self.assertTrue(
                    value in ("none", toast_lift) or is_token_rule,
                    f"{path.name} has a box-shadow that is not an edge rule or the toast lift: {value}",
                )

    def test_copy_says_and_not_an_ampersand(self):
        """The product writes "and" ("Approve and send"). An ampersand in a template or a page
        script is copy, except in a URL's query string, where `&key=` joins parameters, and in
        `&&`. Named entities such as `&middot;` are not ampersands."""
        copy_ampersand = re.compile(r"&amp;(?!\w+=)|(?<!&)&(?!&|amp;|[A-Za-z]+;|#\d+;|\w+=)")
        for path in TEMPLATES + SCRIPTS:
            text = re.sub(r"\{#.*?#\}", "", read(path), flags=re.S)
            for found in copy_ampersand.finditer(text):
                line = text.count(chr(10), 0, found.start()) + 1
                self.fail(f"{path.name}:{line} writes an ampersand: {text.splitlines()[line - 1].strip()}")

    def test_no_em_or_en_dashes_in_rendered_copy(self):
        for path in TEMPLATES + SCRIPTS:
            text = read(path)
            for dash in ("\u2014", "\u2013", "&mdash;", "&ndash;"):
                self.assertNotIn(dash, text, f"{path.name} contains a dash")

    def test_no_page_or_script_writes_an_inline_style(self):
        # A rule written inline cannot be themed, overridden or reviewed in one place; the
        # results page alone had twenty-one before they became classes.
        attribute = re.compile(r"""\sstyle\s*=\s*["']""")
        for path in TEMPLATES + SCRIPTS:
            self.assertIsNone(attribute.search(read(path)), f"{path.name} has an inline style")

    def test_no_template_carries_a_style_block(self):
        """A page's rules live in app/static/css, linked from its head, so a rule is reviewed,
        overridden and tokenised in one place. The operator console and the debtor's page each
        had a page-level block until they moved to operator.css and resolution.css."""
        for path in TEMPLATES:
            self.assertIsNone(re.search(r"<style", read(path)), f"{path.name} has a style block")
        for page, sheet in (("operator.html", "operator.css"), ("resolution.html", "resolution.css")):
            self.assertIn(f'href="/static/css/{sheet}"', read(APP / "templates" / page))
            self.assertIn(".", read(APP / "static" / "css" / sheet))

    def test_signal_red_stays_with_escalate_and_the_locked_state(self):
        """Signal red marks ESCALATE and locked levers only (see tokens.css)."""
        users = {
            path.name for path in STYLES + TEMPLATES if "var(--signal" in read(path)
        }
        # components.css: the Escalate plate, the lock button, the locked plate.
        # operator.css: the engaged kill switch.
        # home.css: the lamp over a locked lever and the Escalate lever's knob.
        self.assertEqual(users, {"components.css", "home.css", "operator.css"})

    def test_amber_is_not_borrowed_by_a_script_written_notice(self):
        """Amber is the lit route, the decision taken. A rewritten draft and an info toast are
        notices, so they are neutral or brass; the page scripts must not paint them amber."""
        results = read(APP / "templates" / "results.html")
        self.assertNotIn("callout-route", results)
        self.assertNotIn("text-route", results)
        self.assertNotIn('"plate-route"', results)
        self.assertNotIn("var(--route)", read(APP / "templates" / "operator.html"))
        components = re.sub(r"/\*.*?\*/", "", read(APP / "static" / "css" / "components.css"), flags=re.S)
        self.assertRegex(components, r"\.toast\.info\s*\{[^}]*border-color:\s*var\(--brass\)")

    def test_amber_stays_with_the_decision_taken_the_position_and_the_primary_action(self):
        """The design direction: amber is the lit route, so it marks the decision the agent took, where the
        visitor is, and the one primary action. Provenance, a deferral to a human, a chart
        series and a row marker are none of those, so none of them may be amber."""
        # A live run's provenance is a neutral plate wherever it is shown, so no template or page
        # script uses the amber outline plate and its rule is gone. `plate-route-solid` (the
        # thrown lever) is the decision taken and stays.
        outline_plate = re.compile(r"plate-route(?![-\w])")
        for path in TEMPLATES + SCRIPTS + STYLES:
            self.assertIsNone(outline_plate.search(read(path)), f"{path.name} uses the amber outline plate")

        def rule(path: str, selector: str) -> str:
            css = re.sub(r"/\*.*?\*/", "", read(APP / "static" / "css" / path), flags=re.S)
            found = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
            self.assertIsNotNone(found, f"{path} has no rule for {selector}")
            return found.group(1)

        borrowed = {
            "app.css": [
                '.live-status[data-state="on"] .live-status__lamp',
                ".timeline-marker.is-review",
                ".table tr.is-demo-debtor td:first-child",
            ],
            "results.css": [
                ".legend__swatch--agent",
                ".legend__swatch--baseline",
                ".bar--agent::-webkit-meter-optimum-value",
                ".bar--agent::-moz-meter-bar",
                ".bar--baseline::-webkit-meter-optimum-value",
                ".bar--baseline::-moz-meter-bar",
            ],
        }
        for path, selectors in borrowed.items():
            for selector in selectors:
                body = rule(path, selector)
                self.assertNotIn("--route", body, f"{selector} is amber")
                self.assertNotIn("--signal", body, f"{selector} is red")

        # The agent series has to read apart from the calendar's in the legend and in the bars.
        def fill(path: str, selector: str) -> str:
            return re.search(r"background:\s*([^;]+);", rule(path, selector)).group(1)

        self.assertNotEqual(
            fill("results.css", ".legend__swatch--agent"), fill("results.css", ".legend__swatch--baseline")
        )
        for engine in ("::-webkit-meter-optimum-value", "::-moz-meter-bar"):
            self.assertEqual(
                fill("results.css", ".bar--agent" + engine), fill("results.css", ".legend__swatch--agent")
            )
            self.assertEqual(
                fill("results.css", ".bar--baseline" + engine), fill("results.css", ".legend__swatch--baseline")
            )

    def test_no_green_in_the_palette(self):
        """Green is not one of the seven hues. The panel itself is a green-tinted neutral
        (low saturation); a success state must not reintroduce a saturated green."""
        for path in STYLES + TEMPLATES:
            for hex_value in re.findall(r"#[0-9a-fA-F]{6}\b", read(path)):
                red, green, blue = (int(hex_value[i : i + 2], 16) / 255 for i in (1, 3, 5))
                hue, lightness, saturation = colorsys.rgb_to_hls(red, green, blue)
                is_green = 0.2 < hue < 0.46 and saturation > 0.25 and 0.1 < lightness < 0.9
                self.assertFalse(is_green, f"{path.name} has a green {hex_value}")

    def test_scripts_do_not_uppercase_plate_text(self):
        """Plates are sentence case. Language codes are the one exception, as ISO codes."""
        for path in TEMPLATES + SCRIPTS:
            for line in read(path).splitlines():
                if "toUpperCase" in line:
                    self.assertIn("language", line, f"{path.name} uppercases text: {line.strip()}")

    def test_a_page_script_can_call_motion_before_motion_js_loads(self):
        """Pages call PayUpMotion from toasts and row removal. motion.js is deferred and may
        fail to load, so a no-motion stand-in has to be installed first."""
        partial = read(APP / "templates" / "_anime.html")
        self.assertIn("window.PayUpMotion =", partial.split("/static/js/motion.js")[0])
        for page in ("operator.html", "results.html", "demo.html"):
            self.assertIn('{% include "_anime.html" %}', read(APP / "templates" / page))

    def test_heading_levels_never_skip_a_level_going_down(self):
        for path in TEMPLATES:
            levels = [int(level) for level in re.findall(r"<h([1-6])\b", read(path))]
            for previous, level in zip([0] + levels, levels, strict=False):
                self.assertLessEqual(level - previous, 1, f"{path.name} jumps from h{previous} to h{level}")

    def test_every_enum_member_the_pages_show_has_a_sentence_case_label(self):
        labels = Environment(loader=FileSystemLoader(APP / "templates")).get_template("_macros.html").module.LABELS
        shown = {
            "strategy": Strategy,
            "state": InvoiceState,
            "channel": Channel,
            "action": ActionClass,
            "dispute": DisputeCategory,
            "language": Language,
            "tone": Tone,
        }
        for kind, enum in shown.items():
            for member in enum:
                self.assertIn(str(member.value), labels[kind], f"no {kind} label for {member.value}")
        for kind, table in labels.items():
            for value, text in table.items():
                # Short acronyms (SMS) are fine; a machine name or shouted word is not.
                self.assertFalse(len(text) > 3 and text.isupper(), f"{kind} {value} label is all caps: {text}")
                self.assertNotIn("_", text, f"{kind} {value} label is a machine name: {text}")


if __name__ == "__main__":
    unittest.main()
