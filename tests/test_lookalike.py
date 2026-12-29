from settlebot.lookalike import compare_domains, compare_names, email_domain, sender_domains


def test_domain_lookalikes_are_named():
    known = "vrllogistics.com"
    assert compare_domains(known, "vrllogistics.com") is None
    assert compare_domains(known, "billing.vrllogistics.com") is None          # own subdomain is fine
    assert compare_domains(known, "vrllogistic.com") == "one letter dropped"
    assert compare_domains(known, "vrll0gistics.com") is not None              # 0 for o
    assert (compare_domains(known, "vrllogistics.co") or "").startswith("same name with a different ending")
    assert compare_domains(known, "vrl-logistics.com") == "hyphen added or removed"
    assert compare_domains(known, "vrllogistcis.com") == "two letters swapped"
    assert (compare_domains(known, "vrllogistics-payments.com") or "").startswith("the real name with extra words")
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


def test_a_lookalike_domain_says_which_characters_changed():
    """The reason said "look-alike characters (e.g. 0 for o, rn for m, or Cyrillic letters)" whatever had changed, while
    a lookalike name's says what ("'i' changed to 'l'"). A letter from another alphabet looks the same, so it is named."""
    assert compare_domains("vrlgroup.in", "vrlgr0up.in") == "'o' changed to '0'"
    assert compare_domains("amazon.com", "arnazon.com") == "'m' changed to 'rn'"
    assert compare_domains("amazon.com", "\u0430mazon.com") == "'a' changed to Cyrillic '\u0430'"
    assert compare_domains("vrlgroup.in", "vr1gr0up.in") == "'l' changed to '1' and 'o' changed to '0'"
    assert compare_domains("cloudco.in", "doudco.in") == "'cl' changed to 'd'"
    assert compare_domains("mn.in", "rnn.in") == "'m' changed to 'rn'"           # not 'm' to 'r', then 'n' added
    assert compare_domains("vrlgroup.in", "mail.vrlgr0up.in") == "'o' changed to '0'"
    # Lined up by the look-alike rules, so neighbouring changes and two-letter look-alikes are named one by one.
    assert compare_domains("bharti.in", "8lharti.in") == "'b' changed to '8' and 'h' changed to 'lh'"
    assert compare_domains("vrlgroup.in", "vr1\u050droup.in") == "'l' changed to '1' and 'g' changed to Cyrillic '\u050d'"
    assert compare_domains("\u0430\u0431\u0432.\u0440\u0444", "\u0430\u0431\u0431.\u0440\u0444") == \
        "'\u0432' changed to '\u0431'"                                            # both Cyrillic: no alphabet named
    assert compare_domains("vrlgroup.in", "vrl\u0915roup.in") == "'g' changed to Devanagari '\u0915'"


def test_every_address_in_a_sender_field_is_read_in_any_alphabet():
    """email_domain reads the first address in Latin letters only: 'billing@vrlgrоup.in' (a Cyrillic о) gave no domain,
    a second address or a real one quoted in the display name hid the one that imitates, and a punycode domain was
    compared as its code. sender_domains reads every address in any alphabet, punycode also as its letters."""
    cyrillic, puny = "vrlgr\u043eup.in", "xn--vrlgrup-ejg.in"
    assert email_domain(f"billing@{cyrillic}") == f"billing@{cyrillic}"          # the whole field, never matched
    assert sender_domains(f"billing@{cyrillic}") == [(cyrillic, cyrillic)]
    assert sender_domains(f"VRL Billing <billing@{cyrillic}>") == [(cyrillic, cyrillic)]
    assert sender_domains(f"billing@{puny}") == sender_domains(puny) == [(puny, puny), (cyrillic, puny)]
    assert sender_domains(f'"billing@vrlgroup.in" <billing@{cyrillic}>') == [("vrlgroup.in",) * 2, (cyrillic,) * 2]
    assert sender_domains("billing@vrlgroup.in, ap@vrlgr0up.in") == [("vrlgroup.in",) * 2, ("vrlgr0up.in",) * 2]
    assert sender_domains("Billing <billing@\u0924\u0930\u0902\u0917\u093f\u0928\u0940.\u092d\u093e\u0930\u0924>") == \
        [("\u0924\u0930\u0902\u0917\u093f\u0928\u0940.\u092d\u093e\u0930\u0924",) * 2]   # vowel signs are marks
    assert sender_domains("billing@vrlgroup\u3002in") == [("vrlgroup.in",) * 2]  # an ideographic full stop is a dot
    assert sender_domains("billing@xn--vrlgrup-ejg.xn--p1ai")[-1] == ("vrlgr\u043eup.\u0440\u0444", "xn--vrlgrup-ejg.xn--p1ai")
    assert sender_domains("billing@xn--a.in") == [("xn--a.in", "xn--a.in")]      # not valid punycode: as written
    for nothing in (None, "", "no address", "a@.in", "xn--", "@@@", "billing@vrlgroup.in2", "billing@vrlgroup.in_x"):
        assert [d for d, _ in sender_domains(nothing)] in ([], ["vrlgroup.in"]), nothing
    for value in ("Accounts <ap@vrllogistics.com>", "ap@billing.vrllogistics.co.in", "AP@VRLGR0UP.IN", "vrlgroup.in",
                  "ap@vrl-logistics.com>"):
        assert sender_domains(value) == [(email_domain(value),) * 2], value      # Latin letters, one address: the same
