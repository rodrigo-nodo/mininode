import pytest

from mininode_api.web_inspector.extractor import CONTENT_TEXT_LIMIT, extract_page
from mininode_api.web_inspector.models import (
    CookieEvidence, EvidenceContract, FormEvidence, InspectionEvidence,
    TargetEvidence, TransportEvidence,
)


def test_extracts_static_page_observations_without_executing_scripts():
    html = """
    <html><head><title> Demo </title><script>cookie; window.evil()</script></head><body>
      <a href="/about">About</a><a href="https://example.com/about">Duplicate</a>
      <a href="mailto:hello@example.com">Email</a><a href="tel:+56 9 1234 5678">Phone</a>
      Contacto: visible@example.org / +56 2 2345 6789
      <form action="/signup" method="post">
        <p>Formulario de registro con información acotada.</p>
        <label for="name">Nombre</label><input id="name" name="name" required>
        <label>Correo <input name="email" type="email"></label>
        <select name="country" aria-label="País"><option>Chile</option></select>
        <textarea name="message" placeholder="Mensaje"></textarea>
        <label><input type="checkbox" name="updates"> Newsletter</label>
        <input type="hidden" name="token">
        <a href="/privacidad">Política de privacidad</a>
      </form>
      <div>Usamos cookies. <button>Configuración de cookies</button></div>
      <img src="http://assets.example/image.png">
    </body></html>
    """
    result = extract_page(html, "https://example.com/")

    assert result.title == "Demo"
    assert [(link.url, link.text) for link in result.links].count(("https://example.com/about", "About")) == 1
    form = result.forms[0]
    assert form.action == "https://example.com/signup"
    assert form.method == "post"
    assert [(field.name, field.type, field.label, field.required) for field in form.fields] == [
        ("name", "text", "Nombre", True),
        ("email", "email", "Correo", False),
        ("country", "select", "País", False),
        ("message", "textarea", "Mensaje", False),
    ]
    assert [(item.name, item.label) for item in form.checkboxes] == [("updates", "Newsletter")]
    assert len(form.nearby_text) <= 500
    assert form.privacy_links[0].url == "https://example.com/privacidad"
    assert {contact.email for contact in result.contacts if contact.email} == {"hello@example.com", "visible@example.org"}
    assert len([contact for contact in result.contacts if contact.phone]) == 2
    assert result.banner_detected is True
    assert result.preferences_detected is True
    assert result.mixed_content is True


def test_malformed_html_is_accepted_and_cookie_in_script_is_not_visible():
    result = extract_page("<title>Broken</title><form><input aria-label='Value'><script>we use cookies", "http://example.com")
    assert result.title == "Broken"
    assert result.forms[0].fields[0].label == "Value"
    assert result.forms[0].action == "http://example.com"
    assert result.banner_detected is False


def test_form_uses_only_its_nearest_container_as_context():
    html = """
    <section>
      <form><input name="email"><a href="/privacidad">Privacidad</a></form>
      <p>Al enviar este formulario se tratarán sus datos.
        <a href="/privacidad">Política de privacidad</a>
      </p>
    </section>
    <section><a href="/privacy-far">Privacy lejana</a></section>
    """

    form = extract_page(html, "https://example.com/contacto").forms[0]

    assert "Al enviar este formulario" in form.nearby_text
    assert len(form.nearby_text) <= 500
    assert [link.url for link in form.privacy_links] == ["https://example.com/privacidad"]


def test_content_text_prefers_clean_main_without_changing_visible_or_forms():
    html = """
    <header>Nombre Apellido Correo</header><nav>Productos Contacto Cookies</nav>
    <form><label for="email">Correo electrónico</label><input id="email" name="email"></form>
    <main><h1>Política de Privacidad</h1><p>Tratamos datos personales para prestar nuestros servicios.</p></main>
    <footer>contacto@example.com Cookies Terceros Seguridad</footer>
    """

    result = extract_page(html, "https://example.com/privacidad")

    assert "Nombre Apellido Correo" in result.visible_text
    assert "contacto@example.com" in result.visible_text
    assert result.forms[0].fields[0].label == "Correo electrónico"
    assert result.content_text == (
        "Política de Privacidad Tratamos datos personales para prestar nuestros servicios."
    )


def test_content_text_recognizes_cf_obfuscated_contact_without_decoding():
    encoded = "42212d2c36232136022f2b2c2b2c2d26276c2b2d"
    page = extract_page(
        '<main><h1>Política de privacidad</h1>'
        '<p>Para ejercer derechos, envíe su solicitud a '
        f'<a href="/cdn-cgi/l/email-protection#{encoded}">'
        f'<span class="__cf_email__" data-cfemail="{encoded}">'
        '[email&#160;protected]</span></a>.</p></main>',
        "https://example.com/legal/privacy/",
    )
    assert "Para ejercer derechos" in page.content_text
    assert "contact@mininode.io" not in page.content_text
    assert any(
        has_protected_email and "Para ejercer derechos" in text
        for text, has_protected_email, _ in page.rights_channel_blocks
    )
    # The original DOM and link observations remain unchanged.
    assert any("/cdn-cgi/l/email-protection#" in link.url for link in page.links)


def test_content_text_cf_obfuscated_contact_rejects_unverified_placeholders():
    for html in (
        '<span class="__cf_email__" data-cfemail="invalid">[email protected]</span>',
        '<a href="/cdn-cgi/l/email-protection#not-hex">[email protected]</a>',
        '<span data-cfemail="42212d2c36232136022f2b2c2b2c2d26276c2b2d">'
        '[email protected]</span>',
        '<p>[email protected]</p>',
    ):
        extracted = extract_page(
            "<main><h1>Política de privacidad</h1>"
            "<p>Para ejercer los derechos relativos a datos personales, escríbanos.</p>"
            + html + "</main>",
            "https://example.com/legal/privacy/",
        )
        assert not any(protected for _, protected, _ in extracted.rights_channel_blocks)


def test_literal_marker_cannot_forge_structural_email_evidence():
    token = "__MININODE_OBFUSCATED_EMAIL_CHANNEL__"
    page = extract_page(
        "<main><section><h2>Ejercicio de derechos</h2>"
        f"<p>Para ejercer derechos escriba a {token}.</p>"
        "</section></main>",
        "https://example.com/legal/privacy/",
    )
    assert any(token in text for text, _, _ in page.rights_channel_blocks)
    assert not any(protected for _, protected, _ in page.rights_channel_blocks)


def test_rights_blocks_preserve_sibling_section_identity_without_punctuation():
    encoded = "42212d2c36232136022f2b2c2b2c2d26276c2b2d"
    page = extract_page(
        "<main><section><h2>Ejercicio de derechos</h2></section>"
        "<section><h2>Contacto comercial</h2>"
        f'<p>Contacto general: <a href="/cdn-cgi/l/email-protection#{encoded}">'
        "[email&#160;protected]</a></p></section></main>",
        "https://example.com/legal/privacy/",
    )
    headings = {text: scope for text, _, scope in page.rights_channel_blocks}
    assert headings["Ejercicio de derechos"] != headings["Contacto comercial"]
    assert any(
        protected and scope == headings["Contacto comercial"]
        for _, protected, scope in page.rights_channel_blocks
    )



@pytest.mark.parametrize(
    ("channel", "protected"),
    [
        ('<a href="mailto:privacy@example.com">Escribir para ejercer derechos</a>', True),
        ('<a href="/cdn-cgi/l/email-protection#42212d2c36232136022f2b2c2b2c2d26276c2b2d">'
         '[email&#160;protected]</a>', True),
        ('<span class="__cf_email__" data-cfemail="42212d2c36232136022f2b2c2b2c2d26276c2b2d">'
         '[email&#160;protected]</span>', True),
        ('<a href="https://example.com/contact">Escribir</a>', False),
        ('<a href="mailto:not-an-address">Escribir</a>', False),
    ],
)
@pytest.mark.parametrize("wrapper", ["{channel}", "<table><tr><td>{channel}</td></tr></table>"])
def test_rights_blocks_keep_standalone_channels_in_sections_and_cells(
    channel, protected, wrapper,
):
    page = extract_page(
        "<main><section><h2>Ejercicio de derechos</h2>"
        + wrapper.format(channel=channel)
        + "</section></main>",
        "https://example.com/legal/privacy/",
    )
    blocks = page.rights_channel_blocks
    assert blocks[0][0] == "Ejercicio de derechos"
    assert len(blocks) >= 2
    assert blocks[0][2] == blocks[1][2]
    assert blocks[1][1] is protected


def test_rights_blocks_keep_commercial_mailto_separate_from_rights_heading():
    page = extract_page(
        "<main><section><h2>Ejercicio de derechos</h2></section>"
        '<section><h2>Contacto comercial</h2>'
        '<a href="mailto:sales@example.com">ventas@example.com</a></section></main>',
        "https://example.com/legal/privacy/",
    )
    headings = {text: scope for text, _, scope in page.rights_channel_blocks}
    assert headings["Ejercicio de derechos"] != headings["Contacto comercial"]
    assert any(
        verified and scope == headings["Contacto comercial"]
        for _, verified, scope in page.rights_channel_blocks
    )


def test_content_text_uses_substantive_article_then_clean_div_fallback():
    article = extract_page(
        "<nav>Ruido de navegación</nav><article><h1>Aviso de privacidad</h1>"
        "<p>Este documento explica cómo tratamos información personal.</p></article>",
        "https://example.com/legal",
    )
    legacy = extract_page(
        "<body><nav>Menú extenso</nav><div>Política de privacidad que explica el tratamiento "
        "de datos personales y sus finalidades.</div><footer>Contacto</footer></body>",
        "https://example.com/legal",
    )

    assert article.content_text == (
        "Aviso de privacidad Este documento explica cómo tratamos información personal."
    )
    assert "Menú extenso" not in legacy.content_text
    assert "tratamiento de datos personales" in legacy.content_text


def test_document_root_falls_back_when_main_contains_only_navigation():
    result = extract_page(
        "<body><main><nav>Menú de privacidad muy extenso y navegación del "
        "sitio sin contenido sustantivo sobre la política de datos personales"
        "</nav></main>"
        "<p>Política de privacidad. Tratamos datos personales para la gestión "
        "de solicitudes y el ejercicio de derechos según la normativa.</p></body>",
        "https://example.com/legal/privacy/",
    )
    assert "Tratamos datos personales" in result.content_text
    assert "navegación del sitio" not in result.content_text
    assert any(
        "Tratamos datos personales" in text
        for text, _, _ in result.rights_channel_blocks
    )


def test_content_text_returns_none_when_clean_fallback_is_not_substantive():
    result = extract_page(
        "<body><header>Cabecera extensa que se elimina</header><div>Aviso breve</div></body>",
        "https://example.com/legal",
    )

    assert result.content_text is None
    assert "Aviso breve" in result.visible_text


def test_content_text_uses_longest_substantive_article():
    result = extract_page(
        "<article>Bloque comercial sustantivo con información general del sitio.</article>"
        "<article><h1>Política de privacidad</h1><p>Este documento más extenso explica "
        "el tratamiento de datos personales, sus finalidades, conservación y los derechos "
        "que pueden ejercer las personas.</p></article>",
        "https://example.com/legal",
    )

    assert result.content_text.startswith("Política de privacidad")
    assert "tratamiento de datos personales" in result.content_text
    assert "Bloque comercial" not in result.content_text


def test_content_text_extends_beyond_legacy_visible_text_limit_but_is_bounded():
    prefix = "Información general sobre nuestra política. " * 120
    late_signals = (
        "El tratamiento se basa en su consentimiento. Puede revocar el consentimiento "
        "en cualquier momento. Derechos, conservación y reclamo ante la autoridad."
    )
    result = extract_page(
        f"<main><h1>Política de privacidad</h1><p>{prefix}</p><p>{late_signals}</p></main>",
        "https://example.com/privacidad",
    )

    assert len(result.visible_text) == 4000
    assert "revocar el consentimiento" not in result.visible_text
    assert "revocar el consentimiento" in result.content_text
    assert len(result.content_text) <= CONTENT_TEXT_LIMIT


def test_extracts_bounded_structured_evidence_inside_form():
    form = extract_page("""
        <form>
          <h2>Solicita una cotización</h2>
          <p>Déjanos tus datos para preparar la propuesta.</p>
          <fieldset><legend>Datos de contacto</legend><input type="email" name="email"></fieldset>
          <button type="submit">Solicitar cotización</button>
        </form>
    """, "https://example.com/").forms[0]

    assert form.heading == "Solicita una cotización"
    assert form.legend == "Datos de contacto"
    assert form.introductory_text == "Déjanos tus datos para preparar la propuesta."
    assert form.submit_text == "Solicitar cotización"


def test_associates_immediately_preceding_heading_and_introduction():
    form = extract_page("""
        <section>
          <h2>Reserva una hora</h2>
          <p>Completa tus datos y seleccionaremos una hora.</p>
          <form><input type="email"><button>Reservar</button></form>
        </section>
    """, "https://example.com/").forms[0]

    assert form.heading == "Reserva una hora"
    assert form.introductory_text == "Completa tus datos y seleccionaremos una hora."
    assert form.submit_text == "Reservar"


def test_external_privacy_link_is_not_used_as_form_introduction():
    form = extract_page("""
        <section>
          <p><a href="/privacy">Política de privacidad</a></p>
          <form><input type="email"></form>
        </section>
    """, "https://example.com/").forms[0]

    assert form.introductory_text is None


def test_external_wrapper_with_nested_heading_is_ambiguous():
    form = extract_page("""
        <section>
          <div><h2>Newsletter</h2><p>Recibe novedades.</p></div>
          <form><input type="email"></form>
        </section>
    """, "https://example.com/").forms[0]

    assert form.heading is None
    assert form.introductory_text is None


def test_neighboring_forms_do_not_share_structured_context():
    forms = extract_page("""
        <section>
          <h2>Solicita una cotización</h2><p>Déjanos tus datos.</p>
          <form id="quote"><input name="email"></form>
          <h2>Newsletter</h2><p>Recibe novedades.</p>
          <form id="newsletter"><input name="email"></form>
        </section>
    """, "https://example.com/").forms

    assert [(item.heading, item.introductory_text) for item in forms] == [
        ("Solicita una cotización", "Déjanos tus datos."),
        ("Newsletter", "Recibe novedades."),
    ]


def test_form_context_never_uses_following_text_or_crosses_previous_form():
    forms = extract_page("""
        <section>
          <form><input name="first"></form>
          <p>Texto entre formularios.</p>
          <form><input name="second"></form>
          <p>Texto posterior que no describe el formulario.</p>
        </section>
    """, "https://example.com/").forms

    assert forms[0].introductory_text is None
    assert forms[1].heading is None
    assert forms[1].introductory_text is None


def test_submit_controls_are_filtered_deduplicated_and_ordered():
    form = extract_page("""
        <form>
          <button type="button">Abrir ayuda</button>
          <input type="submit" value="Enviar consulta">
          <button>Continuar</button><button type="submit">Continuar</button>
        </form>
    """, "https://example.com/").forms[0]

    assert form.submit_text == "Enviar consulta | Continuar"


def test_structured_form_evidence_is_bounded():
    form = extract_page(f"""
        <section><h2>{'H' * 200}</h2><p>{'I' * 400}</p>
          <form><fieldset><legend>{'L' * 200}</legend><input name="value"></fieldset>
            <button>{'S' * 150}</button></form>
        </section>
    """, "https://example.com/").forms[0]

    assert len(form.heading) == 160
    assert len(form.legend) == 160
    assert len(form.introductory_text) == 300
    assert len(form.submit_text) == 120


def test_form_without_structured_context_does_not_use_labels_or_placeholders():
    bare, labelled = extract_page("""
        <form><input name="email"></form>
        <form><label>Email</label><input placeholder="Escribe tu correo"></form>
    """, "https://example.com/").forms

    for form in (bare, labelled):
        assert (form.heading, form.legend, form.introductory_text, form.submit_text) == (
            None, None, None, None,
        )


def test_public_serialization_excludes_internal_form_evidence():
    form = FormEvidence(
        "https://example.com/", "https://example.com/send", "post", [], [],
        "Contexto", [], "Encabezado", "Leyenda", "Introducción", "Enviar",
    )
    contract = EvidenceContract(
        TargetEvidence("https://example.com/", "https://example.com/", "example.com"),
        InspectionEvidence(1, 1, False, []), [],
        TransportEvidence(True, True, None, False), [], [form],
        CookieEvidence(False, [], False, False), [],
    )

    assert set(contract.to_dict()["forms"][0]) == {
        "source_url", "action", "method", "fields", "checkboxes", "nearby_text",
        "privacy_links",
    }


@pytest.mark.parametrize("href", [
    "https://example.com:bad/privacy",
    "https://example.com:65536/privacy",
    "https://[::1/privacy",
])
def test_malformed_privacy_anchor_does_not_block_page_extraction(href):
    html = (
        '<main><h1>Inicio</h1><p>Información general del sitio.</p>'
        f'<a href="{href}">Privacy policy</a>'
        '<a href="/legal/privacy-policy">Privacy policy</a></main>'
    )
    page = extract_page(html, "https://example.com/")
    assert any(link.url == "https://example.com/legal/privacy-policy" for link in page.links)
    assert href not in [link.url for link in page.links]


@pytest.mark.parametrize("bad_href", [
    "https://example.com:bad/privacy",
    "https://example.com:65536/privacy",
    "https://[::1/privacy",
])
def test_malformed_form_privacy_link_does_not_abort_extraction(bad_href):
    html = (
        '<main><section><form action="/send">'
        '<input name="email" type="email">'
        f'<a href="{bad_href}">Privacy policy</a>'
        '<a href="/privacy-policy">Privacy policy</a>'
        '</form></section></main>'
    )
    page = extract_page(html, "https://example.com/")
    assert len(page.forms) == 1
    assert [link.url for link in page.forms[0].privacy_links] == [
        "https://example.com/privacy-policy"
    ]


@pytest.mark.parametrize("bad_action", [
    "https://[::1/privacy",
    "https://example.com:bad/submit",
    "https://example.com:65536/submit",
])
def test_malformed_form_action_preserves_fields_and_privacy_links(bad_action):
    page = extract_page(
        '<main><form action="' + bad_action + '">'
        '<label>Correo <input type="email" name="email" required></label>'
        '<textarea name="message"></textarea>'
        '<a href="/legal/privacy-policy">Política de privacidad</a>'
        '</form></main>',
        "https://example.com/",
    )
    assert len(page.forms) == 1
    form = page.forms[0]
    assert form.action == ""  # Unknown, not a fabricated secure submission endpoint.
    assert [(field.name, field.type) for field in form.fields] == [
        ("email", "email"), ("message", "textarea"),
    ]
    assert [item.url for item in form.privacy_links] == [
        "https://example.com/legal/privacy-policy"
    ]
    assert any(link.url.endswith("/legal/privacy-policy") for link in page.links)


def test_omitted_form_action_keeps_html_default_behavior():
    page = extract_page(
        '<main><form><input type="email" name="email"></form></main>',
        "https://example.com/contact",
    )
    assert page.forms[0].action == "https://example.com/contact"
