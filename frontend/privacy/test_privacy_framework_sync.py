import json
import re
import unittest
from pathlib import Path


PRIVACY_DIR = Path(__file__).parent
REPO_ROOT = PRIVACY_DIR.parents[1]
APP = (PRIVACY_DIR / "app.js").read_text(encoding="utf-8")
HTML = (PRIVACY_DIR / "index.html").read_text(encoding="utf-8")
SYNC = (PRIVACY_DIR / "framework-v0.6.js").read_text(encoding="utf-8")
PRESENTATION = (PRIVACY_DIR / 'score-presentation.js').read_text(encoding='utf-8')
SCORING = json.loads((REPO_ROOT / 'backend/src/mininode_api/domain_packs/privacy/scoring.json').read_text(encoding='utf-8'))
CONTROLS = json.loads(
    (REPO_ROOT / "backend" / "src" / "mininode_api" / "domain_packs" / "privacy" / "controls.json").read_text(encoding="utf-8")
)


class PrivacyFrameworkSyncTests(unittest.TestCase):
    def test_runtime_matrix_matches_backend_framework_0_14(self):
        backend_controls = CONTROLS["controls"]
        backend_codes = {control["code"] for control in backend_controls}
        form_codes = {
            control["code"]
            for control in backend_controls
            if control["domain"] == "Formularios"
        }

        app_config = APP.split("const privacyAreas = [", 1)[1].split("const resultLabels", 1)[0]
        app_codes = set(re.findall(r"code: '(PRV-\d+)'", app_config))
        sync_codes = set(re.findall(r"code: '(PRV-\d+)'", SYNC))
        form_sync_codes = sync_codes & form_codes
        runtime_codes = app_codes | sync_codes

        self.assertEqual(CONTROLS["version"], "0.14")
        self.assertEqual(len(backend_codes), 21)
        self.assertEqual(form_codes, {"PRV-101", "PRV-102", "PRV-103", "PRV-104"})
        self.assertEqual(form_sync_codes, form_codes)
        self.assertEqual(runtime_codes, backend_codes)

    def test_prv201_is_informational_cookie_context(self):
        prv201 = next(control for control in CONTROLS["controls"] if control["code"] == "PRV-201")
        self.assertEqual(prv201["type"], "context")
        self.assertEqual(prv201["score_weight"], 0)
        self.assertRegex(SYNC, r"code: 'PRV-201'.*informational: true")

    def test_v1_informational_form_controls_do_not_drive_area_status(self):
        backend_forms = {
            control["code"]: control
            for control in CONTROLS["controls"]
            if control["domain"] == "Formularios"
        }
        contextual = {
            code
            for code, control in backend_forms.items()
            if control.get("type") == "context" and control.get("score_weight") == 0
        }

        self.assertEqual(contextual, {"PRV-101", "PRV-103", "PRV-104"})
        for code in {"PRV-101", "PRV-103", "PRV-104"}:
            self.assertRegex(SYNC, rf"code: '{code}'.*informational: true")
        self.assertNotRegex(SYNC, r"code: 'PRV-102'.*informational: true")

    def test_informational_controls_use_neutral_non_adverse_labels(self):
        self.assertIn("['Bien', 'Detectado']", SYNC)
        self.assertIn("['Puede mejorar', 'Parcialmente detectado']", SYNC)
        self.assertIn("['Necesita atención', 'No detectado']", SYNC)
        self.assertIn("['No pudimos revisarlo', 'No pudimos revisarlo']", SYNC)
        self.assertIn("['No aplica', 'No aplica']", SYNC)
        self.assertIn("if (!control.informational)", SYNC)
        self.assertIn("state.classList.add('privacy-state--neutral')", SYNC)
        self.assertIn("new MutationObserver((mutations) =>", SYNC)
        self.assertIn("hasRenderedControls", SYNC)
        self.assertIn("informationalObserverV06.observe(diagnosticControls, { childList: true });", SYNC)
        self.assertNotIn("{ childList: true, subtree: true }", SYNC)

    def test_prv201_legacy_state_and_cookie_area_are_neutral(self):
        self.assertIn("control.code === 'PRV-201' && state.textContent === 'No aplica'", SYNC)
        self.assertIn("state.textContent = 'No detectado';", SYNC)
        self.assertIn("area.controls.every((control) => control.informational)", SYNC)
        self.assertIn("heading.textContent = area.name;", SYNC)
        self.assertIn("areaState.textContent = 'Informativo';", SYNC)

    def test_sync_runs_after_app_and_updates_visible_scope(self):
        # Cache-busting versions change independently of script order.
        app_tag = re.search(r'<script src="app\.js\?v=[^"]+" defer></script>', HTML)
        sync_tag = re.search(r'<script src="framework-v0\.6\.js\?v=[^"]+" defer></script>', HTML)
        self.assertIsNotNone(app_tag)
        self.assertIsNotNone(sync_tag)
        self.assertLess(app_tag.start(), sync_tag.start())
        self.assertLess(HTML.index('src="score-presentation.js?'), app_tag.start())
        self.assertIn("formsAreaV06.controls = FORM_CONTROLS_V06;", SYNC)
        self.assertIn("Revisamos 21 puntos de tu sitio en 5 áreas.", SYNC)
        self.assertIn("21 puntos en 5 áreas", SYNC)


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
