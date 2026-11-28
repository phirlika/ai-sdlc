"""FR-022: credentials do not leak through the host's own handling (T005)."""

from __future__ import annotations

import copy
import dataclasses
import json
import logging
import pickle
import traceback

import pytest

from aisdlc.core.config import ConfigError, Secret, load_settings

PLANTED = "planted-s3cret-value-91c2"


def test_string_forms_are_redacted():
    secret = Secret(PLANTED)
    for text in (str(secret), repr(secret), f"{secret}", f"{secret!r}", f"{secret:>40}",
                 # The old formatting styles are exactly what is under test here.
                 "%s %r" % (secret, secret), "{}".format(secret), str([secret]),  # noqa: UP031, UP032
                 str({"password": secret})):
        assert PLANTED not in text


def test_reveal_is_the_only_way_to_read_it():
    assert Secret(PLANTED).reveal() == PLANTED


def test_logging_does_not_leak(caplog):
    with caplog.at_level(logging.DEBUG):
        logging.getLogger("t").warning("value=%s again=%r", Secret(PLANTED), Secret(PLANTED))
    assert PLANTED not in caplog.text


def test_serialization_is_refused():
    secret = Secret(PLANTED)
    with pytest.raises(TypeError):
        json.dumps({"password": secret})
    with pytest.raises(TypeError):
        pickle.dumps(secret)
    with pytest.raises(TypeError):
        vars(secret)


def test_copying_keeps_it_wrapped():
    secret = Secret(PLANTED)
    assert PLANTED not in repr(copy.copy(secret))
    assert PLANTED not in repr(copy.deepcopy(secret))


def test_exception_text_does_not_leak():
    try:
        raise RuntimeError(f"failed with {Secret(PLANTED)}", Secret(PLANTED))
    except RuntimeError:
        assert PLANTED not in traceback.format_exc()


def _write(directory, role, body):
    (directory / f".env.{role}").write_text(body)


BASE = "AISDLC_DB_HOST=127.0.0.1\nAISDLC_DB_PORT=5432\nAISDLC_DB_NAME=x\nAISDLC_STATE_DIR=.state\n"


def test_settings_do_not_leak_through_repr_or_asdict(tmp_path):
    _write(tmp_path, "host", BASE + f"AISDLC_DB_PASSWORD={PLANTED}\n")
    settings = load_settings("host", tmp_path)
    assert settings.db_password.reveal() == PLANTED
    assert PLANTED not in repr(settings)
    assert PLANTED not in str(dataclasses.asdict(settings))


@pytest.mark.parametrize("role", ["owner", "host"])
def test_loader_reads_only_its_own_file(tmp_path, role):
    # Only this role's file exists, so reading any other file would fail.
    _write(tmp_path, role,
           BASE + f"AISDLC_DB_PASSWORD={role}-pw\nAISDLC_OWNER_NAME=someone\n")
    assert load_settings(role, tmp_path).db_password.reveal() == f"{role}-pw"


def test_the_owner_file_must_name_the_human_who_approves(tmp_path):
    _write(tmp_path, "owner", BASE + "AISDLC_DB_PASSWORD=p\n")
    with pytest.raises(ConfigError, match="AISDLC_OWNER_NAME"):
        load_settings("owner", tmp_path)


def test_admin_file_supplies_the_passwords_used_to_create_roles(tmp_path):
    _write(tmp_path, "admin", BASE + "POSTGRES_PASSWORD=a\nAISDLC_OWNER_DB_PASSWORD=o\n"
                                     "AISDLC_HOST_DB_PASSWORD=h\n")
    settings = load_settings("admin", tmp_path)
    assert (settings.db_password.reveal(), settings.owner_db_password.reveal(),
            settings.host_db_password.reveal()) == ("a", "o", "h")


@pytest.mark.parametrize("role", ["owner", "host"])
@pytest.mark.parametrize(
    "key", ["POSTGRES_PASSWORD", "AISDLC_OWNER_DB_PASSWORD", "AISDLC_HOST_DB_PASSWORD"])
def test_non_admin_file_holding_another_roles_password_is_refused(tmp_path, role, key):
    _write(tmp_path, role, BASE + f"AISDLC_DB_PASSWORD=mine\n{key}={PLANTED}\n")
    with pytest.raises(ConfigError) as caught:
        load_settings(role, tmp_path)
    assert PLANTED not in str(caught.value)


def test_process_environment_cannot_supply_a_password(tmp_path, monkeypatch):
    _write(tmp_path, "host", BASE)
    monkeypatch.setenv("AISDLC_DB_PASSWORD", PLANTED)
    with pytest.raises(ConfigError):
        load_settings("host", tmp_path)


def test_malformed_line_error_does_not_repeat_the_line(tmp_path):
    _write(tmp_path, "host", BASE + f"{PLANTED}\n")
    with pytest.raises(ConfigError) as caught:
        load_settings("host", tmp_path)
    assert PLANTED not in str(caught.value)


def test_bad_number_error_does_not_repeat_the_value(tmp_path):
    _write(tmp_path, "host", BASE + f"AISDLC_DB_PASSWORD=p\nAISDLC_REVIEW_LIMIT={PLANTED}\n")
    with pytest.raises(ConfigError) as caught:
        load_settings("host", tmp_path)
    assert PLANTED not in "".join(traceback.format_exception(caught.value))


def test_defaults_match_the_plan_and_can_be_overridden(tmp_path):
    _write(tmp_path, "host", BASE + "AISDLC_DB_PASSWORD=p\n")
    limits = load_settings("host", tmp_path).limits
    assert (limits.claim_renew_seconds, limits.claim_expiry_seconds) == (15, 60)
    assert (limits.delivery_attempts, limits.review_limit, limits.rate_limit_attempts) == (5, 3, 5)
    assert (limits.step_time_limit_seconds, limits.step_failure_limit,
            limits.step_unfinished_limit) == (900, 3, 10)
    assert limits.idle_transaction_seconds == 5
    assert (str(limits.run_cap_usd), str(limits.month_cap_usd)) == ("2", "50")
    _write(tmp_path, "host",
           BASE + "AISDLC_DB_PASSWORD=p\nAISDLC_REVIEW_LIMIT=7\nAISDLC_RUN_CAP_USD=0.5\n")
    limits = load_settings("host", tmp_path).limits
    assert (limits.review_limit, str(limits.run_cap_usd)) == (7, "0.5")
