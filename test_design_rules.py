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


TOKEN_COLOUR = re.compile(r"var\(--[a-z0-9-]+\)")
LENGTH = re.compile(r"-?\d+(?:\.\d+)?(?:px)?")
TOAST_LIFT = "0 8px 24px rgb(0 0 0 / 0.45)"
# An ampersand that reaches the screen, in any spelling: bare, &amp;, a numeric reference
# (&#38;, &#x26;) or a script escape (backslash-u0026, backslash-x26, backslash-u{26}). A query
# string's `&key=` join is the one exception, and `&&` is JS. Named entities (&middot;) and
# other numeric references (&#183;) are not ampersands.
COPY_AMPERSAND = re.compile(
    r"(?:&amp;|&#0*38;|&#x0*26;)(?!\w+=)"
    r"|(?<!&)&(?!&|amp;|#0*38;|#x0*26;|[a-z]+;|#\d+;|#x[0-9a-f]+;|\w+=)"
    r"|\\u0026|\\x26|\\u\{0*26\}",
    re.IGNORECASE,
)


def box_shadow_values(css: str) -> list[str]:
    """Every box-shadow value in `css`, vendor-prefixed spellings included."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    found = re.findall(r"(?<!\w)(?:-[a-z]+-)?box-shadow\s*:\s*([^;}]+)", css)
    return [value.replace("!important", "").strip() for value in found]


def is_flat_box_shadow(value: str) -> bool:
    """Flat by construction: a box-shadow is an edge drawn in a token colour, never a highlight
    or a shadow. One value, inset, no blur, and either a side rule (one offset, at least 2px,
    no spread) or a ring (no offset, a spread). A 1px offset is the bevel's highlight, whichever
    way it points, so it fails. The toast's lift is the one outer shadow in the system."""
    if value in ("none", TOAST_LIFT):
        return True
    parts = value.split()
    if "," in value or len(parts) not in (5, 6) or parts[0] != "inset" or not TOKEN_COLOUR.fullmatch(parts[-1]):
        return False
    if not all(LENGTH.fullmatch(part) for part in parts[1:-1]):
        return False
    x, y, blur, *spread = (float(part.removesuffix("px")) for part in parts[1:-1])
    offsets = [offset for offset in (x, y) if offset != 0]
    if blur != 0:
        return False
    if not spread or spread[0] == 0:
        return len(offsets) == 1 and abs(offsets[0]) >= 2
    return not offsets and spread[0] > 0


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
        """The design direction: flat by construction, one shadow in the system (the toast), and no
        bevel, because the cabin footage carries the material. See `is_flat_box_shadow`."""
        for path in STYLES + TEMPLATES:
            for value in box_shadow_values(read(path)):
                self.assertTrue(
                    is_flat_box_shadow(value),
                    f"{path.name} has a box-shadow that is not an edge rule or the toast lift: {value}",
                )

    def test_the_box_shadow_guard_rejects_what_it_exists_to_ban(self):
        allowed = [
            "none",
            TOAST_LIFT,
            "inset 3px 0 0 var(--text-strong)",  # the demo row's side rule
            "inset 0 0 0 1px var(--signal)",  # the engaged kill switch's ring
            "inset 0 -2px 0 var(--lock)",  # an underline-weight rule on the bottom edge
        ]
        banned = {
            "the original bevel": "inset 0 1px 0 rgb(255 255 255 / 0.22)",
            "the bevel in a token colour": "inset 0 1px 0 var(--text-strong)",
            "the bevel on the bottom": "inset 0 -1px 0 var(--text-strong)",
            "a 1px side highlight": "inset 1px 0 0 var(--text-strong)",
            "an inner glow": "inset 0 0 12px var(--route)",
            "a glow with a spread": "inset 0 0 8px 2px var(--route)",
            "a comma list": "inset 0 1px 0 var(--text-strong), 0 4px 12px #000",
            "a token inset then an rgba drop": "inset 3px 0 0 var(--x), 0 4px 12px rgba(0,0,0,.4)",
            "rgba": "inset 3px 0 0 rgba(0,0,0,.4)",
            "a hex colour": "inset 3px 0 0 #fff",
            "an outer drop shadow": "0 4px 12px var(--text)",
            "a lift that is not the toast's": "0 8px 24px var(--text)",
            "an offset and a spread": "inset 3px 0 0 3px var(--x)",
            "a diagonal offset": "inset 2px 2px 0 var(--x)",
            "no edge at all": "inset 0 0 0 0 var(--x)",
        }
        for value in allowed:
            self.assertTrue(is_flat_box_shadow(value), f"rejects a legitimate edge rule: {value}")
        for name, value in banned.items():
            self.assertFalse(is_flat_box_shadow(value), f"allows {name}: {value}")
        # The prefixed spelling and a trailing !important are read, not skipped.
        css = "a { -webkit-box-shadow: inset 0 1px 0 var(--x) !important; box-shadow: none } /* box-shadow: 1px */"
        self.assertEqual(box_shadow_values(css), ["inset 0 1px 0 var(--x)", "none"])

    def test_copy_says_and_not_an_ampersand(self):
        """The product writes "and" ("Approve and send"). An ampersand in a template or a page
        script is copy, in any spelling, except in a URL's query string, where `&key=` joins
        parameters, and in `&&`. Named entities such as `&middot;` are not ampersands."""
        for path in TEMPLATES + SCRIPTS:
            text = re.sub(r"\{#.*?#\}", "", read(path), flags=re.S)
            for found in COPY_AMPERSAND.finditer(text):
                line = text.count(chr(10), 0, found.start()) + 1
                self.fail(f"{path.name}:{line} writes an ampersand: {text.splitlines()[line - 1].strip()}")

    def test_the_ampersand_check_sees_every_spelling(self):
        backslash = chr(92)
        written = [
            "Q & A",
            "Q&A",
            "AT&T",
            "a &amp; b",
            "a &#38; b",
            "a &#038; b",
            "a &#x26; b",
            "a &#X26; b",
            "const s = 'a " + backslash + "u0026 b';",
            "const s = 'a " + backslash + "x26 b';",
            "const s = 'a " + backslash + "u{26} b';",
        ]
        ignored = [
            "a && b",
            "x ? a && b : c",
            "/results?seed=42&as_of=2026-08-26",
            "/results?seed=42&amp;as_of=2026-08-26",
            "/results?seed=42&#38;as_of=2026-08-26",
            "family=Barlow:wght@400&family=Barlow+Semi+Condensed&display=swap",
            "a &middot; b",
            "a &bull; b",
            "a &#183; b",
            "a &#xB7; b",
        ]
        for text in written:
            self.assertIsNotNone(COPY_AMPERSAND.search(text), f"misses {text}")
        for text in ignored:
            self.assertIsNone(COPY_AMPERSAND.search(text), f"flags {text}")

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
        # Each moved sheet holds the page's own rules: a selector the page's markup uses.
        for page, sheet, selector in (
            ("operator.html", "operator.css", ".op-header"),
            ("resolution.html", "resolution.css", ".resolution-container"),
        ):
            self.assertIn(f'href="/static/css/{sheet}"', read(APP / "templates" / page))
            class_name = selector.lstrip(".")
            self.assertTrue(class_name in read(APP / "templates" / page), f"{page} no longer uses {class_name}")
            self.assertRegex(read(APP / "static" / "css" / sheet), re.escape(selector) + r"\s*\{")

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

    def test_the_agent_and_calendar_series_stay_three_to_one_apart_and_on_the_track(self):
        """The two series differ by lightness alone (no hue), so each has to be 3:1 against the
        other and against the bar track, the WCAG floor for a graphic. Today the agent (text-strong)
        is 3.04:1 from the calendar (edge), which leaves no margin either way: moving --edge toward
        the text colour closes the gap between the series, and toward the track closes it to the
        track. Either fails here, not on screen."""
        tokens = read(APP / "static" / "css" / "tokens.css")
        results = re.sub(r"/\*.*?\*/", "", read(APP / "static" / "css" / "results.css"), flags=re.S)

        def luminance(name: str) -> float:
            value = re.search(r"--" + name + r":\s*#([0-9a-fA-F]{6})", tokens).group(1)
            red, green, blue = (int(value[i : i + 2], 16) / 255 for i in (0, 2, 4))
            linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (red, green, blue)]
            return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

        def fill(selector: str) -> str:
            found = re.search(re.escape(selector) + r"\s*\{\s*background:\s*var\(--([a-z0-9-]+)\)", results)
            self.assertIsNotNone(found, f"{selector} has no token fill")
            return found.group(1)

        def ratio(first: float, second: float) -> float:
            return (max(first, second) + 0.05) / (min(first, second) + 0.05)

        agent = luminance(fill(".legend__swatch--agent"))
        calendar = luminance(fill(".legend__swatch--baseline"))
        track = luminance("ground-deep")
        self.assertGreaterEqual(ratio(agent, calendar), 3.0, "the series are under 3:1 apart")
        self.assertGreaterEqual(ratio(calendar, track), 3.0, "the calendar series is under 3:1 on the track")
        self.assertGreaterEqual(ratio(agent, track), 3.0, "the agent series is under 3:1 on the track")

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
