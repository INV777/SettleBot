from settlebot.lookalike import compare_domains, compare_names, email_domain


def test_domain_lookalikes_are_named():
    known = "vrllogistics.com"
    assert compare_domains(known, "vrllogistics.com") is None
    assert compare_domains(known, "billing.vrllogistics.com") is None          # own subdomain is fine
    assert compare_domains(known, "vrllogistic.com") == "one letter dropped"
    assert compare_domains(known, "vrll0gistics.com") is not None              # 0 for o
    assert compare_domains(known, "vrllogistics.co") .startswith("same name with a different ending")  # ty: ignore[missing-union-attribute]
    assert compare_domains(known, "vrl-logistics.com") == "hyphen added or removed"
    assert compare_domains(known, "vrllogistcis.com") == "two letters swapped"
    assert compare_domains(known, "vrllogistics-payments.com").startswith("the real name with extra words")  # ty: ignore[missing-union-attribute]
    assert compare_domains(known, "tciexpress.in") is None                     # unrelated


def test_cyrillic_and_rn_homoglyphs():
    assert compare_domains("amazon.com", "arnazon.com") is not None
    assert compare_domains("amazon.com", "аmazon.com") is not None             # Cyrillic a


def test_name_lookalikes():
    assert compare_names("VRL Logistics Limited", "VRL Logistics Ltd.") is None   # same entity, same form
    assert compare_names("VRL Logistics Limited", "VRL Logistics Pvt Ltd") == \
        "same name, different legal form (a different legal entity)"
    assert compare_names("VRL Logistics Limited", "VRL Logistlcs Limited") is not None
    assert compare_names("TCI Express Limited", "TCl Express Limited") is not None
    assert compare_names("VRL Logistics Limited", "TCI Express Limited") is None


def test_email_domain():
    assert email_domain("Accounts <ap@vrllogistics.com>") == "vrllogistics.com"
    assert email_domain("vrllogistics.com") == "vrllogistics.com"
    assert email_domain(None) is None


def test_missing_legal_form_is_not_a_different_form():
    assert compare_names("VRL Logistics Limited", "VRL Logistics") is None


def test_a_subdomain_does_not_hide_a_lookalike_domain():
    """Only the first part of the sender's domain was compared, so mail.<lookalike> passed as an unknown domain."""
    known = "vrllogistics.com"
    for imitation in ("vrll0gistics.com", "vrllogistic.com", "vrl-logistics.com", "vrllogistics.co.in"):
        assert compare_domains(known, f"mail.{imitation}") == compare_domains(known, imitation) is not None
        assert compare_domains(known, f"a.b.{imitation}") is not None
    for fine in ("vrllogistics.com", "mail.vrllogistics.com", "a.b.vrllogistics.com", "mail.tciexpress.in",
                 "accounts.example.co.in"):
        assert compare_domains(known, fine) is None, fine
    for short, sender in (("nec.com", "billing.biglobe.ne.jp"), ("ltd.in", "acme.ltd.uk"), ("hp.com", "billing.ap.ariba.com"),
                          ("aws.amazon.com", "mail.ads.google.com"), ("cam.in", "billing.example.com.au")):
        assert compare_domains(short, sender) is None, sender              # short parts match by chance
    assert compare_domains(known, "mail.vrllogistics.com.evil.in") is not None
    assert compare_domains("", "mail.example.com") is None
