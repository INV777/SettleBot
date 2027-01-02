import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

from settlebot.confusables import LOOKS_LATIN, LOOKS_LATIN_BEFORE_NFKC
from settlebot.lookalike import (
    compare_domains,
    compare_names,
    email_domain,
    from_punycode,
    imitated_word,
    looks_alike,
    registered_domain,
    sender_domains,
    skeleton,
    unreadable_domains,
)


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


def test_a_subdomain_on_file_or_before_a_short_name_does_not_hide_a_lookalike_domain():
    """The first part of a domain on file was read as the vendor's name, so with 'mail.vrlgroup.in' on file
    'vrlgr0up.in' passed as unrelated (and 'mail.vrlgr0up.in' read "same name with a different ending"); and a subdomain
    before the sender's domain was dropped only when 5 letters or more were left, so 'mail.tc5.com' passed for
    'tcs.com'. Both sides are now also compared as the domains they are registered under (Public Suffix List)."""
    for known, sender, why in (
            ("mail.vrlgroup.in", "vrlgr0up.in", "'o' changed to '0'"),
            ("mail.vrlgroup.in", "mail.vrlgr0up.in", "'o' changed to '0'"),
            ("mail.vrlgroup.in", "billing.vrlgr0up.in", "'o' changed to '0'"),
            ("in.bosch.com", "b0sch.com", "'o' changed to '0'"),
            ("in.bosch.com", "in.b0sch.com", "'o' changed to '0'"),
            ("in.bosch.com", "bosch.co.in", "same name with a different ending (.co.in instead of .com)"),
            ("in.bosch.com", "bosch-india.com", "the real name with extra words ('bosch-india')"),
            ("in.abb.com", "a8b.com", "'b' changed to '8'"),
            ("mail.tci.co.in", "tc1.co.in", "'i' changed to '1'"),
            ("tcs.com", "mail.tc5.com", "'s' changed to '5'"),
            ("abb.com", "billing.a8b.com", "'b' changed to '8'"),
            ("tci.co.in", "mail.tc1.co.in", "'i' changed to '1'"),
            ("mail.vrlgroup.in", "mail.vrlgr\u043eup.in", "'o' changed to Cyrillic '\u043e'")):
        assert compare_domains(known, sender) == why, (known, sender)
        assert compare_domains(registered_domain(known), registered_domain(sender)) == why    # as with no subdomain
    for known, own in (("mail.vrlgroup.in", "vrlgroup.in"), ("mail.vrlgroup.in", "smtp.vrlgroup.in"),
                       ("in.bosch.com", "bosch.com"), ("in.bosch.com", "de.bosch.com"), ("tcs.com", "mail.tcs.com"),
                       ("acme.github.io", "acme.github.io"), ("acme.github.io", "billing.acme.github.io")):
        assert compare_domains(known, own) is None, own                     # the vendor's own registered domain
    for known, other in (("tcs.com", "notifications.tcsion.com"), ("in.abb.com", "gmail.com"),
                         ("acme.github.io", "other.github.io"), ("in.bosch.com", "example.com")):
        assert compare_domains(known, other) is None, other                 # unrelated
    # Still read as written too, as before, so these stay held although they imitate nothing: a subdomain on file is
    # compared with the sender's first part ('mail' with 'mall', 'gmail' and 'mail'; 'in' with 'in'). Dropping them
    # loosens a hold, so it is Chirag's call.
    assert compare_domains("mail.vrlgroup.in", "mall.vrlgroup.in") == "'i' changed to 'l'"
    assert compare_domains("mail.vrlgroup.in", "gmail.com") == "one letter added"
    assert compare_domains("mail.tci.co.in", "mail.example.co.in") == \
        "same name with a different ending (.example.co.in instead of .tci.co.in)"
    assert compare_domains("in.bosch.com", "in.example.com") == "same name with a different ending (.example.com instead of .bosch.com)"


def test_registered_domain_reads_the_public_suffix_list_offline(tmp_path):
    """The list is the copy tldextract ships: nothing is downloaded and nothing is written to disk. In a fresh process an
    audit hook records, and refuses, every connection and name lookup, and records every file opened for writing and
    every folder made, from the import to the answers; there must be none, whatever tldextract logs or swallows."""
    code = (
        "import json, os, sys\n"
        "seen = []\n"
        "WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND\n"
        "def hook(event, args):\n"
        "    if event.startswith(('socket.connect', 'socket.getaddrinfo', 'socket.gethostbyname', 'urllib.Request')):\n"
        "        seen.append(event)\n"
        "        raise OSError('network used: ' + event)\n"
        "    if event == 'open' and ((isinstance(args[1], str) and any(m in args[1] for m in 'wax+'))\n"
        "                            or (args[1] is None and isinstance(args[2], int) and args[2] & WRITE)):\n"
        "        seen.append('write ' + str(args[0]))\n"
        "    if event in ('os.mkdir', 'os.rename', 'os.replace'):\n"
        "        seen.append(event + ' ' + str(args[0]))\n"
        "sys.addaudithook(hook)\n"
        "from settlebot.lookalike import registered_domain\n"
        "found = [registered_domain(d) for d in ('mail.vrlgroup.in', 'in.bosch.com', 'mail.tci.co.in', 'co.in', "
        "'acme.github.io', 'localhost')]\n"
        "print(json.dumps({'found': found, 'seen': seen}))\n")
    env = {**os.environ, "HOME": str(tmp_path), "XDG_CACHE_HOME": str(tmp_path), "TLDEXTRACT_CACHE": str(tmp_path / "t"),
           "PYTHONPATH": str(Path(__file__).resolve().parents[1]), "PYTHONDONTWRITEBYTECODE": "1"}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60, check=False)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got["found"] == ["vrlgroup.in", "bosch.com", "tci.co.in", "", "acme.github.io", ""]
    assert got["seen"] == [], got["seen"]                                  # no connection, lookup or write
    assert list(tmp_path.iterdir()) == []


def test_a_fault_in_the_suffix_list_falls_back_to_reading_domains_as_written(monkeypatch):
    """If tldextract fails (a broken install, say), domains are compared as written, as before the list was used: the
    run goes on and nothing held then passes."""
    from settlebot import lookalike

    def broken(domain):
        raise RuntimeError("no snapshot")
    monkeypatch.setattr(lookalike, "_SUFFIXES", broken)
    assert lookalike.registered_domain("mail.vrlgroup.in") == ""
    assert compare_domains("vrlgroup.in", "vrlgr0up.in") == "'o' changed to '0'"
    assert compare_domains("mail.vrlgroup.in", "mail.vrlgr0up.in") == \
        "same name with a different ending (.vrlgr0up.in instead of .vrlgroup.in)"     # main's reading and reason
    assert compare_domains("tcs.com", "tcs.com") is None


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


def test_a_letter_of_any_alphabet_that_looks_latin_is_read_as_latin():
    """Only Cyrillic letters were read as the Latin letters they look like. A domain with two Greek letters
    ('vrlgrουp.in') or an Armenian, Devanagari or look-alike Latin one passed as unrelated, so the invoice was
    payable; one such letter was caught only as a one-letter edit. Unicode's confusables now say what looks Latin."""
    k = "vrlgroup.in"
    assert compare_domains(k, "vrlgr\u03bf\u03c5p.in") == "'o' changed to Greek '\u03bf' and 'u' changed to Greek '\u03c5'"
    assert compare_domains(k, "vrlgr\u0585\u057dp.in") == \
        "'o' changed to Armenian '\u0585' and 'u' changed to Armenian '\u057d'"
    assert compare_domains(k, "vrlgr\u0966\u0966p.in") is None                # two ० look like oo, not ou
    assert compare_domains(k, "vrlgr\u0966up.in") == "'o' changed to Devanagari '\u0966'"
    assert compare_domains(k, "vrl\u0261r\u03bfup.in") == \
        "'g' changed to '\u0261' (Latin small letter script g) and 'o' changed to Greek '\u03bf'"
    assert compare_domains("hdfc.com", "\u0570dfc.com") == "'h' changed to Armenian '\u0570'"
    assert compare_domains(k, "mail.vrlgr\u03bf\u03c5p.in") is not None       # behind a subdomain too
    assert compare_domains(k, "\u03b5\u03bb\u03bb\u03ac\u03b4\u03b1.gr") is None          # Greek, unrelated
    assert compare_domains("taranginifreight.in", "\u0924\u0930\u0902\u0917\u093f\u0923\u0940.\u092d\u093e\u0930\u0924") is None
    assert compare_domains(k, "vrlgr\u043e\u0443p.in") is None                  # Cyrillic у looks like y: not ou


def test_a_name_in_letters_that_look_latin_is_held_and_says_which():
    """'VRL LΟGΙSΤΙCS' (four Greek capitals) passed as unrelated, past the two-letter edit limit, and a name caught by
    its look said only "look-alike characters in the name", not which. Names are compared as written too, since
    canonical() puts them in capitals, where a Greek ν (looks like v) and Ν (looks like N) are one letter."""
    alike = "look-alike characters in the name: "
    assert compare_names("VRL Logistics Limited", "VRL L\u039fG\u0399S\u03a4\u0399CS LIMITED") == alike + \
        "'O' changed to Greek '\u039f', 'I' changed to Greek '\u0399' twice and 'T' changed to Greek '\u03a4'"
    assert compare_names("TCI Express Limited", "TCI \u0395\u03a7\u03a1RESS LIMITED") == alike + \
        "'E' changed to Greek '\u0395', 'X' changed to Greek '\u03a7' and 'P' changed to Greek '\u03a1'"
    assert compare_names("Navkar Roadways", "\u039da\u03bdkar Roadways") == \
        alike + "'N' changed to Greek '\u039d' and 'v' changed to Greek '\u03bd'"
    assert compare_names("VRL Logistics Limited", "VRL L0GISTICS LIMITED") == alike + "'o' changed to '0'"
    assert compare_names("Tarangini Freight Private Limited", "T\u0430rangini Freight Pvt Ltd") == \
        alike + "'a' changed to Cyrillic '\u0430'"
    assert compare_names("VRL Logistics Limited", "VRL LOGISTICS LTD") is None              # case and form only
    assert compare_names("Bharti Airtel Limited", "BHARTI AIRTEI LIMITED") == alike + "'l' changed to 'I'"   # as written
    assert compare_names("Clove Dental", "Dove Dental") == alike + "'Cl' changed to 'D'"
    hindi = "\u0936\u0930\u094d\u092e\u093e \u091f\u094d\u0930\u0947\u0921\u0930\u094d\u0938"
    assert compare_names("Sharma Traders", hindi) is None
    assert imitated_word("Swiggy", "SW\u0399GG\u03a5", "") == ("SW\u0399GG\u03a5", "SWIGGY")   # a descriptor word


def test_the_letters_read_before_read_the_same():
    """The hand-made Cyrillic table keeps its readings, in capitals too, and Latin letters fold as they did, so
    nothing held before passes now. Every character in the table is outside ASCII and reads as Latin letters or
    digits."""
    cyrillic = {"а": "a", "ь": "b", "с": "c", "ԁ": "d", "е": "e", "ԍ": "g", "һ": "h", "і": "i", "ј": "j", "к": "k",
                "ӏ": "l", "м": "m", "о": "o", "р": "p", "ԛ": "q", "ѕ": "s", "т": "t", "ѵ": "v", "ԝ": "w", "х": "x",
                "у": "y"}
    for letter, latin in cyrillic.items():
        assert skeleton(letter) == skeleton(letter.upper()) == skeleton(latin), letter
    for text, folded in (("arnazon", "amazon"), ("vr1gr0up", "vrlgrovp"), ("cloudco", "dovdco"), ("SW1GGY", "swlggy")):
        assert skeleton(text) == folded
    # The old reading still counts: next to an i for l, a letter read as Latin now (η) would have changed the result.
    assert compare_domains("i\u03b7di\u03b7go.in", "l\u03b7dl\u03b7go.in") == "'i' changed to 'l' twice"
    # Lined up letter by letter only when each changed letter looks like the one it replaced.
    assert compare_domains("wellclinic.in", "vvelldinic.in") == "'w' changed to 'vv' and 'cl' changed to 'd'"
    chars = "".join(LOOKS_LATIN.values())
    assert len(chars) == len(set(chars)) > 600 and not any(c.isascii() for c in chars)
    assert all(re.fullmatch(r"[a-z0-9]+", latin) for latin in LOOKS_LATIN)
    for char, latin in (("\u03bf", "o"), ("\u0570", "h"), ("\u0261", "g"), ("\u0966", "o"), ("\u13aa", "a"),
                        ("\u0131", "i"), ("\u0395", "e"), ("\u03bd", "v"), ("\u039d", "n")):
        assert char in LOOKS_LATIN[latin], (char, latin)


def test_a_letter_nfkc_changes_is_read_as_the_letter_it_looks_like():
    """Regression: NFKC ran before the look-alike table, so a Greek lunate sigma ϲ (looks like c) was read as ς,
    its capital Ϲ as σ (o), and a long ſ (looks like f) as s. With one more look-alike letter beside it, past the
    one-letter edit that caught it alone, 'tϲiεxpress.in' passed as unrelated to 'tciexpress.in', and the invoice was
    payable. Those letters are now also read before NFKC, as what they look like."""
    k = "tciexpress.in"
    assert compare_domains(k, "t\u03f2i\u03b5xpress.in") == "'c' changed to Greek '\u03f2' and 'e' changed to Greek '\u03b5'"
    assert compare_domains(k, "T\u03f9I\u0395XPRESS.IN") == "'c' changed to Greek '\u03f2' and 'e' changed to Greek '\u03b5'"
    assert compare_domains(k, "t\u03f2\u0131express.in") == \
        "'c' changed to Greek '\u03f2' and 'i' changed to '\u0131' (Latin small letter dotless i)"
    assert compare_domains("fedex.com", "\u017fe\u0501ex.com") == \
        "'f' changed to '\u017f' (Latin small letter long s) and 'd' changed to Cyrillic '\u0501'"
    assert compare_domains(k, "mail.t\u03f2i\u03b5xpress.in") is not None           # behind a subdomain too
    assert compare_names("VRL Logistics Limited", "VRL L\u039fG\u0399STI\u03f9S LIMITED") == "look-alike characters in " \
        "the name: 'O' changed to Greek '\u039f', 'I' changed to Greek '\u0399' and 'C' changed to Greek '\u03f9'"
    assert looks_alike("microso\ufb05", "microsoft")                  # \ufb05 is one letter, \u017ft, and looks like ft
    assert compare_names("TCI Express Limited", "TCI EXPRE\u017f\u017f LIMITED") is None   # \u017f is an s: the same name
    # The reading NFKC gives still counts, so nothing alike before passes: \u03f2 and \u03c2 still look alike.
    assert looks_alike("\u03f2", "\u03c2") and looks_alike("a\u03f2me", "acme")
    assert compare_domains(k, "tciexpress.com") == "same name with a different ending (.com instead of .in)"


def test_the_letters_read_before_nfkc_are_the_ones_it_hides(monkeypatch):
    """Each letter in the second table is one NFKC changes, read as what it looks like only before NFKC; every other
    letter NFKC changes already reads as what it looks like (full-width \uff41 as a, a bold \U0001d7cf as 1, so l)."""
    assert {c for chars in LOOKS_LATIN_BEFORE_NFKC.values() for c in chars} == {"\u03f2", "\u03f9", "\u017f", "\ufb05",
                                                                                  "\U0001ee64"}
    for latin, chars in LOOKS_LATIN_BEFORE_NFKC.items():
        for char in chars:
            assert unicodedata.normalize("NFKC", char) != char
            assert skeleton(char) != skeleton(latin) and skeleton(char, before_nfkc=True) == skeleton(latin), char
    for char, latin in (("\uff41", "a"), ("\U0001d7cf", "l"), ("\uff4d", "rn"), ("\u2161", "ll"), ("\u2110", "l")):
        assert skeleton(char) == skeleton(latin), char
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from make_confusables import reads_as
    table = {c: latin for latin, chars in LOOKS_LATIN.items() for c in chars}
    for text in ("\u03f2", "\u03f9", "\u017f", "\ufb05", "\U0001ee64", "\uff41", "\U0001d7cf", "\uff4d", "\u2161",
                 "vrlgr\u03bf\u03c5p", "arnazon", "\u043a\u043c\u0442\u044c\u050d", "VRLGR\u041eUP", "\ua69d"):
        assert reads_as(text, table) == skeleton(text), text                        # the script reads as skeleton() does


def test_a_dot_above_hidden_by_an_i_is_read_as_the_i():
    """Regression: a dotless ı with a combining dot above (U+0307) renders as i, but read as 'l' plus a mark, so
    'tcı̇express.in' passed as unrelated to 'tciexpress.in' and the invoice was payable. UTS #39 section 5.4
    names this: a mark hidden by the letter it sits on. The reason keeps the dot with its letter."""
    k = "tciexpress.in"
    assert compare_domains(k, "tc\u0131\u0307express.in") == \
        "'i' changed to '\u0131\u0307' (Latin small letter dotless i, Combining dot above)"
    assert compare_domains(k, "tci\u0307express.in") == "'i' changed to 'i\u0307' (Combining dot above)"   # was "one letter added"
    assert compare_domains(k, "TC\u0130EXPRESS.IN") == "'i' changed to 'i\u0307' (Combining dot above)"   # İ in small letters
    assert compare_domains(k, "tc\u0131\u0307\u03b5xpress.in") == "'i' changed to '\u0131\u0307' (Latin small letter " \
        "dotless i, Combining dot above) and 'e' changed to Greek '\u03b5'"
    assert compare_names("VRL Logistics Limited", "VRL LOG\u0131\u0307ST\u0131\u0307CS LIMITED") == "look-alike characters " \
        "in the name: 'i' changed to '\u0131\u0307' (Latin small letter dotless i, Combining dot above) twice"
    assert compare_domains(k, "tc\u0237\u0307express.in") is None        # a dotless j with a dot is a j: not tciexpress
    assert compare_domains("vrlgroup.in", "vrlgr\u03bf\u0307up.in") is None   # a dot over an o shows: not alike
    assert compare_domains("vrlgroup.in", "vrlgr\u043eup.in") == "'o' changed to Cyrillic '\u043e'"      # as before


def test_a_character_no_domain_can_hold_inside_a_sender_domain_is_found():
    """Regression: email_domain and sender_domains stop reading at a character no domain can hold, so
    'billing@tc।еxpress.in' (a Devanagari danda, which Unicode lists as looking like l) gave no domain and nothing was
    compared with the vendor's, and after the vendor's own domain the rest was dropped: 'tciexpress.in', a zero width
    space and '.evil.com' read as 'tciexpress.in'. unreadable_domains finds both, with the domain read without them.
    After a whole domain only a character that shows nothing, or one read as a dot, is inside it: anything visible
    there makes an address no mail comes from, and is read as before."""
    def found(value):
        return [(domain, odd) for domain, odd, _ in unreadable_domains(value)]

    danda = "tc\u0964\u0435xpress.in"
    assert sender_domains(f"billing@{danda}") == [] and email_domain(f"billing@{danda}") == f"billing@{danda}"
    assert sender_domains("billing@tciexpress.in\u200b.evil.com") == [("tciexpress.in",) * 2]   # read as the vendor's
    assert unreadable_domains(f"billing@{danda}") == unreadable_domains(danda) == \
        [(danda, ["\u0964"], "")]                                                       # UTS #46 refuses it
    assert found(f"TCI Billing <billing@{danda}>") == [(danda, ["\u0964"])]
    assert found("billing@tci\u200bexpress.in") == [("tci\u200bexpress.in", ["\u200b"])]
    assert unreadable_domains("billing@tciexpress.in\u200b.evil.com!") == \
        [("tciexpress.in\u200b.evil.com", ["\u200b"], "tciexpress.in.evil.com")]
    assert unreadable_domains("TCI <billing@tciexpress.in\u200bfo>") == \
        [("tciexpress.in\u200bfo", ["\u200b"], "tciexpress.info")]                     # shows as tciexpress.info
    assert unreadable_domains("billing@tciexpress.in\u2024evil.com") == \
        [("tciexpress.in\u2024evil.com", ["\u2024"], "tciexpress.in.evil.com")]        # a dot leader reads as a dot
    assert unreadable_domains("billing@vrlgro\u00adup.in")[0][2] == "vrlgroup.in"        # a soft hyphen from a PDF
    assert found('"billing@tciexpress.in" <billing@tc|express.in>') == [("tc|express.in", ["|"])]
    assert found("billing@\u202etciexpress.in") == [("\u202etciexpress.in", ["\u202e"])]
    assert found("billing@tci\u00adexpress.in, ap@v\u0964r\u200bl.in") == \
        [("tci\u00adexpress.in", ["\u00ad"]), ("v\u0964r\u200bl.in", ["\u0964", "\u200b"])]
    # Characters that show nothing though Unicode calls them marks or letters, a dot leader standing for the only dot,
    # and a joiner (check_invoice keeps a domain on file).
    for value, domain, odd in (("billing@vrlgr\u043eup\u034f.in", "vrlgr\u043eup\u034f.in", ["\u034f"]),
                               ("billing@vrlgr\u043e\ufe0fup.in", "vrlgr\u043e\ufe0fup.in", ["\ufe0f"]),
                               ("billing@vrlgr0\u3164up.in", "vrlgr0\u3164up.in", ["\u3164"]),
                               ("billing@tclexpress\u2024in", "tclexpress\u2024in", ["\u2024"]),
                               ("billing@tciexpress\u094d\u200c.in", "tciexpress\u094d\u200c.in", ["\u200c"]),
                               ("billing@vrlgroup.in\u200baccounts@x.in", "vrlgroup.in\u200baccounts", ["\u200b"])):
        assert found(value) == [(domain, odd)], value
    hindi = "\u0924\u0930\u0902\u0917\u093f\u0928\u0940.\u092d\u093e\u0930\u0924"
    for readable in (None, "", "no address", "Accounts Dept.", "vrlgroup.in (billing)", "billing@vrlgroup.in!",
                     "billing@vrlgroup.in.", "billing@vrlgroup.in\u2026", "billing@vrlgroup.in/invoices/7.pdf",
                     "billing@vrlgroup.in; ap@vrlgroup.in", "Billing <billing@vrlgroup.in>\u200f", "a@.in", "xn--",
                     "@@@", "billing@vrlgroup.in2", "billing@xn--vrlgrup-ejg.in", "billing@vrlgroup\u3002in",
                     f"billing@{hindi}", "billing@vrlgr\u043eup.in", "https://vrlgroup.in/contact", "billing@vrl|group",
                     # after a whole domain, something visible: a query, an HTML entity, a separator, a web address
                     "mailto:billing@vrlgroup.in?subject=Invoice.pdf", "VRL &lt;billing@vrlgroup.in&gt;",
                     "billing@vrlgroup.in&nbsp;", "billing@vrlgroup.in|accounts@vrlgroup.in",
                     "billing@vrlgroup.in|www.vrlgroup.in", "billing@vrlgroup.in\u2022accounts@vrlgroup.in",
                     "billing@vrlgroup.in\uff0caccounts@vrlgroup.in", "\u2018billing@vrlgroup.in\u2019s desk",
                     "billing@vrlgroup.in#contact.us",
                     # after a whole domain, nothing follows: the character is not inside it
                     "billing@evil.com\u2024\u3164", "x@tcs.com\ufe52\uffa0", "billing@vrlgroup.in\u200b",
                     # after a whole domain, a character UTS #46 refuses: no mail comes from such an address
                     "billing@tciexpress.in\u200a.evil.com", "billing@tciexpress.in\x1f.evil.com",
                     "billing@vrlgroup.in\u2009|\u2009accounts@vrlgroup.in", "billing@vrlgroup.in\u200eVRL Logistics"):
        assert unreadable_domains(readable) == [], readable


def test_punycode_pythons_idna_codec_refuses_is_read_as_its_letters():
    """Regression: Python's IDNA codec (IDNA2003's) refuses a label with a letter its mapping would change, such as
    Greek ϲ or Latin ſ, so 'xn--tixpress-gbg22d.in', what a mail header carries for 'tϲiεxpress.in', stayed as its
    code and was never compared as the letters. Read as plain punycode, a label counts only when it codes back to
    itself and gives letters, digits or marks, one outside ASCII."""
    puny, letters = "xn--tixpress-gbg22d.in", "t\u03f2i\u03b5xpress.in"
    assert from_punycode(puny) == letters
    assert sender_domains(f"billing@{puny}") == [(puny, puny), (letters, puny)]
    assert compare_domains("tciexpress.in", from_punycode(puny)) == \
        "'c' changed to Greek '\u03f2' and 'e' changed to Greek '\u03b5'"
    assert from_punycode("xn--strae-oqa.de") == "stra\u00dfe.de"            # IDNA2008's ß, which IDNA2003 maps to ss
    assert from_punycode("xn--vrlgrup-ejg.in") == "vrlgr\u043eup.in"       # as before
    assert from_punycode(puny, lenient=False) == puny                      # as before, for the domains on file
    for code in ("xn--a.in", "xn--abc.in", "xn--.in", "xn--ab-.in", "xn--99999999.in"):   # controls, ASCII, broken
        assert from_punycode(code) == code, code


def test_a_descriptor_word_is_also_read_as_written():
    """Regression: imitated_word read a descriptor through canonical(), which puts it in capitals first: a long ſ
    (looks like f) became S and a dotless ı with a dot above (looks like i) was split off its word, so 'ſLIPKΑRT'
    (with a Greek Α) and 'SWı̇GGY' were no imitation and the name the sources gave was posted to."""
    assert imitated_word("Flipkart", "\u017fLIPK\u0391RT", "") == ("\u017fLIPK\u0391RT", "FLIPKART")
    assert imitated_word("Swiggy", "UPI/SW\u0131\u0307GGY/BLR", "") == ("SW\u0131\u0307GGY", "SWIGGY")
    assert imitated_word("Flipkart", "\u017fLIPK\u0391RT", "\u017fLIPK\u0391RT stores") is None   # the source spells it so
    assert imitated_word("Swiggy", "SWIGGY INSTAMART", "") is None
    assert imitated_word("Microsoft", "MICROSOF", "") is None                                     # cut short, as banks do
    assert imitated_word("Swiggy", "SW1GGY", "") == ("SW1GGY", "SWIGGY")                          # as before
    assert imitated_word("Flipkart", "FLIPK\u0391RT", "") == ("FLIPK\u0391RT", "FLIPKART")        # as before
    # A character that shows nothing inside the word hides nothing either.
    assert imitated_word("Swiggy", "SW\u0131\u0307GGY\ufe0f", "") == ("SW\u0131\u0307GGY", "SWIGGY")
    assert imitated_word("Flipkart", "UPI/FLIPK\u0391RT\u034f", "") == ("FLIPK\u0391RT", "FLIPKART")
