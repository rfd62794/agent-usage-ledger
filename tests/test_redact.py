import secrets
import string

from agent_usage_ledger.ledger import normalize_moment, normalize_row
from agent_usage_ledger.redact import REDACTED, redact_text, safe_id


def fake_token(n=40):
    """A random mixed-case token, made at test time (never a real credential)."""
    alphabet = string.ascii_letters + string.digits
    while True:
        tok = "".join(secrets.choice(alphabet) for _ in range(n))
        if any(c.isupper() for c in tok) and any(c.islower() for c in tok) \
                and any(c.isdigit() for c in tok):
            return tok


def test_common_secret_shapes_are_redacted():
    tok = fake_token()
    samples = [
        f"sk-{tok}",
        f"ghp_{tok}",
        f"Bearer {tok}",
        f"curl -H 'Authorization: token {tok}'",
        f"api_key={tok[:12]}",
        f"eyJ{tok[:12]}.eyJ{tok[:12]}.{tok[:16]}",
        "AKIA" + "".join(secrets.choice(string.ascii_uppercase) for _ in range(16)),
        f"-----BEGIN PRIVATE KEY-----\n{tok}\n-----END PRIVATE KEY-----",
        tok,
    ]
    for s in samples:
        out = redact_text(f"job notes: {s} end")
        assert REDACTED in out, s
        assert tok[:12] not in out, s


def test_ordinary_text_hex_and_uuids_are_left_alone():
    for s in ["fix parser for release 1.2", "tokens: 5000", "a" * 50,
              "3f786850e387550fdab836ed7e6dc881de23001b",
              "123e4567-e89b-12d3-a456-426614174000"]:
        assert redact_text(s) == s


def test_ids_that_look_like_secrets_are_hashed_and_stay_distinct():
    a, b = f"session-{fake_token()}", f"session-{fake_token()}"
    assert safe_id("sess-main-1") == "sess-main-1"
    ha, hb = safe_id(a), safe_id(b)
    assert ha != hb and ha.startswith("h-") and ha == safe_id(a)
    assert safe_id(ha) == ha                       # idempotent


def test_rows_and_moments_never_store_the_secret():
    tok = fake_token()
    r = normalize_row({"row_id": f"r-{tok}", "ts": "2026-03-02T10:00:00Z",
                       "session": f"s-{tok}", "parent": f"p-{tok}",
                       "job": f"deploy with sk-{tok}", "note": f"Bearer {tok}"})
    blob = repr(r)
    assert tok not in blob
    assert r["job"] == f"deploy with {REDACTED}"
    assert r["session"].startswith("h-") and r["session"] != r["parent"]
    m = normalize_moment({"ts": "2026-03-02T10:00:00Z", "kind": "note", "note": f"key {tok}"})
    assert tok not in repr(m)


def test_parent_links_survive_hashing():
    tok = fake_token()
    parent = normalize_row({"row_id": "a", "ts": "2026-03-02T10:00:00Z", "session": tok})
    child = normalize_row({"row_id": "b", "ts": "2026-03-02T10:00:00Z", "parent": tok})
    assert parent["session"] == child["parent"]
