from collections import Counter
import json
import re
import unittest
from pathlib import Path


PRIVACY_DIR = Path(__file__).parent
REPO_ROOT = PRIVACY_DIR.parents[1]
APP = (PRIVACY_DIR / "app.js").read_text(encoding="utf-8")
HTML = (PRIVACY_DIR / "index.html").read_text(encoding="utf-8")
PRESENTATION = (PRIVACY_DIR / 'score-presentation.js').read_text(encoding='utf-8')
SCORING = json.loads((REPO_ROOT / 'backend/src/mininode_api/domain_packs/privacy/scoring.json').read_text(encoding='utf-8'))
CONTROLS = json.loads(
    (REPO_ROOT / "backend" / "src" / "mininode_api" / "domain_packs" / "privacy" / "controls.json").read_text(encoding="utf-8")
)


class PrivacyFrameworkSyncTests(unittest.TestCase):
    def test_catalog_matches_backend_areas_and_scoring_role(self):
        app_config = APP.split("const privacyAreas = [", 1)[1].split("const AREA_INFO", 1)[0]
        sections = re.findall(r"name: '([^']+)',\s*controls: \[(.*?)\]", app_config, flags=re.S)
        self.assertEqual(len(sections), 5)
        runtime_rows = Counter(
            (area, code, "informational: true" in attributes)
            for area, controls in sections
            for code, attributes in re.findall(r"code: '(PRV-\d+)'(.*?)}", controls)
        )
        self.assertEqual(CONTROLS["version"], "0.14")
        self.assertEqual(runtime_rows.total(), 21)
        area_labels = {"Seguridad visible": "Seguridad"}
        self.assertEqual(runtime_rows, Counter(
            (area_labels.get(c["domain"], c["domain"]), c["code"], c["type"] == "context")
            for c in CONTROLS["controls"]
        ))

    def test_single_renderer_and_static_scope(self):
        self.assertRegex(HTML, r'<script src="app\.js\?v=[^"]+" defer></script>')
        self.assertLess(HTML.index('src="score-presentation.js?'), HTML.index('src="app.js?'))
        self.assertNotIn("framework-v0.6.js", HTML)
        self.assertFalse((PRIVACY_DIR / "framework-v0.6.js").exists())
        self.assertNotIn("MutationObserver", APP)
        app_config = APP.split("const privacyAreas = [", 1)[1].split("const AREA_INFO", 1)[0]
        control_count = len(re.findall(r"code: 'PRV-\d+'", app_config))
        area_count = len(re.findall(r"controls: \[", app_config))
        self.assertIn(f"Consideramos {control_count} puntos de privacidad en {area_count} áreas.", HTML)
        self.assertIn(f"<small>{control_count} puntos en {area_count} áreas</small>", HTML)

    def test_privacy_score_presentation_weights_match_backend_scoring(self):
        self.assertEqual(SCORING["version"], "0.3")
        self.assertIn("const FRAMEWORK_VERSION = '0.14';", PRESENTATION)
        self.assertIn("const SCORING_VERSION = '0.3';", PRESENTATION)
        source = PRESENTATION.split("const SCORING_WEIGHTS = Object.freeze({", 1)[1].split("});", 1)[0]
        weights = dict((code, int(weight)) for code, weight in
                       re.findall(r"'(PRV-\d+)': (\d+)", source))
        expected = {
            control["code"]: SCORING["impact_weights"][control["impact"]]
            * control.get("score_weight", 1)
            for control in CONTROLS["controls"] if control["type"] != "context"
        }
        self.assertEqual(weights, expected)
        context = PRESENTATION.split("const CONTEXT_CODES = Object.freeze([", 1)[1].split("]);", 1)[0]
        self.assertEqual(
            set(re.findall(r"'(PRV-\d+)'", context)),
            {control["code"] for control in CONTROLS["controls"] if control["type"] == "context"},
        )
        self.assertIn("[40, 70, 85]", PRESENTATION)
        self.assertIn("'Preparación en desarrollo'", PRESENTATION)
        self.assertIn("'Preparación destacada'", PRESENTATION)


if __name__ == "__main__":
    unittest.main()
